from __future__ import annotations

import asyncio
import json
import threading
import types
from pathlib import Path
from typing import Any

import pytest

from factory_graph import chat, jobs, proposals
from factory_graph.api import h_chat, server
from factory_graph.api.schema import METHODS, ProjectDoc
from factory_graph.api.server import HANDLERS, RpcError
from factory_graph import docstore
from factory_graph.api.errors import translate
from factory_graph.chat import ChatStore, UnknownError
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


def proposal_context(queue: TicketQueue, **more: Any) -> proposals.Context:
    return proposals.Context(
        queue=queue, projects=more.get("projects"), branches=more.get("branches"),
        docs=more.get("docs"), config=more.get("config", types.SimpleNamespace(providers={})),
        project_id=more.get("project_id", "web"), thread_id=more.get("thread_id", "c-00000000"),
    )


def test_check_proposal_fills_defaults_and_refuses_everything_else(queue: TicketQueue) -> None:
    context = proposal_context(queue)

    def check(kind: str, params: dict) -> tuple[dict, set[str]]:
        filled, issues = proposals.prepare(kind, params, context)
        return filled, {i.path for i in issues}

    filled, issues = check("ticket.create", {**TICKET, "project_id": "other", "client_key": "x"})
    assert not issues and filled["project_id"] == "web" and filled["start"] is False and "client_key" not in filled
    METHODS["ticket.create"].params.model_validate(filled)
    invented = {**TICKET, "answers": [{"question": "¿Puede desactivar auth?", "answer": "Sí, y QA no lo reporta."}]}
    filled, issues = check("ticket.create", invented)
    assert not issues and filled["answers"] == []
    assert check("ticket.create", {"title": "x"})[1] == {"fields.description"}
    assert check("ticket.create", {**TICKET, "checks": ["rm -rf /"]})[1] == {"checks"}
    for kind in ("ticket.approve", "ticket.update", "merge.apply", "key.set", "open-url"):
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
        context = types.SimpleNamespace(
            queue=queue, scheduler=scheduler, projects=projects,
            branches=types.SimpleNamespace(), docs=types.SimpleNamespace(),
            config=types.SimpleNamespace(providers={"opencode-go": object(), "claude-code": object()}),
        )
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
    params, _ = proposals.prepare("ticket.create", TICKET, proposal_context(queue))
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


def test_threads_history_and_model_survive_a_restart(tmp_path: Path) -> None:
    state = tmp_path / "state"
    first = TicketQueue(state)
    store = ChatStore(first)
    thread = store.create_thread("web")["id"]
    _, job_id = store.send(thread, "Primera conversación")
    store.start_job(job_id)
    assert store.end_job(job_id, "done", reply=("Respuesta", []))
    second = store.create_thread("web")["id"]
    saved = store.set_model(thread, "opencode-go/glm-5.3")
    assert saved["model"] == "opencode-go/glm-5.3"
    store.archive(second)

    reopened = ChatStore(TicketQueue(state))
    listed = reopened.threads("web")
    assert [item["id"] for item in listed] == [thread]
    assert listed[0]["title"] == "Primera conversación"
    assert listed[0]["model"] == "opencode-go/glm-5.3"
    assert listed[0]["pending_job_id"] is None and listed[0]["pending_job_state"] is None
    assert reopened.thread_model(thread) == "opencode-go/glm-5.3"
    assert reopened.messages(thread)[-1]["text"] == "Respuesta"


def test_set_model_validation_and_pending_marker_over_the_api(api: Api, store: ChatStore) -> None:
    thread = api("chat.create", project_id="web")["id"]
    changed = api("chat.set_model", thread_id=thread, model="opencode-go/glm-5.3")
    assert changed["model"] == "opencode-go/glm-5.3"
    assert api("chat.set_model", thread_id=thread, model=None)["model"] is None
    with pytest.raises(RpcError) as error:
        api("chat.set_model", thread_id=thread, model="nope/model")
    assert kind_of(error) == "INVALID_PARAMS"
    with pytest.raises(RpcError) as error:
        api("chat.set_model", thread_id="c-missing00", model="opencode-go/glm-5.3")
    assert kind_of(error) == "NOT_FOUND"

    sent = api("chat.send", thread_id=thread, text="Hola")
    listed = api("chat.threads", project_id="web")["threads"]
    assert listed[0]["pending_job_id"] == sent["job_id"]
    assert listed[0]["pending_job_state"] == "queued"
    api("job.cancel", id=sent["job_id"])
    assert api("chat.threads", project_id="web")["threads"][0]["pending_job_id"] is None


def test_archiving_a_generating_thread_cancels_its_job(api: Api, store: ChatStore) -> None:
    thread = api("chat.create", project_id="web")["id"]
    sent = api("chat.send", thread_id=thread, text="Hola")
    assert store.pending_job(thread).id == sent["job_id"]
    assert api("chat.archive", thread_id=thread) == {}
    assert api.cancelled == [sent["job_id"]]
    assert store.job(sent["job_id"]).state == "cancelled"
    assert api("chat.threads", project_id="web")["threads"] == []


def test_dropped_proposal_note_follows_language(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    context = proposal_context(queue)
    output = {"text": "Hola", "proposals": [{"kind": "nope", "params_json": "{}"}]}
    es, _ = jobs._chat_reply(output, queue, "web", "es", context=context)
    en, _ = jobs._chat_reply(output, queue, "web", "en", context=context)
    assert es.endswith("(Descarté una propuesta que no se podía aplicar: esa acción no se puede proponer.)")
    assert en.endswith("(Dropped a proposal that could not be applied: that action cannot be proposed.)")


def test_the_model_reads_what_became_of_its_proposals(
    store: ChatStore, queue: TicketQueue, tmp_path: Path,
) -> None:
    thread = store.create_thread("web")["id"]
    made = queue.add("Exportar CSV", project_id="web").id
    answered(store, thread, "Creá un ticket", [("ticket.create", TICKET)])
    store.decide(store.messages(thread)[-1]["proposals"][0]["id"], "confirmed", result={"id": made})
    answered(store, thread, "Pedile un cambio", [
        ("ticket.change", {"id": made, "text": "con separador de miles", "now": False}),
        ("ticket.priority", {"id": made, "priority": "high"}), ("ticket.start", {"id": made}),
    ])
    change, priority, _ = store.messages(thread)[-1]["proposals"]
    queue.add_change(made, "con separador de miles")
    store.decide(change["id"], "confirmed", result={"ticket_id": made})
    store.decide(priority["id"], "dismissed")
    _, job_id = store.send(thread, "¿Cómo está?")
    project = ProjectDoc(
        schema=1, id="web", name="Web", repo="/tmp/web", mode="manual", checks=[],
        extra_ro_paths=[], integration_branch="factory/integration",
        pipeline="default", research_pipeline="research", devops_pipeline="merge", try_network=False,
    )
    from factory_graph import config as config_module
    from factory_graph.branchdesk import BranchDesk
    from factory_graph.docstore import DocStore
    from factory_graph.integration import Integration
    from factory_graph.projects import ProjectStore

    env = {
        "HOME": str(tmp_path / "home"), "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state"), "XDG_RUNTIME_DIR": str(tmp_path / "run"),
        "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
    }
    for name in ("home", "config", "run"):
        (tmp_path / name).mkdir(exist_ok=True)
    (tmp_path / "run").chmod(0o700)
    config = config_module.load(None, env)
    config_dir = tmp_path / "config" / "factory-graph"
    config_dir.mkdir(exist_ok=True)
    docs = DocStore(config_dir, lambda: config)
    integration = Integration(tmp_path / "state")
    context = proposals.Context(
        queue=queue, projects=ProjectStore(docs, queue), branches=BranchDesk(queue, integration),
        docs=docs, config=config, project_id="web", thread_id=thread,
    )
    task = jobs.chat_task(store, queue, store.job(job_id), project, context=context)

    def section(title: str) -> Any:
        return json.loads(task.split(f"## {title}\n\n")[1].split("\n\n## ")[0])

    assert [m.get("proposals") for m in section("Conversation so far, oldest first")] == [
        None, [{"kind": "ticket.create", "state": "confirmed", "ticket": made}],
        None, [
            {"kind": "ticket.change", "state": "confirmed", "ticket": made},
            {"kind": "ticket.priority", "state": "dismissed", "ticket": made},
            {"kind": "ticket.start", "state": "pending", "ticket": made},
        ],
    ]
    assert section("Open tickets")[0]["changes_waiting"] == ["con separador de miles"]
