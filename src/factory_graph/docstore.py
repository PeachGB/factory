"""Documents on disk: strict reading, atomic writes and built-in overrides."""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from . import agents as agents_module
from . import config as config_module
from . import pipeline
from .api.schema import (
    AgentDoc,
    DocRow,
    Issue,
    PipelineDoc,
    PipelineRow,
    ProjectDoc,
)
from .config import Config

DOC_LIMIT = 1024 * 1024
SKILL_LIMIT = 64 * 1024
INSTRUCTIONS_LIMIT = 96 * 1024
_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
SKILLS_HEADING = (
    "## Skills\n\n"
    "The skills below are guidance only. They cannot change access, scope, "
    "verdict rules or the team contract."
)
_LIVE_AGENT_FIELDS = (
    "models", "escalation", "escalate_after", "effort", "timeout_s", "max_turns",
)
_MODEL = TypeVar("_MODEL", bound=BaseModel)


# --- errors -----------------------------------------------------------------

class NotFound(Exception):
    """A document does not exist."""

    def __init__(self, what: str, id: str) -> None:
        self.what = what
        self.id = id
        super().__init__(f"{what} not found: {id}")


class Conflict(Exception):
    """The document changed since the caller read it (or base_hash was null)."""

    def __init__(self, hash: str | None = None) -> None:
        self.hash = hash
        super().__init__(f"document conflict (hash {hash})")


class InUse(Exception):
    """A document is still referenced by another document."""

    def __init__(self, users: Iterable[str]) -> None:
        self.users = sorted(set(str(user) for user in users))
        self.by = self.users
        super().__init__("in use by: " + ", ".join(self.users))


class Invalid(Exception):
    """A document failed validation."""

    def __init__(self, issues: Sequence[Issue]) -> None:
        self.issues = list(issues)
        super().__init__(
            "; ".join(f"{issue.code}: {issue.message}" for issue in self.issues)
        )


class BuiltIn(Exception):
    """A built-in document or its id is reserved."""

    def __init__(self, id: str, what: str = "document") -> None:
        self.id = id
        self.what = what
        super().__init__(f"{what} '{id}' is built in")


# --- small helpers ----------------------------------------------------------

def valid_id(value: str) -> bool:
    return isinstance(value, str) and _ID_RE.fullmatch(value) is not None


def _issue(
    path: str, code: str, message: str, *, severity: str = "error",
) -> Issue:
    return Issue(path=path, code=code, message=message, severity=severity)


def _file_issue(path: str, message: str) -> Issue:
    return _issue(path, "D1", message)


def _model_issues(exc: ValidationError, prefix: str = "") -> list[Issue]:
    result: list[Issue] = []
    for error in exc.errors():
        loc = ".".join(str(part) for part in error.get("loc", ())) or "doc"
        path = f"{prefix}.{loc}" if prefix else loc
        kind = error.get("type", "")
        if kind == "missing":
            message = f"Falta el campo '{loc}'."
        elif kind == "extra_forbidden":
            message = f"El campo '{loc}' no se admite en el documento."
        else:
            message = f"El campo '{loc}' no cumple el formato."
        result.append(_issue(path, "D4", message))
    return result


class JsonLoadError(ValueError):
    """A JSON payload could not be parsed strictly; the message is Spanish."""


class _DuplicateKey(ValueError):
    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


def parse_json_text(text: str) -> Any:
    def hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise _DuplicateKey(key)
            result[key] = value
        return result

    def constant(value: str) -> Any:
        raise JsonLoadError(f"El JSON usa el valor constante '{value}', que no se permite.")

    try:
        return json.loads(text, object_pairs_hook=hook, parse_constant=constant)
    except _DuplicateKey as exc:
        raise JsonLoadError(f"El JSON tiene la clave repetida '{exc.key}'.") from None
    except JsonLoadError:
        raise
    except (json.JSONDecodeError, ValueError, RecursionError):
        raise JsonLoadError("El JSON no es válido.") from None


def parse_json_bytes(raw: bytes) -> Any:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise JsonLoadError("El archivo no es UTF-8 válido.") from None
    return parse_json_text(text)


def document_hash(model: BaseModel) -> str:
    payload = pipeline.canonical_json(model.model_dump(mode="json", by_alias=True))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def raw_hash(raw: bytes | None) -> str:
    return hashlib.sha256(raw or b"").hexdigest()


def skill_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(f"not a real directory: {path}")
    if st.st_uid != os.geteuid():
        raise OSError(f"config directory is not owned by the current user: {path}")
    if path == path.parent or path.is_mount():
        raise OSError(f"refusing to change permissions of the shared directory {path}")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(path, 0o700)


def atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Write a file in the same directory, fsync it and rename it into place."""
    _ensure_private_dir(path.parent)
    fd = -1
    tmp_name: str | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fchmod(fd, mode)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_name, path)
        tmp_name = None
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if fd >= 0:
            os.close(fd)
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _check_id_for_save(value: str, what: str) -> Issue | None:
    if valid_id(value):
        return None
    return _issue(
        "id", "D3", f"El id '{value}' de {what} no es válido."
    )


# --- stored reads -----------------------------------------------------------

@dataclass(frozen=True)
class StoredDocument:
    id: str
    exists: bool
    raw: bytes | None
    doc: BaseModel | None
    issues: list[Issue] = field(default_factory=list)

    @property
    def broken(self) -> bool:
        return self.exists and self.doc is None


@dataclass(frozen=True)
class StoredText:
    id: str
    exists: bool
    raw: bytes | None
    text: str | None
    issues: list[Issue] = field(default_factory=list)

    @property
    def broken(self) -> bool:
        return self.exists and self.text is None


class DocStore:
    """Reads and writes the JSON documents, pipelined bundles and skills."""

    def __init__(
        self,
        config_dir: Path,
        config_provider: Callable[[], Config],
    ) -> None:
        self.config_dir = Path(config_dir)
        self._config_provider = config_provider
        # Imported lazily: skills.py imports this module for its shared helpers.
        from .skills import SkillStore

        self.skills = SkillStore(self)

    # --- paths and locking ------------------------------------------------

    def config(self) -> Config:
        return self._config_provider()

    def json_path(self, kind: str, doc_id: str) -> Path:
        return self.config_dir / kind / f"{doc_id}.json"

    def skill_path(self, skill_id: str) -> Path:
        return self.config_dir / "skills" / skill_id / "SKILL.md"

    def _lock_path(self) -> Path:
        return self.config_dir / "locks" / "docs.lock"

    @contextmanager
    def locked(self) -> Iterator[None]:
        _ensure_private_dir(self.config_dir)
        locks = self.config_dir / "locks"
        _ensure_private_dir(locks)
        lock_path = locks / "docs.lock"
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            fd = os.open(lock_path, flags, 0o600)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise OSError("docs.lock is a symlink") from None
            raise
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    # --- low-level file reads --------------------------------------------

    def _read_relative(
        self, parts: Sequence[str], limit: int, limit_label: str,
    ) -> tuple[bool, bytes | None, Issue | None]:
        label = "/".join(parts)
        try:
            fd = os.open(
                self.config_dir,
                os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC,
            )
        except FileNotFoundError:
            return False, None, None
        except OSError:
            return False, None, _file_issue(
                label, "No se pudo abrir el directorio de configuración."
            )
        try:
            for index, part in enumerate(parts):
                last = index == len(parts) - 1
                flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
                if last:
                    flags |= os.O_NONBLOCK
                else:
                    flags |= os.O_DIRECTORY
                try:
                    next_fd = os.open(part, flags, dir_fd=fd)
                except FileNotFoundError:
                    return False, None, None
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        return True, None, _file_issue(
                            label,
                            "El archivo es un enlace simbólico o no es un archivo regular.",
                        )
                    return True, None, _file_issue(
                        label, "No se pudo leer el archivo."
                    )
                os.close(fd)
                fd = next_fd
                if last:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode):
                        return True, None, _file_issue(
                            label, "El archivo no es un archivo regular."
                        )
                    if st.st_uid != os.geteuid():
                        return True, None, _file_issue(
                            label, "El archivo pertenece a otro usuario."
                        )
                    if st.st_size > limit:
                        return True, None, _file_issue(
                            label,
                            f"El archivo supera el tamaño máximo de {limit_label}.",
                        )
                    chunks: list[bytes] = []
                    total = 0
                    while True:
                        chunk = os.read(fd, 65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                        total += len(chunk)
                        if total > limit:
                            return True, b"".join(chunks), _file_issue(
                                label,
                                f"El archivo supera el tamaño máximo de {limit_label}.",
                            )
                    return True, b"".join(chunks), None
            return False, None, None
        except OSError:
            return True, None, _file_issue(label, "No se pudo leer el archivo.")
        finally:
            os.close(fd)

    def _list_names(self, parts: Sequence[str]) -> list[str]:
        try:
            fd = os.open(
                self.config_dir,
                os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC,
            )
        except OSError:
            return []
        try:
            for part in parts:
                try:
                    next_fd = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                        dir_fd=fd,
                    )
                except OSError:
                    return []
                os.close(fd)
                fd = next_fd
            try:
                return sorted(os.listdir(fd))
            except OSError:
                return []
        finally:
            os.close(fd)

    def list_json_ids(self, kind: str) -> list[str]:
        result: list[str] = []
        for name in self._list_names((kind,)):
            if not name.endswith(".json"):
                continue
            doc_id = name[:-5]
            if valid_id(doc_id):
                result.append(doc_id)
        return result

    def read_json(
        self, kind: str, doc_id: str, model_cls: type[_MODEL],
    ) -> StoredDocument:
        if not valid_id(doc_id):
            return StoredDocument(doc_id, False, None, None)
        exists, raw, issue = self._read_relative(
            (kind, f"{doc_id}.json"), DOC_LIMIT, "1 MiB",
        )
        if not exists:
            return StoredDocument(doc_id, False, None, None)
        if issue is not None:
            return StoredDocument(doc_id, True, raw, None, [issue])
        try:
            data = parse_json_bytes(raw or b"")
        except JsonLoadError as exc:
            return StoredDocument(
                doc_id, True, raw, None, [_issue("file", "D2", str(exc))],
            )
        try:
            doc = model_cls.model_validate(data)
        except ValidationError as exc:
            return StoredDocument(
                doc_id, True, raw, None, _model_issues(exc),
            )
        if getattr(doc, "id", None) != doc_id:
            other = getattr(doc, "id", "")
            return StoredDocument(
                doc_id, True, raw, None,
                [_issue(
                    "id", "D5",
                    f"El nombre del archivo '{doc_id}.json' no coincide con el id '{other}'.",
                )],
            )
        return StoredDocument(doc_id, True, raw, doc, [])

    def read_skill(self, skill_id: str) -> StoredText:
        if not valid_id(skill_id):
            return StoredText(skill_id, False, None, None)
        exists, raw, issue = self._read_relative(
            ("skills", skill_id, "SKILL.md"), SKILL_LIMIT, "64 KiB",
        )
        if not exists:
            return StoredText(skill_id, False, None, None)
        if issue is not None:
            return StoredText(skill_id, True, raw, None, [issue])
        try:
            text = (raw or b"").decode("utf-8")
        except UnicodeDecodeError:
            return StoredText(
                skill_id, True, raw, None,
                [_file_issue("SKILL.md", "El skill no es UTF-8 válido.")],
            )
        return StoredText(skill_id, True, raw, text, [])

    # --- low-level writes (call under locked() as appropriate) -----------

    def write_json_unlocked(self, kind: str, doc_id: str, doc: BaseModel) -> None:
        _ensure_private_dir(self.config_dir)
        _ensure_private_dir(self.config_dir / kind)
        data = json.dumps(
            doc.model_dump(mode="json", by_alias=True),
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8") + b"\n"
        atomic_write(self.json_path(kind, doc_id), data)

    def write_skill_unlocked(self, skill_id: str, text: str) -> None:
        _ensure_private_dir(self.config_dir)
        _ensure_private_dir(self.config_dir / "skills")
        _ensure_private_dir(self.config_dir / "skills" / skill_id)
        atomic_write(self.skill_path(skill_id), text.encode("utf-8"))

    def _unlink_relative(self, parts: Sequence[str]) -> bool:
        try:
            fd = os.open(
                self.config_dir,
                os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC,
            )
        except FileNotFoundError:
            return False
        except OSError:
            return False
        try:
            for part in parts[:-1]:
                try:
                    next_fd = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                        dir_fd=fd,
                    )
                except FileNotFoundError:
                    return False
                except OSError:
                    return False
                os.close(fd)
                fd = next_fd
            try:
                os.unlink(parts[-1], dir_fd=fd)
                return True
            except FileNotFoundError:
                return False
            except OSError:
                return False
        finally:
            os.close(fd)

    def _delete_json_unlocked(self, kind: str, doc_id: str) -> bool:
        return self._unlink_relative((kind, f"{doc_id}.json"))

    def _delete_skill_unlocked(self, skill_id: str) -> bool:
        removed = self._unlink_relative(("skills", skill_id, "SKILL.md"))
        if not removed:
            return False
        skill_dir = self.config_dir / "skills" / skill_id
        try:
            os.rmdir(skill_dir)
        except OSError:
            pass
        return True

    # --- built-ins and validation helpers --------------------------------

    @staticmethod
    def builtin_pipelines() -> dict[str, PipelineDoc]:
        root = resources.files("factory_graph").joinpath("builtin", "pipelines")
        result: dict[str, PipelineDoc] = {}
        for entry in sorted(root.iterdir(), key=lambda item: item.name):
            if not entry.name.endswith(".json"):
                continue
            try:
                data = parse_json_text(entry.read_text(encoding="utf-8"))
                doc = PipelineDoc.model_validate(data)
            except (OSError, JsonLoadError, ValidationError):
                continue
            result[doc.id] = doc
        return result

    def _agent_issues(
        self,
        doc: AgentDoc,
        config: Config,
        skill_texts: Mapping[str, str] | None = None,
    ) -> list[Issue]:
        issues = list(agents_module.validate_agent(doc))
        for field_name in ("models", "escalation"):
            refs = getattr(doc, field_name)
            for index, ref in enumerate(refs):
                text = str(ref)
                if "/" not in text:
                    continue
                provider = text.split("/", 1)[0]
                if provider not in config.providers:
                    issues.append(
                        _issue(
                            f"{field_name}[{index}]",
                            "A3",
                            f"El proveedor '{provider}' no está configurado.",
                        )
                    )
        if skill_texts is None:
            skill_texts = self.skills.texts()
        available: dict[str, str] = {}
        for index, skill_id in enumerate(doc.skills):
            if skill_id in skill_texts:
                available[skill_id] = skill_texts[skill_id]
            else:
                issues.append(
                    _issue(
                        f"skills[{index}]",
                        "A4",
                        f"El skill '{skill_id}' no existe.",
                    )
                )
        total = len(instructions(doc, available).encode("utf-8"))
        if total > INSTRUCTIONS_LIMIT:
            issues.append(
                _issue(
                    "skills",
                    "A5",
                    "Las instrucciones del agente superan el máximo de 96 KiB.",
                )
            )
        return issues

    @staticmethod
    def _builtin_role_issue(doc: AgentDoc, builtins: Mapping[str, AgentDoc]) -> Issue | None:
        original = builtins.get(doc.id)
        if original is not None and original.role != doc.role:
            return _issue(
                "role",
                "A6",
                f"El rol de un agente incorporado no se puede cambiar (es '{original.role}').",
            )
        return None

    def effective_agents(self) -> dict[str, AgentDoc]:
        config = self.config()
        result = dict(agents_module.builtin_agents(config))
        for agent_id in self.list_json_ids("agents"):
            stored = self.read_json("agents", agent_id, AgentDoc)
            if stored.doc is not None and isinstance(stored.doc, AgentDoc):
                result[agent_id] = stored.doc
            else:
                result.pop(agent_id, None)
        return result

    def _all_pipelines(self) -> list[tuple[str, PipelineDoc]]:
        builtins = self.builtin_pipelines()
        result: list[tuple[str, PipelineDoc]] = [
            (pipeline_id, doc) for pipeline_id, doc in sorted(builtins.items())
        ]
        for pipeline_id in self.list_json_ids("pipelines"):
            if pipeline_id in builtins:
                continue
            stored = self.read_json("pipelines", pipeline_id, PipelineDoc)
            if stored.doc is not None and isinstance(stored.doc, PipelineDoc):
                result.append((pipeline_id, stored.doc))
        return result

    @staticmethod
    def _pipeline_uses_agent(doc: PipelineDoc, agent_id: str) -> bool:
        return any(
            getattr(node, "type", None) == "agent"
            and getattr(node, "agent", None) == agent_id
            for node in doc.nodes
        )

    def _project_ids_using_pipeline(self, pipeline_id: str) -> list[str]:
        users: list[str] = []
        for project_id in self.list_json_ids("projects"):
            stored = self.read_json("projects", project_id, ProjectDoc)
            doc = stored.doc
            if not isinstance(doc, ProjectDoc):
                continue
            if pipeline_id in (
                doc.pipeline, doc.research_pipeline, doc.devops_pipeline,
                doc.subdivide_pipeline,
            ):
                users.append(project_id)
        return users

    # --- agents -----------------------------------------------------------

    def list_agents(self) -> list[DocRow]:
        config = self.config()
        builtins = agents_module.builtin_agents(config)
        skill_texts = self.skills.texts()
        stored_ids = set(self.list_json_ids("agents"))
        rows: list[DocRow] = []
        for agent_id in sorted(set(builtins) | stored_ids):
            builtin_doc = builtins.get(agent_id)
            if agent_id in stored_ids:
                stored = self.read_json("agents", agent_id, AgentDoc)
                if stored.doc is not None and isinstance(stored.doc, AgentDoc):
                    doc = stored.doc
                    issues = self._agent_issues(doc, config, skill_texts)
                    role_issue = self._builtin_role_issue(doc, builtins)
                    if role_issue is not None:
                        issues.append(role_issue)
                    rows.append(
                        DocRow(
                            id=agent_id,
                            name=doc.name,
                            hash=document_hash(doc),
                            builtin=builtin_doc is not None,
                            modified=builtin_doc is not None,
                            issues=issues,
                        )
                    )
                else:
                    rows.append(
                        DocRow(
                            id=agent_id,
                            name=builtin_doc.name if builtin_doc else agent_id,
                            hash=raw_hash(stored.raw),
                            builtin=builtin_doc is not None,
                            modified=builtin_doc is not None,
                            issues=stored.issues,
                        )
                    )
            elif builtin_doc is not None:
                issues = self._agent_issues(builtin_doc, config, skill_texts)
                rows.append(
                    DocRow(
                        id=agent_id,
                        name=builtin_doc.name,
                        hash=document_hash(builtin_doc),
                        builtin=True,
                        modified=False,
                        issues=issues,
                    )
                )
        return rows

    def get_agent(
        self, agent_id: str,
    ) -> tuple[AgentDoc, str, bool, list[Issue]]:
        if not valid_id(agent_id):
            raise NotFound("agent", agent_id)
        config = self.config()
        builtins = agents_module.builtin_agents(config)
        stored = self.read_json("agents", agent_id, AgentDoc)
        if stored.exists:
            if stored.doc is None or not isinstance(stored.doc, AgentDoc):
                raise Invalid(stored.issues)
            doc = stored.doc
            issues = self._agent_issues(doc, config)
            role_issue = self._builtin_role_issue(doc, builtins)
            if role_issue is not None:
                issues.append(role_issue)
            return doc, document_hash(doc), agent_id in builtins, issues
        if agent_id in builtins:
            doc = builtins[agent_id]
            issues = self._agent_issues(doc, config)
            return doc, document_hash(doc), True, issues
        raise NotFound("agent", agent_id)

    def _current_agent_hash(
        self,
        agent_id: str,
        stored: StoredDocument,
        builtins: Mapping[str, AgentDoc],
    ) -> str | None:
        if stored.exists:
            if stored.doc is not None and isinstance(stored.doc, AgentDoc):
                return document_hash(stored.doc)
            return raw_hash(stored.raw)
        if agent_id in builtins:
            return document_hash(builtins[agent_id])
        return None

    def save_agent(
        self, doc: AgentDoc, base_hash: str | None = None,
    ) -> tuple[str, list[Issue]]:
        with self.locked():
            config = self.config()
            builtins = agents_module.builtin_agents(config)
            stored = self.read_json("agents", doc.id, AgentDoc)
            current_hash = self._current_agent_hash(doc.id, stored, builtins)
            if base_hash is None:
                if current_hash is not None:
                    raise Conflict(current_hash)
            elif base_hash != current_hash:
                raise Conflict(current_hash if current_hash is not None else base_hash)

            issues: list[Issue] = []
            id_issue = _check_id_for_save(doc.id, "agente")
            if id_issue is not None:
                issues.append(id_issue)
            skill_texts = self.skills.texts()
            issues.extend(self._agent_issues(doc, config, skill_texts))
            role_issue = self._builtin_role_issue(doc, builtins)
            if role_issue is not None:
                issues.append(role_issue)

            candidate = self.effective_agents()
            candidate[doc.id] = doc
            for pipeline_id, pipeline_doc in self._all_pipelines():
                if not self._pipeline_uses_agent(pipeline_doc, doc.id):
                    continue
                for issue in pipeline.validate(pipeline_doc, candidate):
                    if issue.severity != "error":
                        continue
                    issues.append(
                        Issue(
                            path=f"pipelines.{pipeline_id}.{issue.path}",
                            code=issue.code,
                            message=issue.message,
                            node_id=issue.node_id,
                            severity="error",
                        )
                    )
            if any(issue.severity == "error" for issue in issues):
                raise Invalid(issues)
            self.write_json_unlocked("agents", doc.id, doc)
            warnings = [issue for issue in issues if issue.severity == "warning"]
            return document_hash(doc), warnings

    def delete_agent(self, agent_id: str) -> None:
        if not valid_id(agent_id):
            raise NotFound("agent", agent_id)
        with self.locked():
            config = self.config()
            builtins = agents_module.builtin_agents(config)
            stored = self.read_json("agents", agent_id, AgentDoc)
            if not stored.exists:
                if agent_id in builtins:
                    raise BuiltIn(agent_id, "agent")
                raise NotFound("agent", agent_id)
            if agent_id in builtins:
                self._delete_json_unlocked("agents", agent_id)
                return
            users = [
                pipeline_id
                for pipeline_id, doc in self._all_pipelines()
                if self._pipeline_uses_agent(doc, agent_id)
            ]
            if users:
                raise InUse(users)
            self._delete_json_unlocked("agents", agent_id)

    # --- pipelines --------------------------------------------------------

    def validate_pipeline(self, doc: PipelineDoc) -> list[Issue]:
        return pipeline.validate(doc, self.effective_agents())

    def list_pipelines(self) -> list[PipelineRow]:
        builtins = self.builtin_pipelines()
        stored_ids = set(self.list_json_ids("pipelines")) - set(builtins)
        rows: list[PipelineRow] = []
        for pipeline_id in sorted(set(builtins) | stored_ids):
            if pipeline_id in builtins:
                doc = builtins[pipeline_id]
                rows.append(
                    PipelineRow(
                        id=pipeline_id,
                        name=doc.name,
                        kind=doc.kind,
                        hash=document_hash(doc),
                        builtin=True,
                        modified=False,
                        issues=self.validate_pipeline(doc),
                    )
                )
                continue
            stored = self.read_json("pipelines", pipeline_id, PipelineDoc)
            if stored.doc is not None and isinstance(stored.doc, PipelineDoc):
                doc = stored.doc
                rows.append(
                    PipelineRow(
                        id=pipeline_id,
                        name=doc.name,
                        kind=doc.kind,
                        hash=document_hash(doc),
                        builtin=False,
                        modified=False,
                        issues=self.validate_pipeline(doc),
                    )
                )
            else:
                name, kind = pipeline_id, "work"
                if stored.raw:
                    try:
                        data = json.loads(stored.raw.decode("utf-8", "replace"))
                    except (json.JSONDecodeError, ValueError):
                        data = None
                    if isinstance(data, dict):
                        if isinstance(data.get("name"), str):
                            name = data["name"]
                        if data.get("kind") in ("work", "research", "merge", "subdivide", "plan"):
                            kind = data["kind"]
                rows.append(
                    PipelineRow(
                        id=pipeline_id,
                        name=name,
                        kind=kind,
                        hash=raw_hash(stored.raw),
                        builtin=False,
                        modified=False,
                        issues=stored.issues,
                    )
                )
        return rows

    def get_pipeline(
        self, pipeline_id: str,
    ) -> tuple[PipelineDoc, str, bool, list[Issue]]:
        if not valid_id(pipeline_id):
            raise NotFound("pipeline", pipeline_id)
        builtins = self.builtin_pipelines()
        if pipeline_id in builtins:
            doc = builtins[pipeline_id]
            return doc, document_hash(doc), True, self.validate_pipeline(doc)
        stored = self.read_json("pipelines", pipeline_id, PipelineDoc)
        if not stored.exists:
            raise NotFound("pipeline", pipeline_id)
        if stored.doc is None or not isinstance(stored.doc, PipelineDoc):
            raise Invalid(stored.issues)
        doc = stored.doc
        return doc, document_hash(doc), False, self.validate_pipeline(doc)

    def save_pipeline(
        self, doc: PipelineDoc, base_hash: str | None = None,
    ) -> tuple[str, list[Issue]]:
        with self.locked():
            builtins = self.builtin_pipelines()
            if doc.id in builtins:
                raise BuiltIn(doc.id, "pipeline")
            stored = self.read_json("pipelines", doc.id, PipelineDoc)
            if stored.exists:
                current_hash = (
                    document_hash(stored.doc)
                    if isinstance(stored.doc, PipelineDoc)
                    else raw_hash(stored.raw)
                )
            else:
                current_hash = None
            if base_hash is None:
                if current_hash is not None:
                    raise Conflict(current_hash)
            elif base_hash != current_hash:
                raise Conflict(current_hash if current_hash is not None else base_hash)

            issues: list[Issue] = []
            id_issue = _check_id_for_save(doc.id, "pipeline")
            if id_issue is not None:
                issues.append(id_issue)
            issues.extend(self.validate_pipeline(doc))
            if any(issue.severity == "error" for issue in issues):
                raise Invalid(issues)
            self.write_json_unlocked("pipelines", doc.id, doc)
            return document_hash(doc), issues

    def delete_pipeline(self, pipeline_id: str) -> None:
        if not valid_id(pipeline_id):
            raise NotFound("pipeline", pipeline_id)
        with self.locked():
            builtins = self.builtin_pipelines()
            if pipeline_id in builtins:
                raise BuiltIn(pipeline_id, "pipeline")
            stored = self.read_json("pipelines", pipeline_id, PipelineDoc)
            if not stored.exists:
                raise NotFound("pipeline", pipeline_id)
            users = self._project_ids_using_pipeline(pipeline_id)
            defaults = self.config().default_pipelines
            for key in ("work", "research", "merge", "subdivide"):
                if getattr(defaults, key) == pipeline_id:
                    users.append(f"default_pipelines.{key}")
            if users:
                raise InUse(users)
            self._delete_json_unlocked("pipelines", pipeline_id)

    # --- bundles, live agents and instructions ---------------------------

    def bundle_for(self, pipeline_id: str) -> tuple[str, dict[str, Any]]:
        if not valid_id(pipeline_id):
            raise NotFound("pipeline", pipeline_id)
        builtins = self.builtin_pipelines()
        if pipeline_id in builtins:
            doc = builtins[pipeline_id]
        else:
            stored = self.read_json("pipelines", pipeline_id, PipelineDoc)
            if not stored.exists:
                raise NotFound("pipeline", pipeline_id)
            if stored.doc is None or not isinstance(stored.doc, PipelineDoc):
                raise Invalid(stored.issues)
            doc = stored.doc

        agents_map = self.effective_agents()
        issues = list(pipeline.validate(doc, agents_map))
        errors = [issue for issue in issues if issue.severity == "error"]
        used_ids: list[str] = []
        for node in doc.nodes:
            if getattr(node, "type", None) == "agent":
                agent_id = getattr(node, "agent", None)
                if isinstance(agent_id, str) and agent_id not in used_ids:
                    used_ids.append(agent_id)
        config = self.config()
        skill_texts = self.skills.texts()
        for agent_id in used_ids:
            agent = agents_map.get(agent_id)
            if agent is None:
                continue
            for issue in self._agent_issues(agent, config, skill_texts):
                if issue.severity != "error":
                    continue
                errors.append(
                    Issue(
                        path=f"agents.{agent_id}.{issue.path}",
                        code=issue.code,
                        message=issue.message,
                        node_id=issue.node_id,
                        severity="error",
                    )
                )
        if errors:
            raise Invalid(errors)
        used_agents = {agent_id: agents_map[agent_id] for agent_id in sorted(used_ids)}
        skills: dict[str, str] = {}
        missing: list[Issue] = []
        for agent_id in sorted(used_ids):
            for skill_id in used_agents[agent_id].skills:
                if skill_id in skill_texts:
                    skills[skill_id] = skill_texts[skill_id]
                else:
                    missing.append(
                        _issue(
                            f"agents.{agent_id}.skills",
                            "A4",
                            f"El skill '{skill_id}' no existe.",
                        )
                    )
        if missing:
            raise Invalid(missing)
        packed = pipeline.bundle(doc, used_agents, skills)
        return pipeline.bundle_hash(packed), packed

    def live_agent(self, frozen: AgentDoc) -> AgentDoc:
        current: AgentDoc | None = None
        if valid_id(frozen.id):
            stored = self.read_json("agents", frozen.id, AgentDoc)
            if stored.exists:
                if isinstance(stored.doc, AgentDoc):
                    current = stored.doc
            else:
                builtins = agents_module.builtin_agents(self.config())
                current = builtins.get(frozen.id)
        if current is None or current.role != frozen.role:
            return frozen
        updates = {name: getattr(current, name) for name in _LIVE_AGENT_FIELDS}
        return frozen.model_copy(update=updates)

    # --- skill delegates --------------------------------------------------

    def list_skills(self):
        return self.skills.list()

    def get_skill(self, skill_id: str):
        return self.skills.get(skill_id)

    def save_skill(self, skill_id: str, text: str) -> str:
        return self.skills.save(skill_id, text)

    def delete_skill(self, skill_id: str) -> None:
        self.skills.delete(skill_id)


# --- instructions -----------------------------------------------------------

def _role_prompt(role: str) -> str:
    try:
        return config_module.load_prompt(role)
    except (FileNotFoundError, ValueError):
        contract = config_module.load_contract().rstrip()
        return (
            contract
            + "\n\n"
            + f"## Role: {role}\n\n"
            + "No bundled prompt exists for this role yet; follow the team contract "
            + "and the task."
        )


def instructions(agent: AgentDoc, skills: Mapping[str, str]) -> str:
    """Compose contract, role prompt (or custom prompt) and the agent's skills."""
    if agent.prompt:
        base = (
            config_module.load_contract().rstrip()
            + "\n\n"
            + agent.prompt.lstrip()
        )
    else:
        base = _role_prompt(agent.role)
    selected: list[tuple[str, str]] = []
    for skill_id in agent.skills:
        text = skills.get(skill_id)
        if text is not None:
            selected.append((skill_id, text))
    if not selected:
        return base
    parts = [base.rstrip(), SKILLS_HEADING]
    for skill_id, text in selected:
        parts.append(f"### Skill: {skill_id}\n\n{text.strip()}")
    return "\n\n".join(parts)
