"""Project documents: probing repositories and validating project settings."""
from __future__ import annotations

import os
import re
import shutil
import stat
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from . import config as config_module
from . import gitflow, proc
from .api.schema import Issue, PipelineDoc, ProjectDoc, ProjectDocInput, ProjectProbeResult
from .config import Config
from .docstore import (
    DocStore,
    Conflict,
    Invalid,
    NotFound,
    _model_issues,
    atomic_write,
    document_hash,
    valid_id,
)

DEFAULT_INTEGRATION_BRANCH = "factory/integration"
_GIT_TIMEOUT_S = 30.0
_MAX_OUTPUT = 4 * 1024 * 1024
_PIPELINE_FIELDS = (
    ("pipeline", "work"),
    ("research_pipeline", "research"),
    ("devops_pipeline", "merge"),
    ("subdivide_pipeline", "subdivide"),
)


class RepoError(Exception):
    """The repository cannot be used by a project. `reason` is API data."""

    def __init__(self, reason: str, message: str | None = None, *, detail: str | None = None) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(message or f"repository error: {reason}")


class BadState(Exception):
    """The project cannot change in its current state."""

    def __init__(
        self,
        state: str,
        allowed: Sequence[str] = (),
        message: str | None = None,
    ) -> None:
        self.state = state
        self.allowed = list(allowed)
        super().__init__(message or f"bad state: {state}")


@dataclass(frozen=True)
class StoredProject:
    doc: ProjectDoc
    hash: str
    issues: list[Issue]


def _issue(path: str, code: str, message: str, *, severity: str = "error") -> Issue:
    return Issue(path=path, code=code, message=message, severity=severity)


def _slug(name: str) -> str:
    normalized = (
        unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    )
    cleaned = re.sub(r"[^a-z0-9]+", "-", normalized.lower()).strip("-")
    if not cleaned:
        cleaned = "project"
    if not cleaned[0].isalpha():
        cleaned = "p-" + cleaned
    cleaned = cleaned[:32].rstrip("-")
    if not cleaned:
        cleaned = "project"
    if not cleaned[0].isalpha():
        cleaned = ("p-" + cleaned)[:32].rstrip("-")
    return cleaned


def _unique_slug(base: str, existing: set[str]) -> str:
    if base not in existing:
        return base
    suffix = 2
    while True:
        tail = f"-{suffix}"
        prefix = base[: 32 - len(tail)].rstrip("-") or "p"
        candidate = prefix + tail
        if candidate not in existing:
            return candidate
        suffix += 1


def _git_prefix(cwd: Path) -> list[str]:
    argv = ["git", "--no-pager", "-C", str(cwd)]
    for conf in gitflow._GLOBAL_FLAGS:
        argv.extend(["-c", conf])
    return argv


def _git(
    cwd: Path,
    args: Sequence[str],
    *,
    overrides: Sequence[tuple[str, str]] = (),
    timeout_s: float = _GIT_TIMEOUT_S,
) -> proc.ProcResult:
    argv = _git_prefix(cwd)
    argv.extend(args)
    env = gitflow._env()
    if overrides:
        env = dict(env)
        env["GIT_CONFIG_COUNT"] = str(len(overrides))
        for index, (key, value) in enumerate(overrides):
            env[f"GIT_CONFIG_KEY_{index}"] = key
            env[f"GIT_CONFIG_VALUE_{index}"] = value
    return proc.run(
        argv,
        env=env,
        cwd=cwd,
        timeout_s=timeout_s,
        max_output=_MAX_OUTPUT,
    )


def _driver_overrides(repo: Path) -> list[tuple[str, str]]:
    try:
        return gitflow._read_driver_overrides(_git_prefix(repo), repo, _GIT_TIMEOUT_S)
    except gitflow.WorkspaceError as exc:
        raise RepoError("not_git", str(exc)) from None


def _info_attributes_has_filter(
    repo: Path, overrides: Sequence[tuple[str, str]],
) -> bool:
    res = _git(
        repo,
        ["rev-parse", "--path-format=absolute", "--git-path", "info/attributes"],
        overrides=overrides,
    )
    if res.timed_out or res.exit_code != 0 or not res.stdout.strip():
        raise RepoError("not_git", "could not inspect the repository attributes")
    path = Path(gitflow._line(res.stdout))
    try:
        content = gitflow._read_regular(path, 1_048_576)
    except FileNotFoundError:
        return False
    except OSError:
        raise RepoError("lfs", "could not inspect repository attributes safely") from None
    return gitflow.GitWorkspace._attributes_use_filter(content)


def _inspect_repo(path: str | Path) -> tuple[str, list[str], str | None, bool]:
    raw = os.fspath(path)
    if not raw or "\0" in raw:
        raise RepoError("not_git", "not a git repository")
    try:
        raw = config_module.expand_repo_path(raw)
    except ValueError as exc:
        raise RepoError("not_git", str(exc)) from None
    real = os.path.realpath(raw)
    if not os.path.isdir(real):
        raise RepoError("not_git", "not a git repository")
    if (
        not (Path(real) / ".git").exists()
        and (Path(real) / "HEAD").is_file()
        and (Path(real) / "objects").is_dir()
    ):
        raise RepoError("bare", "bare repositories are not supported")
    res = _git(Path(real), ["rev-parse", "--is-bare-repository", "--is-inside-work-tree"])
    if res.timed_out or res.exit_code != 0:
        raise RepoError("not_git", "not a git repository")
    flags = [gitflow._decode(line).strip() for line in res.stdout.splitlines()]
    if flags and flags[0] == "true":
        raise RepoError("bare", "bare repositories are not supported")
    if len(flags) < 2 or flags[1] != "true":
        raise RepoError("not_git", "not a git work tree")
    res = _git(Path(real), ["rev-parse", "--show-toplevel"])
    if res.timed_out or res.exit_code != 0 or not res.stdout.strip():
        raise RepoError("not_git", "not a git work tree")
    repo = os.path.realpath(gitflow._line(res.stdout))
    if not os.path.isdir(repo):
        raise RepoError("not_git", "not a git work tree")
    repo_path = Path(repo)
    overrides = _driver_overrides(repo_path)
    if _info_attributes_has_filter(repo_path, overrides):
        raise RepoError("lfs", "repositories with filter attributes such as Git LFS are not supported")
    res = _git(
        repo_path, ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], overrides=overrides,
    )
    if res.timed_out or res.exit_code != 0 or not res.stdout.strip():
        raise RepoError("no_commits", "the repository has no commits yet")
    if _uses_lfs(repo_path, overrides):
        raise RepoError("lfs", "repositories with filter attributes such as Git LFS are not supported")

    res = _git(
        repo_path, ["for-each-ref", "--format=%(refname:short)", "refs/heads"], overrides=overrides,
    )
    if res.timed_out or res.exit_code != 0:
        raise RepoError("not_git", "could not list branches")
    branches = sorted(
        line for line in (gitflow._decode(raw_line) for raw_line in res.stdout.splitlines()) if line
    )
    res = _git(repo_path, ["symbolic-ref", "--quiet", "--short", "HEAD"], overrides=overrides)
    current_branch = (
        gitflow._line(res.stdout) if not res.timed_out and res.exit_code == 0 else None
    )
    if current_branch == "":
        current_branch = None
    res = _git(
        repo_path,
        ["status", "--porcelain=v1", "-z", "--untracked-files=normal", "--ignore-submodules=dirty"],
        overrides=overrides,
    )
    if res.timed_out or res.exit_code != 0:
        raise RepoError("not_git", "could not read the repository status")
    dirty = bool(res.stdout)
    return repo, branches, current_branch, dirty


def _uses_lfs(repo: Path, overrides: Sequence[tuple[str, str]] = ()) -> bool:
    if os.path.lexists(repo / ".lfsconfig"):
        return True
    res = _git(repo, ["ls-tree", "-r", "-z", "--full-tree", "HEAD"], overrides=overrides)
    if res.timed_out or res.exit_code != 0:
        return False
    checked: set[str] = set()
    for entry in res.stdout.split(b"\0"):
        if not entry:
            continue
        meta, sep, raw_path = entry.partition(b"\t")
        if not sep:
            continue
        path = gitflow._decode(raw_path)
        if path.rsplit("/", 1)[-1] != ".gitattributes":
            continue
        parts = meta.split(b" ")
        if len(parts) < 3 or parts[1] != b"blob":
            continue
        blob = gitflow._decode(parts[2])
        if blob in checked:
            continue
        checked.add(blob)
        blob_res = _git(repo, ["cat-file", "blob", blob], overrides=overrides)
        if blob_res.timed_out or blob_res.exit_code != 0:
            continue
        if gitflow.GitWorkspace._attributes_use_filter(blob_res.stdout):
            return True
    return False


def _default_branch(repo: Path, branches: Sequence[str], current: str | None) -> str | None:
    res = _git(repo, ["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"])
    if not res.timed_out and res.exit_code == 0:
        target = gitflow._line(res.stdout).strip()
        prefix = "refs/remotes/origin/"
        if target.startswith(prefix):
            name = target[len(prefix):]
            if name:
                return name
    branch_set = set(branches)
    for candidate in ("main", "master"):
        if candidate in branch_set:
            return candidate
    return current


def _branch_syntax_ok(name: str) -> bool:
    if not isinstance(name, str) or not name or name.startswith("-") or "\0" in name:
        return False
    res = _git(Path("/"), ["check-ref-format", "--branch", name])
    return not res.timed_out and res.exit_code == 0


def failure_detail(exc: BaseException) -> str:
    """One line for the user about why the system or git refused."""
    if isinstance(exc, OSError) and exc.strerror:
        text = f"{exc.strerror}: {exc.filename}" if exc.filename else exc.strerror
    else:
        text = str(exc)
    return " ".join(text.split())[:500] or type(exc).__name__


def _location(location: str) -> str:
    """The real path of the existing folder where a new project goes."""
    try:
        if "\0" in location:
            raise ValueError("NUL in the location")
        expanded = config_module.expand_repo_path(location)
        if not os.path.isabs(expanded):
            raise ValueError("the location is not absolute")
        real = os.path.realpath(expanded)
        found = os.path.isdir(real)
    except (OSError, ValueError):
        found = False
    if not found:
        raise RepoError("location", "the location is not an existing folder")
    return real


def _check_folder_name(folder: str) -> None:
    if (
        folder in ("", ".", "..")
        or folder.casefold() == ".git"
        or "/" in folder
        or any(unicodedata.category(char) in ("Cc", "Cs") for char in folder)
        or len(os.fsencode(folder)) > 255
    ):
        raise RepoError("folder_name", f"invalid folder name: {folder!r}")


def _check_target(target: Path) -> None:
    """Only a folder that is missing or empty can hold a new project."""
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode):
        raise RepoError("not_empty", "the path exists and is not a folder")
    if os.path.lexists(target / ".git") or ((target / "HEAD").is_file() and (target / "objects").is_dir()):
        raise RepoError("is_repo", "the folder is already a git repository")
    with os.scandir(target) as entries:
        if next(entries, None) is not None:
            raise RepoError("not_empty", "the folder is not empty")


class NewRepo:
    """The folder and repository of a project being created. `undo` removes only what `create` made."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._made_folder = False
        self._made_git = False

    def create(self, branch: str) -> None:
        """A repository on `branch` with one commit of an empty tree. Nothing is ever added to it."""
        try:
            os.mkdir(self.path)
            self._made_folder = True
        except FileExistsError:
            _check_target(self.path)
        # Making .git ourselves claims the folder: whoever comes second is refused.
        try:
            os.mkdir(self.path / ".git")
        except FileExistsError:
            raise RepoError("is_repo", "the folder is already a git repository") from None
        self._made_git = True
        if os.listdir(self.path) != [".git"]:
            raise RepoError("not_empty", "the folder is not empty")
        self._git(["init", "--quiet", "--template=", f"--initial-branch={branch}"])
        overrides = gitflow._read_driver_overrides(_git_prefix(self.path), self.path, _GIT_TIMEOUT_S)
        for key, fallback in (("user.name", "factory-graph"), ("user.email", "factory-graph@localhost")):
            res = _git(self.path, ["config", "--get", key], overrides=overrides)
            if res.timed_out or res.exit_code != 0 or not gitflow._line(res.stdout).strip():
                overrides.append((key, fallback))
        self._git(
            ["commit", "--quiet", "--allow-empty", "--no-verify", "--no-gpg-sign", "-m", "Initial commit"],
            overrides,
        )

    def _git(self, args: list[str], overrides: Sequence[tuple[str, str]] = ()) -> None:
        res = _git(self.path, args, overrides=overrides)
        if res.timed_out:
            raise gitflow.WorkspaceError(f"git {args[0]} timed out")
        if res.exit_code != 0:
            raise gitflow.WorkspaceError(f"git {args[0]} failed: {gitflow._short_error(res)}")

    def undo(self) -> None:
        """Never raises, so the error that led here is the one reported. Files of others stay."""
        if self._made_git:
            shutil.rmtree(self.path / ".git", ignore_errors=True)
        if self._made_folder:
            try:
                os.rmdir(self.path)
            except OSError:
                pass


class ProjectStore:
    """Project documents on top of a DocStore."""

    def __init__(self, store: DocStore, queue: Any | None = None) -> None:
        self.store = store
        self.queue = queue

    def _existing_ids(self) -> set[str]:
        return set(self.store.list_json_ids("projects"))

    def _removed_repo(self, project_id: str) -> str | None:
        path = self.store.config_dir / "removed" / project_id
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            return None
        try:
            with os.fdopen(fd, "rb") as handle:
                text = handle.read(4096).decode("utf-8", "replace").strip()
            return text or None
        except OSError:
            return None

    def _historical_busy_ids(self, repo: str) -> set[str]:
        """Ids mentioned by old tickets, merges or threads that belong to another repository."""
        if self.queue is None:
            return set()
        target = os.path.realpath(repo)
        with self.queue.transaction(immediate=False) as conn:
            ticket_rows = conn.execute(
                "SELECT project_id, repo FROM tickets WHERE project_id IS NOT NULL",
            ).fetchall()
            merge_ids = {
                str(row["project_id"]) for row in conn.execute(
                    "SELECT DISTINCT project_id FROM merges",
                ).fetchall()
            }
            branch_merge_ids = {
                str(row["project_id"]) for row in conn.execute(
                    "SELECT DISTINCT project_id FROM branch_merges",
                ).fetchall()
            }
            thread_ids = {
                str(row["project_id"]) for row in conn.execute(
                    "SELECT DISTINCT project_id FROM threads",
                ).fetchall()
            }
        repos_by_id: dict[str, set[str | None]] = {}
        for row in ticket_rows:
            repos_by_id.setdefault(str(row["project_id"]), set()).add(row["repo"])
        busy: set[str] = set()
        for project_id in set(repos_by_id) | merge_ids | branch_merge_ids | thread_ids:
            repos = repos_by_id.get(project_id)
            if not repos:
                removed = self._removed_repo(project_id)
                repos = {removed} if removed else set()
            normalized = {
                os.path.realpath(value) if isinstance(value, str) and value else None
                for value in repos
            }
            if normalized != {target}:
                busy.add(project_id)
        return busy

    def probe(self, path: str | Path) -> ProjectProbeResult:
        repo, branches, current_branch, dirty = _inspect_repo(path)
        name = Path(repo).name or "repo"
        doc_id = _unique_slug(
            _slug(name), self._existing_ids() | self._historical_busy_ids(repo),
        )
        target = _default_branch(Path(repo), branches, current_branch)
        if target == DEFAULT_INTEGRATION_BRANCH:
            target = None
        suggested = self._new_doc(doc_id, name, repo, target)
        return ProjectProbeResult(
            repo=repo,
            branches=branches,
            current_branch=current_branch,
            dirty=dirty,
            suggested=suggested,
        )

    def _new_doc(
        self,
        doc_id: str,
        name: str,
        repo: str,
        target_branch: str | None,
        mode: str = "manual",
        checks: Sequence[str] = (),
    ) -> ProjectDoc:
        """A document with the defaults of a new project."""
        defaults = self.store.config().default_pipelines
        return ProjectDoc(
            schema=1,
            id=doc_id,
            name=name,
            repo=repo,
            mode=mode,
            checks=list(checks),
            network=None,
            extra_ro_paths=[],
            integration_branch=DEFAULT_INTEGRATION_BRANCH,
            target_branch=target_branch,
            pipeline=defaults.work,
            research_pipeline=defaults.research,
            devops_pipeline=defaults.merge,
            subdivide_pipeline=defaults.subdivide,
            try_command=None,
            try_network=False,
        )

    def _pipeline_kind(self, pipeline_id: str) -> str | None:
        if not valid_id(pipeline_id):
            return None
        builtins = self.store.builtin_pipelines()
        if pipeline_id in builtins:
            return builtins[pipeline_id].kind
        stored = self.store.read_json("pipelines", pipeline_id, PipelineDoc)
        if isinstance(stored.doc, PipelineDoc):
            return stored.doc.kind
        return None

    def _validate_doc(
        self,
        doc: ProjectDoc,
        config: Config,
        *,
        report_branch_issues: bool = True,
    ) -> list[Issue]:
        issues: list[Issue] = []
        if not valid_id(doc.id):
            issues.append(_issue("id", "P1", f"El id '{doc.id}' del proyecto no es válido."))
        if not doc.name.strip():
            issues.append(_issue("name", "P2", "El nombre del proyecto no puede estar vacío."))
        for field_name in ("integration_branch", "target_branch"):
            branch = getattr(doc, field_name)
            if branch is None:
                continue
            if not _branch_syntax_ok(branch):
                if report_branch_issues:
                    issues.append(
                        _issue(
                            field_name,
                            "P3",
                            f"La rama '{branch}' no es válida.",
                        )
                    )
        if (
            doc.target_branch is not None
            and doc.target_branch == doc.integration_branch
        ):
            issues.append(
                _issue(
                    "target_branch",
                    "P3",
                    "La rama destino tiene que ser distinta de la rama de integración.",
                )
            )
        for field_name, expected_kind in _PIPELINE_FIELDS:
            pipeline_id = getattr(doc, field_name)
            kind = self._pipeline_kind(pipeline_id)
            if kind != expected_kind:
                issues.append(
                    _issue(
                        field_name,
                        "P4",
                        f"El pipeline '{pipeline_id}' no existe o no es de tipo '{expected_kind}'.",
                    )
                )
        path_error = False
        for index, raw in enumerate(doc.extra_ro_paths):
            if "\0" in raw:
                path_error = True
                issues.append(
                    _issue(
                        f"extra_ro_paths[{index}]",
                        "P5",
                        "La ruta extra no puede contener NUL.",
                    )
                )
        if not path_error:
            try:
                config_module._validate_extra_ro_paths(
                    list(doc.extra_ro_paths), "extra_ro_paths", None,
                )
            except (config_module.ConfigError, ValueError, OSError):
                issues.append(
                    _issue(
                        "extra_ro_paths",
                        "P5",
                        "Alguna ruta extra no es válida: tiene que ser absoluta y no puede "
                        "coincidir con, contener ni estar dentro del home, la configuración, "
                        "el estado, el runtime ni '/'.",
                    )
                )
            else:
                config_real = os.path.realpath(str(self.store.config_dir))
                for index, raw in enumerate(doc.extra_ro_paths):
                    expanded = config_module._expand_path(raw, None)
                    real = os.path.realpath(expanded)
                    if config_module._overlaps(real, config_real):
                        issues.append(
                            _issue(
                                f"extra_ro_paths[{index}]",
                                "P5",
                                "La ruta extra no puede coincidir con, contener ni estar "
                                "dentro del directorio de configuración.",
                            )
                        )
        for index, check in enumerate(doc.checks):
            if not check.strip() or "\0" in check:
                issues.append(
                    _issue(
                        f"checks[{index}]",
                        "P6",
                        "Cada check tiene que ser un texto no vacío sin NUL.",
                    )
                )
        if doc.try_command is not None:
            if not doc.try_command.strip() or "\0" in doc.try_command:
                issues.append(
                    _issue(
                        "try_command",
                        "P7",
                        "El comando de prueba tiene que ser un texto no vacío sin NUL.",
                    )
                )
        return issues

    def validate(self, doc: ProjectDoc, config: Config | None = None) -> list[Issue]:
        """The project's own rules for a document, without writing anything."""
        return self._validate_doc(doc, self.store.config() if config is None else config)

    def _raise_bad_branch(self, doc: ProjectDoc) -> None:
        for field_name in ("integration_branch", "target_branch"):
            branch = getattr(doc, field_name)
            if branch is not None and not _branch_syntax_ok(branch):
                raise RepoError("branch", f"invalid branch name: {branch!r}")

    def _duplicate_repo(self, repo: str, ignore_id: str | None = None) -> bool:
        target = os.path.realpath(repo)
        for project_id in self.store.list_json_ids("projects"):
            if project_id == ignore_id:
                continue
            stored = self.store.read_json("projects", project_id, ProjectDoc)
            if not isinstance(stored.doc, ProjectDoc):
                continue
            if os.path.realpath(stored.doc.repo) == target:
                return True
        return False

    def add(
        self,
        doc: ProjectDocInput | ProjectDoc | Mapping[str, Any],
    ) -> StoredProject:
        with self.store.locked():
            try:
                if isinstance(doc, ProjectDoc):
                    data = doc.model_dump(mode="json", by_alias=True)
                    explicit_id: str | None = doc.id
                elif isinstance(doc, ProjectDocInput):
                    data = doc.model_dump(mode="json", by_alias=True)
                    explicit_id = None
                elif isinstance(doc, Mapping):
                    raw = dict(doc)
                    if "id" in raw:
                        parsed = ProjectDoc.model_validate(raw)
                        data = parsed.model_dump(mode="json", by_alias=True)
                        explicit_id = parsed.id
                    else:
                        parsed_in = ProjectDocInput.model_validate(raw)
                        data = parsed_in.model_dump(mode="json", by_alias=True)
                        explicit_id = None
                else:
                    raise TypeError("project document must be a model or mapping")
            except ValidationError as exc:
                raise Invalid(_model_issues(exc)) from None

            repo, _branches, _current, _dirty = _inspect_repo(str(data.get("repo", "")))
            if explicit_id is not None:
                if not valid_id(explicit_id):
                    raise Invalid([
                        _issue("id", "P1", f"El id '{explicit_id}' del proyecto no es válido.")
                    ])
                if os.path.lexists(self.store.json_path("projects", explicit_id)):
                    raise Invalid([
                        _issue("id", "P1", f"Ya existe un proyecto con el id '{explicit_id}'.")
                    ])
                if explicit_id in self._historical_busy_ids(repo):
                    raise Invalid([
                        _issue(
                            "id", "P1",
                            f"El id '{explicit_id}' ya está ligado a otro repositorio.",
                        )
                    ])
                doc_id = explicit_id
            else:
                name = str(data.get("name", ""))
                repo_hint = str(data.get("repo", ""))
                try:
                    repo_hint = config_module.expand_repo_path(repo_hint)
                except ValueError:
                    pass
                base_name = name if name.strip() else (Path(repo_hint).name or "project")
                doc_id = _unique_slug(
                    _slug(base_name), self._existing_ids() | self._historical_busy_ids(repo),
                )
            data["id"] = doc_id
            try:
                parsed_doc = ProjectDoc.model_validate(data)
            except ValidationError as exc:
                raise Invalid(_model_issues(exc)) from None

            if self._duplicate_repo(repo):
                raise RepoError("duplicate", "a project already uses this repository")
            parsed_doc = parsed_doc.model_copy(update={"repo": repo})
            self._raise_bad_branch(parsed_doc)
            issues = self._validate_doc(parsed_doc, self.store.config())
            if any(issue.severity == "error" for issue in issues):
                raise Invalid(issues)
            self.store.write_json_unlocked("projects", parsed_doc.id, parsed_doc)
            return StoredProject(
                doc=parsed_doc,
                hash=document_hash(parsed_doc),
                issues=issues,
            )

    def create(
        self,
        *,
        location: str,
        folder: str,
        name: str,
        mode: str = "manual",
        target_branch: str = "main",
        checks: Sequence[str] = (),
    ) -> tuple[StoredProject, NewRepo]:
        """A new repository in `location`/`folder`, added as a project. Everything is checked before the
        disk is touched. The NewRepo lets the caller take it back if what follows fails."""
        parent = _location(location)
        _check_folder_name(folder)
        repo = os.path.join(parent, folder)
        with self.store.locked():
            doc_id = _unique_slug(
                _slug(name if name.strip() else folder),
                self._existing_ids() | self._historical_busy_ids(repo),
            )
            try:
                doc = self._new_doc(doc_id, name, repo, target_branch, mode, checks)
            except ValidationError as exc:
                raise Invalid(_model_issues(exc)) from None
            # Git keeps branches as files: one cannot be inside another. And it takes no branch "@".
            if (
                target_branch == "@"
                or target_branch.startswith(DEFAULT_INTEGRATION_BRANCH + "/")
                or DEFAULT_INTEGRATION_BRANCH.startswith(target_branch + "/")
            ):
                raise RepoError("branch", f"invalid branch name: {target_branch!r}")
            self._raise_bad_branch(doc)
            issues = self._validate_doc(doc, self.store.config())
            if any(issue.severity == "error" for issue in issues):
                raise Invalid(issues)
            if self._duplicate_repo(repo):
                raise RepoError("duplicate", "a project already uses this repository")

            new = NewRepo(Path(repo))
            writing = False
            try:
                _check_target(new.path)
                new.create(target_branch)
                writing = True
                self.store.write_json_unlocked("projects", doc.id, doc)
            except BaseException as exc:
                if writing:     # the id was free, so whatever is there is ours
                    try:
                        self.store._delete_json_unlocked("projects", doc.id)
                    except OSError:
                        pass
                new.undo()
                if isinstance(exc, (OSError, gitflow.WorkspaceError)):
                    detail = failure_detail(exc)
                    raise RepoError("create_failed", f"could not create the project: {detail}", detail=detail) from exc
                raise
            return StoredProject(doc=doc, hash=document_hash(doc), issues=issues), new

    def discard(self, project_id: str) -> None:
        """Deletes the document of a project whose creation failed. Unlike `remove`, keeps no record."""
        with self.store.locked():
            self.store._delete_json_unlocked("projects", project_id)

    def update(
        self,
        doc: ProjectDoc,
        base_hash: str,
        has_worktrees: Callable[[str], bool] | None = None,
    ) -> StoredProject:
        with self.store.locked():
            stored = self.store.read_json("projects", doc.id, ProjectDoc)
            if not stored.exists:
                raise NotFound("project", doc.id)
            if not isinstance(stored.doc, ProjectDoc):
                raise Invalid(stored.issues)
            old = stored.doc
            current_hash = document_hash(old)
            if base_hash != current_hash:
                raise Conflict(current_hash)

            issues: list[Issue] = []
            try:
                candidate_repo = os.path.realpath(config_module.expand_repo_path(doc.repo))
            except ValueError:
                candidate_repo = None
            same_repo = (
                candidate_repo == os.path.realpath(old.repo)
                if candidate_repo is not None
                else doc.repo == old.repo
            )
            if not same_repo:
                issues.append(
                    _issue(
                        "repo", "P8",
                        "No se puede cambiar el repositorio de un proyecto.",
                    )
                )
            elif doc.repo != old.repo:
                doc = doc.model_copy(update={"repo": old.repo})
            self._raise_bad_branch(doc)
            issues.extend(self._validate_doc(doc, self.store.config()))
            if doc.integration_branch != old.integration_branch:
                if has_worktrees is not None and has_worktrees(doc.id):
                    raise BadState(
                        "worktrees", [],
                        "integration branch cannot change while tickets have worktrees",
                    )
            if any(issue.severity == "error" for issue in issues):
                raise Invalid(issues)
            self.store.write_json_unlocked("projects", doc.id, doc)
            return StoredProject(
                doc=doc,
                hash=document_hash(doc),
                issues=issues,
            )

    def remove(self, project_id: str) -> None:
        if not valid_id(project_id):
            raise NotFound("project", project_id)
        with self.store.locked():
            stored = self.store.read_json("projects", project_id, ProjectDoc)
            if not stored.exists:
                raise NotFound("project", project_id)
            if isinstance(stored.doc, ProjectDoc):
                atomic_write(
                    self.store.config_dir / "removed" / project_id,
                    (os.path.realpath(stored.doc.repo) + "\n").encode("utf-8"),
                )
            self.store._delete_json_unlocked("projects", project_id)

    def list(self) -> list[StoredProject]:
        config = self.store.config()
        result: list[StoredProject] = []
        for project_id in self.store.list_json_ids("projects"):
            stored = self.store.read_json("projects", project_id, ProjectDoc)
            if not isinstance(stored.doc, ProjectDoc):
                continue
            doc = stored.doc
            issues = self._validate_doc(doc, config)
            result.append(
                StoredProject(
                    doc=doc,
                    hash=document_hash(doc),
                    issues=issues,
                )
            )
        return result

    def get(self, project_id: str) -> StoredProject:
        if not valid_id(project_id):
            raise NotFound("project", project_id)
        stored = self.store.read_json("projects", project_id, ProjectDoc)
        if not stored.exists:
            raise NotFound("project", project_id)
        if not isinstance(stored.doc, ProjectDoc):
            raise Invalid(stored.issues)
        doc = stored.doc
        issues = self._validate_doc(doc, self.store.config())
        return StoredProject(
            doc=doc,
            hash=document_hash(doc),
            issues=issues,
        )
