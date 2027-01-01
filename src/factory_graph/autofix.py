"""What the service does by itself with a ticket that stopped, in a project that asks for it (`on_stop: "fix"`).

An agent has already looked into the stop and its proposal is on the card (rescue.py). Here plain rules say whether
the service may press the button: only for changes that allow nothing new, only while the ticket moves forward, and
at most a few times. When a repair does not move it, the way of working changes: a stronger model, then smaller
tickets. After that, or when only a person can answer, the user is asked, with everything that was tried.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from . import rescue
from .harness.native import STOPPED

MAX_FIXES = 3
# Without a proposal, another try is worth it once: the stop may have been bad luck.
_RETRY = rescue.ON_REQUEST - {"checks_blocked", "check_unavailable", "no_changes"}

StepName = Literal["look", "fix", "stronger", "split"]
# Why the user is asked: only they can answer, it would allow something new, too much was spent, the repairs did not
# help, or nobody found one.
Reason = Literal["person", "permission", "budget", "tries", "nothing"]


@dataclass(frozen=True)
class Step:
    name: StepName
    did: tuple[str, ...] = ()       # the changes of the card, or "retry"
    mark: tuple[Any, ...] = ()      # the same mark twice: the last repair moved nothing


def allows_something(change: Mapping[str, Any]) -> bool:
    """The checks judge the agents' work, a folder is the user's, and a package that the ticket added is new code."""
    kind = change.get("kind")
    return kind not in ("guidance", "timeout", "close", "prepare") or (kind == "prepare" and bool(change.get("changed")))


def decide(
    question: Mapping[str, Any], changes: Sequence[Mapping[str, Any]], *, outdated: bool = False,
    past: Sequence[Mapping[str, Any]] = (), spent: int = 0, budget: int = 0,
) -> Step | Reason:
    """`past`: what was done by itself since the user last had a say. `budget` 0: no limit."""
    context = question.get("context") or {}
    kind = str(question.get("kind") or "")
    if kind not in rescue.ON_REQUEST or str(context.get("error") or "").startswith(STOPPED):
        return "person"
    if any(p.get("step") == "failed" and p.get("interrupt_id") == question.get("interrupt_id") for p in past):
        return "nothing"
    if budget and spent >= budget:
        return "budget"
    found = context.get("diagnosis") or {}
    if not found.get("why") and not changes and not outdated and not (past and past[-1].get("step") == "look"):
        return Step("look")
    if any(allows_something(c) for c in changes):
        return "permission"
    able = context.get("auto") or {}
    did = tuple(sorted(str(c["kind"]) for c in changes)) or ("retry",)
    mark = (kind, str(context.get("cause") or ""), *did, str(able.get("tree") or ""))
    fixes = [p for p in past if p.get("step") == "fix"]
    if (changes or outdated or kind in _RETRY) and len(fixes) < MAX_FIXES and all(
        list(mark) != list(p.get("mark") or ()) for p in fixes
    ):
        return Step("fix", did, mark)
    if kind == "no_changes" and not changes:
        return "nothing"                # nobody knows what to change: a stronger model would not either
    used = {p.get("step") for p in past}
    if able.get("stronger") and "stronger" not in used:
        return Step("stronger", did, mark)
    if able.get("split") and "split" not in used:
        return Step("split", (), mark)
    return "tries" if fixes else "nothing"
