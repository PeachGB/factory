import os
import signal
import subprocess
import sys
import textwrap
import time

from factory_graph import proc

ENV = {"PATH": os.environ["PATH"]}


def test_output_exit_code_and_clean_environment(monkeypatch):
    monkeypatch.setenv("SOME_KEY", "hidden")
    r = proc.run(["sh", "-c", "env; echo err >&2; exit 3"], env=ENV, timeout_s=10)
    assert r.exit_code == 3 and b"SOME_KEY" not in r.stdout and r.stderr == b"err\n"


def test_missing_program():
    assert proc.run(["no-such-program-x"], env=ENV, timeout_s=10).exit_code == 127


def test_stdin_and_arguments_are_not_interpreted():
    assert proc.run(["cat"], env=ENV, timeout_s=10, stdin=b"$(id)").stdout == b"$(id)"
    assert proc.run(["printf", "%s", "a; id"], env=ENV, timeout_s=10).stdout == b"a; id"


def test_output_is_bounded_and_keeps_both_ends():
    r = proc.run(["sh", "-c", "echo FIRST; yes | head -c 5000000; echo LAST"], env=ENV, timeout_s=20, max_output=1000)
    assert r.truncated and len(r.stdout) < 1100 and r.stdout.startswith(b"FIRST") and r.stdout.endswith(b"LAST\n")


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:  # gone, possibly between open and read
        return False


def _gone(pid: int) -> bool:
    end = time.monotonic() + 5
    while _alive(pid) and time.monotonic() < end:
        time.sleep(0.05)
    return not _alive(pid)


def test_timeout_kills_grandchildren(tmp_path):
    pidfile = tmp_path / "pid"
    start = time.monotonic()
    r = proc.run(["sh", "-c", f"sleep 60 & echo $! > {pidfile}; wait"], env=ENV, timeout_s=1)
    assert r.timed_out and r.exit_code is None and time.monotonic() - start < 8
    assert _gone(int(pidfile.read_text()))


def test_child_dies_when_the_caller_is_killed(tmp_path):
    pidfile = tmp_path / "pid"
    code = textwrap.dedent(f"""
        import os
        from factory_graph import proc
        proc.run(["sh", "-c", "echo $$ > {pidfile}; exec sleep 60"], env={{"PATH": os.environ["PATH"]}}, timeout_s=60)
    """)
    parent = subprocess.Popen([sys.executable, "-c", code])
    end = time.monotonic() + 10
    while not (pidfile.exists() and pidfile.read_text().strip()) and time.monotonic() < end:
        time.sleep(0.05)
    parent.send_signal(signal.SIGKILL)
    parent.wait()
    assert _gone(int(pidfile.read_text()))


def test_host_path_keeps_only_absolute_non_empty_entries(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin::.:node_modules/.bin:/bin:relative")
    assert proc.host_path(None) == "/usr/bin:/bin"
    assert proc.host_path(":/opt/tools:.:/usr/bin:") == "/opt/tools:/usr/bin"
    assert proc.host_path("") == ""


def test_stdout_line_callback_receives_each_line_without_newline():
    lines = []
    r = proc.run(
        ["printf", "one\\ntwo\\nthree"], env=ENV, timeout_s=10,
        on_stdout_line=lines.append,
    )
    assert r.exit_code == 0 and r.timed_out is False and r.stop_reason is None
    assert lines == [b"one", b"two", b"three"]


def test_stdout_line_callback_stop_run_kills_group_at_once(tmp_path):
    pidfile = tmp_path / "pid"
    seen = []

    def on_line(line):
        seen.append(line)
        raise proc.StopRun("bad line")

    start = time.monotonic()
    r = proc.run(
        ["sh", "-c", f"sleep 60 & echo $! > {pidfile}; echo first; sleep 60"],
        env=ENV, timeout_s=30, on_stdout_line=on_line,
    )
    assert time.monotonic() - start < 5
    assert seen == [b"first"]
    assert r.stop_reason == "bad line"
    assert r.timed_out is False and r.exit_code is None
    assert _gone(int(pidfile.read_text()))
