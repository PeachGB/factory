from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory_graph.contracts import (
    Access,
    Capabilities,
    CommandResult,
    DiffResult,
    Diagnosis,
    HarnessDeps,
    ModelRef,
    Output,
    Plan,
    Preflight,
    Progress,
    Reply,
    Report,
    RoleRequest,
    Status,
    Verdict,
)
from factory_graph.harness import demo as demo_module
from factory_graph.harness.demo import DemoHarness, create
from factory_graph.harness.registry import load_harness


class _Checks:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def run(self, command, cwd, access, timeout_s):
        self.calls.append((command, Path(cwd), access, timeout_s))
        return CommandResult(exit_code=0, output="ok\n")


class _Diff:
    def __call__(self, cwd, path):
        root = Path(cwd)
        files = tuple(sorted(
            str(item.relative_to(root))
            for item in root.rglob("*")
            if item.is_file() and ".git" not in item.parts
        ))
        return DiffResult(files=files, text="diff --git a/x b/x\n+ok")


@pytest.fixture(autouse=True)
def _no_demo_delay(monkeypatch):
    monkeypatch.setenv("FACTORY_GRAPH_DEMO_DELAY_MS", "0")


def _worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "wt"
    wt.mkdir()
    return wt


def _deps(tmp_path: Path, seen: list[Progress], checks: _Checks | None = None) -> HarnessDeps:
    return HarnessDeps(
        state_dir=tmp_path / "state",
        secret=lambda name: None,
        redact=lambda text: text.replace("secret", "[redacted]"),
        diff=_Diff(),
        checks=checks or _Checks(),
        progress=seen.append,
    )


def _request(
    wt: Path, *, output: Output, role: str, task: str, session_id: str,
    access: Access | None = None,
) -> RoleRequest:
    if access is None:
        access = Access.WRITE if role == "build" else Access.READ
    return RoleRequest(
        ticket_id="t-12345678",
        role=role,
        instructions="instructions",
        task=task,
        cwd=wt,
        access=access,
        output=output,
        session_id=session_id,
        model=ModelRef(provider="p", model="m2"),
        timeout_s=60,
        max_turns=10,
    )


def _ticket(title: str, extra: str = "") -> str:
    text = f"Ticket t-12345678: {title}"
    return f"{text}\n\n{extra}" if extra else text


def _tool_names(seen: list[Progress]) -> list[str]:
    return [
        str(event.data.get("name"))
        for event in seen
        if event.kind == "tool"
    ]


def test_lead_plans_with_architect_and_spanish_text(tmp_path: Path) -> None:
    wt = _worktree(tmp_path)
    seen: list[Progress] = []
    harness = DemoHarness(_deps(tmp_path, seen))
    request = _request(
        wt, output=Output.PLAN, role="lead",
        task=_ticket("Agregar saludo", "Quiero un saludo nuevo."),
        session_id="t-12345678-g0-lead-0-0",
    )
    result = harness.run(request)
    assert result.status is Status.OK
    plan = Plan.model_validate(result.output)
    assert plan.roles == ["architect"]
    assert plan.question is None
    assert plan.acceptance_criteria
    assert "Agregar saludo" in plan.acceptance_criteria[0]
    assert "Agregar saludo" in plan.summary
    assert "Plan" in plan.summary
    assert result.usage.input_tokens > 0 and result.usage.output_tokens > 0
    assert result.model == "m2"
    assert "list_dir" in _tool_names(seen)
    assert "submit_plan" in _tool_names(seen)
    assert "text" in [event.kind for event in seen]
    assert "usage" in [event.kind for event in seen]


def test_same_session_id_returns_stored_result_and_limit_is_not_stored(
    tmp_path: Path,
) -> None:
    wt = _worktree(tmp_path)
    seen: list[Progress] = []
    harness = DemoHarness(_deps(tmp_path, seen))
    request = _request(
        wt, output=Output.PLAN, role="lead",
        task=_ticket("Agregar saludo"),
        session_id="stored-session",
    )
    first = harness.run(request)
    assert first.status is Status.OK
    count = len(seen)
    session_file = tmp_path / "state" / "sessions" / "stored-session.json"
    assert session_file.is_file()
    assert json.loads(session_file.read_text())["result"]["status"] == "ok"

    again = harness.run(_request(
        wt, output=Output.PLAN, role="lead",
        task=_ticket("[limit] Cambiado"),
        session_id="stored-session",
    ))
    assert again.status is Status.OK
    assert again.output == first.output
    assert len(seen) == count

    limited = harness.run(_request(
        wt, output=Output.PLAN, role="lead",
        task=_ticket("[limit] Agregar saludo"),
        session_id="limit-session",
    ))
    assert limited.status is Status.LIMIT
    limit_file = tmp_path / "state" / "sessions" / "limit-session.json"
    assert limit_file.is_file()
    assert json.loads(limit_file.read_text())["result"] is None
    recovered = harness.run(_request(
        wt, output=Output.PLAN, role="lead",
        task=_ticket("Agregar saludo"),
        session_id="limit-session",
    ))
    assert recovered.status is Status.OK


def test_build_writes_edits_and_runs_command_through_toolbox(tmp_path: Path) -> None:
    wt = _worktree(tmp_path)
    seen: list[Progress] = []
    checks = _Checks()
    harness = DemoHarness(_deps(tmp_path, seen, checks))
    first = harness.run(_request(
        wt, output=Output.REPORT, role="build", access=Access.WRITE,
        task=_ticket("Agregar saludo"),
        session_id="t-12345678-g0-build-1-0",
    ))
    assert first.status is Status.OK
    report = Report.model_validate(first.output)
    md_rel, py_rel = "demo/agregar-saludo.md", "demo/agregar_saludo.py"
    assert report.files_changed == [md_rel, py_rel]
    assert (wt / md_rel).is_file() and (wt / py_rel).is_file()
    assert "- Ronda 1" in (wt / md_rel).read_text(encoding="utf-8")
    assert "return 1" in (wt / py_rel).read_text(encoding="utf-8")
    assert len(checks.calls) == 1
    assert "demo ronda 1" in checks.calls[0][0]
    assert checks.calls[0][2] is Access.WRITE
    tool_events = [event.data for event in seen if event.kind == "tool"]
    names = [data["name"] for data in tool_events]
    assert names.count("write_file") == 2
    assert names.count("run_command") == 1
    assert "submit_report" in names
    write = next(data for data in tool_events if data["name"] == "write_file")
    assert "content" not in write["args"]
    assert write["args"]["chars"] > 0
    assert first.usage.input_tokens > 0

    start = len(seen)
    second = harness.run(_request(
        wt, output=Output.REPORT, role="build", access=Access.WRITE,
        task=_ticket("Agregar saludo", "Feedback from earlier rounds:\n1. review rejected the work"),
        session_id="t-12345678-g0-build-2-0",
    ))
    assert second.status is Status.OK
    assert "- Ronda 2" in (wt / md_rel).read_text(encoding="utf-8")
    assert "return 2" in (wt / py_rel).read_text(encoding="utf-8")
    assert len(checks.calls) == 2
    assert "demo ronda 2" in checks.calls[1][0]
    second_tools = _tool_names(seen[start:])
    assert second_tools.count("edit_file") == 2
    edit = next(
        event.data for event in seen[start:] if event.kind == "tool" and event.data.get("name") == "edit_file"
    )
    assert "old" not in edit["args"] and "new" not in edit["args"]
    assert edit["args"]["old_chars"] > 0 and edit["args"]["new_chars"] > 0


def test_verdict_roles_read_diff_and_accept(tmp_path: Path) -> None:
    wt = _worktree(tmp_path)
    (wt / "demo").mkdir()
    (wt / "demo" / "agregar-saludo.md").write_text("- Ronda 1\n", encoding="utf-8")
    for role, access in (
        ("qa", Access.VERIFY), ("security", Access.READ), ("review", Access.READ),
    ):
        seen: list[Progress] = []
        harness = DemoHarness(_deps(tmp_path, seen))
        result = harness.run(_request(
            wt, output=Output.VERDICT, role=role, access=access,
            task=_ticket("Agregar saludo"),
            session_id=f"{role}-first",
        ))
        assert result.status is Status.OK, role
        verdict = Verdict.model_validate(result.output)
        assert verdict.verdict == "accept"
        assert verdict.findings == []
        assert verdict.summary
        assert "git_diff" in _tool_names(seen), role
        assert "submit_verdict" in _tool_names(seen), role


def test_reject_tag_rejects_first_round_with_two_findings_then_accepts(
    tmp_path: Path,
) -> None:
    wt = _worktree(tmp_path)
    seen: list[Progress] = []
    harness = DemoHarness(_deps(tmp_path, seen))
    rejected = harness.run(_request(
        wt, output=Output.VERDICT, role="review",
        task=_ticket("[reject] Agregar saludo"),
        session_id="review-round-1",
    ))
    assert rejected.status is Status.OK
    verdict = Verdict.model_validate(rejected.output)
    assert verdict.verdict == "reject"
    assert len(verdict.findings) == 2
    assert all(item.severity in ("major", "blocker") for item in verdict.findings)
    assert verdict.summary

    accepted = harness.run(_request(
        wt, output=Output.VERDICT, role="review",
        task=_ticket(
            "[reject] Agregar saludo",
            "Feedback from earlier rounds:\n1. review rejected the work: faltan cosas",
        ),
        session_id="review-round-2",
    ))
    assert accepted.status is Status.OK
    verdict = Verdict.model_validate(accepted.output)
    assert verdict.verdict == "accept"
    assert verdict.findings == []


def test_question_tag_asks_first_time_and_continues_with_guidance(
    tmp_path: Path,
) -> None:
    wt = _worktree(tmp_path)
    seen: list[Progress] = []
    harness = DemoHarness(_deps(tmp_path, seen))
    asked = harness.run(_request(
        wt, output=Output.PLAN, role="lead",
        task=_ticket("[question] Agregar saludo"),
        session_id="lead-question-1",
    ))
    assert asked.status is Status.OK
    plan = Plan.model_validate(asked.output)
    assert plan.question is not None and "?" in plan.question
    assert "Querés" in plan.question

    guided = harness.run(_request(
        wt, output=Output.PLAN, role="lead",
        task=_ticket(
            "[question] Agregar saludo",
            "User guidance:\n- Usá un enfoque simple.",
        ),
        session_id="lead-question-2",
    ))
    assert guided.status is Status.OK
    plan = Plan.model_validate(guided.output)
    assert plan.question is None


def test_limit_applies_to_every_role_and_fail_fails_build(tmp_path: Path) -> None:
    wt = _worktree(tmp_path)
    seen: list[Progress] = []
    harness = DemoHarness(_deps(tmp_path, seen))
    cases = [
        (Output.PLAN, "lead"),
        (Output.REPORT, "architect"),
        (Output.REPORT, "build"),
        (Output.VERDICT, "qa"),
        (Output.REPLY, "chat"),
        (Output.PREFLIGHT, "intake"),
    ]
    for index, (output, role) in enumerate(cases):
        result = harness.run(_request(
            wt, output=output, role=role,
            access=Access.WRITE if role == "build" else Access.READ,
            task=_ticket("[limit] Agregar saludo"),
            session_id=f"limit-{index}-{role}",
        ))
        assert result.status is Status.LIMIT, role
        assert result.error

    failed = harness.run(_request(
        wt, output=Output.REPORT, role="build", access=Access.WRITE,
        task=_ticket("[fail] Agregar saludo"),
        session_id="fail-build",
    ))
    assert failed.status is Status.FAILED
    assert failed.error
    assert not (wt / "demo").exists()


def test_slow_tag_uses_longer_pauses(tmp_path: Path, monkeypatch) -> None:
    wt = _worktree(tmp_path)
    seen: list[Progress] = []
    harness = DemoHarness(_deps(tmp_path, seen))
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(demo_module.time, "sleep", fake_sleep)
    monkeypatch.setenv("FACTORY_GRAPH_DEMO_DELAY_MS", "10")
    normal = harness.run(_request(
        wt, output=Output.PLAN, role="lead",
        task=_ticket("Agregar saludo"),
        session_id="delay-normal",
    ))
    assert normal.status is Status.OK
    normal_sleeps = list(sleeps)
    sleeps.clear()
    slow = harness.run(_request(
        wt, output=Output.PLAN, role="lead",
        task=_ticket("[slow] Agregar saludo"),
        session_id="delay-slow",
    ))
    assert slow.status is Status.OK
    slow_sleeps = list(sleeps)
    assert normal_sleeps and slow_sleeps
    assert all(value == pytest.approx(0.01) for value in normal_sleeps)
    assert all(value == pytest.approx(0.04) for value in slow_sleeps)
    assert sum(slow_sleeps) > sum(normal_sleeps)


def test_reply_proposes_one_ticket_only_for_a_request(tmp_path: Path) -> None:
    wt = _worktree(tmp_path)
    seen: list[Progress] = []
    harness = DemoHarness(_deps(tmp_path, seen))
    result = harness.run(_request(
        wt, output=Output.REPLY, role="chat",
        task='User: Agregá un botón de exportar al listado\n{"project_id":"p-demo"}',
        session_id="reply-request",
    ))
    assert result.status is Status.OK
    reply = Reply.model_validate(result.output)
    assert reply.text and "Listo" in reply.text and "confirmalo" in reply.text
    assert len(reply.proposals) == 1
    assert reply.proposals[0].kind == "ticket.create"
    params = json.loads(reply.proposals[0].params_json)
    assert params["project_id"] == "p-demo"
    assert "Agregá un botón" in params["title"]
    assert params["fields"]["description"]

    plain = harness.run(_request(
        wt, output=Output.REPLY, role="chat",
        task="User: Hola, ¿cómo estás?",
        session_id="reply-plain",
    ))
    assert plain.status is Status.OK
    reply = Reply.model_validate(plain.output)
    assert reply.proposals == []
    assert "Contame" in reply.text


def test_preflight_returns_two_understood_one_assumption_one_question(
    tmp_path: Path,
) -> None:
    wt = _worktree(tmp_path)
    seen: list[Progress] = []
    harness = DemoHarness(_deps(tmp_path, seen))
    result = harness.run(_request(
        wt, output=Output.PREFLIGHT, role="intake",
        task=_ticket("Exportar listado", "Quiero exportar el listado a CSV."),
        session_id="preflight-1",
    ))
    assert result.status is Status.OK
    preflight = Preflight.model_validate(result.output)
    assert len(preflight.understood) == 2
    assert len(preflight.assumptions) == 1
    assert len(preflight.questions) == 1
    assert preflight.questions[0].question
    assert preflight.questions[0].suggestion
    assert "Exportar listado" in preflight.understood[0]
    assert "submit_preflight" in _tool_names(seen)


def test_report_roles_list_what_they_did_and_factory_works(tmp_path: Path) -> None:
    wt = _worktree(tmp_path)
    seen: list[Progress] = []
    harness = DemoHarness(_deps(tmp_path, seen))
    harness.run(_request(
        wt, output=Output.REPORT, role="build", access=Access.WRITE,
        task=_ticket("Agregar saludo"),
        session_id="report-build",
    ))
    for role in ("architect", "product", "design", "release"):
        start = len(seen)
        result = harness.run(_request(
            wt, output=Output.REPORT, role=role,
            task=_ticket("Agregar saludo"),
            session_id=f"report-{role}",
        ))
        assert result.status is Status.OK, role
        report = Report.model_validate(result.output)
        assert report.summary
        assert report.files_changed == [
            "demo/agregar-saludo.md", "demo/agregar_saludo.py",
        ]
        assert "git_diff" in _tool_names(seen[start:]), role
        assert "submit_report" in _tool_names(seen[start:]), role

    factory_demo = create("p", {}, _deps(tmp_path, []))
    assert isinstance(factory_demo, DemoHarness)
    assert factory_demo.name == "demo"
    capabilities = factory_demo.capabilities()
    assert isinstance(capabilities, Capabilities)
    assert capabilities.enforces_access and capabilities.sandboxed
    assert capabilities.resume and capabilities.usage
    assert capabilities.max_access is Access.WRITE
    loaded = load_harness("factory_graph.harness.demo:create", "p", {}, _deps(tmp_path, []))
    assert isinstance(loaded, DemoHarness)


def test_split_tag_only_counts_in_the_ticket_title_line(tmp_path: Path) -> None:
    wt = _worktree(tmp_path)
    seen: list[Progress] = []
    harness = DemoHarness(_deps(tmp_path, seen))
    child = _ticket(
        "Parte 1: Tarea enorme",
        "Parte 1 del pedido.\n\n--\n"
        "Subticket 1 of 2 of ticket t-parent (Tarea enorme [split]), split because:\n"
        "Es muy grande.",
    )
    result = harness.run(_request(
        wt, output=Output.PLAN, role="lead",
        task=child, session_id="child-plan",
    ))
    assert result.status is Status.OK
    plan = Plan.model_validate(result.output)
    assert plan.split is None
    assert plan.build_task

    parent = harness.run(_request(
        wt, output=Output.PLAN, role="lead",
        task=_ticket("Tarea enorme [split]"),
        session_id="parent-plan",
    ))
    assert parent.status is Status.OK
    parent_plan = Plan.model_validate(parent.output)
    assert parent_plan.split is not None
    assert parent_plan.split.reason


def test_faster_tag_is_detected_in_a_check_command_in_the_full_task(
    tmp_path: Path,
) -> None:
    wt = _worktree(tmp_path)
    seen: list[Progress] = []
    harness = DemoHarness(_deps(tmp_path, seen))
    task = _ticket(
        "Arreglar el chequeo",
        "Checks failed:\nsleep 30 # [faster]\n\nProduce a diagnosis.",
    )
    result = harness.run(_request(
        wt, output=Output.DIAGNOSIS, role="diagnose",
        task=task, session_id="diagnose-faster",
    ))
    assert result.status is Status.OK
    diagnosis = Diagnosis.model_validate(result.output)
    assert diagnosis.checks == ["test -f README.md"]
    assert diagnosis.checks_note
