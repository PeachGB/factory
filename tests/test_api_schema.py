from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError

from factory_graph.api import schema as api_schema
from factory_graph.api import tsgen

ROOT = Path(__file__).resolve().parents[1]

EXPECTED_METHODS = {
    "system.hello", "system.status", "system.doctor", "system.path",
    "settings.get", "settings.set",
    "language.get", "language.set",
    "project.probe", "project.list", "project.add", "project.create", "project.update",
    "project.remove", "project.pause",
    "ticket.list", "ticket.get", "ticket.preflight", "ticket.create",
    "ticket.update", "ticket.start", "ticket.interrupt", "ticket.change",
    "ticket.answer", "ticket.approve", "ticket.reject", "ticket.cancel",
    "ticket.retry", "ticket.priority", "ticket.diagnose", "ticket.diff", "ticket.fix", "ticket.try",
    "ticket.try_stop",
    "run.get", "event.list", "event.subscribe", "event.unsubscribe",
    "pipeline.list", "pipeline.get", "pipeline.validate", "pipeline.save",
    "pipeline.delete", "pipeline.set_default",
    "agent.list", "agent.get", "agent.instructions", "agent.save", "agent.delete",
    "skill.list", "skill.get", "skill.delete", "export.get",
    "import.preview", "import.apply",
    "provider.list", "provider.models", "provider.usage", "provider.save", "provider.remove", "key.set", "key.clear",
    "chat.threads", "chat.create", "chat.archive", "chat.set_model", "chat.messages", "chat.send",
    "job.get", "job.cancel", "proposal.confirm", "proposal.dismiss",
    "merge.status", "merge.prepare", "merge.apply", "merge.join", "merge.discard",
    "branch.list", "branch_merge.list", "branch_merge.get",
    "branch_merge.create", "branch_merge.renew", "branch_merge.apply",
    "branch_merge.discard",
    "external.projects", "external.create", "external.change", "external.checks", "external.status",
    "request.list", "request.confirm", "request.discard",
}

EXPECTED_ERROR_CODES = {
    "PARSE": -32700,
    "INVALID_REQUEST": -32600,
    "UNKNOWN_METHOD": -32601,
    "INTERNAL": -32603,
    "INVALID_PARAMS": -32602,
    "HELLO_REQUIRED": -32001,
    "NOT_FOUND": -32002,
    "BAD_STATE": -32003,
    "CONFLICT": -32004,
    "INVALID_DOCUMENT": -32005,
    "IN_USE": -32006,
    "REPO": -32007,
    "KEYS": -32008,
    "MERGE": -32009,
    "PINNED": -32010,
    "LIMIT": -32011,
}


def _ts() -> str:
    return "2026-12-26T23:56:00.000000+00:00"


def _hash(ch: str = "a") -> str:
    return ch * 64


def _sha(ch: str = "b") -> str:
    return ch * 40


def _project_doc(with_id: bool = False) -> dict:
    doc = {
        "schema": 1,
        "name": "Demo",
        "repo": "/tmp/demo",
        "mode": "manual",
        "checks": ["pytest -q"],
        "extra_ro_paths": [],
        "integration_branch": "factory/integration",
        "pipeline": "default",
        "research_pipeline": "research",
        "devops_pipeline": "merge",
        "try_network": False,
    }
    if with_id:
        doc["id"] = "demo"
    return doc


def _pipeline_doc() -> dict:
    return {
        "schema": 1,
        "id": "p1",
        "name": "Pipeline one",
        "kind": "work",
        "nodes": [
            {"id": "plan", "type": "agent", "agent": "lead", "optional": False},
            {"id": "work", "type": "group", "label": "Build"},
            {"id": "checks", "type": "checks"},
            {"id": "ask", "type": "question", "text": "Which one?"},
            {"id": "approve", "type": "approval"},
            {
                "id": "cond",
                "type": "condition",
                "test": {"field": "round", "op": "gt", "value": 1},
            },
            {"id": "integrate", "type": "integrate"},
        ],
        "edges": [{"from": "plan", "on": "ok", "to": "checks"}],
        "fixer": "build",
        "limits": {"build_rounds": 3, "conflict_rounds": 2},
        "layout": {"plan": {"x": 10, "y": 20.5}},
    }


def _agent_doc() -> dict:
    return {
        "schema": 1,
        "id": "builder",
        "name": "Builder",
        "description": "Implementa los cambios.",
        "role": "build",
        "prompt": "Build it.",
        "models": ["opencode-go/model-a"],
        "escalation": ["claude-code/sonnet"],
        "escalate_after": 2,
        "effort": None,
        "access": "write",
        "timeout_s": 3600,
        "max_turns": 150,
        "skills": ["skill-a"],
    }


def test_every_method_has_strict_params_result_and_errors() -> None:
    assert set(api_schema.METHODS) == EXPECTED_METHODS
    for name, method in api_schema.METHODS.items():
        assert issubclass(method.params, BaseModel), name
        assert issubclass(method.result, BaseModel), name
        assert method.params.model_config.get("extra") == "forbid", name
        assert method.result.model_config.get("extra") == "forbid", name
        assert method.params.model_config.get("strict") is True, name
        assert method.result.model_config.get("strict") is True, name
        assert isinstance(method.errors, tuple), name
        for kind in method.errors:
            assert kind in api_schema.ERRORS, (name, kind)
        assert isinstance(method.mutates, bool), name


def test_schema_document_shape_and_cli_output() -> None:
    document = api_schema.schema_document()
    assert set(document) == {
        "methods", "events", "errors", "template_fields", "$defs",
    }
    assert set(document["methods"]) == EXPECTED_METHODS
    for name, method in document["methods"].items():
        assert set(method) == {"params", "result", "errors", "mutates"}
        assert method["params"]["$ref"].startswith("#/$defs/")
        assert method["result"]["$ref"].startswith("#/$defs/")
        params_name = method["params"]["$ref"].split("/")[-1]
        result_name = method["result"]["$ref"].split("/")[-1]
        assert params_name in document["$defs"], name
        assert result_name in document["$defs"], name
        assert method["errors"] == list(api_schema.METHODS[name].errors)
        assert method["mutates"] is api_schema.METHODS[name].mutates
    for kind in document["events"]:
        ref = document["events"][kind]["$ref"].split("/")[-1]
        assert ref in document["$defs"], kind
    for kind, code in EXPECTED_ERROR_CODES.items():
        assert document["errors"][kind]["code"] == code
        ref = document["errors"][kind]["data"]["$ref"].split("/")[-1]
        assert ref in document["$defs"], kind

    completed = subprocess.run(
        [sys.executable, "-m", "factory_graph.api.schema"],
        check=True, capture_output=True, text=True,
    )
    assert json.loads(completed.stdout) == document


def test_generated_files_match_committed_ones(tmp_path: Path) -> None:
    generated = api_schema.write_generated(tmp_path)
    expected_paths = [
        tmp_path / "src" / "api" / "schema.gen.json",
        tmp_path / "src" / "api" / "types.gen.ts",
        tmp_path / "src-tauri" / "methods.gen.json",
    ]
    assert generated == expected_paths
    pairs = [
        (expected_paths[0], ROOT / "ui" / "src" / "api" / "schema.gen.json"),
        (expected_paths[1], ROOT / "ui" / "src" / "api" / "types.gen.ts"),
        (expected_paths[2], ROOT / "ui" / "src-tauri" / "methods.gen.json"),
    ]
    for produced, committed in pairs:
        assert committed.is_file(), committed
        assert produced.read_text(encoding="utf-8") == committed.read_text(
            encoding="utf-8"
        ), committed
    allowlist = json.loads(
        (ROOT / "ui" / "src-tauri" / "methods.gen.json").read_text("utf-8")
    )
    assert allowlist == sorted(EXPECTED_METHODS)


def test_typescript_generation_covers_methods_events_errors_and_defs() -> None:
    text = (ROOT / "ui" / "src" / "api" / "types.gen.ts").read_text("utf-8")
    assert text.startswith("// Generated by factory_graph.api.schema.")
    assert "export interface Methods {" in text
    for name in EXPECTED_METHODS:
        method = api_schema.METHODS[name]
        line = (
            f'"{name}": {{ params: {method.params.__name__}; '
            f"result: {method.result.__name__} }};"
        )
        assert line in text, name
    for kind in api_schema.EVENT_DATA:
        assert f'| "{kind}"' in text
    for kind in EXPECTED_ERROR_CODES:
        assert f'| "{kind}"' in text
    assert "export interface PipelineDoc" in text
    assert "layout: Record<string, Point>;" in text
    assert "nodes: (AgentNode | GroupNode |" in text
    assert "export type EventKind =" in text
    assert "export type ErrorKind =" in text


def test_typescript_generator_handles_schema_constructs() -> None:
    assert tsgen.ts_type({}) == "unknown"
    assert tsgen.ts_type({"type": "null"}) == "null"
    assert tsgen.ts_type({"const": 1}) == "1"
    assert tsgen.ts_type({"enum": ["a", "b"]}) == '"a" | "b"'
    assert tsgen.ts_type(
        {"anyOf": [{"type": "string"}, {"type": "null"}]}
    ) == "string | null"
    assert tsgen.ts_type(
        {"type": "array", "items": {"anyOf": [{"type": "string"}, {"type": "null"}]}}
    ) == "(string | null)[]"
    assert tsgen.ts_type(
        {"$ref": "#/$defs/Thing"}
    ) == "Thing"
    assert tsgen.ts_type(
        {"type": "object", "additionalProperties": True}
    ) == "Record<string, unknown>"
    assert tsgen.ts_type(
        {
            "type": "object",
            "patternProperties": {"^[a-z]+$": {"$ref": "#/$defs/Point"}},
        }
    ) == "Record<string, Point>"
    assert tsgen.ts_type(
        {
            "type": "object",
            "properties": {"x-y": {"type": "string"}},
            "required": ["x-y"],
            "additionalProperties": False,
        }
    ) == '{ "x-y": string }'
    mini = {
        "$defs": {"A": {"type": "object", "properties": {}, "required": []}},
        "methods": {
            "a.b": {
                "params": {"$ref": "#/$defs/A"},
                "result": {"$ref": "#/$defs/A"},
            }
        },
        "events": {"e": {"$ref": "#/$defs/A"}},
        "errors": {"E": {"code": 1}},
    }
    out = tsgen.generate(mini)
    assert "export interface A {" in out
    assert '"a.b": { params: A; result: A };' in out
    assert 'export type EventKind =\n  | "e";' in out
    assert 'export type ErrorKind =\n  | "E";' in out


def test_template_fields_match_section_3_6() -> None:
    assert api_schema.TEMPLATE_FIELDS == {
        "feature": {
            "kind": "work",
            "fields": {
                "description": {"type": "text", "required": True},
                "acceptance": {"type": "list", "required": False},
                "motivation": {"type": "text", "required": False},
                "context": {"type": "text", "required": False},
            },
        },
        "bug": {
            "kind": "work",
            "fields": {
                "description": {"type": "text", "required": True},
                "actual": {"type": "text", "required": True},
                "expected": {"type": "text", "required": True},
                "steps": {"type": "text", "required": False},
                "acceptance": {"type": "list", "required": False},
                "context": {"type": "text", "required": False},
            },
        },
        "refactor": {
            "kind": "work",
            "fields": {
                "description": {"type": "text", "required": True},
                "target": {"type": "text", "required": True},
                "motivation": {"type": "text", "required": True},
                "acceptance": {"type": "list", "required": False},
                "context": {"type": "text", "required": False},
            },
        },
        "research": {
            "kind": "research",
            "fields": {
                "description": {"type": "text", "required": True},
                "question": {"type": "text", "required": True},
                "hypotheses": {"type": "list", "required": False},
                "scope": {"type": "text", "required": False},
                "motivation": {"type": "text", "required": False},
                "context": {"type": "text", "required": False},
            },
        },
        "free": {
            "kind": "work",
            "fields": {
                "description": {"type": "text", "required": False},
            },
        },
    }


def test_events_and_errors_cover_sections_2_3_and_3_2() -> None:
    for kind in (
        "stage", "run_started", "run_finished", "tool", "text", "usage",
        "checks", "change", "project", "document", "settings", "job",
        "chat", "merge", "try", "notice", "created", "done", "needs_you",
    ):
        assert kind in api_schema.EVENT_DATA
        assert kind in api_schema.EventKind.__args__
    assert set(api_schema.ERROR_CODES) == set(EXPECTED_ERROR_CODES)
    assert api_schema.ERROR_CODES == EXPECTED_ERROR_CODES
    assert set(api_schema.ERRORS) == set(api_schema.ErrorKind.__args__)

    event = {
        "seq": 1, "at": _ts(), "kind": "tool",
        "data": {"name": "read_file", "args": {"path": "a"}, "ok": True, "result": "x", "ms": 1.5},
    }
    assert api_schema.Event.model_validate(event).kind == "tool"
    with pytest.raises(ValidationError):
        api_schema.Event.model_validate({**event, "kind": "unknown-kind"})
    with pytest.raises(ValidationError):
        api_schema.Event.model_validate({**event, "extra": 1})
    with pytest.raises(ValidationError):
        api_schema.NoticeEventData.model_validate(
            {"level": "critical", "code": "ticket_done", "params": {}}
        )
    with pytest.raises(ValidationError):
        api_schema.NoticeEventData.model_validate(
            {"level": "info", "code": "other", "params": {}}
        )
    assert api_schema.NoticeEventData.model_validate(
        {"level": "info", "code": "ticket_done", "params": {"ticket_id": "t-1"}}
    ).code == "ticket_done"
    assert api_schema.BadStateErrorData.model_validate(
        {"state": "done", "allowed": ["queued"]}
    ).allowed == ["queued"]
    with pytest.raises(ValidationError):
        api_schema.RepoErrorData.model_validate({"reason": "unknown"})


def test_project_and_ticket_models_are_strict() -> None:
    doc = api_schema.ProjectDoc.model_validate(_project_doc(with_id=True))
    assert doc.id == "demo"
    with pytest.raises(ValidationError):
        api_schema.ProjectDocInput.model_validate(_project_doc(with_id=True))
    with pytest.raises(ValidationError):
        api_schema.ProjectDoc.model_validate({**_project_doc(True), "extra": 1})
    with pytest.raises(ValidationError):
        api_schema.ProjectDoc.model_validate({**_project_doc(True), "mode": "invalid"})
    with pytest.raises(ValidationError):
        api_schema.ProjectDoc.model_validate({**_project_doc(True), "id": "Bad"})
    with pytest.raises(ValidationError):
        api_schema.ProjectDoc.model_validate(
            {**_project_doc(True), "id": "a" * 33}
        )
    with pytest.raises(ValidationError):
        api_schema.ProjectDoc.model_validate(
            {**_project_doc(True), "id": "_bad"}
        )

    ticket = {
        "id": "t-12345678",
        "project_id": "demo",
        "title": "Fix it",
        "kind": "work",
        "template": "bug",
        "priority": "normal",
        "state": "queued",
        "start": "auto",
        "created_at": _ts(),
        "updated_at": _ts(),
        "details": "Details",
        "fields": {"description": "x"},
        "assumptions": [],
        "plan_assumptions": [],
        "checks": [],
        "changes": [],
        "generation": 0,
        "attempts": 0,
        "repairs": [],
    }
    parsed = api_schema.Ticket.model_validate(ticket)
    assert parsed.id == "t-12345678"
    assert parsed.question is None
    assert parsed.phase == "work"
    split = api_schema.Ticket.model_validate(
        {**ticket, "state": "split", "phase": "subdivide"}
    )
    assert split.state == "split" and split.phase == "subdivide"
    subdivide = api_schema.TicketRow.model_validate(
        {**{k: v for k, v in ticket.items() if k in api_schema.TicketRow.model_fields},
         "state": "queued", "phase": "subdivide"}
    )
    assert subdivide.phase == "subdivide"
    row = api_schema.TicketRow.model_validate(
        {k: v for k, v in ticket.items() if k in api_schema.TicketRow.model_fields}
    )
    assert row.kind == "work"
    for bad in (
        {**ticket, "state": "paused"},
        {**ticket, "phase": "other"},
        {**ticket, "created_at": "2026-12-26 23:56"},
        {**ticket, "extra": "no"},
        {**ticket, "generation": "0"},
        {**ticket, "generation": True},
    ):
        with pytest.raises(ValidationError):
            api_schema.Ticket.model_validate(bad)
    with pytest.raises(ValidationError):
        api_schema.TicketRow.model_validate(
            {k: v for k, v in {**ticket, "state": "unknown"}.items()
             if k in api_schema.TicketRow.model_fields}
        )
    with pytest.raises(ValidationError):
        api_schema.TicketRow.model_validate(
            {k: v for k, v in {**ticket, "template": "other"}.items()
             if k in api_schema.TicketRow.model_fields}
        )


def test_project_doc_without_id_validates_for_add() -> None:
    params = api_schema.ProjectAddParams.model_validate({"doc": _project_doc()})
    assert params.doc.name == "Demo"
    with pytest.raises(ValidationError):
        api_schema.ProjectAddParams.model_validate(
            {"doc": {**_project_doc(), "id": "demo"}}
        )


def test_pipeline_document_ranges_patterns_and_unions() -> None:
    doc = api_schema.PipelineDoc.model_validate(_pipeline_doc())
    assert doc.nodes[0].type == "agent"
    assert doc.nodes[1].type == "group"
    dumped = doc.model_dump(by_alias=True)
    assert dumped["edges"][0]["from"] == "plan"
    assert doc.layout["plan"] == api_schema.Point(x=10, y=20.5)

    variants = [
        {**_pipeline_doc(), "kind": "research", "nodes": [
            {"id": "report", "type": "report"},
        ], "edges": []},
        {**_pipeline_doc(), "kind": "merge", "nodes": [
            {"id": "merge", "type": "merge"},
            {"id": "integrate", "type": "integrate"},
        ], "edges": []},
        {**_pipeline_doc(), "edges": [
            {"from": "plan", "on": "ok", "to": "checks"},
        ]},
    ]
    for item in variants:
        api_schema.PipelineDoc.model_validate(item)

    bad_cases = [
        {**_pipeline_doc(), "limits": {"build_rounds": 0, "conflict_rounds": 0}},
        {**_pipeline_doc(), "limits": {"build_rounds": 11, "conflict_rounds": 0}},
        {**_pipeline_doc(), "limits": {"build_rounds": 1, "conflict_rounds": 6}},
        {**_pipeline_doc(), "nodes": [
            {"id": "n", "type": "agent", "agent": "a", "optional": False}
        ] * 41},
        {**_pipeline_doc(), "nodes": [{"id": "Bad", "type": "checks"}]},
        {**_pipeline_doc(), "nodes": [{"id": "c", "type": "unknown"}]},
        {**_pipeline_doc(), "nodes": [
            {"id": "c", "type": "condition",
             "test": {"field": "template", "op": "matches", "value": ["x"]}},
        ]},
        {**_pipeline_doc(), "edges": [{"from": "plan", "on": "maybe", "to": "checks"}]},
        {**_pipeline_doc(), "edges": [{"from": "plan", "on": "ok", "to": "Bad"}]},
        {**_pipeline_doc(), "extra": True},
        {**_pipeline_doc(), "layout": {"Bad": {"x": 1, "y": 2}}},
    ]
    for item in bad_cases:
        with pytest.raises(ValidationError):
            api_schema.PipelineDoc.model_validate(item)

    test = api_schema.ConditionTest.model_validate(
        {"field": "changed_files", "op": "any_glob", "value": ["src/**"]}
    )
    assert test.value == ["src/**"]
    with pytest.raises(ValidationError):
        api_schema.ConditionTest.model_validate(
            {"field": "round", "op": "gt", "value": "2"}
        )
    with pytest.raises(ValidationError):
        api_schema.ConditionTest.model_validate(
            {"field": "round", "op": "gt", "value": True}
        )


def test_agent_document_ranges_patterns_and_description() -> None:
    doc = api_schema.AgentDoc.model_validate(_agent_doc())
    assert doc.role == "build"
    assert doc.description == "Implementa los cambios."
    assert doc.effort is None

    bad_cases = [
        {**_agent_doc(), "extra": True},
        {**_agent_doc(), "role": "researcher"},
        {**_agent_doc(), "schema": 2},
        {**_agent_doc(), "models": []},
        {**_agent_doc(), "models": ["opencode-go/a"] * 6},
        {**_agent_doc(), "models": ["no-slash"]},
        {**_agent_doc(), "escalation": ["p/m"] * 4},
        {**_agent_doc(), "escalate_after": 0},
        {**_agent_doc(), "escalate_after": 6},
        {**_agent_doc(), "effort": "extreme"},
        {**_agent_doc(), "access": "admin"},
        {**_agent_doc(), "timeout_s": 59},
        {**_agent_doc(), "timeout_s": 14401},
        {**_agent_doc(), "max_turns": 0},
        {**_agent_doc(), "max_turns": 501},
        {**_agent_doc(), "skills": ["s"] * 5},
        {**_agent_doc(), "description": "x" * 121},
        {**_agent_doc(), "prompt": "x" * 32769},
    ]
    for item in bad_cases:
        with pytest.raises(ValidationError):
            api_schema.AgentDoc.model_validate(item)
    missing_effort = {k: v for k, v in _agent_doc().items() if k != "effort"}
    with pytest.raises(ValidationError):
        api_schema.AgentDoc.model_validate(missing_effort)
    no_prompt = {k: v for k, v in _agent_doc().items() if k != "prompt"}
    assert api_schema.AgentDoc.model_validate(no_prompt).prompt is None


def test_preflight_import_and_key_param_shapes() -> None:
    api_schema.Preflight.model_validate(
        {
            "understood": ["a"] * 8,
            "assumptions": ["b"] * 8,
            "questions": [
                {"question": "q", "why": "w", "suggestion": "s"}
            ] * 5,
        }
    )
    for field, count in (("understood", 9), ("assumptions", 9), ("questions", 6)):
        base = {"understood": [], "assumptions": [], "questions": []}
        base[field] = (
            [{"question": "q", "why": "w", "suggestion": "s"}] * count
            if field == "questions" else ["x"] * count
        )
        with pytest.raises(ValidationError):
            api_schema.Preflight.model_validate(base)

    access = api_schema.ImportAccess.model_validate(
        {"agent": "builder", "from": "verify", "to": "write"}
    )
    assert access.from_ == "verify"
    assert access.model_dump(by_alias=True)["from"] == "verify"
    model = api_schema.ImportModel.model_validate(
        {"agent": "builder", "from": ["p/m"], "to": ["p/n"], "sends_code_to": []}
    )
    assert model.from_ == ["p/m"]
    with pytest.raises(ValidationError):
        api_schema.ImportAccess.model_validate(
            {"agent": "builder", "from": "read", "to": "write", "extra": 1}
        )

    # The handler reports bad key names/values as KEYS, not INVALID_PARAMS.
    key = api_schema.KeySetParams.model_validate({"name": "bad name", "value": "short"})
    assert key.name == "bad name"
    with pytest.raises(ValidationError):
        api_schema.KeySetParams.model_validate({"name": "OK", "value": 5})

    with pytest.raises(ValidationError):
        api_schema.PipelineGetParams.model_validate({})
    with pytest.raises(ValidationError):
        api_schema.PipelineGetParams.model_validate(
            {"id": "p1", "hash": _hash()}
        )
    assert api_schema.PipelineGetParams.model_validate({"hash": _hash()}).hash == _hash()
    assert api_schema.AgentGetParams.model_validate({"id": "a"}).id == "a"

    assert api_schema.TicketDiffParams.model_validate(
        {"id": "t-1", "offset": 0, "limit": 200000}
    ).limit == 200000
    with pytest.raises(ValidationError):
        api_schema.TicketDiffParams.model_validate(
            {"id": "t-1", "offset": 0, "limit": 200001}
        )
    with pytest.raises(ValidationError):
        api_schema.ChatSendParams.model_validate(
            {"thread_id": "c-1", "text": "x" * 32769}
        )
    with pytest.raises(ValidationError):
        api_schema.ImportPreviewParams.model_validate({"content": "x" * 1_048_577})
