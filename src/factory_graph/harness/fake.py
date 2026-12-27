"""Scripted harness for dry runs and tests."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from ..contracts import (
    OUTPUT_MODELS,
    Capabilities,
    Output,
    RoleRequest,
    RoleResult,
    Status,
    Usage,
)

ScriptEntry = RoleResult | Callable[[RoleRequest], RoleResult]


def _default_result(request: RoleRequest) -> RoleResult:
    model_cls = OUTPUT_MODELS[request.output]
    if request.output is Output.PLAN:
        payload: dict[str, Any] = {
            "summary": f"Plan for {request.ticket_id}",
            "acceptance_criteria": [f"Acceptance criteria for {request.ticket_id}"],
            "roles": [],
            "build_task": f"Implement {request.ticket_id}",
            "commit_message": f"Implement {request.ticket_id}",
            "question": None,
            "follow_ups": [],
        }
    elif request.output is Output.VERDICT:
        payload = {
            "verdict": "accept",
            "summary": f"Accepted {request.ticket_id}",
            "findings": [],
            "checks_run": [],
            "follow_ups": [],
        }
    else:
        payload = {
            "summary": f"Report for {request.ticket_id}",
            "files_changed": [],
            "checks_run": [],
            "risks": [],
            "follow_ups": [],
        }
    validated = model_cls.model_validate(payload)
    output = validated.model_dump(mode="json")
    summary = payload["summary"]
    return RoleResult(
        status=Status.OK,
        text=summary,
        output=output,
        session_id=request.session_id,
        usage=Usage(),
        model=request.model.model,
    )


class FakeHarness:
    name = "fake"

    def __init__(self, script: Mapping[tuple[str, int], ScriptEntry] | None = None) -> None:
        self.script: dict[tuple[str, int], ScriptEntry] = dict(script or {})
        self.requests: list[RoleRequest] = []
        self._calls: dict[str, int] = {}

    def capabilities(self) -> Capabilities:
        return Capabilities(
            enforces_access=True,
            sandboxed=True,
            resume=True,
            usage=True,
        )

    def run(self, request: RoleRequest) -> RoleResult:
        self.requests.append(request)
        index = self._calls.get(request.role, 0)
        self._calls[request.role] = index + 1
        entry = self.script.get((request.role, index))
        if entry is None:
            return _default_result(request)
        result = entry(request) if callable(entry) else entry
        if not isinstance(result, RoleResult):
            raise TypeError("FakeHarness script entries must return RoleResult")
        return result
