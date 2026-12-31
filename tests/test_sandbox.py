import os
import shlex
import shutil
import socket
import time
from pathlib import Path

import pytest

from factory_graph import sandbox as sandbox_module
from factory_graph.contracts import Access
from factory_graph.proc import ProcResult
from factory_graph.sandbox import CHILD_ENV, SandboxRunner, SandboxSettings

BWRAP_MISSING = shutil.which("bwrap") is None
needs_bwrap = pytest.mark.skipif(BWRAP_MISSING, reason="bubblewrap (bwrap) is not installed")


def _make_runner(tmp_path, *, mode="required", network=False, extra_ro_paths=(),
                 command_timeout_s=20, max_output_chars=30_000, redact=None,
                 worktree_name="wt", bwrap="bwrap"):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    worktree = tmp_path / worktree_name
    worktree.mkdir(exist_ok=True)
    gitfile = worktree / ".git"
    if not gitfile.exists():
        gitfile.write_text("gitdir: /nonexistent/main-repo/.git/worktrees/t\n")
    settings = SandboxSettings(
        mode=mode,
        network=network,
        extra_ro_paths=tuple(extra_ro_paths),
        command_timeout_s=command_timeout_s,
        max_output_chars=max_output_chars,
    )
    runner = SandboxRunner(settings, state, redact, bwrap=bwrap)
    return runner, worktree, state


@needs_bwrap
def test_cannot_read_home_state_dir_or_main_repo(tmp_path, monkeypatch):
    host_home = tmp_path / "host-home"
    host_home.mkdir()
    monkeypatch.setenv("HOME", str(host_home))
    runner, worktree, state = _make_runner(tmp_path)
    state_secret = state / "secret.txt"
    state_secret.write_text("STATE-SECRET-DATA\n")
    home_secret = host_home / "secret.txt"
    home_secret.write_text("HOME-SECRET-DATA\n")
    repo = tmp_path / "main-repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "config").write_text("token = REPO-SECRET-TOKEN\n")
    for target, secret in ((home_secret, "HOME-SECRET-DATA"),
                           (state_secret, "STATE-SECRET-DATA"),
                           (repo / ".git" / "config", "REPO-SECRET-TOKEN")):
        result = runner.run(f"cat {shlex.quote(str(target))}", worktree, Access.WRITE, 10)
        assert result.exit_code != 0, target
        assert secret not in result.output


@needs_bwrap
def test_cannot_write_outside_worktree(tmp_path):
    runner, worktree, state = _make_runner(tmp_path)
    outside = tmp_path / "outside.txt"
    for command in (
        f"echo BAD > {shlex.quote(str(outside))}",
        "echo BAD > ../sibling.txt",
        f"echo BAD > {shlex.quote(str(state))}/x",
        "echo BAD > /usr/evil",
    ):
        result = runner.run(command, worktree, Access.WRITE, 10)
        assert result.exit_code != 0, (command, result.output)
    assert not outside.exists()
    assert not (state / "x").exists()
    assert not (tmp_path / "sibling.txt").exists()


@needs_bwrap
def test_no_network_by_default(tmp_path):
    runner, worktree, _ = _make_runner(tmp_path)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    try:
        code = (
            "import socket; s=socket.socket(); s.settimeout(2); "
            f"s.connect(('127.0.0.1', {port})); print('NETWORK-' + 'REACHED')"
        )
        result = runner.run(f"python3 -c {shlex.quote(code)}", worktree, Access.WRITE, 10)
        assert result.exit_code != 0
        assert "NETWORK-REACHED" not in result.output
    finally:
        listener.close()


@needs_bwrap
def test_environment_is_allowlisted_and_parent_proc_hidden(tmp_path, monkeypatch):
    runner, worktree, _ = _make_runner(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-SUPERSECRET-123456")
    monkeypatch.setenv("OPENCODE_API_KEY", "oc-SUPERSECRET-abcdef")
    parent_pid = os.getpid()
    result = runner.run(
        f"env; cat /proc/{parent_pid}/environ 2>/dev/null || true",
        worktree, Access.WRITE, 10,
    )
    assert result.exit_code == 0
    assert "SUPERSECRET" not in result.output
    allowed = set(CHILD_ENV) | {"PWD", "SHLVL", "_"}
    env_names = {line.split("=", 1)[0] for line in result.output.splitlines() if "=" in line}
    assert env_names <= allowed
    assert "HOME=/tmp/home" in result.output
    assert "CI=1" in result.output
    assert "ANTHROPIC_API_KEY" not in result.output
    assert "OPENCODE_API_KEY" not in result.output


@needs_bwrap
def test_git_file_cannot_be_changed_removed_or_replaced(tmp_path):
    runner, worktree, _ = _make_runner(tmp_path)
    original = (worktree / ".git").read_text()
    attempts = [
        "printf evil >> .git",
        "rm -f .git",
        "printf 'gitdir: /evil\\n' > .git.tmp && mv -f .git.tmp .git",
        "mv .git moved.git",
        "ln -s /tmp/evil .git.new && mv -f .git.new .git",
    ]
    for command in attempts:
        result = runner.run(command, worktree, Access.WRITE, 10)
        assert result.exit_code != 0, (command, result.output)
        assert (worktree / ".git").read_text() == original
    assert not (worktree / "moved.git").exists()


@needs_bwrap
def test_verify_discards_all_writes(tmp_path):
    runner, worktree, _ = _make_runner(tmp_path)
    (worktree / "keep.txt").write_text("original\n")
    (worktree / "doomed.txt").write_text("still here\n")
    command = (
        "set -e; echo new > added.txt; echo changed > keep.txt; rm -f doomed.txt; "
        "mkdir -p sub; echo nested > sub/f; "
        "test \"$(cat keep.txt)\" = changed; test -f added.txt; test ! -e doomed.txt"
    )
    result = runner.run(command, worktree, Access.VERIFY, 10)
    assert result.exit_code == 0, result.output
    assert not (worktree / "added.txt").exists()
    assert not (worktree / "sub").exists()
    assert (worktree / "doomed.txt").read_text() == "still here\n"
    assert (worktree / "keep.txt").read_text() == "original\n"
    assert (worktree / ".git").read_text().startswith("gitdir: ")


@needs_bwrap
def test_background_process_does_not_survive(tmp_path):
    runner, worktree, _ = _make_runner(tmp_path)
    start = time.monotonic()
    result = runner.run(
        "(sleep 0.5; echo ALIVE > bg_marker) & echo started",
        worktree, Access.WRITE, 10,
    )
    assert result.exit_code == 0
    assert time.monotonic() - start < 4
    time.sleep(1.2)
    assert not (worktree / "bg_marker").exists()


@needs_bwrap
def test_timeout_kills_and_reports(tmp_path):
    runner, worktree, _ = _make_runner(tmp_path, command_timeout_s=1)
    start = time.monotonic()
    result = runner.run("sleep 30", worktree, Access.WRITE, 1)
    assert result.exit_code is None
    assert result.timed_out is True
    assert time.monotonic() - start < 8


@needs_bwrap
def test_output_is_capped_redacted_and_keeps_both_ends(tmp_path):
    secret = "TOP-SECRET-TOKEN-999"
    runner, worktree, _ = _make_runner(
        tmp_path, max_output_chars=320, redact=lambda text: text.replace(secret, "[redacted]"),
    )
    command = (
        f"printf 'FIRST {secret}\\n'; head -c 100000 /dev/zero | tr '\\0' x; "
        "printf '\\nLAST\\n'"
    )
    result = runner.run(command, worktree, Access.WRITE, 10)
    assert result.exit_code == 0
    assert len(result.output) <= 320
    assert "FIRST" in result.output and "LAST" in result.output
    assert "truncated" in result.output
    assert secret not in result.output
    assert "[redacted]" in result.output


@needs_bwrap
def test_read_is_refused_without_running(tmp_path):
    runner, worktree, _ = _make_runner(tmp_path)
    marker = worktree / "read_marker.txt"
    result = runner.run(f"echo RAN > {shlex.quote(str(marker))}", worktree, Access.READ, 10)
    assert result.exit_code is None
    assert result.error
    assert not marker.exists()


@needs_bwrap
def test_extra_ro_paths_mount_read_only(tmp_path):
    tool_dir = tmp_path / "toolchain"
    tool_dir.mkdir()
    (tool_dir / "version.txt").write_text("1.2.3\n")
    runner, worktree, _ = _make_runner(tmp_path, extra_ro_paths=(str(tool_dir),))
    result = runner.run(
        f"cat {shlex.quote(str(tool_dir / 'version.txt'))}; "
        f"echo BAD > {shlex.quote(str(tool_dir / 'new.txt'))}",
        worktree, Access.WRITE, 10,
    )
    assert "1.2.3" in result.output
    assert result.exit_code != 0
    assert not (tool_dir / "new.txt").exists()


def test_extra_ro_paths_rejects_home_state_and_root(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    home = Path.home()
    bad = [
        str(home),
        str(home.parent),
        "/",
        str(state),
        str(tmp_path),
    ]
    for path in bad:
        settings = SandboxSettings(extra_ro_paths=(path,))
        with pytest.raises(ValueError):
            SandboxRunner(settings, state)
    inside_home = SandboxSettings(extra_ro_paths=(str(home / "some-toolchain"),))
    assert SandboxRunner(inside_home, state) is not None


def test_extra_ro_paths_rejects_config_state_and_runtime_overlaps(
    tmp_path, monkeypatch,
):
    home = tmp_path / "home"
    home.mkdir()
    config_root = tmp_path / "config"
    config_dir = config_root / "factory-graph"
    config_dir.mkdir(parents=True)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_root))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.delenv("FACTORY_GRAPH_CONFIG", raising=False)
    bad = [
        str(config_dir),
        str(config_dir / "projects"),
        str(config_root),
        str(state),
        str(state / "sessions"),
        str(runtime),
        str(runtime / "factory-graph"),
    ]
    for path in bad:
        settings = SandboxSettings(extra_ro_paths=(path,))
        with pytest.raises(ValueError):
            SandboxRunner(settings, state)
    allowed = [
        str(home / ".cargo" / "bin"),
        "~/.cargo/bin",
        str(tmp_path / "tools"),
    ]
    for path in allowed:
        settings = SandboxSettings(extra_ro_paths=(path,))
        assert SandboxRunner(settings, state) is not None


def test_argv_matches_run_argv_in_both_modes(tmp_path, monkeypatch):
    seen: list[list[str]] = []

    def fake_run(argv, *, env, cwd=None, timeout_s, max_output=1_000_000,
                 merge_stderr=False, stdin=None, on_stdout=None):
        seen.append(list(argv))
        if "--help" in argv:
            return ProcResult(
                exit_code=0, stdout=b"--overlay-src --tmp-overlay\n",
                stderr=b"", timed_out=False, truncated=False,
            )
        return ProcResult(
            exit_code=0, stdout=b"ok\n", stderr=b"", timed_out=False, truncated=False,
        )

    monkeypatch.setattr(sandbox_module.proc, "run", fake_run)
    off_runner, worktree, _ = _make_runner(tmp_path, mode="off")
    assert off_runner.argv("echo hi", worktree, Access.WRITE) == [
        "/bin/sh", "-c", "echo hi",
    ]
    seen.clear()
    result = off_runner.run("echo hi", worktree, Access.WRITE)
    assert result.exit_code == 0
    assert seen == [off_runner.argv("echo hi", worktree, Access.WRITE)]
    assert off_runner.run("echo hi", worktree, Access.VERIFY).exit_code is None
    with pytest.raises(ValueError):
        off_runner.argv("echo hi", worktree, Access.VERIFY)
    with pytest.raises(ValueError):
        off_runner.argv("echo hi", worktree, Access.READ)

    sandboxed, sandbox_worktree, _ = _make_runner(tmp_path, bwrap="/bin/true")
    for access in (Access.WRITE, Access.VERIFY):
        sandboxed._checked = True
        sandboxed._ready_error = None
        seen.clear()
        result = sandboxed.run("echo hi", sandbox_worktree, access)
        assert result.exit_code == 0
        run_args = [args for args in seen if "--help" not in args]
        assert run_args == [sandboxed.argv("echo hi", sandbox_worktree, access)]
    assert "--overlay-src" in sandboxed.argv("echo hi", sandbox_worktree, Access.VERIFY)


@needs_bwrap
def test_missing_bwrap_required_errors_without_running(tmp_path):
    runner, worktree, _ = _make_runner(tmp_path, bwrap="/nonexistent/bwrap-not-installed")
    marker = worktree / "should_not_exist.txt"
    result = runner.run(f"echo RAN > {shlex.quote(str(marker))}", worktree, Access.WRITE, 5)
    assert result.exit_code is None
    assert result.error and "bwrap" in result.error.lower()
    assert not marker.exists()
    self_test = runner.self_test()
    assert self_test.exit_code is None and self_test.error


def test_failing_self_test_errors_without_running(tmp_path):
    fake = tmp_path / "fake-bwrap"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    runner, worktree, _ = _make_runner(tmp_path, bwrap=str(fake))
    marker = worktree / "should_not_exist.txt"
    result = runner.run(f"echo RAN > {shlex.quote(str(marker))}", worktree, Access.WRITE, 5)
    assert result.exit_code is None
    assert result.error and "self-test" in result.error.lower()
    assert not marker.exists()


def test_mode_off_write_works_verify_refused_and_env_clean(tmp_path, monkeypatch):
    runner, worktree, _ = _make_runner(tmp_path, mode="off")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-SUPERSECRET-123456")
    marker = worktree / "off.txt"
    result = runner.run(
        f"env; echo ran > {shlex.quote(str(marker))}", worktree, Access.WRITE, 10,
    )
    assert result.exit_code == 0
    assert marker.read_text() == "ran\n"
    assert "SUPERSECRET" not in result.output
    allowed = set(CHILD_ENV) | {"PWD", "SHLVL", "_"}
    names = {line.split("=", 1)[0] for line in result.output.splitlines() if "=" in line}
    assert names <= allowed
    assert "HOME=/tmp/home" in result.output
    assert "TERM=dumb" in result.output
    assert "CI=1" in result.output

    verify_marker = worktree / "verify_off.txt"
    refused = runner.run(
        f"echo ran > {shlex.quote(str(verify_marker))}", worktree, Access.VERIFY, 10,
    )
    assert refused.exit_code is None and refused.error
    assert not verify_marker.exists()

    read_marker = worktree / "read_off.txt"
    refused_read = runner.run(
        f"echo ran > {shlex.quote(str(read_marker))}", worktree, Access.READ, 10,
    )
    assert refused_read.exit_code is None and refused_read.error
    assert not read_marker.exists()


@needs_bwrap
def test_cwd_with_spaces_and_quotes_works(tmp_path):
    name = "wt with spaces and 'single' and \"double\" quotes"
    runner, worktree, _ = _make_runner(tmp_path, worktree_name=name)
    result = runner.run("pwd; printf ok > 'out file.txt'", worktree, Access.WRITE, 10)
    assert result.exit_code == 0, result.output
    assert str(worktree) in result.output
    assert (worktree / "out file.txt").read_text() == "ok"


@needs_bwrap
def test_self_test_passes(tmp_path):
    runner, _, _ = _make_runner(tmp_path)
    result = runner.self_test()
    assert result.exit_code == 0, result.error
    assert result.error is None


@needs_bwrap
def test_network_enabled_has_resolv_conf(tmp_path):
    runner, worktree, _ = _make_runner(tmp_path, network=True)
    result = runner.run("cat /etc/resolv.conf", worktree, Access.WRITE, 10)
    assert result.exit_code == 0, result.output
    assert result.output.strip()


def test_command_timeout_is_a_ceiling_and_toolchain_bin_is_on_path(tmp_path):
    tool = tmp_path / "tool" / "bin" / "mytool"
    tool.parent.mkdir(parents=True)
    tool.write_text("#!/bin/sh\necho tool-ran\n")
    tool.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    settings = SandboxSettings(mode="off", command_timeout_s=1, extra_ro_paths=(str(tool.parents[1]),))
    runner = SandboxRunner(settings, tmp_path / "state")
    assert runner.run("sleep 30", work, Access.WRITE, timeout_s=3600).timed_out
    assert "tool-ran" in runner.run("mytool", work, Access.WRITE).output


def test_failed_self_test_is_not_remembered_after_bwrap_becomes_available(tmp_path):
    marker = tmp_path / "bwrap-ok"
    fake = tmp_path / "fake-bwrap"
    fake.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--help" ]; then echo "--overlay-src --tmp-overlay"; exit 0; fi\n'
        f'if [ -f {shlex.quote(str(marker))} ]; then exit 0; fi\n'
        "exit 1\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    runner, worktree, _ = _make_runner(tmp_path, bwrap=str(fake))
    first = runner.run("true", worktree, Access.WRITE, 5)
    assert first.exit_code is None
    assert first.error and "self-test" in first.error.lower()
    marker.write_text("ok", encoding="utf-8")
    second = runner.run("true", worktree, Access.WRITE, 5)
    assert second.exit_code == 0, second.error
    assert second.error is None
