"""Stopped tickets against the project as it is now.

A stop stores what an agent proposed for the settings of that moment. Those settings belong to the project: another
ticket's fix, or the user, may change them while the ticket waits. So a card is always compared with the project
before it is shown or applied, and a stop that the project already answered goes on by itself.
"""
from __future__ import annotations

import json
import logging
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from . import rescue
from .docstore import Conflict, Invalid, NotFound
from .queue import ConflictError, StateError, Ticket

logger = logging.getLogger(__name__)

ABOUT_CHECKS = ("checks_blocked", "check_unavailable")
_NEEDS_THE_USER = frozenset({"prepare", "path"})      # they allow something: never applied without a press
_TRIES = 3


@dataclass(frozen=True)
class Card:
    changes: list[dict[str, Any]]       # what is still to be done, which is what a press applies
    skip: list[str]                     # what the project already has, or has in another way
    outdated: bool                      # the project is not the one the ticket stopped with
    checks: list[str]
    limit: int


def read(ticket: Ticket, doc: Any, sandbox: Any, state_dir: Any) -> Card | None:
    question = ticket.question if isinstance(ticket.question, Mapping) else {}
    if ticket.state != "needs_you" or question.get("kind") not in rescue.ON_REQUEST:
        return None
    context = question.get("context") or {}
    # A press may have replaced the checks of a ticket with its own: they are the ones it stopped with.
    checks = [str(c) for c in ((context.get("commands") or ticket.checks) if ticket.checks else doc.checks)]
    limit = int(doc.check_timeout_s or sandbox.command_timeout_s)
    folders = [str(f) for f in (*sandbox.extra_ro_paths, *doc.extra_ro_paths)]
    changes: list[dict[str, Any]] = []
    skip: list[str] = []
    for change in context.get("changes") or []:
        kind = change["kind"]
        over = (
            (kind == "checks" and not ticket.checks and checks != list(change["from"]))
            or (kind == "timeout" and limit != change["from"])
            or (kind == "path" and change["to"] in doc.extra_ro_paths)
            or (kind == "prepare" and rescue.settled(state_dir, doc.id, str(change["key"]), folders))
        )
        if over:
            skip.append(kind)
        else:
            changes.append({**change, "folders": folders} if kind == "prepare" else dict(change))
    changes = rescue.seen_together(changes)
    # The packages of a download could read other folders than the card said.
    outdated = bool(skip) or any(
        set(new["folders"]) != set(old["folders"])
        for new in changes for old in context["changes"] if new["kind"] == old["kind"] == "prepare"
    )
    if question.get("kind") in ABOUT_CHECKS:
        before = context.get("settings")
        outdated = (
            outdated or (not ticket.checks and checks != list(context.get("commands") or []))
            or (isinstance(before, Mapping) and dict(before) != rescue.project_settings(doc))
        )
    return Card(changes, skip, outdated, checks, limit)


class Stops:
    def __init__(self, core: Any) -> None:
        self._core = core
        # A press changes the project and answers its ticket: nobody may answer in between.
        self.lock = threading.Lock()
        self._sent: dict[str, str] = {}         # never twice for the same reason, whatever the ticket answers

    def card(self, ticket: Ticket) -> Card | None:
        """None when there is nothing to compare: another state, another question, or no project any more."""
        core = self._core
        if ticket.project_id is None or ticket.state != "needs_you":
            return None
        try:
            doc = core.projects.get(str(ticket.project_id)).doc
        except (NotFound, Invalid):
            return None
        return read(ticket, doc, core.config.sandbox, core.state_dir)

    def shown(self, ticket: Ticket, view: dict[str, Any]) -> dict[str, Any]:
        """The ticket as the window gets it: with the changes that a press would apply now."""
        card = self.card(ticket)
        if card is None or not card.outdated:
            return view
        question = view["question"]
        now = {"checks": card.checks, "limit": card.limit}
        return {**view, "question": {
            **question, "context": {**question["context"], "changes": card.changes, "outdated": True, "now": now},
        }}

    def fix(self, ticket: Ticket, interrupt_id: str) -> Ticket | None:
        """The user's press. None when there is nothing to apply and nothing changed."""
        core = self._core
        with self.lock:
            # It may have gone on, or stopped again, while the lock was taken.
            ticket = core.queue.get(ticket.id) or ticket
            if ticket.state != "needs_you" or (ticket.question or {}).get("interrupt_id") != interrupt_id:
                raise ConflictError("the ticket is waiting for something else now")
            for attempt in range(_TRIES):
                card = self.card(ticket)
                if card is None or not (card.changes or card.outdated):
                    return None
                stored = core.projects.get(str(ticket.project_id))
                changes = {c["kind"]: c for c in card.changes}
                update: dict[str, Any] = {}
                if "timeout" in changes:
                    update["check_timeout_s"] = int(changes["timeout"]["to"])
                if "checks" in changes and not ticket.checks:
                    update["checks"] = [str(c) for c in changes["checks"]["to"]]
                if "path" in changes:
                    update["extra_ro_paths"] = [*stored.doc.extra_ro_paths, str(changes["path"]["to"])]
                try:
                    if update:
                        core.projects.update(stored.doc.model_copy(update=update), stored.hash)
                except Conflict:
                    if attempt + 1 == _TRIES:
                        raise
                    continue
                break
            if "prepare" in changes:
                offer = changes["prepare"]
                rescue.allow(core.state_dir, str(ticket.project_id), str(offer["key"]), offer["folders"])
            if update:
                with core.queue.transaction() as conn:
                    core.queue.append_event(
                        conn, None, "project", {"id": stored.doc.id, "action": "updated"}, project_id=stored.doc.id,
                    )
            self._sent.clear()          # a press can solve what sent the others back to where they are
            return core.queue.answer(
                ticket.id, "", interrupt_id=interrupt_id, decision="fix", skip=card.skip if card.outdated else None,
            )

    def settle(self) -> None:
        """Every ticket that stopped for something the project has solved since goes on. No model is asked."""
        with self.lock:
            for ticket in self._core.queue.list(states=("needs_you",)):
                try:
                    self._settle(ticket)
                except (StateError, ConflictError):
                    pass                        # somebody else answered it
                except Exception:
                    logger.exception("cannot compare the stop of %s with its project", ticket.id)

    def _settle(self, ticket: Ticket) -> None:
        question = ticket.question if isinstance(ticket.question, Mapping) else {}
        if question.get("kind") not in ABOUT_CHECKS:
            return                              # an agent's work is in it: only the user sends that on
        card = self.card(ticket)
        if card is None or not card.outdated or any(c["kind"] in _NEEDS_THE_USER for c in card.changes):
            return
        context = question.get("context") or {}
        doc = self._core.projects.get(str(ticket.project_id)).doc
        reason = json.dumps([
            card.checks, card.limit, rescue.project_settings(doc), context.get("commands"), context.get("settings"),
        ], sort_keys=True, default=str)
        if self._sent.get(ticket.id) == reason:
            return
        self._sent[ticket.id] = reason
        kinds: Sequence[str] = [str(c["kind"]) for c in context.get("changes") or []]
        self._core.queue.answer(
            ticket.id, "", interrupt_id=question.get("interrupt_id"), decision="fix", skip=kinds,
        )
