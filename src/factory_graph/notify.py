"""Notice events and desktop notifications (ARCHITECTURE 2.3, 3.12, section 9).

The service turns a source event into at most one ``notice`` event. The notice
pump starts at the current event cursor because there is nowhere to persist
one: old events must not produce new notifications after a restart.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .language import lang_for_locale

logger = logging.getLogger(__name__)

LIMIT = 120
MAX_EVENTS = 200
NOTIFY_TIMEOUT_S = 5.0

# Bidi formatting controls are Cf, but list them so the intent survives a
# unicode database change.
_BIDI = {
    0x061C, 0x200E, 0x200F,
    *range(0x202A, 0x202F),
    *range(0x2066, 0x206A),
}


def _is_control_or_bidi(char: str) -> bool:
    return (
        ord(char) in _BIDI
        or unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp")
    )


def sanitize(value: Any, *, limit: int = LIMIT) -> str:
    """Remove control and bidi characters, escape markup and cap the length."""
    text = "" if value is None else str(value)
    clean = "".join(char for char in text if not _is_control_or_bidi(char))
    escaped = (
        clean.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    if len(escaped) <= limit:
        return escaped
    cut = escaped[:limit]
    amp = cut.rfind("&")
    if amp != -1 and cut.find(";", amp) == -1:
        cut = cut[:amp]
    return cut


@dataclass(frozen=True)
class Notice:
    data: dict[str, Any]
    ticket_id: str | None
    project_id: str | None
    raw_title: str
    raw_project: str


def _sanitize_params(
    ticket_id: str | None, project_id: str | None,
    title: str, project: str,
) -> dict[str, str]:
    params: dict[str, str] = {}
    if ticket_id is not None:
        params["ticket_id"] = sanitize(ticket_id)
    params["project_id"] = sanitize(project_id or "")
    params["title"] = sanitize(title)
    params["project"] = sanitize(project)
    return params


def _project_name(
    resolver: Callable[[str], str] | Mapping[str, str] | None, project_id: str,
) -> str:
    if not project_id:
        return ""
    if callable(resolver):
        try:
            value = resolver(project_id)
        except Exception:
            value = None
    elif isinstance(resolver, Mapping):
        value = resolver.get(project_id)
    else:
        value = None
    return str(value or project_id)


def build_notice(
    event: Any,
    queue: Any,
    project_name: Callable[[str], str] | Mapping[str, str] | None = None,
    calls: Callable[[Any, Any], bool] | None = None,
) -> Notice | None:
    """`calls`: whether a stop needs the user, or the service repairs it by itself."""
    kind = getattr(event, "kind", "")
    data = getattr(event, "data", None)
    data = data if isinstance(data, dict) else {}
    ticket_id = getattr(event, "ticket_id", None)
    project_id = getattr(event, "project_id", None)

    if kind == "auto_fix" and data.get("step") == "look":
        return None                 # only another look at the reason: nothing was decided
    if kind in ("done", "needs_you", "failed", "split", "auto_fix"):
        ticket = queue.get(ticket_id) if ticket_id is not None else None
        if kind == "needs_you" and calls is not None and ticket is not None and not calls(
            ticket, (data.get("question") or {}).get("interrupt_id"),
        ):
            return None
        if ticket is not None:
            title = ticket.title
            project_id = project_id or ticket.project_id
        else:
            raw_title = data.get("title")
            title = str(raw_title) if raw_title else str(ticket_id or "")
        project = _project_name(project_name, str(project_id or ""))
        if kind == "done":
            code, level = "ticket_done", "info"
        elif kind == "needs_you":
            question = data.get("question")
            if not isinstance(question, dict) and ticket is not None:
                question = ticket.question
            question_kind = (
                question.get("kind") if isinstance(question, dict) else None
            )
            if question_kind == "providers_unavailable":
                code, level = "providers_unavailable", "error"
            else:
                code, level = "ticket_needs_you", "attention"
        elif kind == "auto_fix":
            failed = data.get("step") == "failed"
            code, level = ("ticket_needs_you", "attention") if failed else ("ticket_fixing", "info")
        elif kind == "split":
            code, level = "ticket_split", "info"
        else:
            code, level = "ticket_failed", "error"
        params = _sanitize_params(
            str(ticket_id) if ticket_id is not None else None,
            str(project_id) if project_id is not None else None,
            title, project,
        )
        if kind == "split":
            children = data.get("children")
            if children is None and ticket is not None and isinstance(ticket.result, dict):
                children = ticket.result.get("children")
            ids = []
            if isinstance(children, list):
                for child in children:
                    if isinstance(child, dict) and child.get("id") is not None:
                        ids.append(str(child["id"]))
                    elif child is not None:
                        ids.append(str(child))
            params["children"] = sanitize(", ".join(ids))
        return Notice(
            data={"level": level, "code": code, "params": params},
            ticket_id=str(ticket_id) if ticket_id is not None else None,
            project_id=str(project_id) if project_id is not None else None,
            raw_title=title,
            raw_project=project,
        )

    if kind in ("project", "project_paused"):
        if kind == "project" and data.get("action") != "pause":
            return None
        pid = data.get("id") or project_id
        if not pid:
            return None
        pid = str(pid)
        project = _project_name(project_name, pid)
        reason = None
        try:
            state = queue.project_state(pid)
            reason = getattr(state, "pause_reason", None)
        except Exception:
            reason = None
        level = "error" if reason else "attention"
        params = _sanitize_params(None, pid, project, project)
        return Notice(
            data={"level": level, "code": "project_paused", "params": params},
            ticket_id=None,
            project_id=pid,
            raw_title=project,
            raw_project=project,
        )

    if kind in ("merge", "merge_ready"):
        if kind == "merge" and data.get("state") != "ready":
            return None
        tid = data.get("ticket_id") or ticket_id
        tid = str(tid) if tid is not None else None
        ticket = queue.get(tid) if tid is not None else None
        if ticket is not None:
            title = ticket.title
            project_id = project_id or ticket.project_id
        else:
            title = str(data.get("title") or tid or "")
        project = _project_name(project_name, str(project_id or ""))
        params = _sanitize_params(tid, str(project_id or ""), title, project)
        return Notice(
            data={"level": "info", "code": "merge_ready", "params": params},
            ticket_id=tid,
            project_id=str(project_id) if project_id is not None else None,
            raw_title=title,
            raw_project=project,
        )
    return None


def notice_for_event(
    event: Any,
    queue: Any,
    project_name: Callable[[str], str] | Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """The notice event data for one source event, or None."""
    notice = build_notice(event, queue, project_name)
    return None if notice is None else notice.data


def notice_lang(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    return lang_for_locale(source.get("LC_ALL") or source.get("LANG"))


def notice_body(code: str, title: str, project: str = "", lang: str = "es") -> str:
    """Notification body before sanitising, in Spanish (Rioplatense) or English."""
    if lang == "en":
        if code == "ticket_done":
            return f"“{title}” is ready to merge"
        if code == "ticket_needs_you":
            return f"“{title}” needs you"
        if code == "ticket_failed":
            return f"“{title}” failed"
        if code == "ticket_split":
            return f"“{title}” was split into subtickets"
        if code == "ticket_fixing":
            return f"“{title}” got stuck and is being repaired. You do not have to do anything"
        if code == "providers_unavailable":
            return f"“{title}” is waiting for a provider"
        if code == "project_paused":
            return f"Project “{title}” was paused"
        if code == "merge_ready":
            return f"“{title}” is ready to merge"
        return title
    if code == "ticket_done":
        return f"«{title}» está listo para mergear"
    if code == "ticket_needs_you":
        return f"«{title}» te necesita"
    if code == "ticket_failed":
        return f"«{title}» falló"
    if code == "ticket_split":
        return f"«{title}» se partió en subtickets"
    if code == "ticket_fixing":
        return f"«{title}» se trabó y se está arreglando solo. No tenés que hacer nada"
    if code == "providers_unavailable":
        return f"«{title}» espera por un proveedor"
    if code == "project_paused":
        return f"El proyecto «{title}» se pausó"
    if code == "merge_ready":
        return f"«{title}» está listo para mergear"
    return title


def _notify_env(env: Mapping[str, str] | None) -> dict[str, str]:
    source = os.environ if env is None else env
    allowed = (
        "PATH", "HOME", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY",
        "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "LANG", "LC_ALL",
    )
    return {key: source[key] for key in allowed if key in source}


async def send_notify_send(
    title: str, body: str, *, env: Mapping[str, str] | None = None,
) -> bool:
    """Run ``notify-send -a factory-graph -- TITLE BODY`` when it exists."""
    child_env = _notify_env(env)
    binary = shutil.which("notify-send", path=child_env.get("PATH"))
    if binary is None:
        return False
    argv = [
        binary, "-a", "factory-graph", "--",
        sanitize(title), sanitize(body).replace("\\", "\\\\"),
    ]
    try:
        child = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=child_env,
        )
    except OSError:
        return False
    try:
        await asyncio.wait_for(child.wait(), timeout=NOTIFY_TIMEOUT_S)
    except TimeoutError:
        try:
            child.kill()
        except ProcessLookupError:
            pass
        try:
            await child.wait()
        except Exception:
            pass
        return False
    return child.returncode == 0


class NoticePump:
    """Read new events and write at most one notice per source event."""

    def __init__(
        self,
        queue: Any,
        events: Any,
        *,
        config_provider: Callable[[], Any] | None = None,
        notify_clients: Callable[[], int] | None = None,
        project_name: Callable[[str], str] | Mapping[str, str] | None = None,
        start_cursor: int | None = None,
        on_change: Callable[[], None] | None = None,
        env: Mapping[str, str] | None = None,
        language_provider: Callable[[], str] | None = None,
        calls: Callable[[Any, Any], bool] | None = None,
    ) -> None:
        self.queue = queue
        self.events = events
        self._config_provider = config_provider
        self._notify_clients = notify_clients or (lambda: 0)
        self._project_name = project_name
        self._start_cursor = start_cursor
        self._on_change = on_change
        self._env = env
        self._language_provider = language_provider
        self._calls = calls
        self._closed = False

    def _notify_enabled(self) -> bool:
        if self._config_provider is None:
            return True
        try:
            config = self._config_provider()
        except Exception:
            return False
        service = getattr(config, "service", None)
        return bool(getattr(service, "notify", False))

    def _language(self) -> str:
        if self._language_provider is not None:
            try:
                value = self._language_provider()
                if value in ("es", "en"):
                    return value
            except Exception:
                pass
        return notice_lang(self._env)

    async def _maybe_notify(self, notice: Notice) -> None:
        if not self._notify_enabled():
            return
        try:
            if int(self._notify_clients()) > 0:
                return
        except Exception:
            pass
        title = notice.raw_project or "factory-graph"
        lang = notice.data.get("language") if notice.data.get("language") in ("es", "en") else self._language()
        body = notice_body(str(notice.data["code"]), notice.raw_title, notice.raw_project, lang=str(lang))
        try:
            await send_notify_send(title, body, env=self._env)
        except Exception:
            logger.exception("notify-send failed")

    async def run(self) -> None:
        cursor = self._start_cursor
        if cursor is None:
            cursor = int(await asyncio.to_thread(self.queue.last_seq))
        while not self._closed:
            try:
                rows = await asyncio.to_thread(
                    self.queue.read_events, cursor, MAX_EVENTS,
                )
            except Exception:
                logger.exception("notice pump read failed")
                await asyncio.sleep(0.05)
                continue
            if not rows:
                if self.events is not None:
                    try:
                        await self.events.wait_change(cursor)
                    except Exception:
                        logger.exception("notice pump wait failed")
                        await asyncio.sleep(0.05)
                else:
                    await asyncio.sleep(0.05)
                continue
            for source in rows:
                if self._closed:
                    return
                cursor = max(cursor, int(source.seq))
                if self._on_change is not None:
                    try:
                        self._on_change()
                    except Exception:
                        pass
                notice = build_notice(source, self.queue, self._project_name, self._calls)
                if notice is None:
                    continue
                notice.data["language"] = self._language()
                try:
                    await asyncio.to_thread(
                        self.queue.event,
                        "notice",
                        notice.data,
                        ticket_id=notice.ticket_id,
                        project_id=notice.project_id,
                    )
                except Exception:
                    logger.exception("writing notice event failed")
                    continue
                await self._maybe_notify(notice)

    async def close(self) -> None:
        self._closed = True

