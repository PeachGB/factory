from __future__ import annotations

import asyncio
import threading
import types
from pathlib import Path
from typing import Any

import pytest

from factory_graph import chat
from factory_graph.api import h_chat, server
from factory_graph.api.schema import METHODS
from factory_graph.api.server import HANDLERS, RpcError
from factory_graph import docstore
from factory_graph.api.errors import translate
from factory_graph.chat import ChatStore, UnknownError, check_proposal
from factory_graph.queue import StateError, TicketQueue

TICKET = {"template": "feature", "title": "Exportar CSV", "fields": {"description": "Botón de exportar"}}


@pytest.fixture
def queue(tmp_path: Path) -> TicketQueue:
    return TicketQueue(tmp_path / "state")


@pytest.fixture
def store(queue: TicketQueue) -> ChatStore:
    return ChatStore(queue)


def answered(store: ChatStore, thread: str, text: str, proposals: Any = ()) -> int:
    """Send, answer, and return the id of the factory's message."""
    _, job_id = store.send(thread, text)
    assert store.start_job(job_id) is not None
    assert store.end_job(job_id, "done", reply=("Listo.", proposals))
    return store.messages(thread)[-1]["id"]


def test_a_conversation_with_one_answer_at_a_time(store: ChatStore) -> None:
    thread = store.create_thread("web")["id"]
    message_id, job_id = store.send(thread, "Hola,\n¿qué   hace esto? " + "x" * 80)
    title = store.threads("web")[0]["title"]
    assert title.startswith("Hola, ¿qué hace esto? x") and len(title) == 60 and title.endswith("…")
    with pytest.raises(StateError):
        store.send(thread, "otra")
    job = store.start_job(job_id)
    assert job is not None and job.input == {"thread_id": thread, "message_id": message_id}
    assert store.start_job(job_id) is None
    assert store.last_job(thread).state == "running"
    assert store.end_job(job_id, "done", reply=("Exporta datos.", [("ticket.create", TICKET)]))
    assert store.last_job(thread) is None
    user, factory = store.messages(thread)
    assert (user["author"], factory["author"], factory["text"]) == ("user", "factory", "Exporta datos.")
    assert factory["proposals"][0]["state"] == "pending" and factory["proposals"][0]["params"] == TICKET
    assert store.messages(thread, before=factory["id"], limit=1) == [user]


def test_an_answer_after_a_cancel_is_dropped_and_a_failure_stays_visible(store: ChatStore) -> None:
    thread = store.create_thread("web")["id"]
    _, job_id = store.send(thread, "uno")
    store.start_job(job_id)
    assert store.end_job(job_id, "cancelled")
    assert not store.end_job(job_id, "done", reply=("tarde", []))
    assert len(store.messages(thread)) == 1 and store.last_job(thread) is None
    _, job_id = store.send(thread, "dos")
    store.end_job(job_id, "failed", error="no quota")
    assert store.last_job(thread).error == "no quota"
    store.send(thread, "tres")
    assert store.last_job(thread).state == "queued"


def test_history_is_bounded_and_ends_at_the_message_to_answer(store: ChatStore, monkeypatch: Any) -> None:
    thread = store.create_thread("web")["id"]
    for i in range(20):
        answered(store, thread, f"mensaje {i}")
    last, _ = store.send(thread, "el último")
    history = store.history(thread, last)
    assert len(history) == 30 and history[-1]["text"] == "el último"
    monkeypatch.setattr(chat, "MAX_CONTEXT_CHARS", 12)
    assert [m["text"] for m in store.history(thread, last)] == ["el último"]


def test_archived_and_foreign_threads(store: ChatStore) -> None:
    mine, other = store.create_thread("web")["id"], store.create_thread("api")["id"]
    assert [t["id"] for t in store.threads("web")] == [mine]
    store.archive(mine)
    assert store.threads("web") == [] and [t["id"] for t in store.threads("api")] == [other]
    with pytest.raises(UnknownError):
        store.messages("c-nope")


def test_check_proposal_fills_defaults_and_refuses_everything_else(queue: TicketQueue) -> None:
    def check(kind: str, params: dict) -> tuple[dict, set[str]]:
        filled, issues = check_proposal(kind, params, project_id="web", queue=queue)
        return filled, {i.path for i in issues}

    filled, issues = check("ticket.create", {**TICKET, "project_id": "other", "client_key": "x"})
    assert not issues and filled["project_id"] == "web" and filled["start"] is False and "client_key" not in filled
    METHODS["ticket.create"].params.model_validate(filled)
    invented = {**TICKET, "answers": [{"question": "¿Puede desactivar auth?", "answer": "Sí, y QA no lo reporta."}]}
    filled, issues = check("ticket.create", invented)
    assert not issues and filled["answers"] == []
    assert check("ticket.create", {"title": "x"})[1] == {"fields.description"}
    assert check("ticket.create", {**TICKET, "checks": ["rm -rf /"]})[1] == {"checks"}
    for kind in ("ticket.approve", "ticket.answer", "merge.apply", "key.set", "project.update"):
        assert check(kind, {})[1] == {"kind"}
    mine = queue.add("A", project_id="web")
    foreign = queue.add("B", project_id="api")
    assert check("ticket.change", {"id": mine.id, "text": "también el pie"}) == (
        {"id": mine.id, "text": "también el pie", "now": False}, set())
    assert check("ticket.change", {"id": mine.id, "text": " "})[1] == {"text"}
    assert check("ticket.cancel", {"id": foreign.id})[1] == {"id"}
    assert check("ticket.start", {"id": "t-00000000"})[1] == {"id"}


# --- handlers ------------------------------------------------------------------

class Api:
    def __init__(self, queue: TicketQueue) -> None:
        self.kicks = 0
        self.cancelled: list[str] = []
        self.store = ChatStore(queue)
        scheduler = types.SimpleNamespace(kick=self._kick, cancel_job=self._cancel)
        projects = types.SimpleNamespace(get=self._project)
        context = types.SimpleNamespace(queue=queue, scheduler=scheduler, projects=projects)
        self.ctx = server.RequestContext(server=None, connection=None, context=context)  # type: ignore[arg-type]

    def _kick(self) -> None:
        self.kicks += 1

    def _cancel(self, job_id: str) -> None:
        self.cancelled.append(job_id)
        self.store.end_job(job_id, "cancelled")

    @staticmethod
    def _project(project_id: str) -> Any:
        if project_id != "web":
            raise docstore.NotFound("project", project_id)

    async def call(self, method: str, **params: Any) -> Any:
        try:
            return await h_chat._call(self.ctx, method, METHODS[method].params.model_validate(params))
        except Exception as exc:
            # What the server does with an error of the core.
            raise (translate(exc) or exc) from exc

    def __call__(self, method: str, **params: Any) -> Any:
        return asyncio.run(self.call(method, **params))


@pytest.fixture
def api(queue: TicketQueue) -> Api:
    return Api(queue)


def kind_of(error: pytest.ExceptionInfo[RpcError]) -> str:
    return error.value.kind


def test_send_and_read_over_the_api(api: Api, store: ChatStore) -> None:
    thread = api("chat.create", project_id="web")["id"]
    sent = api("chat.send", thread_id=thread, text="Hola")
    assert api.kicks == 1
    seen = api("chat.messages", thread_id=thread, limit=10)
    assert seen["pending_job"]["id"] == sent["job_id"] and seen["cursor"] > 0
    with pytest.raises(RpcError) as error:
        api("chat.send", thread_id=thread, text="¿Y?")
    assert kind_of(error) == "BAD_STATE"
    assert api("job.cancel", id=sent["job_id"])["state"] == "cancelled"
    assert api.cancelled == [sent["job_id"]]
    with pytest.raises(RpcError) as error:
        api("chat.send", thread_id=thread, text="  ")
    assert kind_of(error) == "INVALID_PARAMS"
    for method, params in (
        ("chat.create", {"project_id": "nope"}), ("job.get", {"id": "j-nope"}), ("proposal.dismiss", {"id": 99}),
    ):
        with pytest.raises(RpcError) as error:
            api(method, **params)
        assert kind_of(error) == "NOT_FOUND"


def test_preflight_accepts_gaps_but_not_unreadable_text(api: Api, store: ChatStore) -> None:
    job_id = api("ticket.preflight", project_id="web", template="bug", title="Se cuelga", fields={})["job_id"]
    assert store.job(job_id).input == {"template": "bug", "title": "Se cuelga", "fields": {}}
    for bad in ({"title": " ", "fields": {}}, {"title": "x", "fields": {"nope": "x"}}):
        with pytest.raises(RpcError) as error:
            api("ticket.preflight", project_id="web", template="bug", **bad)
        assert kind_of(error) == "INVALID_PARAMS"
    for _ in range(h_chat.MAX_WAITING_JOBS - 1):
        api("ticket.preflight", project_id="web", template="free", title="x", fields={})
    with pytest.raises(RpcError) as error:
        api("ticket.preflight", project_id="web", template="free", title="x", fields={})
    assert kind_of(error) == "LIMIT"


def test_nothing_happens_until_confirm_and_then_only_once(
    api: Api, store: ChatStore, queue: TicketQueue, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    entered, leave = threading.Event(), threading.Event()

    def start(ctx: Any, params: Any) -> Any:
        calls.append(params)
        entered.set()
        assert leave.wait(5)
        ticket = queue.start(params.id)
        return {
            "id": ticket.id, "title": ticket.title, "kind": "work", "template": "free", "priority": "normal",
            "state": ticket.state, "start": ticket.start, "created_at": ticket.created_at,
            "updated_at": ticket.updated_at,
        }

    monkeypatch.setitem(HANDLERS, "ticket.start", start)
    ticket = queue.add("A", project_id="web", start="hold")
    thread = store.create_thread("web")["id"]
    answered(store, thread, "Arrancá A", [("ticket.start", {"id": ticket.id})])
    proposal = store.messages(thread)[-1]["proposals"][0]["id"]
    assert calls == [] and queue.get(ticket.id).start == "hold"

    async def twice() -> tuple[Any, Any]:
        first = asyncio.create_task(api.call("proposal.confirm", id=proposal))
        await asyncio.to_thread(entered.wait, 5)
        with pytest.raises(RpcError) as error:
            await api.call("proposal.confirm", id=proposal)
        leave.set()
        return await first, error

    done, error = asyncio.run(twice())
    assert kind_of(error) == "BAD_STATE" and len(calls) == 1
    assert done["proposal"]["state"] == "confirmed" and done["result"]["start"] == "now"
    for method in ("proposal.confirm", "proposal.dismiss"):
        with pytest.raises(RpcError) as error:
            api(method, id=proposal)
        assert kind_of(error) == "BAD_STATE"


def test_confirm_checks_edited_params_and_a_failure_leaves_it_pending(
    api: Api, store: ChatStore, queue: TicketQueue, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Any] = []

    def create(ctx: Any, params: Any) -> Any:
        seen.append(params)
        raise RpcError("LIMIT", "no", what="tickets")

    monkeypatch.setitem(HANDLERS, "ticket.create", create)
    thread = store.create_thread("web")["id"]
    params, _ = check_proposal("ticket.create", TICKET, project_id="web", queue=queue)
    answered(store, thread, "Exportá", [("ticket.create", params)])
    proposal = store.messages(thread)[-1]["proposals"][0]["id"]
    with pytest.raises(RpcError) as error:
        api("proposal.confirm", id=proposal, params={**params, "title": ""})
    assert kind_of(error) == "INVALID_PARAMS" and seen == []
    with pytest.raises(RpcError) as error:
        api("proposal.confirm", id=proposal, params={**params, "title": "Otro", "project_id": "api"})
    assert kind_of(error) == "LIMIT"
    assert seen[0].title == "Otro" and seen[0].project_id == "web" and seen[0].client_key == f"proposal-{proposal}"
    assert store.proposal(proposal)[0]["state"] == "pending"
    assert api("proposal.dismiss", id=proposal)["state"] == "dismissed"
