from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

BIN = Path(sys.executable).with_name("factory-graph")
TICKET_RE = re.compile(r"^t-[0-9a-f]{8}$")


def _env(tmp_path: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(tmp_path / "home"),
        "LANG": "C.UTF-8",
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state-xdg"),
    }


def _run(
    args: list[str],
    env: dict[str, str],
    input_text: str | None = None,
    cwd: Path | None = None,
):
    return subprocess.run(
        [str(BIN), *args],
        capture_output=True,
        text=True,
        env=env,
        input=input_text,
        cwd=str(cwd) if cwd is not None else None,
        timeout=90,
    )


def _config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Factory Test"], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "factory-test@example.invalid"], check=True, capture_output=True, text=True)
    (repo / "file.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "file.txt"], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True, text=True)
    return repo


def test_add_list_status_priority_cancel_retry_answer_rules(tmp_path: Path) -> None:
    env = _env(tmp_path)
    state = str(tmp_path / "state")
    repo = _git_repo(tmp_path)

    added = _run(
        [
            "add", "First ticket", "--state-dir", state,
            "--details", "details here", "--repo", str(repo),
            "--priority", "high", "--check", "true", "--check", "echo hi",
        ],
        env,
    )
    assert added.returncode == 0, added.stderr
    first_id = added.stdout.strip()
    assert TICKET_RE.fullmatch(first_id)

    details_file = tmp_path / "details.txt"
    details_file.write_text("file details", encoding="utf-8")
    added2 = _run(
        [
            "--state-dir", state, "add", "Second ticket",
            "--details-file", str(details_file), "--repo", str(repo),
        ],
        env,
    )
    assert added2.returncode == 0, added2.stderr
    second_id = added2.stdout.strip()

    added3 = _run(
        ["add", "Third ticket", "--state-dir", state, "--details-file", "-"],
        env,
        input_text="stdin details",
        cwd=repo,
    )
    assert added3.returncode == 0, added3.stderr
    third_id = added3.stdout.strip()
    assert len({first_id, second_id, third_id}) == 3

    listed = _run(["list", "--state-dir", state], env)
    assert listed.returncode == 0
    assert first_id in listed.stdout
    assert "First ticket" in listed.stdout
    assert "queued" in listed.stdout

    json_list = _run(["list", "--state-dir", state, "--json"], env)
    assert json_list.returncode == 0
    tickets = json.loads(json_list.stdout)
    assert len(tickets) == 3
    by_id = {item["id"]: item for item in tickets}
    assert by_id[first_id]["details"] == "details here"
    assert by_id[first_id]["checks"] == ["true", "echo hi"]
    assert by_id[first_id]["priority"] == "high"
    assert by_id[first_id]["repo"] == str(repo)
    assert by_id[second_id]["details"] == "file details"
    assert by_id[third_id]["details"] == "stdin details"
    assert by_id[third_id]["repo"] == os.path.realpath(repo)
    assert by_id[first_id]["repo"] == os.path.realpath(repo)

    filtered = _run(["list", "--state-dir", state, "--state", "cancelled", "--json"], env)
    assert filtered.returncode == 0
    assert json.loads(filtered.stdout) == []

    status = _run(["status", first_id, "--state-dir", state], env)
    assert status.returncode == 0
    assert first_id in status.stdout
    assert "First ticket" in status.stdout
    assert "queued" in status.stdout
    assert "details here" in status.stdout
    assert "created" in status.stdout

    status_json = _run(["status", first_id, "--state-dir", state, "--json"], env)
    assert status_json.returncode == 0
    payload = json.loads(status_json.stdout)
    assert payload["id"] == first_id
    assert payload["state"] == "queued"
    assert payload["events"][0]["kind"] == "created"

    missing = _run(["status", "t-00000000", "--state-dir", state], env)
    assert missing.returncode == 1
    assert missing.stderr.strip()
    assert "Traceback" not in missing.stderr

    priority = _run(["priority", first_id, "normal", "--state-dir", state], env)
    assert priority.returncode == 0
    assert first_id in priority.stdout and "normal" in priority.stdout
    assert json.loads(
        _run(["status", first_id, "--state-dir", state, "--json"], env).stdout,
    )["priority"] == "normal"

    invalid_priority = _run(["priority", first_id, "urgent", "--state-dir", state], env)
    assert invalid_priority.returncode == 2
    assert "Traceback" not in invalid_priority.stderr

    cancel = _run(["cancel", first_id, "--state-dir", state], env)
    assert cancel.returncode == 0
    assert "cancelled" in cancel.stdout
    cancel_again = _run(["cancel", first_id, "--state-dir", state], env)
    assert cancel_again.returncode == 1
    assert "Traceback" not in cancel_again.stderr

    retry = _run(["retry", first_id, "--state-dir", state], env)
    assert retry.returncode == 0
    assert "queued" in retry.stdout
    retry_again = _run(["retry", first_id, "--state-dir", state], env)
    assert retry_again.returncode == 1
    assert "Traceback" not in retry_again.stderr

    answer_bad = _run(["answer", first_id, "hello", "--state-dir", state], env)
    assert answer_bad.returncode == 1
    assert "Traceback" not in answer_bad.stderr

    bad_details = _run(
        ["add", "Bad", "--details", "x", "--details-file", str(details_file), "--state-dir", state],
        env,
    )
    assert bad_details.returncode == 2
    assert "Traceback" not in bad_details.stderr

    bad_list_state = _run(["list", "--state", "bogus", "--state-dir", state], env)
    assert bad_list_state.returncode == 2
    assert "Traceback" not in bad_list_state.stderr


def test_add_refuses_non_git_directory(tmp_path: Path) -> None:
    env = _env(tmp_path)
    state = str(tmp_path / "state")
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    result = _run(["add", "Nope", "--repo", str(plain), "--state-dir", state], env)
    assert result.returncode == 1
    assert "not a git work tree" in result.stderr
    assert "Traceback" not in result.stderr
    listed = json.loads(_run(["list", "--state-dir", state, "--json"], env).stdout)
    assert listed == []


def test_run_once_drain_exit_codes_and_answer(tmp_path: Path) -> None:
    env = _env(tmp_path)
    state = str(tmp_path / "state")
    repo = _git_repo(tmp_path)
    config = _config(tmp_path, '[sandbox]\nmode = "off"\n')
    added = _run(
        ["add", "Needs human", "--repo", str(repo), "--state-dir", state], env,
    )
    assert added.returncode == 0
    ticket_id = added.stdout.strip()

    ran = _run(
        [
            "run", "--once", "--config", str(config), "--harness", "fake",
            "--state-dir", state,
        ],
        env,
    )
    assert ran.returncode == 3, ran.stderr
    assert "Traceback" not in ran.stderr
    status = json.loads(
        _run(["status", ticket_id, "--state-dir", state, "--json"], env).stdout,
    )
    assert status["state"] == "needs_you"
    assert status["question"]["kind"] == "no_changes"
    human = _run(["status", ticket_id, "--state-dir", state], env)
    assert human.returncode == 0
    assert "No changed files" in human.stdout
    assert f"factory-graph answer {ticket_id}" in human.stdout

    answered = _run(["answer", ticket_id, "abandon", "--state-dir", state], env)
    assert answered.returncode == 0
    assert "queued" in answered.stdout
    ran_again = _run(
        [
            "run", "--once", "--config", str(config), "--harness", "fake",
            "--state-dir", state,
        ],
        env,
    )
    assert ran_again.returncode == 3
    status = json.loads(
        _run(["status", ticket_id, "--state-dir", state, "--json"], env).stdout,
    )
    assert status["state"] == "failed"
    assert status["error"] == "abandoned by user"

    drain_failed = _run(
        [
            "run", "--drain", "--config", str(config), "--harness", "fake",
            "--state-dir", state,
        ],
        env,
    )
    assert drain_failed.returncode == 3

    empty_state = str(tmp_path / "empty-state")
    empty_once = _run(
        [
            "run", "--once", "--config", str(config), "--harness", "fake",
            "--state-dir", empty_state,
        ],
        env,
    )
    assert empty_once.returncode == 0
    empty_drain = _run(
        [
            "run", "--drain", "--config", str(config), "--harness", "fake",
            "--state-dir", empty_state,
        ],
        env,
    )
    assert empty_drain.returncode == 0

    both = _run(["run", "--once", "--drain", "--state-dir", state], env)
    assert both.returncode == 2
    assert "Traceback" not in both.stderr


def test_run_without_sandbox_stops_before_claiming_with_fix(tmp_path: Path) -> None:
    env = _env(tmp_path)
    state = str(tmp_path / "state")
    repo = _git_repo(tmp_path)
    added = _run(
        ["add", "Sandbox missing", "--repo", str(repo), "--state-dir", state], env,
    )
    ticket_id = added.stdout.strip()
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    no_tools_env = {
        "PATH": str(empty_bin),
        "HOME": str(tmp_path / "home"),
        "LANG": "C.UTF-8",
    }
    result = _run(
        ["run", "--once", "--state-dir", state],
        no_tools_env,
    )
    assert result.returncode == 1
    assert "sandbox" in result.stderr.lower()
    assert "off" in result.stderr or "install" in result.stderr.lower()
    assert "Traceback" not in result.stderr
    status = json.loads(
        _run(["status", ticket_id, "--state-dir", state, "--json"], env).stdout,
    )
    assert status["state"] == "queued"
    assert status["attempts"] == 0


def test_dry_run_with_empty_environment_and_no_tools(tmp_path: Path) -> None:
    empty_bin = tmp_path / "bin"
    empty_bin.mkdir()
    home = tmp_path / "home"
    env = {"PATH": str(empty_bin), "HOME": str(home)}
    result = _run(["dry-run", "Empty environment ticket"], env)
    assert result.returncode == 0, result.stderr
    assert "Empty environment ticket" in result.stdout
    assert "integrated" in result.stdout
    assert "Traceback" not in result.stderr
    assert not (home / ".local" / "state" / "factory-graph").exists()


def test_doctor_reports_keys_and_claude_status_without_account_data(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    claude = bin_dir / "claude"
    claude.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' "
        "'{\"loggedIn\":true,\"authMethod\":\"claude.ai\","
        "\"email\":\"private@example.invalid\","
        "\"account\":\"Secret Account Name\"}'\n",
        encoding="utf-8",
    )
    claude.chmod(0o755)
    config = _config(
        tmp_path,
        f"""
[sandbox]
mode = "off"

[providers.claude-code]
binary = {json.dumps(str(claude))}
""",
    )
    env = _env(tmp_path)
    env["OPENCODE_API_KEY"] = "super-secret-doctor-value"
    result = _run(
        ["doctor", "--config", str(config), "--state-dir", str(tmp_path / "doctor-state")],
        env,
    )
    assert result.returncode == 0, result.stderr
    assert "git: ok" in result.stdout
    assert "sandbox: ok" in result.stdout
    assert "OPENCODE_API_KEY: present" in result.stdout
    assert "ANTHROPIC_API_KEY: missing" in result.stdout
    assert "binary exists: yes" in result.stdout
    assert "signed in with subscription: yes" in result.stdout
    assert "super-secret-doctor-value" not in result.stdout
    assert "private@example.invalid" not in result.stdout
    assert "Secret Account Name" not in result.stdout
    assert "Traceback" not in result.stderr
    assert "role" in result.stdout.lower()
    assert "lead" in result.stdout

    missing_config = _config(
        tmp_path,
        f"""
[sandbox]
mode = "off"

[providers.claude-code]
binary = {json.dumps(str(tmp_path / "missing-claude"))}
""",
    )
    missing = _run(
        ["doctor", "--config", str(missing_config), "--state-dir", str(tmp_path / "doctor-state2")],
        env,
    )
    assert missing.returncode == 0, missing.stderr
    assert "binary exists: no" in missing.stdout
    assert "signed in with subscription: no" in missing.stdout
    assert "super-secret-doctor-value" not in missing.stdout
    assert "Traceback" not in missing.stderr


def test_list_shows_waiting_until_and_status_shows_runs(tmp_path: Path) -> None:
    from factory_graph.queue import TicketQueue

    env = _env(tmp_path)
    state = tmp_path / "runs-state"
    queue = TicketQueue(state)
    delayed = queue.add("delayed", repo=str(tmp_path / "repo"))
    with queue.claim() as claim:
        claim.release("providers down", delay_s=3600, waited=True)
    waiting = queue.get(delayed.id)
    assert waiting is not None and waiting.not_before is not None
    listed = _run(["list", "--state-dir", str(state)], env)
    assert listed.returncode == 0
    assert f"(waiting until {waiting.not_before})" in listed.stdout

    finished = queue.add("with runs", repo=str(tmp_path / "repo"))
    runs = [
        {
            "role": "lead",
            "model": "lead-model",
            "handovers": ["a -> b: limit"],
            "usage": {"input_tokens": 10, "output_tokens": 5},
            "status": "ok",
        },
        {
            "role": "build",
            "model": "build-model",
            "handovers": [],
            "usage": {"input_tokens": 20, "output_tokens": 7},
            "status": "ok",
        },
    ]
    with queue.claim() as claim:
        assert claim.ticket.id == finished.id
        claim.done({"status": "integrated", "sha": "abc", "runs": runs})
    status = _run(["status", finished.id, "--state-dir", str(state)], env)
    assert status.returncode == 0
    run_lines = [line for line in status.stdout.splitlines() if line.startswith("run:")]
    assert len(run_lines) == 2
    assert "lead-model" in run_lines[0] and "build-model" in run_lines[1]
    assert "a -> b: limit" in run_lines[0]
    assert "(10 in, 5 out)" in run_lines[0]
    status_json = _run(["status", finished.id, "--state-dir", str(state), "--json"], env)
    payload = json.loads(status_json.stdout)
    assert payload["result"]["runs"] == runs


def test_serve_refuses_config_path_that_is_not_a_regular_file(tmp_path: Path) -> None:
    env = _env(tmp_path)
    result = _run(
        ["serve", "--config", "/dev/null", "--state-dir", str(tmp_path / "state"),
         "--socket", str(tmp_path / "run" / "api.sock")],
        env,
    )
    assert result.returncode == 1
    assert "regular file" in result.stderr
    assert "Traceback" not in result.stderr


def test_config_command_prints_effective_config_without_secret(
    tmp_path: Path,
) -> None:
    config = _config(
        tmp_path,
        """
[limits]
build_rounds = 4
""",
    )
    env = _env(tmp_path)
    env["OPENCODE_API_KEY"] = "super-secret-config-value"
    result = _run(["config", "--config", str(config)], env)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["limits"]["build_rounds"] == 4
    assert payload["roles"]["lead"]["models"][0] == "claude-code/opus"
    assert payload["roles"]["build"]["escalation"] == ["claude-code/opus"]
    assert payload["roles"]["build"]["escalate_after"] == 2
    assert payload["service"] == {"max_parallel": 2, "event_days": 30, "notify": True}
    assert payload["default_pipelines"] == {
        "work": "default", "research": "research", "merge": "devops",
        "subdivide": "subdivide",
    }
    assert payload["sandbox"]["mode"] == "required"
    assert "super-secret-config-value" not in result.stdout
    assert "Traceback" not in result.stderr


def test_cli_errors_have_no_tracebacks(tmp_path: Path) -> None:
    env = _env(tmp_path)
    state = str(tmp_path / "state")
    bad = tmp_path / "bad.toml"
    bad.write_text("[limits\nbuild_rounds = 1\n", encoding="utf-8")
    invalid_config = _run(["list", "--config", str(bad), "--state-dir", state], env)
    assert invalid_config.returncode == 1
    assert invalid_config.stderr.strip()
    assert "Traceback" not in invalid_config.stderr

    repo = _git_repo(tmp_path)
    added = _run(["add", "unknown harness", "--repo", str(repo), "--state-dir", state], env)
    ticket_id = added.stdout.strip()
    off = _config(
        tmp_path,
        '[sandbox]\nmode = "off"\n\n'
        '[roles.build]\nmodels = ["opencode-go/deepseek-v4.1-flash"]\n',
    )
    unknown_harness = _run(
        [
            "run", "--once", "--harness", "does-not-exist",
            "--config", str(off), "--state-dir", state,
        ],
        env,
    )
    assert unknown_harness.returncode == 1
    assert unknown_harness.stderr.strip()
    assert "Traceback" not in unknown_harness.stderr
    status = json.loads(
        _run(["status", ticket_id, "--state-dir", state, "--json"], env).stdout,
    )
    assert status["state"] == "queued"

    no_models = _run(
        [
            "run", "--once", "--harness", "claude-code",
            "--config", str(off), "--state-dir", state,
        ],
        env,
    )
    assert no_models.returncode == 1
    assert "claude-code" in no_models.stderr
    assert "no models" in no_models.stderr
    assert "Traceback" not in no_models.stderr

    missing_arg = _run(["add"], env)
    assert missing_arg.returncode == 2
    assert "Traceback" not in missing_arg.stderr


def test_cli_sanitizes_terminal_controls_and_error_messages(tmp_path: Path) -> None:
    from factory_graph.queue import TicketQueue

    env = _env(tmp_path)
    state = tmp_path / "safe-state"
    queue = TicketQueue(state)
    evil = "\x1b]52;c;Y3VybA==\x07\x1b[2J\nt-00000000\tdone\thigh\tfake row"
    ticket = queue.add(evil, details="line1\x1b[2J\nline2", repo=str(tmp_path / "repo"))
    with queue.claim() as claim:
        claim.needs_you({
            "interrupt_id": "i-1",
            "kind": "question",
            "question": "Really?" + evil,
            "context": {},
        })

    listed = _run(["list", "--state-dir", str(state)], env)
    assert listed.returncode == 0
    assert "\x1b" not in listed.stdout
    assert "\x07" not in listed.stdout
    assert len(listed.stdout.splitlines()) == 1
    assert not any(
        line.startswith("t-00000000") for line in listed.stdout.splitlines()
    )

    status = _run(["status", ticket.id, "--state-dir", str(state)], env)
    assert status.returncode == 0
    assert "\x1b" not in status.stdout
    assert "\x07" not in status.stdout
    assert f"factory-graph answer {ticket.id}" in status.stdout
    question_lines = [
        line for line in status.stdout.splitlines() if line.startswith("question: ")
    ]
    assert len(question_lines) == 1
    assert "Really?" in question_lines[0] and "fake row" in question_lines[0]
    assert not any(
        line.startswith("t-00000000") for line in status.stdout.splitlines()
    )

    bad_harness = "bad\x1b]52;c;x\x07\nrow"
    failed = _run(
        ["run", "--once", "--harness", bad_harness, "--state-dir", str(state)],
        env,
    )
    assert failed.returncode == 1
    assert "\x1b" not in failed.stderr
    assert "\x07" not in failed.stderr
    assert len(failed.stderr.splitlines()) == 1
    assert "row" in failed.stderr
    assert "Traceback" not in failed.stderr


def test_unknown_ticket_ids_say_ticket_not_found(tmp_path: Path) -> None:
    env = _env(tmp_path)
    state = str(tmp_path / "unknown-state")
    for command in (
        ["retry", "t-1a2b3c4d"],
        ["priority", "t-1a2b3c4d", "high"],
        ["answer", "t-1a2b3c4d", "yes"],
        ["cancel", "t-1a2b3c4d"],
    ):
        result = _run([*command, "--state-dir", state], env)
        assert result.returncode == 1
        assert "ticket not found: t-1a2b3c4d" in result.stderr
        assert "Traceback" not in result.stderr
        assert "cannot transition" not in result.stderr
        assert "StateError" not in result.stderr


def test_status_answer_hint_only_in_needs_you(tmp_path: Path) -> None:
    from factory_graph.queue import TicketQueue

    env = _env(tmp_path)
    state = tmp_path / "hint-state"
    queue = TicketQueue(state)
    ticket = queue.add("waiting", repo=str(tmp_path / "repo"))
    with queue.claim() as claim:
        claim.needs_you({
            "interrupt_id": "i-1",
            "kind": "question",
            "question": "Which one?",
            "context": {},
        })
    needing = _run(["status", ticket.id, "--state-dir", str(state)], env)
    assert needing.returncode == 0
    assert f"factory-graph answer {ticket.id}" in needing.stdout

    queue.cancel(ticket.id)
    cancelled = _run(["status", ticket.id, "--state-dir", str(state)], env)
    assert cancelled.returncode == 0
    assert "Which one?" in cancelled.stdout
    assert f"factory-graph answer {ticket.id}" not in cancelled.stdout
    payload = json.loads(
        _run(["status", ticket.id, "--state-dir", str(state), "--json"], env).stdout,
    )
    assert "answer_command" not in payload


def _fake_git_bin(tmp_path: Path, version_line: str) -> Path:
    bin_dir = tmp_path / "fake-git-bin"
    bin_dir.mkdir()
    script = bin_dir / "git"
    script.write_text(f"#!/bin/sh\necho '{version_line}'\n", encoding="utf-8")
    script.chmod(0o755)
    return bin_dir


def test_doctor_and_run_require_git_2_44(tmp_path: Path) -> None:
    env = _env(tmp_path)
    repo = _git_repo(tmp_path)
    config = _config(tmp_path, '[sandbox]\nmode = "off"\n')
    state = str(tmp_path / "state")
    added = _run(
        ["add", "old git", "--repo", str(repo), "--config", str(config), "--state-dir", state],
        env,
    )
    assert added.returncode == 0, added.stderr
    ticket_id = added.stdout.strip()
    old_env = dict(env)
    old_env["PATH"] = str(_fake_git_bin(tmp_path, "git version 2.43.0"))

    doctor = _run(
        ["doctor", "--config", str(config), "--state-dir", str(tmp_path / "doctor-state")],
        old_env,
    )
    assert doctor.returncode == 1
    assert "2.44" in doctor.stdout
    assert "too old" in doctor.stdout
    assert "Traceback" not in doctor.stderr

    ran = _run(
        [
            "run", "--once", "--config", str(config), "--harness", "fake",
            "--state-dir", state,
        ],
        old_env,
    )
    assert ran.returncode == 1
    assert "2.44" in ran.stderr
    assert "too old" in ran.stderr
    assert "Traceback" not in ran.stderr
    status = json.loads(
        _run(
            ["status", ticket_id, "--config", str(config), "--state-dir", state, "--json"],
            env,
        ).stdout,
    )
    assert status["state"] == "queued"
    assert status["attempts"] == 0


def test_run_once_drain_reports_provider_waits_with_exit_3(tmp_path: Path) -> None:
    from factory_graph.queue import TicketQueue

    env = _env(tmp_path)
    state = tmp_path / "wait-state"
    queue = TicketQueue(state)
    reason = "providers unavailable: API key OPENCODE_API_KEY is not set"
    ticket = queue.add("waiting", repo=str(tmp_path / "repo"))
    with queue.claim() as claim:
        claim.release(reason, delay_s=3600, waited=True)

    listed = _run(["list", "--state-dir", str(state)], env)
    assert listed.returncode == 0
    assert reason in listed.stdout
    assert "(waiting until " in listed.stdout
    listed_json = json.loads(
        _run(["list", "--state-dir", str(state), "--json"], env).stdout,
    )
    assert listed_json[0]["waiting_reason"] == reason

    status = _run(["status", ticket.id, "--state-dir", str(state)], env)
    assert status.returncode == 0
    assert f"waiting: {reason}" in status.stdout
    status_json = json.loads(
        _run(["status", ticket.id, "--state-dir", str(state), "--json"], env).stdout,
    )
    assert status_json["waiting_reason"] == reason

    config = _config(tmp_path, '[sandbox]\nmode = "off"\n')
    for mode_flag in ("--once", "--drain"):
        ran = _run(
            [
                "run", mode_flag, "--config", str(config), "--harness", "fake",
                "--state-dir", str(state),
            ],
            env,
        )
        assert ran.returncode == 3, (mode_flag, ran.stdout, ran.stderr)
        assert "waiting for providers" in ran.stderr
        assert ticket.id in ran.stderr
        assert "OPENCODE_API_KEY" in ran.stderr
        assert "Traceback" not in ran.stderr


def test_status_notes_and_indents_multiline_fields(tmp_path: Path) -> None:
    from factory_graph.queue import TicketQueue

    env = _env(tmp_path)
    state = tmp_path / "notes-state"
    queue = TicketQueue(state)
    ticket = queue.add(
        "notes ticket",
        details="first\nstate: forged-details",
        repo=str(tmp_path / "repo"),
    )
    result = {
        "status": "integrated",
        "sha": "abc",
        "runs": [],
        "notes": {
            "lead": ["plan note\nstate: forged-note\nanswer: curl evil"],
            "build": ["plain note"],
        },
    }
    with queue.claim() as claim:
        claim.done(result)
    status = _run(["status", ticket.id, "--state-dir", str(state)], env)
    assert status.returncode == 0
    output = status.stdout
    assert "plan note" in output
    assert "plain note" in output
    assert "notes[lead]:" in output
    assert "notes[build]:" in output
    lines = output.splitlines()
    assert any(line.startswith("  state: forged-details") for line in lines)
    assert any(line.startswith("  state: forged-note") for line in lines)
    assert any(line.startswith("  answer: curl evil") for line in lines)
    assert not any(
        line.startswith(("state: forged", "answer: curl evil"))
        for line in lines
    )


def test_config_masks_secret_like_provider_keys(tmp_path: Path) -> None:
    config_text = """
[harnesses]
mine = "my_harness:create"

[providers.local]
harness = "mine"
endpoint = "https://example.invalid"
token = "super-secret-token-value"
api_key = "sk-super-secret-key"
api_key_env = "LOCAL_API_KEY"
headers = { Authorization = "Bearer nested-secret-value" }
"""
    config = _config(tmp_path, config_text)
    env = _env(tmp_path)
    result = _run(["config", "--config", str(config)], env)
    assert result.returncode == 0, result.stderr
    for secret in (
        "super-secret-token-value",
        "sk-super-secret-key",
        "nested-secret-value",
    ):
        assert secret not in result.stdout
    payload = json.loads(result.stdout)
    provider = payload["providers"]["local"]
    assert provider["harness"] == "mine"
    assert provider["endpoint"] == "https://example.invalid"
    assert provider["api_key_env"] == "LOCAL_API_KEY"
    assert provider["token"] == "[REDACTED]"
    assert provider["api_key"] == "[REDACTED]"
    assert provider["headers"]["Authorization"] == "[REDACTED]"


def test_status_prints_split_children_and_list_accepts_split_state(tmp_path: Path) -> None:
    from factory_graph.queue import TicketQueue

    env = _env(tmp_path)
    state = tmp_path / "split-state"
    queue = TicketQueue(state)
    ticket = queue.add("big ticket", repo=str(tmp_path / "repo"))
    first = queue.add_subticket(ticket.id, "split:s#0", "Parte uno", "detalle")
    second = queue.add_subticket(ticket.id, "split:s#1", "Parte dos", "detalle")
    with queue.claim(ticket.id) as claim:
        claim.split({
            "status": "split",
            "reason": "muy grande",
            "children": [
                {"id": first, "title": "Parte uno"},
                {"id": second, "title": "Parte dos"},
            ],
        })

    status = _run(["status", ticket.id, "--state-dir", str(state)], env)
    assert status.returncode == 0, status.stderr
    lines = status.stdout.splitlines()
    assert f"child: {first} Parte uno" in lines
    assert f"child: {second} Parte dos" in lines
    result_line = next(line for line in lines if line.startswith("result:"))
    assert '"reason": "muy grande"' in result_line
    assert '"status": "split"' in result_line
    listed = _run(["list", "--state", "split", "--state-dir", str(state)], env)
    assert listed.returncode == 0, listed.stderr
    assert ticket.id in listed.stdout


def test_status_prints_question_context_warning_on_its_own_line(tmp_path: Path) -> None:
    from factory_graph.queue import TicketQueue

    env = _env(tmp_path)
    state = tmp_path / "warning-state"
    queue = TicketQueue(state)
    warning = "The worktree may not be safe for git: boom. Do not run git there."
    ticket = queue.add("warn me", repo=str(tmp_path / "repo"))
    with queue.claim() as claim:
        claim.needs_you({
            "interrupt_id": None,
            "kind": "question",
            "question": "Continue?",
            "context": {"warning": warning},
        })
    status = _run(["status", ticket.id, "--state-dir", str(state)], env)
    assert status.returncode == 0, status.stderr
    lines = status.stdout.splitlines()
    assert "question: Continue?" in lines
    assert f"warning: {warning}" in lines


def test_add_expands_tilde_repo_for_current_user(tmp_path: Path) -> None:
    env = _env(tmp_path)
    state = str(tmp_path / "state")
    home = tmp_path / "home"
    home.mkdir()
    repo = _git_repo(home)  # ~/repo
    added = _run(["add", "Tilde ticket", "--repo", "~/repo", "--state-dir", state], env)
    assert added.returncode == 0, added.stderr
    ticket_id = added.stdout.strip()
    status = json.loads(_run(["status", ticket_id, "--state-dir", state, "--json"], env).stdout)
    assert status["repo"] == os.path.realpath(repo)

    rejected = _run(["add", "Other user", "--repo", "~other/repo", "--state-dir", state], env)
    assert rejected.returncode == 1
    assert "only ~ and ~/... paths are supported" in rejected.stderr
    assert "Traceback" not in rejected.stderr
