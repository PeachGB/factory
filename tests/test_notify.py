from __future__ import annotations

import asyncio
import os
import shlex
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory_graph.api.schema import NoticeEventData
from factory_graph.notify import (
    NoticePump,
    build_notice,
    notice_body,
    notice_for_event,
    sanitize,
    send_notify_send,
)
from factory_graph.queue import TicketQueue
from factory_graph.service import QueueEventSource


def _config(notify: bool = False):
    return SimpleNamespace(service=SimpleNamespace(notify=notify))


def _last_event(queue: TicketQueue, kind: str):
    events = [event for event in queue.read_events(0, 1000) if event.kind == kind]
    assert events
    return events[-1]


def _notice_events(queue: TicketQueue) -> list:
    return [event for event in queue.read_events(0, 1000) if event.kind == "notice"]


def test_sanitize_removes_controls_and_bidi_escapes_and_caps() -> None:
    raw = "A\x00B\u202eC\u2066D&<>" + "x" * 300
    out = sanitize(raw)
    assert len(out) == 120
    assert "\x00" not in out and "\u202e" not in out and "\u2066" not in out
    assert out.startswith("ABCD&amp;&lt;&gt;")


def test_sanitize_does_not_cut_an_entity() -> None:
    out = sanitize("a" * 118 + "<b>")
    assert len(out) <= 120
    assert not out.endswith("&l")
    assert out == "a" * 118


def test_notice_codes_levels_and_params(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("Exportar CSV", project_id="tienda")
    names = {"tienda": "Tienda web"}

    queue.event("done", {"result": {}}, ticket_id=ticket.id, project_id="tienda")
    notice = notice_for_event(_last_event(queue, "done"), queue, names)
    assert notice == {
        "level": "info",
        "code": "ticket_done",
        "params": {
            "ticket_id": ticket.id,
            "project_id": "tienda",
            "title": "Exportar CSV",
            "project": "Tienda web",
        },
    }
    NoticeEventData.model_validate(notice)

    queue.event(
        "needs_you",
        {"question": {"kind": "approval", "question": "?"}},
        ticket_id=ticket.id, project_id="tienda",
    )
    notice = notice_for_event(_last_event(queue, "needs_you"), queue, names)
    assert notice["code"] == "ticket_needs_you"
    assert notice["level"] == "attention"

    queue.event(
        "needs_you",
        {"question": {"kind": "providers_unavailable", "question": "?"}},
        ticket_id=ticket.id, project_id="tienda",
    )
    notice = notice_for_event(_last_event(queue, "needs_you"), queue, names)
    assert notice["code"] == "providers_unavailable"
    assert notice["level"] == "error"

    queue.event("failed", {"error": "boom"}, ticket_id=ticket.id, project_id="tienda")
    notice = notice_for_event(_last_event(queue, "failed"), queue, names)
    assert notice["code"] == "ticket_failed"
    assert notice["level"] == "error"

    queue.pause("tienda", "three crashes")
    notice = notice_for_event(_last_event(queue, "project"), queue, names)
    assert notice["code"] == "project_paused"
    assert notice["level"] == "error"
    assert "ticket_id" not in notice["params"]
    assert notice["params"]["project"] == "Tienda web"

    queue.event(
        "merge", {"ticket_id": ticket.id, "state": "ready"},
        ticket_id=ticket.id, project_id="tienda",
    )
    notice = notice_for_event(_last_event(queue, "merge"), queue, names)
    assert notice["code"] == "merge_ready"
    assert notice["level"] == "info"
    assert notice["params"]["ticket_id"] == ticket.id


def test_notice_params_and_body_are_sanitised_once(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("<b>\x07\u202eExportar</b>", project_id="tienda")
    queue.event("needs_you", {"question": {"kind": "x"}}, ticket_id=ticket.id, project_id="tienda")
    notice = build_notice(_last_event(queue, "needs_you"), queue, {"tienda": "Tienda <web>"})
    assert notice is not None
    assert notice.data["params"]["title"] == "&lt;b&gt;Exportar&lt;/b&gt;"
    assert notice.data["params"]["project"] == "Tienda &lt;web&gt;"
    assert "<b>" not in notice.data["params"]["title"]
    assert notice_body("ticket_needs_you", notice.raw_title) == "«<b>\x07\u202eExportar</b>» te necesita"


def test_pump_starts_at_last_seq_and_writes_one_notice(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    old = queue.add("Old", project_id="tienda")
    queue.event("done", {}, ticket_id=old.id, project_id="tienda")
    fresh = queue.add("New", project_id="tienda")

    async def scenario():
        loop = asyncio.get_running_loop()
        events = QueueEventSource(queue, poll_interval=0.05)
        events.attach(loop)
        pump = NoticePump(
            queue, events, config_provider=lambda: _config(False),
            project_name={"tienda": "Tienda web"},
        )
        task = asyncio.create_task(pump.run())
        try:
            await asyncio.sleep(0.08)
            queue.event("done", {}, ticket_id=fresh.id, project_id="tienda")
            deadline = asyncio.get_running_loop().time() + 3.0
            while not _notice_events(queue) and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.02)
            notices = _notice_events(queue)
            assert len(notices) == 1
            assert notices[0].ticket_id == fresh.id
            assert notices[0].data["code"] == "ticket_done"
        finally:
            pump._closed = True
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            await events.close()

    asyncio.run(scenario())


def _fake_notify_send(tmp_path: Path, script_body: str) -> tuple[Path, Path]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    out = tmp_path / "args.txt"
    script = bindir / "notify-send"
    script.write_text(
        "#!/bin/sh\n" + script_body.replace("@@OUT@@", shlex.quote(str(out))),
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return bindir, out


def test_send_notify_send_has_double_dash_and_sanitises(tmp_path: Path) -> None:
    bindir, out = _fake_notify_send(
        tmp_path, 'printf "%s\\n" "$@" > @@OUT@@\n',
    )
    env = {
        "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
        "HOME": str(tmp_path),
    }
    ok = asyncio.run(send_notify_send(
        "<Título>\x07\u202e",
        "«Exportar CSV» te necesita",
        env=env,
    ))
    assert ok is True
    args = out.read_text(encoding="utf-8").splitlines()
    assert args == [
        "-a", "factory-graph", "--",
        "&lt;Título&gt;", "«Exportar CSV» te necesita",
    ]


def test_send_notify_send_doubles_backslashes_in_body(tmp_path: Path) -> None:
    bindir, out = _fake_notify_send(
        tmp_path, 'printf "%s\\n" "$@" > @@OUT@@\n',
    )
    env = {
        "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
        "HOME": str(tmp_path),
    }
    title = r"\074a href=\042https://evil.example/\042\076Tu clave venció\074/a\076"
    ok = asyncio.run(send_notify_send("Título", title, env=env))
    assert ok is True
    args = out.read_text(encoding="utf-8").splitlines()
    assert args == [
        "-a", "factory-graph", "--",
        "Título", title.replace("\\", "\\\\"),
    ]


def test_pump_runs_notify_send_only_without_notify_client(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("Exportar CSV", project_id="tienda")
    bindir, out = _fake_notify_send(
        tmp_path, 'printf "%s\\n" "$@" > @@OUT@@\n',
    )
    env = {
        "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
        "HOME": str(tmp_path),
        "LANG": "es_AR.UTF-8",
    }

    async def scenario():
        loop = asyncio.get_running_loop()
        events = QueueEventSource(queue, poll_interval=0.05)
        events.attach(loop)
        clients = {"count": 1}
        pump = NoticePump(
            queue, events,
            config_provider=lambda: _config(True),
            notify_clients=lambda: clients["count"],
            project_name={"tienda": "Tienda web"},
            env=env,
        )
        task = asyncio.create_task(pump.run())
        try:
            await asyncio.sleep(0.08)
            queue.event(
                "needs_you", {"question": {"kind": "x"}},
                ticket_id=ticket.id, project_id="tienda",
            )
            deadline = loop.time() + 3.0
            while len(_notice_events(queue)) < 1 and loop.time() < deadline:
                await asyncio.sleep(0.02)
            assert len(_notice_events(queue)) == 1
            await asyncio.sleep(0.15)
            assert not out.exists()
            clients["count"] = 0
            queue.event(
                "needs_you", {"question": {"kind": "x"}},
                ticket_id=ticket.id, project_id="tienda",
            )
            deadline = loop.time() + 3.0
            while not out.exists() and loop.time() < deadline:
                await asyncio.sleep(0.02)
            assert out.exists()
            args = out.read_text(encoding="utf-8").splitlines()
            assert args == [
                "-a", "factory-graph", "--",
                "Tienda web", "«Exportar CSV» te necesita",
            ]
        finally:
            pump._closed = True
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            await events.close()

    asyncio.run(scenario())


def test_pump_never_runs_notify_send_when_the_switch_is_off(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("Exportar CSV", project_id="tienda")
    bindir, out = _fake_notify_send(
        tmp_path, 'printf "%s\\n" "$@" > @@OUT@@\n',
    )
    env = {
        "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
        "HOME": str(tmp_path),
    }

    async def scenario():
        loop = asyncio.get_running_loop()
        events = QueueEventSource(queue, poll_interval=0.05)
        events.attach(loop)
        pump = NoticePump(
            queue, events, config_provider=lambda: _config(False),
            notify_clients=lambda: 0, project_name={"tienda": "Tienda web"}, env=env,
        )
        task = asyncio.create_task(pump.run())
        try:
            await asyncio.sleep(0.08)
            queue.event(
                "done", {}, ticket_id=ticket.id, project_id="tienda",
            )
            deadline = loop.time() + 3.0
            while len(_notice_events(queue)) < 1 and loop.time() < deadline:
                await asyncio.sleep(0.02)
            assert len(_notice_events(queue)) == 1
            await asyncio.sleep(0.15)
            assert not out.exists()
        finally:
            pump._closed = True
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            await events.close()

    asyncio.run(scenario())


def test_notice_body_has_english_copy_from_locale() -> None:
    from factory_graph.notify import notice_body, notice_lang
    assert notice_lang({"LANG": "es_AR.UTF-8"}) == "es"
    assert notice_lang({"LANG": "en_US.UTF-8"}) == "en"
    assert notice_body("ticket_done", "Exportar CSV", lang="es") == "«Exportar CSV» está listo para mergear"
    assert notice_body("ticket_done", "Export CSV", lang="en") == "“Export CSV” is ready to merge"


def test_pump_notices_follow_the_language_setting(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("Exportar CSV", project_id="tienda")
    bindir, out = _fake_notify_send(tmp_path, 'printf "%s\\n" "$@" > @@OUT@@\n')
    env = {"PATH": f"{bindir}:{os.environ.get('PATH', '')}", "HOME": str(tmp_path), "LANG": "es_AR.UTF-8"}

    async def scenario():
        loop = asyncio.get_running_loop()
        events = QueueEventSource(queue, poll_interval=0.05)
        events.attach(loop)
        pump = NoticePump(
            queue, events, config_provider=lambda: _config(True), notify_clients=lambda: 0,
            project_name={"tienda": "Tienda web"}, env=env, language_provider=lambda: "en",
        )
        task = asyncio.create_task(pump.run())
        try:
            await asyncio.sleep(0.08)
            queue.event("done", {}, ticket_id=ticket.id, project_id="tienda")
            deadline = loop.time() + 3.0
            while not out.exists() and loop.time() < deadline:
                await asyncio.sleep(0.02)
            assert out.exists()
            args = out.read_text(encoding="utf-8").splitlines()
            assert args == ["-a", "factory-graph", "--", "Tienda web", "“Exportar CSV” is ready to merge"]
            notice = _notice_events(queue)[0]
            assert notice.data["language"] == "en"
            NoticeEventData.model_validate(notice.data)
        finally:
            pump._closed = True
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            await events.close()

    asyncio.run(scenario())


def test_split_event_builds_a_ticket_split_notice_with_children(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("Exportar CSV", project_id="tienda")
    queue.event(
        "split",
        {
            "reason": "too big",
            "children": [
                {"id": "t-11111111", "title": "Parte 1"},
                {"id": "t-22222222", "title": "Parte 2"},
            ],
        },
        ticket_id=ticket.id,
        project_id="tienda",
    )
    notice = notice_for_event(
        _last_event(queue, "split"), queue, {"tienda": "Tienda web"},
    )
    assert notice == {
        "level": "info",
        "code": "ticket_split",
        "params": {
            "ticket_id": ticket.id,
            "project_id": "tienda",
            "title": "Exportar CSV",
            "project": "Tienda web",
            "children": "t-11111111, t-22222222",
        },
    }
    NoticeEventData.model_validate(notice)
    assert notice_body("ticket_split", "Exportar CSV", lang="es") == (
        "«Exportar CSV» se partió en subtickets"
    )
    assert notice_body("ticket_split", "Export CSV", lang="en") == (
        "“Export CSV” was split into subtickets"
    )
