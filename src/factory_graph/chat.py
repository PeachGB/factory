"""Threads, messages, proposals and the jobs behind them, in queue.db.

A proposal is only text from a model until the user confirms it: nothing here runs one.
"""
from __future__ import annotations

import json
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from . import templates
from .api.schema import METHODS, Issue
from .db import now
from .queue import StateError, TicketQueue

MAX_CONTEXT_MESSAGES = 30
MAX_CONTEXT_CHARS = 60_000
TITLE_CHARS = 60

# Proposals whose action is running right now; they cannot be dismissed meanwhile.
CONFIRMING: set[int] = set()


class UnknownError(LookupError):
    def __init__(self, what: str, key: Any) -> None:
        super().__init__(f"{what} not found: {key}")
        self.what = what
        self.key = str(key)


@dataclass(frozen=True)
class JobRecord:
    id: str
    kind: str
    project_id: str
    state: str
    input: dict[str, Any]
    result: dict[str, Any] | None
    error: str | None


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _job(row: Any) -> JobRecord:
    return JobRecord(
        id=row["id"], kind=row["kind"], project_id=row["project_id"], state=row["state"],
        input=json.loads(row["input_json"]),
        result=None if row["result_json"] is None else json.loads(row["result_json"]),
        error=row["error"],
    )


def _proposal(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"], "kind": row["kind"], "params": json.loads(row["params_json"]),
        "state": row["state"],
        "result": None if row["result_json"] is None else json.loads(row["result_json"]),
    }


class ChatStore:
    def __init__(self, queue: TicketQueue) -> None:
        self.queue = queue

    # --- threads ---------------------------------------------------------------

    def _thread_view(self, conn: Any, row: Any) -> dict[str, Any]:
        pending = conn.execute(
            "SELECT id, state FROM jobs WHERE kind = 'chat' AND state IN ('queued', 'running') "
            "AND json_extract(input_json, '$.thread_id') = ? ORDER BY created_at DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        item = dict(row)
        item.setdefault("model", None)
        item["pending_job_id"] = None if pending is None else pending["id"]
        item["pending_job_state"] = None if pending is None else pending["state"]
        return item

    def threads(self, project_id: str) -> list[dict[str, Any]]:
        with self.queue.transaction(immediate=False) as conn:
            rows = conn.execute(
                "SELECT t.id, t.title, t.created_at, t.model, "
                "COALESCE(MAX(m.created_at), t.created_at) AS last_at "
                "FROM threads t LEFT JOIN messages m ON m.thread_id = t.id "
                "WHERE t.project_id = ? AND t.archived = 0 GROUP BY t.id ORDER BY last_at DESC, t.id",
                (project_id,),
            ).fetchall()
            return [self._thread_view(conn, row) for row in rows]

    def create_thread(self, project_id: str) -> dict[str, Any]:
        thread_id, stamp = f"c-{secrets.token_hex(4)}", now()
        with self.queue.transaction() as conn:
            conn.execute(
                "INSERT INTO threads(id, project_id, created_at) VALUES (?, ?, ?)", (thread_id, project_id, stamp),
            )
            self._event(conn, project_id, thread_id)
            row = conn.execute(
                "SELECT t.id, t.title, t.created_at, t.model, "
                "COALESCE(MAX(m.created_at), t.created_at) AS last_at "
                "FROM threads t LEFT JOIN messages m ON m.thread_id = t.id WHERE t.id = ? GROUP BY t.id",
                (thread_id,),
            ).fetchone()
            return self._thread_view(conn, row)

    def set_model(self, thread_id: str, model: str | None) -> dict[str, Any]:
        with self.queue.transaction() as conn:
            thread = self._thread(conn, thread_id)
            conn.execute("UPDATE threads SET model = ? WHERE id = ?", (model, thread_id))
            self._event(conn, thread["project_id"], thread_id)
            row = conn.execute(
                "SELECT t.id, t.title, t.created_at, t.model, "
                "COALESCE(MAX(m.created_at), t.created_at) AS last_at "
                "FROM threads t LEFT JOIN messages m ON m.thread_id = t.id WHERE t.id = ? GROUP BY t.id",
                (thread_id,),
            ).fetchone()
            return self._thread_view(conn, row)

    def thread_model(self, thread_id: str) -> str | None:
        with self.queue.transaction(immediate=False) as conn:
            row = self._thread(conn, thread_id)
        return row["model"]

    def archive(self, thread_id: str) -> None:
        with self.queue.transaction() as conn:
            project_id = self._thread(conn, thread_id)["project_id"]
            conn.execute("UPDATE threads SET archived = 1 WHERE id = ?", (thread_id,))
            self._event(conn, project_id, thread_id)

    def pending_job(self, thread_id: str) -> JobRecord | None:
        """The queued or running job of a thread, if any."""
        with self.queue.transaction(immediate=False) as conn:
            self._thread(conn, thread_id)
            row = self._pending(conn, thread_id)
        return None if row is None else _job(row)

    def project_of(self, thread_id: str) -> str:
        with self.queue.transaction(immediate=False) as conn:
            return self._thread(conn, thread_id)["project_id"]

    @staticmethod
    def _thread(conn: Any, thread_id: str) -> Any:
        row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
        if row is None:
            raise UnknownError("thread", thread_id)
        return row

    def _event(self, conn: Any, project_id: str, thread_id: str, message_id: int | None = None) -> None:
        data = {"thread_id": thread_id, **({} if message_id is None else {"message_id": message_id})}
        self.queue.append_event(conn, None, "chat", data, project_id=project_id)

    # --- messages --------------------------------------------------------------

    def messages(self, thread_id: str, *, before: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """The newest `limit` messages older than `before`, oldest first."""
        with self.queue.transaction(immediate=False) as conn:
            self._thread(conn, thread_id)
            rows = conn.execute(
                "SELECT id, author, text, created_at FROM messages WHERE thread_id = ? AND (? IS NULL OR id < ?) "
                "ORDER BY id DESC LIMIT ?", (thread_id, before, before, limit),
            ).fetchall()
            messages = [{**dict(row), "proposals": []} for row in reversed(rows)]
            if messages:
                by_id = {m["id"]: m for m in messages}
                for row in conn.execute(
                    "SELECT * FROM proposals WHERE message_id BETWEEN ? AND ? ORDER BY id",
                    (messages[0]["id"], messages[-1]["id"]),
                ):
                    if row["message_id"] in by_id:
                        by_id[row["message_id"]]["proposals"].append(_proposal(row))
        return messages

    def send(self, thread_id: str, text: str) -> tuple[int, str]:
        """Store the user's message and the job that answers it. One answer at a time per thread."""
        with self.queue.transaction() as conn:
            thread = self._thread(conn, thread_id)
            if self._pending(conn, thread_id) is not None:
                raise StateError("the factory is still answering in this thread")
            cursor = conn.execute(
                "INSERT INTO messages(thread_id, author, text, created_at) VALUES (?, 'user', ?, ?)",
                (thread_id, text, now()),
            )
            message_id = int(cursor.lastrowid)
            if not thread["title"]:
                title = " ".join(text.split())
                title = title if len(title) <= TITLE_CHARS else title[:TITLE_CHARS - 1].rstrip() + "…"
                conn.execute("UPDATE threads SET title = ? WHERE id = ?", (title, thread_id))
            job_id = self._insert_job(
                conn, "chat", thread["project_id"], {"thread_id": thread_id, "message_id": message_id},
            )
            self._event(conn, thread["project_id"], thread_id, message_id)
        return message_id, job_id

    def history(self, thread_id: str, up_to: int) -> list[dict[str, Any]]:
        """What the model reads: the last messages that fit, oldest first, `up_to` always among them."""
        kept: list[dict[str, Any]] = []
        room = MAX_CONTEXT_CHARS
        for message in reversed(self.messages(thread_id, before=up_to + 1, limit=MAX_CONTEXT_MESSAGES)):
            room -= len(message["text"])
            if kept and room < 0:
                break
            kept.append(message)
        return kept[::-1]

    # --- jobs ------------------------------------------------------------------

    def _insert_job(self, conn: Any, kind: str, project_id: str, data: Mapping[str, Any]) -> str:
        job_id = f"j-{secrets.token_hex(4)}"
        conn.execute(
            "INSERT INTO jobs(id, kind, project_id, input_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (job_id, kind, project_id, _dumps(data), now()),
        )
        self._job_event(conn, project_id, job_id, kind, "queued")
        return job_id

    def _job_event(self, conn: Any, project_id: str, job_id: str, kind: str, state: str) -> None:
        self.queue.append_event(
            conn, None, "job", {"id": job_id, "kind": kind, "state": state}, project_id=project_id,
        )

    def _pending(self, conn: Any, thread_id: str) -> Any:
        return conn.execute(
            "SELECT * FROM jobs WHERE kind = 'chat' AND state IN ('queued', 'running') "
            "AND json_extract(input_json, '$.thread_id') = ? ORDER BY created_at DESC LIMIT 1", (thread_id,),
        ).fetchone()

    def last_job(self, thread_id: str) -> JobRecord | None:
        """The job answering now, or the last one if it failed after the last message."""
        with self.queue.transaction(immediate=False) as conn:
            row = self._pending(conn, thread_id) or conn.execute(
                "SELECT * FROM jobs WHERE kind = 'chat' AND json_extract(input_json, '$.thread_id') = ? "
                "ORDER BY rowid DESC LIMIT 1", (thread_id,),
            ).fetchone()
        job = None if row is None else _job(row)
        return None if job is None or job.state in ("done", "cancelled") else job

    def create_preflight(self, project_id: str, data: Mapping[str, Any]) -> str:
        with self.queue.transaction() as conn:
            return self._insert_job(conn, "preflight", project_id, data)

    def job(self, job_id: str) -> JobRecord:
        with self.queue.transaction(immediate=False) as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise UnknownError("job", job_id)
        return _job(row)

    def start_job(self, job_id: str) -> JobRecord | None:
        """Take a queued job; None if another process has it or the user cancelled it."""
        with self.queue.transaction() as conn:
            changed = conn.execute(
                "UPDATE jobs SET state = 'running' WHERE id = ? AND state = 'queued'", (job_id,),
            ).rowcount
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not changed:
                return None
            self._job_event(conn, row["project_id"], job_id, row["kind"], "running")
        return _job(row)

    def end_job(
        self, job_id: str, state: str, *, result: Any = None, error: str | None = None, usage: Any = None,
        reply: tuple[str, Sequence[tuple[str, Mapping[str, Any]]]] | None = None,
    ) -> bool:
        """Close a job, with the factory's message if it is a chat. False when it was over already:
        an answer that arrives after a cancel is dropped."""
        with self.queue.transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise UnknownError("job", job_id)
            if row["state"] not in ("queued", "running"):
                return False
            conn.execute(
                "UPDATE jobs SET state = ?, result_json = ?, error = ?, usage_json = ?, ended_at = ? WHERE id = ?",
                (
                    state, None if result is None else _dumps(result), error,
                    None if usage is None else _dumps(usage), now(), job_id,
                ),
            )
            if reply is not None:
                text, proposals = reply
                thread_id = json.loads(row["input_json"])["thread_id"]
                message_id = conn.execute(
                    "INSERT INTO messages(thread_id, author, text, job_id, created_at) "
                    "VALUES (?, 'factory', ?, ?, ?)", (thread_id, text, job_id, now()),
                ).lastrowid
                for kind, params in proposals:
                    conn.execute(
                        "INSERT INTO proposals(message_id, kind, params_json) VALUES (?, ?, ?)",
                        (message_id, kind, _dumps(params)),
                    )
                self._event(conn, row["project_id"], thread_id, message_id)
            self._job_event(conn, row["project_id"], job_id, row["kind"], state)
        return True

    # --- proposals -------------------------------------------------------------

    def proposal(self, proposal_id: int) -> tuple[dict[str, Any], str, str]:
        """The proposal with the thread and project it was made in."""
        with self.queue.transaction(immediate=False) as conn:
            row = conn.execute(
                "SELECT p.*, t.id AS thread_id, t.project_id AS project_id FROM proposals p "
                "JOIN messages m ON m.id = p.message_id JOIN threads t ON t.id = m.thread_id WHERE p.id = ?",
                (proposal_id,),
            ).fetchone()
        if row is None:
            raise UnknownError("proposal", proposal_id)
        return _proposal(row), row["thread_id"], row["project_id"]

    def decide(
        self, proposal_id: int, state: str, *, params: Mapping[str, Any] | None = None, result: Any = None,
    ) -> dict[str, Any]:
        _, thread_id, project_id = self.proposal(proposal_id)
        if state == "dismissed" and proposal_id in CONFIRMING:
            raise StateError("this proposal is being confirmed")
        with self.queue.transaction() as conn:
            changed = conn.execute(
                "UPDATE proposals SET state = ?, params_json = COALESCE(?, params_json), result_json = ? "
                "WHERE id = ? AND state = 'pending'",
                (
                    state, None if params is None else _dumps(params),
                    None if result is None else _dumps(result), proposal_id,
                ),
            ).rowcount
            if not changed:
                raise StateError("this proposal was already decided")
            self._event(conn, project_id, thread_id)
        return self.proposal(proposal_id)[0]




# --- what a model may propose --------------------------------------------------

PROPOSABLE = ("ticket.create", "ticket.change", "ticket.start", "ticket.cancel", "ticket.retry", "ticket.priority")


def check_proposal(
    kind: str, params: Mapping[str, Any], *, project_id: str, queue: TicketQueue,
) -> tuple[dict[str, Any], list[Issue]]:
    """The full params of the API method, and what is wrong with them. Runs when the reply arrives and
    again on confirm, because the ticket may have moved and the user may have edited them."""
    if kind not in PROPOSABLE:
        return {}, [Issue(path="kind", code="not_proposable", message="Eso no se puede proponer.", severity="error")]
    if kind == "ticket.create":
        filled = {
            "template": "feature", "fields": {}, "priority": "normal", "assumptions": [], "answers": [],
            "start": False, **params, "project_id": project_id,
        }
        filled["answers"] = []        # the model never speaks as the user
        filled.pop("client_key", None)
    elif kind == "ticket.change":
        filled = {"now": False, **params}
    else:
        filled = dict(params)
    try:
        model = METHODS[kind].params.model_validate(filled)
    except ValidationError as exc:
        return filled, [
            Issue(path=".".join(map(str, e["loc"])) or "$", code=e["type"], message=e["msg"], severity="error")
            for e in exc.errors()
        ]
    filled = model.model_dump(mode="json", exclude_none=True)
    if kind == "ticket.create":
        return filled, templates.validate(
            filled["template"], filled["title"], filled["fields"],
            assumptions=filled["assumptions"], answers=filled["answers"],
        )
    ticket = queue.get(filled["id"])
    if ticket is None or ticket.project_id != project_id:
        return filled, [Issue(path="id", code="not_found", message="Ese ticket no es de este proyecto.", severity="error")]
    if kind == "ticket.change" and not filled["text"].strip():
        return filled, [Issue(path="text", code="required", message="Falta decir qué cambia.", severity="error")]
    return filled, []
