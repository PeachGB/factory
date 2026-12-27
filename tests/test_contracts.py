from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from factory_graph.contracts import (
    OUTPUT_MODELS,
    Access,
    ChangesPort,
    DiffResult,
    HarnessDeps,
    IntegrationResult,
    ModelRef,
    NullChanges,
    NullRecorder,
    Output,
    Plan,
    Preflight,
    Progress,
    RecorderPort,
    Reply,
    RoleRequest,
    Workspace,
    WorkspaceError,
)
from factory_graph.fake_workspace import FakeWorkspace
from factory_graph.harness.tools import create_toolbox


def _deps(**overrides) -> HarnessDeps:
    values = {
        "state_dir": Path("/tmp/state"),
        "secret": lambda name: None,
        "redact": lambda text: text,
        "diff": lambda path, sub: DiffResult(files=(), text=""),
        "checks": None,
    }
    values.update(overrides)
    return HarnessDeps(**values)


def test_progress_and_harness_deps_default_noop() -> None:
    deps = _deps()
    event = Progress(session_id="s1", kind="text", data={"text": "hello"})
    assert event.session_id == "s1"
    assert event.kind == "text"
    assert event.data == {"text": "hello"}
    assert deps.progress(event) is None
    seen: list[Progress] = []
    custom = _deps(progress=seen.append)
    custom.progress(event)
    assert seen == [event]


def test_plan_assumptions_default_and_strict() -> None:
    plan = Plan.model_validate(
        {
            "summary": "s",
            "acceptance_criteria": ["a"],
            "roles": [],
            "build_task": "b",
            "commit_message": "c",
        },
    )
    assert plan.assumptions == []
    assert "assumptions" not in plan.model_dump(mode="json")
    plan = Plan.model_validate(
        {
            "summary": "s",
            "acceptance_criteria": ["a"],
            "roles": [],
            "build_task": "b",
            "commit_message": "c",
            "assumptions": ["small doubt"],
        },
    )
    assert plan.assumptions == ["small doubt"]
    assert plan.model_dump(mode="json")["assumptions"] == ["small doubt"]
    with pytest.raises(ValidationError):
        Plan.model_validate(
            {
                "summary": "s",
                "acceptance_criteria": ["a"],
                "roles": [],
                "build_task": "b",
                "commit_message": "c",
                "assumptions": ["ok"],
                "unknown": 1,
            },
        )


def test_integration_result_base_defaults_to_none() -> None:
    result = IntegrationResult(status="integrated", sha="abc")
    assert result.base is None
    result = IntegrationResult(status="moved", detail="tip moved", base="1234")
    assert result.base == "1234"


def test_preflight_model_is_strict_and_bounded() -> None:
    assert OUTPUT_MODELS[Output.PREFLIGHT] is Preflight
    preflight = Preflight.model_validate(
        {
            "understood": ["want x"],
            "assumptions": ["y is empty"],
            "questions": [
                {"question": "Which mode?", "why": "changes result", "suggestion": "auto"},
            ],
        },
    )
    assert preflight.questions[0].suggestion == "auto"
    with pytest.raises(ValidationError):
        Preflight.model_validate(
            {"understood": ["x"], "assumptions": [], "questions": [], "extra": 1},
        )
    with pytest.raises(ValidationError):
        Preflight.model_validate(
            {"understood": ["x"] * 9, "assumptions": [], "questions": []},
        )
    with pytest.raises(ValidationError):
        Preflight.model_validate(
            {"understood": [], "assumptions": ["a"] * 9, "questions": []},
        )
    with pytest.raises(ValidationError):
        Preflight.model_validate(
            {
                "understood": [],
                "assumptions": [],
                "questions": [
                    {"question": "q", "why": "w", "suggestion": "s"},
                ] * 6,
            },
        )
    with pytest.raises(ValidationError):
        Preflight.model_validate(
            {
                "understood": [],
                "assumptions": [],
                "questions": [{"question": "q", "why": "w"}],
            },
        )


def test_reply_model_is_strict_and_bounded() -> None:
    assert OUTPUT_MODELS[Output.REPLY] is Reply
    reply = Reply.model_validate(
        {
            "text": "Done",
            "proposals": [
                {"kind": "ticket.create", "params_json": '{"title":"x"}'},
            ],
        },
    )
    assert reply.proposals[0].kind == "ticket.create"
    assert Reply.model_validate({"text": "No action"}).proposals == []
    with pytest.raises(ValidationError):
        Reply.model_validate({"text": "x", "proposals": [], "extra": 1})
    with pytest.raises(ValidationError):
        Reply.model_validate({"text": "x", "proposals": [{"kind": "chat.send", "params_json": "{}"}]})
    with pytest.raises(ValidationError):
        Reply.model_validate(
            {
                "text": "x",
                "proposals": [
                    {"kind": "ticket.start", "params_json": "{}"},
                ] * 6,
            },
        )
    with pytest.raises(ValidationError):
        Reply.model_validate({"text": "", "proposals": []})


def test_null_ports_are_noops() -> None:
    recorder = NullRecorder()
    run_id = recorder.run_started(
        key="session-1",
        ticket_id="t-1",
        generation=0,
        node="build",
        agent="build",
        role="build",
        round=0,
        tree="abc",
    )
    assert run_id == 0
    assert recorder.run_finished(
        "session-1",
        state="ok",
        model="m",
        handovers=[],
        output={},
        error=None,
        usage=None,
    ) is None
    assert recorder.event("stage", {"node": "build"}, ticket_id="t-1") is None
    assert hasattr(NullRecorder(), "run_started")
    assert hasattr(NullRecorder(), "run_finished")
    assert hasattr(NullRecorder(), "event")
    assert callable(getattr(RecorderPort, "run_started"))
    assert callable(getattr(RecorderPort, "run_finished"))
    assert callable(getattr(RecorderPort, "event"))

    changes = NullChanges()
    assert changes.pending("t-1") == ()
    assert callable(getattr(ChangesPort, "pending"))


def test_workspace_has_drop_unchanged() -> None:
    assert callable(getattr(Workspace, "drop_unchanged"))


def test_toolbox_finishing_names_for_new_outputs(tmp_path: Path) -> None:
    deps = _deps()
    for output, expected in (
        (Output.REPLY, "submit_reply"),
        (Output.PREFLIGHT, "submit_preflight"),
    ):
        request = RoleRequest(
            ticket_id="t-1",
            role="chat",
            instructions="",
            task="",
            cwd=tmp_path,
            access=Access.READ,
            output=output,
            session_id="s-1",
            model=ModelRef("opencode-go", "glm-5.3"),
        )
        box = create_toolbox(request, deps)
        try:
            finishing = [spec.name for spec in box.specs(Access.READ, output) if spec.finishing]
        finally:
            box.close()
        assert finishing == [expected]


def test_fake_workspace_drop_unchanged(tmp_path: Path) -> None:
    workspace = FakeWorkspace(tmp_path / "root")
    clean = workspace.prepare("t-clean", "clean", tmp_path / "repo")
    workspace.drop_unchanged(clean)
    assert not clean.path.exists()

    changed = workspace.prepare("t-changed", "changed", tmp_path / "repo")
    workspace.touch(changed, "a.txt")
    with pytest.raises(WorkspaceError):
        workspace.drop_unchanged(changed)

    committed = workspace.prepare("t-committed", "committed", tmp_path / "repo")
    workspace.touch(committed, "a.txt")
    workspace.commit(committed, "msg", workspace.snapshot(committed))
    with pytest.raises(WorkspaceError):
        workspace.drop_unchanged(committed)
