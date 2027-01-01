"""Service tests for external chats and requests (acceptance A)."""
from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from factory_graph import db, external, templates
from factory_graph.api import schema as api_schema
from factory_graph.api.client import RpcClient
from factory_graph.api.server import RpcError
from factory_graph.external import ExternalStore, TooMany, hidden, plain
from factory_graph.queue import StateError, TicketQueue
from test_api_handlers import Api, _new_repo


@pytest.fixture
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    instance = Api(tmp_path / "srv", monkeypatch).start()
    try:
        yield instance
    finally:
        instance.close()


def _project(api: Api, tmp_path: Path, name: str = "web", **changes: Any):
    repo = _new_repo(tmp_path / name)
    return repo, api.add(repo, **changes)["doc"]["id"]


@contextmanager
def _external(api: Api, name: str = "outside", notify: bool = False):
    client = RpcClient(api.socket_path, auto_hello=False, timeout=20)
    try:
        client.call("system.hello", {
            "client": "mcp", "version": "1", "notify": notify, "external": name,
        })
        yield client
    finally:
        client.close()


def _app_client(api: Api) -> RpcClient:
    return RpcClient(api.socket_path, timeout=20).connect()


def _create(client: RpcClient, pid: str, title: str = "New ticket",
            template: str = "feature", fields: dict[str, Any] | None = None):
    return client.call("external.create", {
        "project_id": pid, "template": template, "title": title,
        "fields": fields if fields is not None else {"description": "Do it"},
    })


def _change(client: RpcClient, ticket_id: str, text: str = "Change it"):
    return client.call("external.change", {"id": ticket_id, "text": text})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _issues(exc: RpcError) -> list[dict[str, Any]]:
    return list(exc.data.get("issues") or [])


def _set_ticket(api: Api, ticket_id: str, **fields: Any) -> None:
    assignments = []
    values: list[Any] = []
    for key, value in fields.items():
        assignments.append(f"{key} = ?")
        values.append(json.dumps(value) if key.endswith("_json") and not isinstance(value, str) else value)
    values.append(ticket_id)
    with api.queue.transaction() as conn:
        conn.execute(f"UPDATE tickets SET {', '.join(assignments)} WHERE id = ?", values)


def test_external_allowlist_and_second_hello(api: Api, tmp_path: Path) -> None:
    repo, pid = _project(api, tmp_path)
    with _external(api, "chat") as ext:
        assert ext.call("external.projects", {})["projects"][0]["id"] == pid
        for method in sorted(api_schema.METHODS):
            if method == "system.hello" or method.startswith("external."):
                continue
            with pytest.raises(RpcError) as caught:
                ext.call(method, {})
            assert caught.value.kind == "UNKNOWN_METHOD", method
        for method in ("provider.models", "provider.usage", "agent.instructions"):
            with pytest.raises(RpcError) as caught:
                ext.call(method, {})
            assert caught.value.kind == "UNKNOWN_METHOD", method
        # A second hello without external does not turn the connection into an app one.
        ext.call("system.hello", {"client": "x", "version": "1", "notify": False})
        with pytest.raises(RpcError) as caught:
            ext.call("ticket.list", {})
        assert caught.value.kind == "UNKNOWN_METHOD"
        assert "projects" in ext.call("external.projects", {})
    for method in sorted(m for m in api_schema.METHODS if m.startswith("external.")):
        with pytest.raises(RpcError) as caught:
            api.call(method)
        assert caught.value.kind == "UNKNOWN_METHOD", method


def test_external_projects_create_status_and_request_list_without_leaks(
    api: Api, tmp_path: Path,
) -> None:
    canary_repo = "CANARY_REPO_PATH_8b1"
    repo = _new_repo(tmp_path / canary_repo)
    pid = api.add(repo, name="Demo Project")["doc"]["id"]
    target = api.queue.add(
        "Target ticket", details="CANARY_DETAILS_9c2", repo=str(repo), project_id=pid,
    )
    _set_ticket(
        api, target.id, state="needs_you", error="CANARY_ERROR_7d3",
        question_json={"interrupt_id": None, "kind": "approval",
                       "question": "CANARY_QUESTION_6e4", "context": {"secret": "CANARY_QUESTION_6e4"}},
    )

    with _external(api, "chat one") as ext:
        projects = ext.call("external.projects", {})
        assert projects == {"projects": [{"id": pid, "name": "Demo Project"}]}
        ticket_status = ext.call("external.status", {"id": target.id})
        assert ticket_status["request_id"] is None
        assert ticket_status["request_state"] is None
        assert ticket_status["kind"] is None
        assert ticket_status["project_id"] == pid
        assert ticket_status["title"] == "Target ticket"
        assert ticket_status["ticket_id"] == target.id
        assert ticket_status["ticket_state"] == "needs_you"
        assert ticket_status["waiting_for"] == "approval"
        assert ticket_status["repeated"] is False

        created = _create(
            ext, pid, "Nuevo", fields={"description": "Hacer algo", "motivation": "Porque si"},
        )
        assert created["request_id"].startswith("r-")
        assert created["request_state"] == "pending"
        assert created["kind"] == "ticket"
        assert created["project_id"] == pid
        assert created["title"] == "Nuevo"
        assert created["ticket_id"] is None
        assert created["repeated"] is False
        rid = created["request_id"]
        assert [t.id for t in api.queue.list(project_id=pid)] == [target.id]
        assert api.queue.next_for(pid, "auto", _now()) is None

        status = ext.call("external.status", {"id": rid})
        assert status == created

        counts = next(
            p["counts"] for p in api.call("project.list")["projects"] if p["doc"]["id"] == pid
        )
        assert counts["requests"] == 1

        changed = _change(ext, target.id, "Cambiar algo")
        assert changed["request_state"] == "pending"
        assert changed["kind"] == "change"
        assert changed["ticket_id"] == target.id
        assert changed["title"] == "Target ticket"
        assert changed["ticket_state"] == "needs_you"
        assert changed["waiting_for"] == "approval"
        assert changed["repeated"] is False
        assert api.queue.changes(target.id) == []

        listed = api.call("request.list", project_id=pid)["requests"]
        by_id = {r["id"]: r for r in listed}
        ticket_request = by_id[rid]
        assert ticket_request["kind"] == "ticket"
        assert ticket_request["title"] == "Nuevo"
        assert ticket_request["template"] == "feature"
        assert "Hacer algo" in ticket_request["text"]
        assert ticket_request["client"] == "chat one"
        assert ticket_request["outcome"] is None
        change_request = by_id[changed["request_id"]]
        assert change_request["kind"] == "change"
        assert change_request["template"] is None
        assert change_request["text"] == "Cambiar algo"
        assert change_request["ticket_id"] == target.id
        assert change_request["outcome"] == "after_approval"

        # Raw external replies never contain the repо path, details, question or error.
        raw = json.dumps([
            projects, ticket_status, created, status, changed, ext.call("external.projects", {}),
        ], ensure_ascii=False)
        for canary in (
            str(repo), canary_repo, "CANARY_DETAILS_9c2", "CANARY_QUESTION_6e4",
            "CANARY_ERROR_7d3",
        ):
            assert canary not in raw

    confirmed = api.call("request.confirm", id=rid, start=False)
    ticket = api.queue.get(confirmed["ticket_id"])
    assert ticket is not None and ticket.state == "queued" and ticket.start == "auto"
    request = next(r for r in api.call("request.list", project_id=pid, states=["confirmed"])["requests"]
                   if r["id"] == rid)
    assert request["state"] == "confirmed"
    assert request["ticket_id"] == ticket.id
    with _external(api, "chat one") as ext:
        made = ext.call("external.status", {"id": ticket.id})
        assert made["request_id"] == rid
        assert made["request_state"] == "confirmed"
        assert made["kind"] == "ticket"
        assert made["ticket_state"] == "queued"

    confirmed_change = api.call("request.confirm", id=changed["request_id"], start=False)
    assert confirmed_change == {"ticket_id": target.id}
    assert len(api.queue.changes(target.id)) == 1
    with pytest.raises(RpcError) as caught:
        api.call("request.confirm", id=rid, start=False)
    assert caught.value.kind == "BAD_STATE"


def test_external_output_does_not_leak_errors_and_plain_rules() -> None:
    for char in (
        "\x07", "\u200b", "\ud800", "\ue000", "\u0378", "\u2028", "\u2029",
        "\u034f", "\u115f", "\u1160", "\u17b4", "\u17b5", "\u180b", "\u180f",
        "\u2800", "\u3164", "\ufe00", "\ufe0e", "\uffa0", "\U000e0000", "\U000e0fff",
    ):
        assert hidden(char) == 0, repr(char)
    assert hidden("a\nb\tc\r\nd") is None
    assert hidden("\r") == 0
    assert plain("a\nb\x07c", 20) == "a bc"
    assert plain("abcdef", 4) == "abc…"
    assert plain("a\u200bb", 10) == "ab"


def test_external_validation_refusals(api: Api, tmp_path: Path) -> None:
    repo, pid = _project(api, tmp_path)
    target = api.queue.add("Target", project_id=pid, repo=str(repo))
    with _external(api, "chat") as ext:
        def error(params: dict[str, Any]) -> RpcError:
            with pytest.raises(RpcError) as caught:
                ext.call("external.create", params)
            assert caught.value.kind == "INVALID_PARAMS"
            return caught.value

        base = {"project_id": pid, "template": "feature", "title": "Ok",
                "fields": {"description": "Fine"}}
        cases = [
            ({**base, "title": "Bad\u200b"}, "title", "invisible"),
            ({**base, "fields": {"description": "Bad\u202e"}}, "fields.description", "invisible"),
            ({**base, "fields": {"description": "Fine", "motivation": "\n\n\n\n\n\n"}},
             "fields.motivation", "blank"),
            ({**base, "fields": {"description": "Fine", "context": " " * 80}},
             "fields.context", "blank"),
            ({**base, "title": "x" * 10, "fields": {"description": "y" * 19990}},
             "fields", "too_long"),
            ({**base, "fields": {"description": "Fine", "nope": "x"}},
             "fields.nope", "unknown"),
            ({**base, "fields": {"description": "Fine", "actual": "x"}},
             "fields.actual", "unknown"),
            ({**base, "start": True}, "start", "extra_forbidden"),
            ({**base, "priority": "high"}, "priority", "extra_forbidden"),
        ]
        for params, path, code in cases:
            exc = error(params)
            assert any(i["path"] == path and i["code"] == code for i in _issues(exc)), (
                params, _issues(exc),
            )

        with pytest.raises(RpcError) as caught:
            ext.call("external.create", {
                "project_id": pid, "template": "feature", "title": "Ok",
                "fields": {"description": "Fine", "start": True},
            })
        assert any(i["path"] == "fields.start" for i in _issues(caught.value))

        # Change text validation.
        for text, code in (
            (" ", "required"), ("x" * 20001, "too_long"),
            ("bad\u200b", "invisible"), (" " * 80, "blank"),
        ):
            with pytest.raises(RpcError) as caught:
                _change(ext, target.id, text)
            assert caught.value.kind == "INVALID_PARAMS"
            assert any(i["path"] == "text" and i["code"] == code for i in _issues(caught.value)), (
                code, _issues(caught.value),
            )

        # Side doors for external.change.
        merge = api.queue.add("merge", kind="merge", project_id=pid, repo=str(repo))
        with pytest.raises(RpcError) as caught:
            _change(ext, merge.id)
        assert caught.value.kind == "NOT_FOUND"

        orphan = api.queue.add("orphan", repo=str(repo))
        with pytest.raises(RpcError) as caught:
            _change(ext, orphan.id)
        assert caught.value.kind == "NOT_FOUND"

        cancelled = api.queue.add("cancelled", project_id=pid, repo=str(repo))
        _set_ticket(api, cancelled.id, state="cancelled")
        with pytest.raises(RpcError) as caught:
            _change(ext, cancelled.id)
        assert caught.value.kind == "BAD_STATE" and caught.value.data["state"] == "cancelled"

        repo2, pid2 = _project(api, tmp_path, "other")
        removed_ticket = api.queue.add("gone", project_id=pid2, repo=str(repo2))
        api.call("project.remove", id=pid2)
        with pytest.raises(RpcError) as caught:
            _change(ext, removed_ticket.id)
        assert caught.value.kind == "NOT_FOUND"

        with pytest.raises(RpcError) as caught:
            ext.call("external.create", {
                **base, "project_id": "missing",
            })
        assert caught.value.kind == "NOT_FOUND"
        with pytest.raises(RpcError) as caught:
            ext.call("external.status", {"id": "t-00000000"})
        assert caught.value.kind == "NOT_FOUND"
        with pytest.raises(RpcError) as caught:
            ext.call("external.status", {"id": "r-00000000"})
        assert caught.value.kind == "NOT_FOUND"


def test_limits_repeats_expiry_and_limits_at_the_edge(api: Api, tmp_path: Path) -> None:
    repo1, pid1 = _project(api, tmp_path, "one")
    repo2, pid2 = _project(api, tmp_path, "two")
    store = ExternalStore(api.queue)
    with _external(api, "chat") as ext, _external(api, "other") as other:
        first = _create(ext, pid1, "Same", fields={"description": "Same body"})
        again = _create(ext, pid1, "Same", fields={"description": "Same body"})
        from_other = _create(other, pid1, "Same", fields={"description": "Same body"})
        assert first["request_id"] == again["request_id"] == from_other["request_id"]
        assert first["repeated"] is False
        assert again["repeated"] is True and from_other["repeated"] is True
        assert len(api.call("request.list", project_id=pid1)["requests"]) == 1

        assert api.call("request.discard", id=first["request_id"]) == {}
        discarded = _create(ext, pid1, "Same", fields={"description": "Same body"})
        assert discarded["request_id"] == first["request_id"]
        assert discarded["request_state"] == "discarded" and discarded["repeated"] is True

        old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat(timespec="microseconds")
        with api.queue.transaction() as conn:
            conn.execute(
                "UPDATE requests SET created_at = ? WHERE id = ?", (old, first["request_id"]),
            )
        fresh = _create(ext, pid1, "Same", fields={"description": "Same body"})
        assert fresh["request_id"] != first["request_id"]
        assert fresh["repeated"] is False and fresh["request_state"] == "pending"

        # 20 pending in one project; the 21st is refused, but a repeat still succeeds.
        for index in range(19):
            _create(ext, pid1, f"Pending {index}")
        requests = api.call("request.list", project_id=pid1, states=["pending"])["requests"]
        assert len(requests) == 20
        with pytest.raises(RpcError) as caught:
            _create(ext, pid1, "Pending 21")
        assert caught.value.kind == "LIMIT" and caught.value.data["what"] == "pending"
        repeated_at_limit = _create(ext, pid1, "Same", fields={"description": "Same body"})
        assert repeated_at_limit["repeated"] is True

        # 30 new rows in an hour across projects; the 31st is refused.
        for index in range(10):
            _create(ext, pid2, f"Other pending {index}")
        with pytest.raises(RpcError) as caught:
            _create(ext, pid2, "Other pending 10")
        assert caught.value.kind == "LIMIT" and caught.value.data["what"] == "rate"
        repeated_at_rate = _create(other, pid2, "Other pending 0")
        assert repeated_at_rate["repeated"] is True

    # Old discarded rows are pruned on create.
    with api.queue.transaction() as conn:
        conn.execute(
            "UPDATE requests SET created_at = ? WHERE created_at >= ?",
            (
                (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(timespec="microseconds"),
                (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="microseconds"),
            ),
        )
    repo3, pid3 = _project(api, tmp_path, "three")
    with _external(api, "chat") as ext:
        gone = _create(ext, pid3, "Old")
        api.call("request.discard", id=gone["request_id"])
        long_ago = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat(timespec="microseconds")
        with api.queue.transaction() as conn:
            conn.execute(
                "UPDATE requests SET decided_at = ? WHERE id = ?",
                (long_ago, gone["request_id"]),
            )
        _create(ext, pid3, "New")
        assert store.get(gone["request_id"]) is None


def test_limits_hold_under_concurrent_calls(api: Api, tmp_path: Path) -> None:
    _repo, pid = _project(api, tmp_path)
    store = ExternalStore(api.queue)

    def make(index: int) -> bool:
        try:
            store.create(
                kind="ticket", project_id=pid, title=f"Concurrent {index}",
                body={"template": "feature", "fields": {"description": "x"}}, client="c",
            )
            return True
        except TooMany as exc:
            assert exc.what == "pending"
            return False

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(make, range(25)))
    assert results.count(True) == 20
    assert results.count(False) == 5
    assert len(store.list(pid, states=["pending"], limit=100)) == 20


def test_concurrent_confirms_and_discard_race(api: Api, tmp_path: Path) -> None:
    repo, pid = _project(api, tmp_path)
    with _external(api, "chat") as ext:
        made = _create(ext, pid, "Race")
    rid = made["request_id"]

    def confirm_once() -> Any:
        client = _app_client(api)
        try:
            return client.call("request.confirm", {"id": rid, "start": False})
        except RpcError as exc:
            return exc.kind
        finally:
            client.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(lambda _: confirm_once(), range(8)))
    winners = [outcome for outcome in outcomes if isinstance(outcome, dict)]
    assert len(winners) == 1
    assert all(outcome == "BAD_STATE" for outcome in outcomes if not isinstance(outcome, dict))
    tickets = api.queue.list(project_id=pid)
    assert len(tickets) == 1 and tickets[0].id == winners[0]["ticket_id"]
    row = ExternalStore(api.queue).get(rid)
    assert row is not None and row["state"] == "confirmed"
    assert row["ticket_id"] == tickets[0].id

    with _external(api, "chat") as ext:
        second = _create(ext, pid, "Second")
        third = _create(ext, pid, "Third")
        fourth = _create(ext, pid, "Fourth")
    # Sequential discard then confirm, and confirm then discard, are refused.
    assert api.call("request.discard", id=second["request_id"]) == {}
    with pytest.raises(RpcError) as caught:
        api.call("request.confirm", id=second["request_id"], start=False)
    assert caught.value.kind == "BAD_STATE"
    api.call("request.confirm", id=fourth["request_id"], start=False)
    with pytest.raises(RpcError) as caught:
        api.call("request.discard", id=fourth["request_id"])
    assert caught.value.kind == "BAD_STATE"

    # Concurrent discard against confirm: one wins, and the state agrees with ticket count.
    before = len(api.queue.list(project_id=pid))
    barrier = threading.Barrier(2)
    outcomes: list[Any] = [None, None]

    def confirm_third() -> None:
        client = _app_client(api)
        try:
            barrier.wait()
            outcomes[0] = client.call("request.confirm", {"id": third["request_id"], "start": False})
        except RpcError as exc:
            outcomes[0] = exc.kind
        finally:
            client.close()

    def discard_third() -> None:
        client = _app_client(api)
        try:
            barrier.wait()
            outcomes[1] = client.call("request.discard", {"id": third["request_id"]})
        except RpcError as exc:
            outcomes[1] = exc.kind
        finally:
            client.close()

    threads = [threading.Thread(target=confirm_third), threading.Thread(target=discard_third)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert sum(isinstance(item, (dict,)) for item in outcomes) == 1
    assert any(item == "BAD_STATE" for item in outcomes)
    row = ExternalStore(api.queue).get(third["request_id"])
    assert row is not None
    after = len(api.queue.list(project_id=pid))
    assert after - before == (1 if row["state"] == "confirmed" else 0)


def test_confirm_rolls_back_when_settle_raises(
    api: Api, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, pid = _project(api, tmp_path)
    target = api.queue.add("Target", project_id=pid, repo=str(repo))
    with _external(api, "chat") as ext:
        ticket_request = _create(ext, pid, "Rollback")
        change_request = _change(ext, target.id, "Rollback change")
    tickets_before = api.queue.list(project_id=pid)
    changes_before = api.queue.changes(target.id)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("boom")

    with monkeypatch.context() as patch:
        patch.setattr(ExternalStore, "settle", boom)
        with pytest.raises(RpcError) as caught:
            api.call("request.confirm", id=ticket_request["request_id"], start=False)
        assert caught.value.kind == "INTERNAL"
    assert api.queue.list(project_id=pid) == tickets_before
    assert ExternalStore(api.queue).get(ticket_request["request_id"])["state"] == "pending"

    with monkeypatch.context() as patch:
        patch.setattr(ExternalStore, "settle", boom)
        with pytest.raises(RpcError) as caught:
            api.call("request.confirm", id=change_request["request_id"], start=False)
        assert caught.value.kind == "INTERNAL"
    assert api.queue.changes(target.id) == changes_before
    assert api.queue.list(project_id=pid) == tickets_before
    assert ExternalStore(api.queue).get(change_request["request_id"])["state"] == "pending"


def test_ticket_requests_do_not_create_tickets_or_start_anything(
    api: Api, tmp_path: Path,
) -> None:
    repo, pid = _project(api, tmp_path, mode="auto")
    with _external(api, "chat") as ext:
        made = _create(ext, pid, "Held in requests")
    rid = made["request_id"]
    assert api.queue.list(project_id=pid) == []
    assert api.queue.next_for(pid, "auto", _now()) is None
    assert api.queue.counts(pid) == {"queued": 0, "running": 0, "needs_you": 0, "failed": 0}
    assert api.queue.claim() is None
    assert api.queue.claim(rid) is None
    for action in (
        lambda: api.queue.cancel(rid),
        lambda: api.queue.retry(rid),
        lambda: api.queue.start(rid),
        lambda: api.queue.set_priority(rid, "high"),
        lambda: api.queue.add_change(rid, "Change"),
        lambda: api.queue.interrupt(rid),
    ):
        with pytest.raises(StateError):
            action()
    assert api.queue.adopt(str(repo), pid) == []
    with pytest.raises(ValueError):
        api.queue.add_followup(rid, "fu", "Follow up")
    assert api.queue.changes(rid) == []
    assert api.queue.list(project_id=pid) == []
    assert api.queue.next_for(pid, "auto", _now()) is None
    # The project view exposes pending requests; removing the project discards them.
    project = next(
        p for p in api.call("project.list")["projects"] if p["doc"]["id"] == pid
    )
    assert project["counts"]["requests"] == 1
    assert api.call("project.remove", id=pid) == {}
    assert ExternalStore(api.queue).get(rid)["state"] == "discarded"
    assert api.queue.list(project_id=pid) == []


def test_change_requests_leave_every_target_state_untouched(
    api: Api, tmp_path: Path,
) -> None:
    repo, pid = _project(api, tmp_path)
    states = [
        ("queued", {}, "applied"),
        ("running", {"stage": "build"}, "applied"),
        ("failed", {"error": "boom"}, "on_retry"),
        ("needs_you", {"question_json": {"interrupt_id": None, "kind": "question",
                                         "question": "Which?", "context": {}}}, "after_answer"),
        ("needs_you", {"question_json": {"interrupt_id": None, "kind": "approval",
                                         "question": "Ok?", "context": {}}}, "after_approval"),
        ("done", {}, "new_ticket"),
        ("running", {"stage": "integrate"}, "new_ticket"),
        ("split", {}, "new_ticket"),
    ]
    targets = []
    for index, (state, extra, outcome) in enumerate(states):
        ticket = api.queue.add(f"Target {index}", project_id=pid, repo=str(repo))
        _set_ticket(api, ticket.id, state=state, **extra)
        targets.append((ticket.id, outcome))
    with _external(api, "chat") as ext:
        for index, (target_id, outcome) in enumerate(targets):
            before = api.queue.get(target_id)
            changes_before = api.queue.changes(target_id)
            tickets_before = api.queue.list(project_id=pid)
            made = _change(ext, target_id, f"Change {index}\nsecond line")
            assert made["request_state"] == "pending"
            assert api.queue.get(target_id) == before
            assert api.queue.changes(target_id) == changes_before
            assert api.queue.list(project_id=pid) == tickets_before
            request = next(
                r for r in api.call(
                    "request.list", project_id=pid, ticket_id=target_id, states=["pending"],
                )["requests"] if r["id"] == made["request_id"]
            )
            assert request["outcome"] == outcome
            assert request["text"] == f"Change {index}\nsecond line"

    # Confirm on a done ticket makes the new ticket and settles the request.
    done_id, _ = targets[5]
    with _external(api, "chat") as ext:
        moved = _change(ext, done_id, "Move to new ticket")
    count_before = len(api.queue.list(project_id=pid))
    result = api.call("request.confirm", id=moved["request_id"], start=False)
    assert result["ticket_id"] != done_id
    assert len(api.queue.list(project_id=pid)) == count_before + 1
    change = api.queue.changes(done_id)[-1]
    assert change.state == "moved" and change.new_ticket_id == result["ticket_id"]
    assert ExternalStore(api.queue).get(moved["request_id"])["state"] == "confirmed"

    # Confirm on a split ticket also creates a new ticket and settles the request.
    split_id, _ = targets[7]
    with _external(api, "chat") as ext:
        moved_split = _change(ext, split_id, "Follow up after the split")
    count_before = len(api.queue.list(project_id=pid))
    split_result = api.call("request.confirm", id=moved_split["request_id"], start=False)
    assert split_result["ticket_id"] != split_id
    assert len(api.queue.list(project_id=pid)) == count_before + 1
    split_change = api.queue.changes(split_id)[-1]
    assert split_change.state == "moved" and split_change.new_ticket_id == split_result["ticket_id"]
    assert ExternalStore(api.queue).get(moved_split["request_id"])["state"] == "confirmed"


def test_confirm_ticket_start_flag_and_change_on_done(api: Api, tmp_path: Path) -> None:
    repo, pid = _project(api, tmp_path, mode="manual")
    with _external(api, "chat") as ext:
        first = _create(ext, pid, "Wait")
        second = _create(ext, pid, "Start now")
    wait = api.call("request.confirm", id=first["request_id"], start=False)
    assert api.queue.get(wait["ticket_id"]).start == "auto"
    running = api.call("request.confirm", id=second["request_id"], start=True)
    assert api.queue.get(running["ticket_id"]).start == "now"


def test_events_are_existing_project_actions(api: Api, tmp_path: Path) -> None:
    repo, pid = _project(api, tmp_path)
    cursor = api.queue.last_seq()
    with _external(api, "chat") as ext:
        created = _create(ext, pid, "Events")
    api.call("request.discard", id=created["request_id"])
    events = api.queue.read_events(
        after=cursor, project_id=pid, kinds=["project"],
    )
    assert [(e.data["id"], e.data["action"]) for e in events] == [
        (pid, "request"), (pid, "request_decided"),
    ]


def test_queue_also_runs_in_transaction_after_created(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    seen: dict[str, Any] = {}

    def mark(conn: sqlite3.Connection, ticket_id: str) -> None:
        event = conn.execute(
            "SELECT kind FROM events WHERE ticket_id = ? ORDER BY seq DESC LIMIT 1",
            (ticket_id,),
        ).fetchone()
        seen["event"] = event["kind"]
        seen["ticket"] = ticket_id

    ticket = queue.add("With also", project_id="p1", also=mark)
    assert seen == {"event": "created", "ticket": ticket.id}
    assert queue.get(ticket.id) is not None

    before = queue.list()
    events = len(queue.events(ticket.id))

    def fail(conn: sqlite3.Connection, _made: Any) -> None:
        raise RuntimeError("no")

    with pytest.raises(RuntimeError):
        queue.add("Rollback", project_id="p1", also=fail)
    assert queue.list() == before

    change_ticket = queue.add("Change target", project_id="p1")
    seen_change: dict[str, Any] = {}

    def mark_change(conn: sqlite3.Connection, change_id: int) -> None:
        event = conn.execute(
            "SELECT kind FROM events WHERE ticket_id = ? ORDER BY seq DESC LIMIT 1",
            (change_ticket.id,),
        ).fetchone()
        seen_change["event"] = event["kind"]
        seen_change["id"] = change_id

    added = queue.add_change(change_ticket.id, "change", also=mark_change)
    assert seen_change == {"event": "change", "id": added.id}
    changes_before = queue.changes(change_ticket.id)
    with pytest.raises(RuntimeError):
        queue.add_change(change_ticket.id, "rollback", also=fail)
    assert queue.changes(change_ticket.id) == changes_before
    assert len(queue.events(ticket.id)) == events


def test_old_database_gains_requests_table_and_schema_version(tmp_path: Path) -> None:
    path = tmp_path / "state" / "queue.db"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as conn:
        conn.executescript(db._SCHEMA_V0)
        conn.executescript(db._MIGRATION_V1)
    conn = db.open(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        columns = [
            str(row[1]) for row in conn.execute("PRAGMA table_info(requests)")
        ]
        assert columns == [
            "id", "kind", "project_id", "ticket_id", "change_id", "title",
            "body_json", "client", "digest", "state", "created_at", "decided_at",
        ]
        indexes = {
            str(row[1]) for row in conn.execute("PRAGMA index_list(requests)")
        }
        assert "idx_requests_project" in indexes
    finally:
        conn.close()
    queue = TicketQueue(path.parent)
    store = ExternalStore(queue)
    row, repeated = store.create(
        kind="ticket", project_id="p1", title="Old db", body={"template": "feature",
        "fields": {"description": "x"}}, client="c",
    )
    assert row["id"].startswith("r-") and repeated is False


def _checks(client: RpcClient, pid: str, commands: list[str]):
    return client.call("external.checks", {"project_id": pid, "checks": commands})


def _project_view(api: Api, pid: str) -> dict[str, Any]:
    return next(p for p in api.call("project.list")["projects"] if p["doc"]["id"] == pid)


def _set_project_checks(api: Api, pid: str, commands: list[str]) -> dict[str, Any]:
    current = _project_view(api, pid)
    doc = {**current["doc"], "checks": commands}
    return api.call("project.update", doc=doc, base_hash=current["hash"])


def test_checks_request_files_confirms_and_discards(api: Api, tmp_path: Path) -> None:
    repo, pid = _project(api, tmp_path, checks=["old check"])
    before = _project_view(api, pid)
    tickets_before = api.queue.list(project_id=pid)
    cursor = api.queue.last_seq()

    with _external(api, "chat") as ext:
        filed = _checks(ext, pid, ["  echo one  ", "echo two"])
        assert filed["request_id"].startswith("r-")
        assert filed["request_state"] == "pending"
        assert filed["kind"] == "checks"
        assert filed["project_id"] == pid
        assert filed["title"] == ""
        assert filed["ticket_id"] is None
        assert filed["new_ticket_id"] is None
        assert filed["ticket_state"] is None
        assert filed["waiting_for"] is None
        assert filed["repeated"] is False
        rid = filed["request_id"]

        assert ext.call("external.status", {"id": rid}) == filed

        # Filing only inserts a pending request: the project and its tickets are untouched.
        after_filing = _project_view(api, pid)
        assert after_filing["doc"] == before["doc"]
        assert after_filing["hash"] == before["hash"]
        assert api.queue.list(project_id=pid) == tickets_before
        counts = after_filing["counts"]
        assert counts["requests"] == 1

        card = next(
            r for r in api.call("request.list", project_id=pid)["requests"]
            if r["id"] == rid
        )
        assert card["kind"] == "checks"
        assert card["title"] == ""
        assert card["template"] is None
        assert card["outcome"] is None
        assert card["text"] == "echo one\necho two"
        assert card["checks"] == ["echo one", "echo two"]
        assert card["checks_changed"] is False
        assert card["client"] == "chat"

    confirmed = api.call("request.confirm", id=rid, start=False)
    assert confirmed == {"ticket_id": None}
    after_confirm = _project_view(api, pid)
    assert after_confirm["doc"]["checks"] == ["echo one", "echo two"]
    expected_doc = {**before["doc"], "checks": ["echo one", "echo two"]}
    assert after_confirm["doc"] == expected_doc
    assert after_confirm["hash"] != before["hash"]
    assert api.queue.list(project_id=pid) == tickets_before
    assert ExternalStore(api.queue).get(rid)["state"] == "confirmed"
    events = api.queue.read_events(after=cursor, project_id=pid, kinds=["project"])
    assert [(e.data["id"], e.data["action"]) for e in events] == [
        (pid, "request"), (pid, "updated"), (pid, "request_decided"),
    ]

    # A second request can be discarded: the project stays as it was.
    with _external(api, "chat") as ext:
        second = _checks(ext, pid, ["pytest -q"])
        assert second["request_state"] == "pending"
    assert api.call("request.discard", id=second["request_id"]) == {}
    after_discard = _project_view(api, pid)
    assert after_discard["doc"] == expected_doc
    assert after_discard["hash"] == after_confirm["hash"]
    assert ExternalStore(api.queue).get(second["request_id"])["state"] == "discarded"

    # An empty list is accepted and clears the project's checks when confirmed.
    with _external(api, "chat") as ext:
        cleared = _checks(ext, pid, [])
        assert cleared["request_state"] == "pending"
    assert api.call("request.confirm", id=cleared["request_id"], start=False) == {"ticket_id": None}
    assert _project_view(api, pid)["doc"]["checks"] == []


def test_checks_requests_validate_commands_and_limits(api: Api, tmp_path: Path) -> None:
    repo, pid = _project(api, tmp_path, checks=["echo base"])
    before = _project_view(api, pid)
    with _external(api, "chat") as ext:
        def error(params: dict[str, Any]) -> RpcError:
            with pytest.raises(RpcError) as caught:
                ext.call("external.checks", params)
            return caught.value

        cases = [
            ("blank command", {"project_id": pid, "checks": ["   "]}, "checks[0]", "P6"),
            ("nul command", {"project_id": pid, "checks": ["echo hi\0"]}, "checks.0", "invisible"),
            ("nul project rule", {"project_id": pid, "checks": ["echo hi\0"]}, "checks[0]", "P6"),
            ("invisible", {"project_id": pid, "checks": ["echo\u200bhi"]}, "checks.0", "invisible"),
            ("blank run", {"project_id": pid, "checks": ["echo" + " " * 80 + "hi"]}, "checks.0", "blank"),
            ("too many commands", {"project_id": pid, "checks": ["echo ok"] * 31}, "checks", "too_long"),
            ("too long", {"project_id": pid, "checks": ["x" * 10000, "y" * 10001]}, "checks", "too_long"),
            ("not a list", {"project_id": pid, "checks": "echo ok"}, "checks", "list_type"),
            ("not strings", {"project_id": pid, "checks": [1]}, "checks.0", "string_type"),
            ("other setting", {"project_id": pid, "checks": ["echo ok"], "mode": "auto"}, "mode", "extra_forbidden"),
        ]
        for label, params, path, code in cases:
            exc = error(params)
            assert exc.kind == "INVALID_PARAMS", (label, exc.kind, exc.data)
            assert any(i["path"] == path and i["code"] == code for i in _issues(exc)), (
                label, _issues(exc),
            )

        with pytest.raises(RpcError) as caught:
            ext.call("external.checks", {"project_id": "missing", "checks": ["echo ok"]})
        assert caught.value.kind == "NOT_FOUND"

        # Nothing was filed and the project is untouched.
        assert _project_view(api, pid)["doc"] == before["doc"]
        assert api.call("request.list", project_id=pid)["requests"] == []

    # The params expose no other project setting.
    assert set(api_schema.ExternalChecksParams.model_fields) == {"project_id", "checks"}


def test_checks_repeat_digest_follows_the_project_checks(api: Api, tmp_path: Path) -> None:
    repo, pid = _project(api, tmp_path, checks=["echo base"])
    with _external(api, "chat") as ext, _external(api, "other") as other:
        first = _checks(ext, pid, ["echo new"])
        again = _checks(other, pid, ["  echo new  "])
        assert first["request_id"] == again["request_id"]
        assert first["repeated"] is False and again["repeated"] is True
        assert len(api.call("request.list", project_id=pid)["requests"]) == 1

    # Same commands after the project's checks moved file a new request.
    _set_project_checks(api, pid, ["echo other"])
    with _external(api, "chat") as ext:
        moved = _checks(ext, pid, ["echo new"])
        assert moved["request_id"] != first["request_id"]
        assert moved["request_state"] == "pending"
        assert moved["repeated"] is False
        listed = {r["id"]: r for r in api.call("request.list", project_id=pid)["requests"]}
        assert listed[first["request_id"]]["checks_changed"] is True
        assert listed[moved["request_id"]]["checks_changed"] is False


def test_checks_changed_in_the_meantime_conflicts_and_discard_works(
    api: Api, tmp_path: Path,
) -> None:
    repo, pid = _project(api, tmp_path, checks=["echo base"])
    with _external(api, "chat") as ext:
        filed = _checks(ext, pid, ["echo new"])
        rid = filed["request_id"]
        assert next(
            r for r in api.call("request.list", project_id=pid)["requests"]
            if r["id"] == rid
        )["checks_changed"] is False

    _set_project_checks(api, pid, ["echo other"])
    changed = _project_view(api, pid)
    listed = next(
        r for r in api.call("request.list", project_id=pid)["requests"]
        if r["id"] == rid
    )
    assert listed["checks_changed"] is True
    assert listed["checks"] == ["echo new"]

    with pytest.raises(RpcError) as caught:
        api.call("request.confirm", id=rid, start=False)
    assert caught.value.kind == "CONFLICT"
    assert _project_view(api, pid)["doc"] == changed["doc"]
    assert _project_view(api, pid)["hash"] == changed["hash"]
    assert ExternalStore(api.queue).get(rid)["state"] == "pending"

    assert api.call("request.discard", id=rid) == {}
    assert _project_view(api, pid)["doc"] == changed["doc"]
    assert ExternalStore(api.queue).get(rid)["state"] == "discarded"


def test_checks_already_equal_settle_without_writing(api: Api, tmp_path: Path) -> None:
    repo, pid = _project(api, tmp_path, checks=["echo base"])
    with _external(api, "chat") as ext:
        filed = _checks(ext, pid, ["echo new"])
        rid = filed["request_id"]

    # Simulate a request whose commands are already the project's checks.
    applied = _set_project_checks(api, pid, ["echo new"])
    cursor = api.queue.last_seq()
    assert api.call("request.confirm", id=rid, start=False) == {"ticket_id": None}
    after = _project_view(api, pid)
    assert after["doc"]["checks"] == ["echo new"]
    assert after["hash"] == applied["hash"]
    assert ExternalStore(api.queue).get(rid)["state"] == "confirmed"
    events = api.queue.read_events(after=cursor, project_id=pid, kinds=["project"])
    assert [e.data["action"] for e in events] == ["request_decided"]
