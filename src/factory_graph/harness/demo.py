"""Scripted harness for trying the app without any model."""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
import unicodedata
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..contracts import (
    Access,
    Capabilities,
    HarnessDeps,
    Output,
    Progress,
    RoleRequest,
    RoleResult,
    Status,
    Usage,
)
from .errors import exception_text
from .native import ToolBox
from .tools import create_toolbox

SESSION_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,120}")
_TAG_BRACKET_RE = re.compile(
    r"\[(reject|question|limit|fail|slow|faster|already|nodiagnosis|split)\]", re.IGNORECASE,
)
_TICKET_LINE_RE = re.compile(r"^Ticket [^\n:]+:\s*(.*)$", re.MULTILINE)
_REQUEST_RE = re.compile(
    r"\b(agreg\w*|añad\w*|cre\w*|hac\w*|hacé|arregl\w*|correg\w*|cambi\w*|"
    r"implement\w*|sum\w*|sac\w*|elimin\w*|borr\w*|renombr\w*|revis\w*|"
    r"escrib\w*|arm\w*|prepar\w*|pon\w*|poné|necesito|quiero|podés|podes|"
    r"fix|add|create|implement|update|remove|change)\b",
    re.IGNORECASE,
)
_DEFAULT_DELAY_MS = 400


def _redact_value(value: Any, redact: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redact_value(item, redact) for item in value]
    if isinstance(value, tuple):
        return [_redact_value(item, redact) for item in value]
    if isinstance(value, dict):
        return {
            (redact(key) if isinstance(key, str) else key): _redact_value(item, redact)
            for key, item in value.items()
        }
    return value


def _usage_dict(usage: Usage) -> dict[str, int]:
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cache_read_tokens": usage.cache_read_tokens,
    }


def _usage_from_dict(value: Any) -> Usage:
    data = value if isinstance(value, Mapping) else {}
    return Usage(
        input_tokens=int(data.get("input_tokens", 0) or 0),
        output_tokens=int(data.get("output_tokens", 0) or 0),
        cache_read_tokens=int(data.get("cache_read_tokens", 0) or 0),
    )


def _slugify(text: str, fallback: str) -> str:
    normalized = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", normalized.lower()).strip("-")
    if not slug:
        normalized = unicodedata.normalize("NFKD", fallback).encode("ascii", "ignore").decode()
        slug = re.sub(r"[^a-z0-9]+", "-", normalized.lower()).strip("-")
    return (slug or "demo")[:48].strip("-") or "demo"


def _parse_title_and_tags(task: str) -> tuple[str, set[str]]:
    match = _TICKET_LINE_RE.search(task)
    raw = match.group(1) if match else (task.splitlines()[0] if task.splitlines() else "")
    # Legacy markers may appear anywhere in the task (e.g. a check command in a diagnosis).
    tags = {
        item.group(1).lower()
        for item in _TAG_BRACKET_RE.finditer(task)
        if item.group(1).lower() != "split"
    }
    # [split] is a title marker: a child's origin line embeds the parent's [split] title,
    # and scanning the whole task would make every demo child split again.
    if any(item.group(1).lower() == "split" for item in _TAG_BRACKET_RE.finditer(raw)):
        tags.add("split")
    title = _TAG_BRACKET_RE.sub("", raw).strip()
    title = re.sub(r"\s+", " ", title).strip()[:160]
    if not title:
        title = "Ticket de demo"
    return title, tags


def _has_guidance(task: str) -> bool:
    lower = task.lower()
    return any(marker in lower for marker in (
        "user guidance", "guidance", "answer:", "answer from", "user answer",
        "respuesta:", "respuesta del usuario",
    ))


def _has_feedback(task: str) -> bool:
    lower = task.lower()
    return any(marker in lower for marker in (
        "feedback", "rejected the work", "round 2", "ronda 2",
    ))


def _user_text(task: str) -> str:
    lines = [line.strip() for line in task.splitlines() if line.strip()]
    for line in lines:
        lower = line.lower()
        for marker in ("user:", "usuario:", "message:", "mensaje:"):
            if lower.startswith(marker):
                text = line[len(marker):].strip()
                if text:
                    return text[:2000]
    if lines:
        text = lines[-1]
    else:
        text = task.strip()
    return text[:2000] or "Hacer un cambio en el proyecto"


def _project_id(task: str) -> str:
    match = re.search(r'"project_id"\s*:\s*"([A-Za-z0-9][A-Za-z0-9_-]*)"', task)
    if match:
        return match.group(1)
    match = re.search(r"\bproject_id\s*[:=]\s*([A-Za-z0-9][A-Za-z0-9_-]*)", task)
    if match:
        return match.group(1)
    return "demo"


def _looks_like_request(text: str) -> bool:
    return bool(_REQUEST_RE.search(text))


class DemoHarness:
    """Pretends to be a model, using the real ToolBox to change the worktree."""

    name = "demo"

    def __init__(self, deps: HarnessDeps) -> None:
        self._deps = deps
        self._sessions_dir = Path(deps.state_dir) / "sessions"
        self._progress = deps.progress

    def capabilities(self) -> Capabilities:
        return Capabilities(
            enforces_access=True,
            sandboxed=True,
            resume=True,
            usage=True,
            max_access=Access.WRITE,
        )

    def run(self, request: RoleRequest) -> RoleResult:
        if not SESSION_ID_RE.fullmatch(request.session_id):
            return self._failed(
                request, "invalid session id: must match [A-Za-z0-9._-]{1,120}",
            )
        try:
            cached = self._load_session(request.session_id)
        except (OSError, ValueError) as exc:
            return self._failed(
                request,
                f"session file error: {type(exc).__name__}: {exc}",
            )
        if cached is not None:
            return cached
        try:
            self._store_running(request.session_id)
        except OSError as exc:
            return self._failed(
                request,
                f"could not save session file: {type(exc).__name__}: {exc}",
            )
        title, tags = _parse_title_and_tags(request.task)
        if "limit" in tags:
            return RoleResult(
                status=Status.LIMIT,
                text="El proveedor de la demo está saturado; probá de nuevo en un rato.",
                session_id=request.session_id,
                usage=Usage(),
                model=request.model.model,
                error="demo limit [limit]",
                permanent=False,
            )
        if "fail" in tags and request.role == "build":
            usage = self._usage(request, "El build falló")
            result = RoleResult(
                status=Status.FAILED,
                text="El build de la demo falló a propósito.",
                session_id=request.session_id,
                usage=usage,
                model=request.model.model,
                error="build failed on purpose [fail]",
            )
            try:
                self._store_session(result)
            except OSError:
                pass
            return result
        try:
            result = self._run_output(request, title, tags)
        except Exception as exc:
            result = self._failed(
                request,
                exception_text(exc, self._deps.redact, prefix="demo error: "),
                usage=self._usage(request, "falló"),
            )
        if result.status not in (Status.LIMIT, Status.TIMEOUT):
            try:
                self._store_session(result)
            except OSError as exc:
                if result.status is Status.OK:
                    return self._failed(
                        request,
                        f"could not save session file: {type(exc).__name__}: {exc}",
                    )
        return result

    def _failed(
        self, request: RoleRequest, error: str, *, usage: Usage | None = None,
    ) -> RoleResult:
        return RoleResult(
            status=Status.FAILED,
            text="",
            session_id=request.session_id,
            usage=usage or Usage(),
            model=request.model.model,
            error=self._deps.redact(error),
        )

    def _run_output(
        self, request: RoleRequest, title: str, tags: set[str],
    ) -> RoleResult:
        slug = _slugify(title, request.ticket_id)
        module = re.sub(r"[^a-z0-9_]+", "_", slug.replace("-", "_"))
        if not module:
            module = "demo"
        if module[0].isdigit():
            module = "demo_" + module
        md_rel = f"demo/{slug}.md"
        py_rel = f"demo/{module}.py"
        slow = "slow" in tags
        toolbox: ToolBox | None = None
        try:
            toolbox = create_toolbox(request, self._deps)
            if request.output is Output.PREFLIGHT:
                return self._preflight(request, toolbox, title, slow)
            if request.output is Output.REPLY:
                return self._reply(request, toolbox, slow)
            if request.output is Output.DIAGNOSIS:
                return self._diagnosis(request, toolbox, tags, slow)
            if request.output is Output.PLAN:
                return self._plan(request, toolbox, title, tags, slow)
            if request.output is Output.SPLIT:
                return self._split(request, toolbox, title, slow)
            if request.output is Output.VERDICT:
                return self._verdict(
                    request, toolbox, title, tags, slow, md_rel, py_rel,
                )
            if request.role == "build" or request.access is Access.WRITE:
                return self._build(
                    request, toolbox, title, slow, md_rel, py_rel,
                )
            return self._report(
                request, toolbox, title, slow, md_rel, py_rel,
            )
        finally:
            if toolbox is not None:
                toolbox.close()

    def _emit(self, request: RoleRequest, kind: str, data: Mapping[str, Any]) -> None:
        try:
            self._progress(Progress(
                session_id=request.session_id,
                kind=kind,  # type: ignore[arg-type]
                data=dict(data),
            ))
        except Exception:
            pass

    def _usage(self, request: RoleRequest, text: str) -> Usage:
        prompt_chars = len(request.instructions) + len(request.task)
        return Usage(
            input_tokens=max(40, min(1_000_000, prompt_chars // 4 + 32)),
            output_tokens=max(16, min(100_000, len(text) // 4 + 32)),
            cache_read_tokens=0,
        )

    def _delay_seconds(self, slow: bool) -> float:
        raw = os.environ.get("FACTORY_GRAPH_DEMO_DELAY_MS")
        try:
            millis = float(raw) if raw is not None and raw.strip() else _DEFAULT_DELAY_MS
        except ValueError:
            millis = _DEFAULT_DELAY_MS
        if millis < 0:
            millis = 0
        if slow:
            millis *= 4
        return millis / 1000.0

    def _pause(self, slow: bool) -> None:
        seconds = self._delay_seconds(slow)
        if seconds > 0:
            time.sleep(seconds)

    def _call(
        self, toolbox: ToolBox, request: RoleRequest, name: str,
        arguments: dict[str, Any], slow: bool,
    ) -> Any:
        self._pause(slow)
        return toolbox.call(name, arguments)

    def _finish(
        self, request: RoleRequest, toolbox: ToolBox, name: str,
        payload: dict[str, Any], text: str, slow: bool,
    ) -> RoleResult:
        usage = self._usage(request, text)
        self._emit(request, "text", {"text": text})
        self._emit(request, "usage", {"model": str(request.model), **_usage_dict(usage)})
        outcome = self._call(toolbox, request, name, payload, slow)
        if outcome.is_error or outcome.finished is None:
            return RoleResult(
                status=Status.FAILED,
                text=text,
                session_id=request.session_id,
                usage=usage,
                model=request.model.model,
                error=outcome.text,
            )
        return RoleResult(
            status=Status.OK,
            text=text,
            output=outcome.finished,
            session_id=request.session_id,
            usage=usage,
            model=request.model.model,
        )

    def _plan(
        self, request: RoleRequest, toolbox: ToolBox, title: str,
        tags: set[str], slow: bool,
    ) -> RoleResult:
        self._call(toolbox, request, "list_dir", {"path": "."}, slow)
        if "split" in tags and not _has_guidance(request.task):
            reason = (
                f"El ticket «{title}» abarca dos entregables independientes que no "
                "conviene resolver en una sola corrida."
            )
            summary = f"Plan para «{title}»: el ticket se parte en dos subtickets."
            payload = {"summary": summary, "split": {"reason": reason}}
            return self._finish(request, toolbox, "submit_plan", payload, summary, slow)
        asking = "question" in tags and not _has_guidance(request.task)
        summary = (
            f"Plan para «{title}»: pido una revisión de arquitectura y después "
            "construyo un archivo de documentación y un módulo chico."
        )
        question = (
            "¿Querés que lo haga de una con un enfoque simple o preferís que "
            "primero te muestre una propuesta más detallada?"
            if asking else None
        )
        payload = {
            "summary": summary,
            "acceptance_criteria": [
                f"El ticket «{title}» queda implementado con la documentación "
                "y el módulo de demo, y el comando de verificación termina bien.",
            ],
            "roles": ["architect"],
            "build_task": (
                f"Implementá «{title}» con un archivo Markdown en demo/ y un "
                "módulo de Python chico, y ejecutá un comando de verificación."
            ),
            "commit_message": f"Implementar {title}",
            "question": question,
            "follow_ups": [],
        }
        return self._finish(request, toolbox, "submit_plan", payload, summary, slow)

    def _split(
        self, request: RoleRequest, toolbox: ToolBox, title: str, slow: bool,
    ) -> RoleResult:
        self._call(toolbox, request, "list_dir", {"path": "."}, slow)
        reason = (
            f"El ticket «{title}» abarca dos entregables independientes que no "
            "conviene resolver en una sola corrida."
        )
        payload = {
            "reason": reason,
            "subtickets": [
                {
                    "title": f"Parte 1: {title}",
                    "details": (
                        f"Parte 1 del pedido original «{title}». Prepará la base y la "
                        "estructura que la segunda parte va a usar; este subticket se "
                        "sostiene solo y describe todo lo que necesita."
                    ),
                    "acceptance": [
                        f"La parte 1 de «{title}» está implementada y verificada.",
                    ],
                },
                {
                    "title": f"Parte 2: {title}",
                    "details": (
                        f"Parte 2 del pedido original «{title}». Completá el trabajo "
                        "sobre la base de la parte 1; este subticket se sostiene solo y "
                        "describe todo lo que necesita."
                    ),
                    "acceptance": [
                        f"La parte 2 de «{title}» está implementada y verificada.",
                    ],
                },
            ],
        }
        return self._finish(request, toolbox, "submit_split", payload, reason, slow)

    def _build(
        self, request: RoleRequest, toolbox: ToolBox, title: str, slow: bool,
        md_rel: str, py_rel: str,
    ) -> RoleResult:
        cwd = Path(request.cwd)
        md_path = cwd / md_rel
        py_path = cwd / py_rel
        md_exists = md_path.is_file()
        previous_round = 0
        old_md = ""
        if md_exists:
            try:
                old_md = md_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                old_md = ""
            rounds = [int(item) for item in re.findall(r"- Ronda (\d+)", old_md)]
            previous_round = max(rounds) if rounds else 0
        round_no = previous_round + 1 if md_exists else 1
        if round_no < 1:
            round_no = 1
        self._call(toolbox, request, "git_diff", {}, slow)
        errors: list[str] = []
        if not md_exists or "<!-- demo-round -->" not in old_md:
            markdown = (
                f"# {title}\n\n"
                f"Ticket {request.ticket_id}, generado por la demo de factory-graph.\n\n"
                f"- Ronda {round_no}\n"
                "<!-- demo-round -->\n"
            )
            outcome = self._call(
                toolbox, request, "write_file",
                {"path": md_rel, "content": markdown}, slow,
            )
        else:
            outcome = self._call(
                toolbox, request, "edit_file",
                {
                    "path": md_rel,
                    "old": "<!-- demo-round -->",
                    "new": f"- Ronda {round_no}\n<!-- demo-round -->",
                },
                slow,
            )
        if outcome.is_error:
            errors.append(outcome.text)
        old_py = ""
        if py_path.is_file():
            try:
                old_py = py_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                old_py = ""
        old_return = f"    return {previous_round}\n"
        if previous_round and old_return in old_py:
            outcome = self._call(
                toolbox, request, "edit_file",
                {
                    "path": py_rel,
                    "old": old_return,
                    "new": f"    return {round_no}\n",
                },
                slow,
            )
        else:
            module_text = (
                f'"""Demo module for {title}."""\n\n\n'
                "def demo_value() -> int:\n"
                f"    return {round_no}\n"
            )
            outcome = self._call(
                toolbox, request, "write_file",
                {"path": py_rel, "content": module_text}, slow,
            )
        if outcome.is_error:
            errors.append(outcome.text)
        command = f"python3 -c \"print('demo ronda {round_no} ok')\""
        command_outcome = self._call(
            toolbox, request, "run_command", {"command": command}, slow,
        )
        usage = self._usage(request, "reporte de build")
        if errors:
            result = RoleResult(
                status=Status.FAILED,
                text="No pude escribir los archivos de la demo.",
                session_id=request.session_id,
                usage=usage,
                model=request.model.model,
                error=self._deps.redact("; ".join(errors)),
            )
            return result
        risks: list[str] = []
        if command_outcome.is_error:
            risks.append("El comando de verificación de la demo no terminó bien.")
        summary = (
            f"Escribí {md_rel} y {py_rel} en la ronda {round_no}, y ejecuté "
            "un comando para verificar que todo anda."
        )
        payload = {
            "summary": summary,
            "files_changed": [md_rel, py_rel],
            "checks_run": [command],
            "risks": risks,
            "follow_ups": [],
        }
        return self._finish(request, toolbox, "submit_report", payload, summary, slow)

    def _report(
        self, request: RoleRequest, toolbox: ToolBox, title: str, slow: bool,
        md_rel: str, py_rel: str,
    ) -> RoleResult:
        self._call(toolbox, request, "git_diff", {}, slow)
        files: list[str] = []
        try:
            diff = self._deps.diff(Path(request.cwd), None)
            files = list(diff.files)
        except Exception:
            files = []
        if not files:
            for rel in (md_rel, py_rel):
                if (Path(request.cwd) / rel).is_file():
                    files.append(rel)
        summaries = {
            "architect": (
                f"Revisé el ticket «{title}» y definí un enfoque simple: un "
                "archivo de documentación y un módulo de Python chicos."
            ),
            "product": f"Revisé el pedido de «{title}» y confirmé que el alcance es claro.",
            "design": (
                f"Revisé la experiencia de «{title}» y no hacen falta cambios de interfaz."
            ),
            "release": (
                f"Revisé los archivos del cambio para «{title}» y no veo riesgos de despliegue."
            ),
        }
        summary = summaries.get(
            request.role, f"Revisé el trabajo de «{title}» y no encontré problemas.",
        )
        payload = {
            "summary": summary,
            "files_changed": files,
            "checks_run": [],
            "risks": [],
            "follow_ups": [],
        }
        return self._finish(request, toolbox, "submit_report", payload, summary, slow)

    def _verdict(
        self, request: RoleRequest, toolbox: ToolBox, title: str,
        tags: set[str], slow: bool, md_rel: str, py_rel: str,
    ) -> RoleResult:
        self._call(toolbox, request, "git_diff", {}, slow)
        md_path = Path(request.cwd) / md_rel
        if md_path.is_file():
            self._call(toolbox, request, "read_file", {"path": md_rel}, slow)
        current_round = 0
        if md_path.is_file():
            try:
                text = md_path.read_text(encoding="utf-8", errors="replace")
                rounds = [int(item) for item in re.findall(r"- Ronda (\d+)", text)]
                current_round = max(rounds) if rounds else 0
            except OSError:
                current_round = 0
        later_round = _has_feedback(request.task) or current_round > 1
        if "reject" in tags and request.role == "review" and not later_round:
            summary = (
                "Rechazo el cambio: en la primera ronda faltan dos ajustes "
                "para que quede completo."
            )
            payload = {
                "verdict": "reject",
                "summary": summary,
                "findings": [
                    {
                        "severity": "major",
                        "where": md_rel,
                        "problem": "La documentación no cuenta qué se verificó en la ronda.",
                        "fix": "Agregá una línea con el resultado de la verificación.",
                    },
                    {
                        "severity": "major",
                        "where": py_rel,
                        "problem": "El módulo no refleja la ronda actual.",
                        "fix": "Actualizá el valor del módulo para la ronda nueva.",
                    },
                ],
                "checks_run": [],
                "follow_ups": [],
            }
            return self._finish(request, toolbox, "submit_verdict", payload, summary, slow)
        summaries = {
            "qa": f"El cambio de «{title}» cumple lo pedido en la revisión de la demo.",
            "security": (
                f"No encontré riesgos de seguridad en el cambio de «{title}»."
            ),
            "review": f"El cambio de «{title}» se ve correcto y no tengo objeciones.",
        }
        summary = summaries.get(
            request.role, f"Acepto el cambio de «{title}».",
        )
        payload = {
            "verdict": "accept",
            "summary": summary,
            "findings": [],
            "checks_run": [],
            "follow_ups": [],
        }
        return self._finish(request, toolbox, "submit_verdict", payload, summary, slow)

    def _reply(
        self, request: RoleRequest, toolbox: ToolBox, slow: bool,
    ) -> RoleResult:
        text = _user_text(request.task)
        if _looks_like_request(text):
            title = re.sub(r"\s+", " ", text).strip()[:120] or "Pedido desde el chat"
            params = {
                "project_id": _project_id(request.task),
                "template": "feature",
                "title": title,
                "fields": {"description": text},
                "priority": "normal",
                "assumptions": [],
                "answers": [],
                "start": False,
            }
            reply_text = (
                f"Listo: te preparo un ticket para «{title}». Revisalo y "
                "confirmalo cuando quieras."
            )
            payload = {
                "text": reply_text,
                "proposals": [{
                    "kind": "ticket.create",
                    "params_json": json.dumps(
                        params, ensure_ascii=False, separators=(",", ":"),
                    ),
                }],
            }
        else:
            reply_text = (
                "¡Hola! Contame qué querés hacer en el proyecto y te armo un ticket."
            )
            payload = {"text": reply_text, "proposals": []}
        return self._finish(request, toolbox, "submit_reply", payload, reply_text, slow)

    def _diagnosis(
        self, request: RoleRequest, toolbox: ToolBox, tags: set[str], slow: bool,
    ) -> RoleResult:
        if "nodiagnosis" in tags:
            return self._failed(request, "the demo agent does not diagnose this ticket")
        self._call(toolbox, request, "list_dir", {"path": "."}, slow)
        payload: dict[str, Any] = {
            "what": "El ticket se detuvo y el agente de demostración leyó el motivo.",
            "why": "Es una explicación de ejemplo: el agente de demostración no analiza el proyecto.",
        }
        if "faster" in tags:
            payload |= {
                "checks": ["test -f README.md"], "checks_note": "Ya no se corren las pruebas lentas.",
            }
        elif "already" in tags:
            payload["already_done"] = True
        else:
            payload["guidance"] = "Follow the ticket step by step and leave the files changed."
        return self._finish(request, toolbox, "submit_diagnosis", payload, payload["what"], slow)

    def _preflight(
        self, request: RoleRequest, toolbox: ToolBox, title: str, slow: bool,
    ) -> RoleResult:
        snippet = title.strip() or "lo que pediste en el ticket"
        text = "Revisé el pedido antes de crear el ticket y te dejo una pregunta."
        payload = {
            "understood": [
                f"Entendí que el pedido trata sobre: {snippet}.",
                "Entendí que hay que dejarlo implementado y con una verificación.",
            ],
            "assumptions": [
                "Asumo que el cambio entra dentro del alcance actual del proyecto."
            ],
            "questions": [{
                "question": (
                    "¿Querés que lo implemente directo o preferís revisar primero "
                    "una propuesta?"
                ),
                "why": "Cambia cuánto detalle ves antes de tocar el código.",
                "suggestion": "Implementalo directo y mostrame el resultado.",
            }],
        }
        return self._finish(request, toolbox, "submit_preflight", payload, text, slow)

    def _session_path(self, session_id: str) -> Path:
        return self._sessions_dir / f"{session_id}.json"

    def _load_session(self, session_id: str) -> RoleResult | None:
        try:
            raw = self._session_path(session_id).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"invalid session file {session_id}.json") from exc
        if not isinstance(data, dict):
            raise ValueError(f"invalid session file {session_id}.json")
        stored = data.get("result")
        if isinstance(stored, dict) and stored.get("status") != Status.LIMIT.value:
            return self._result_from_stored(stored)
        return None

    def _result_from_stored(self, data: Mapping[str, Any]) -> RoleResult:
        try:
            status = Status(str(data["status"]))
        except (KeyError, ValueError) as exc:
            raise ValueError("invalid stored session result") from exc
        output = data.get("output")
        return RoleResult(
            status=status,
            text=str(data.get("text", "")),
            output=output if isinstance(output, dict) else None,
            session_id=data.get("session_id"),
            usage=_usage_from_dict(data.get("usage")),
            model=str(data.get("model", "")),
            error=data.get("error"),
            permanent=bool(data.get("permanent", False)),
        )

    def _persist(self, session_id: str, state: dict[str, Any]) -> None:
        self._sessions_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = json.dumps(
            _redact_value(state, self._deps.redact),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self._sessions_dir), prefix=".tmp-", suffix=".json",
        )
        handle = None
        try:
            os.fchmod(fd, 0o600)
            handle = os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace")
            fd = -1
            with handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self._session_path(session_id))
            os.chmod(self._session_path(session_id), 0o600)
        except BaseException:
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _store_running(self, session_id: str) -> None:
        self._persist(session_id, {
            "version": 1,
            "session_id": session_id,
            "state": "running",
            "result": None,
        })

    def _store_session(self, result: RoleResult) -> None:
        assert result.session_id is not None
        self._persist(result.session_id, {
            "version": 1,
            "session_id": result.session_id,
            "state": "finished",
            "result": {
                "status": result.status.value,
                "text": result.text,
                "output": result.output,
                "session_id": result.session_id,
                "usage": _usage_dict(result.usage),
                "model": result.model,
                "error": result.error,
                "permanent": bool(result.permanent),
            },
        })


def create(provider: str, settings: Mapping[str, Any], deps: HarnessDeps) -> DemoHarness:
    """HarnessFactory for the demo harness."""
    return DemoHarness(deps)
