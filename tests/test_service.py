from __future__ import annotations

import asyncio
import base64
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from factory_graph.api.client import RpcClient
from factory_graph.api.server import EventFilter
from factory_graph.queue import TicketQueue
from factory_graph.service import QueueEventSource, Service

STUB = r'''
import base64, json, os, signal, sys, time
from pathlib import Path
from factory_graph.queue import TicketQueue

ticket_id = sys.argv[1] if len(sys.argv) > 1 else ""
mode_file = os.environ.get("STUB_MODE_FILE")
if mode_file and Path(mode_file).exists():
    mode = Path(mode_file).read_text().strip()
else:
    mode = os.environ.get("STUB_MODE", "done")
marker = os.environ.get("STUB_MARKER")

def record(event, **extra):
    if not marker:
        return
    item = {"event": event, "id": ticket_id, "pid": os.getpid(), "t": time.time()}
    item.update(extra)
    with open(marker, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(item) + "\n")

print(f"stub {ticket_id} {mode}", flush=True)
record("spawn", mode=mode)
if mode == "fail":
    os._exit(1)

claim = None
def on_term(signum, frame):
    record("term")
    if claim is not None:
        try:
            claim.release("terminated")
        except Exception as exc:
            record("release_error", error=repr(exc))
    raise SystemExit(0)

signal.signal(signal.SIGTERM, on_term)
if mode == "ignore_term":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

queue = TicketQueue(os.environ["STUB_STATE_DIR"])
ticket = queue.get(ticket_id)
if ticket is None:
    os._exit(3)
project_id = ticket.project_id or "p"
try:
    with queue.project_lock(project_id):
        claim = queue.claim(ticket_id)
        if claim is None:
            record("nothing")
            os._exit(3)
        with claim:
            record("claimed", project_id=project_id, attempt=claim.ticket.attempts)
            if mode == "capture":
                raw = Path("/proc/self/environ").read_bytes()
                record(
                    "env",
                    path=os.environ.get("PATH", ""),
                    environ_b64=base64.b64encode(raw).decode("ascii"),
                )
                claim.done({})
                record("done")
            elif mode in ("sleep", "ignore_term"):
                while True:
                    time.sleep(0.2)
            else:
                if mode == "slowdone":
                    time.sleep(float(os.environ.get("STUB_SLEEP", "0.4")))
                claim.done({})
                record("done")
except BlockingIOError:
    record("locked")
    os._exit(3)
'''

RUNNER = r'''
import asyncio, json, sys
import factory_graph.scheduler as scheduler_module
from factory_graph.scheduler import ProjectView
from factory_graph.service import Service

payload = json.load(open(sys.argv[1], encoding="utf-8"))
if payload.get("backoff_delays") is not None:
    scheduler_module.BACKOFF_DELAYS = tuple(payload["backoff_delays"])
if payload.get("nothing_delay") is not None:
    scheduler_module.NOTHING_TO_CLAIM_DELAY_S = float(payload["nothing_delay"])
if payload.get("interrupt_grace_s") is not None:
    scheduler_module.INTERRUPT_GRACE_S = float(payload["interrupt_grace_s"])
if payload.get("pass_interval") is not None:
    scheduler_module.PASS_INTERVAL_S = float(payload["pass_interval"])
if payload.get("job_limit_s") is not None:
    scheduler_module.JOB_LIMIT_S = float(payload["job_limit_s"])

def projects():
    return [ProjectView(**item) for item in payload.get("projects", [])]

def spawn_argv(item_id):
    return payload["argv"] + [item_id]

async def main():
    service = Service(
        config_path=payload.get("config_path"),
        state_dir=payload["state_dir"],
        socket_path=payload["socket_path"],
        spawn_argv=spawn_argv,
        job_argv=spawn_argv,
        projects=projects,
    )
    return await service.run()

raise SystemExit(asyncio.run(main()))
'''


def _base_env(tmp_path: Path) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path / "home"),
        "LANG": "C.UTF-8",
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state-xdg"),
        "XDG_RUNTIME_DIR": str(tmp_path / "runtime"),
    }
    Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
    Path(env["XDG_CONFIG_HOME"]).mkdir(parents=True, exist_ok=True)
    Path(env["XDG_RUNTIME_DIR"]).mkdir(mode=0o700, parents=True, exist_ok=True)
    return env


class Running:
    def __init__(self, tmp_path: Path, *, mode: str, projects: list[dict] | None = None,
                 config_path: str | None = None, env_extra: dict[str, str] | None = None,
                 payload_extra: dict | None = None, state_dir: Path | None = None,
                 mode_file: Path | None = None):
        self.tmp = tmp_path
        self.env = _base_env(tmp_path)
        self.state_dir = state_dir or (tmp_path / "state")
        self.socket = Path(self.env["XDG_RUNTIME_DIR"]) / "api.sock"
        self.marker = tmp_path / "marker.jsonl"
        self.stub = tmp_path / "stub_service.py"
        if not self.stub.exists():
            self.stub.write_text(STUB, encoding="utf-8")
        self.runner = tmp_path / "runner.py"
        if not self.runner.exists():
            self.runner.write_text(RUNNER, encoding="utf-8")
        mode_file = mode_file or (tmp_path / "stub_mode.txt")
        mode_file.write_text(mode, encoding="utf-8")
        self.mode_file = mode_file
        env = dict(self.env)
        env.update({
            "STUB_STATE_DIR": str(self.state_dir),
            "STUB_MARKER": str(self.marker),
            "STUB_MODE_FILE": str(mode_file),
        })
        if env_extra:
            env.update(env_extra)
        self.env = env
        payload = {
            "state_dir": str(self.state_dir),
            "socket_path": str(self.socket),
            "argv": [sys.executable, str(self.stub)],
            "projects": projects or [],
            "config_path": config_path,
        }
        if payload_extra:
            payload.update(payload_extra)
        self.payload_path = tmp_path / "payload.json"
        self.payload_path.write_text(json.dumps(payload), encoding="utf-8")
        self.proc: subprocess.Popen[str] | None = None

    def start(self) -> subprocess.Popen[str]:
        self.proc = subprocess.Popen(
            [sys.executable, str(self.runner), str(self.payload_path)],
            env=self.env,
            cwd=str(Path(__file__).resolve().parent.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        return self.proc

    def wait_socket(self, timeout: float = 8.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.socket.exists():
                return
            if self.proc is not None and self.proc.poll() is not None:
                out = self.proc.stderr.read() if self.proc.stderr else ""
                raise AssertionError(f"service exited early: {self.proc.returncode} {out}")
            time.sleep(0.03)
        raise AssertionError("service socket did not appear")

    def records(self, event: str | None = None) -> list[dict]:
        if not self.marker.exists():
            return []
        items = []
        for line in self.marker.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            if event is None or item["event"] == event:
                items.append(item)
        return items

    def stop(self, timeout: float = 10.0) -> int:
        assert self.proc is not None
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
        try:
            code = self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
            raise AssertionError("service did not stop after SIGTERM")
        if self.proc.stderr:
            self.proc.stderr.close()
        return code

    def kill(self) -> None:
        assert self.proc is not None
        self.proc.kill()
        self.proc.wait(timeout=5)
        if self.proc.stderr:
            self.proc.stderr.close()


def _wait(predicate, timeout: float = 8.0, message: str = "condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.03)
    raise AssertionError(f"timed out waiting for {message}")


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            return handle.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def _project(project_id: str, tmp_path: Path, mode: str = "auto", name: str = "Tienda web"):
    return {
        "id": project_id, "mode": mode, "repo": str(tmp_path), "name": name,
    }


def test_second_instance_exits_4_and_sandbox_off_exits_1(tmp_path: Path) -> None:
    env = _base_env(tmp_path)
    state = str(tmp_path / "state")
    socket = str(Path(env["XDG_RUNTIME_DIR"]) / "api.sock")
    serve_code = (
        "import sys\n"
        "from factory_graph.service import serve\n"
        "raise SystemExit(serve(sys.argv[1] or None, sys.argv[2], sys.argv[3]))\n"
    )
    off = tmp_path / "off.toml"
    off.write_text('[sandbox]\nmode = "off"\n', encoding="utf-8")
    refused = subprocess.run(
        [sys.executable, "-c", serve_code, str(off), state, socket],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert refused.returncode == 1
    assert "off" in refused.stderr.lower()
    assert not Path(socket).exists()

    first = subprocess.Popen(
        [sys.executable, "-c", serve_code, "", state, socket],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    try:
        _wait(lambda: Path(socket).exists(), message="first socket")
        second = subprocess.run(
            [sys.executable, "-c", serve_code, "", state, socket],
            env=env, capture_output=True, text=True, timeout=30,
        )
        assert second.returncode == 4
        assert "already running" in second.stderr
        # The refused instance must not remove the running service's socket.
        assert Path(socket).exists()
        first.send_signal(signal.SIGTERM)
        assert first.wait(timeout=10) == 0
        assert not Path(socket).exists()
    finally:
        if first.poll() is None:
            first.kill()
            first.wait(timeout=5)
        if first.stderr:
            first.stderr.close()


def test_service_refuses_without_xdg_runtime_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from factory_graph import config as config_module
    from factory_graph.service import default_socket_path, serve

    with pytest.raises(config_module.ConfigError) as caught:
        default_socket_path({})
    assert "XDG_RUNTIME_DIR" in str(caught.value)
    with pytest.raises(config_module.ConfigError):
        default_socket_path({"XDG_RUNTIME_DIR": "relative/run"})

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    assert serve(None, tmp_path / "state", None) == 1
    err = capsys.readouterr().err
    assert "XDG_RUNTIME_DIR" in err and "socket" in err
    assert not (scratch / f"factory-graph-{os.getuid()}").exists()


def test_two_projects_run_in_parallel_with_one_ticket_each(tmp_path: Path) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    one = queue.add("one", project_id="p1")
    two = queue.add("two", project_id="p2")
    service = Running(
        tmp_path, mode="slowdone",
        projects=[_project("p1", tmp_path), _project("p2", tmp_path, name="Otra")],
        state_dir=state, env_extra={"STUB_SLEEP": "0.45"},
    )
    service.start()
    try:
        service.wait_socket()
        _wait(
            lambda: queue.get(one.id).state == "done"
            and queue.get(two.id).state == "done",
            timeout=10, message="both done",
        )
        assert service.stop() == 0
    finally:
        if service.proc and service.proc.poll() is None:
            service.kill()
    claims = service.records("claimed")
    assert {item["id"] for item in claims} == {one.id, two.id}
    assert len({item["pid"] for item in claims}) == 2
    starts = [item["t"] for item in claims]
    ends = [item["t"] for item in service.records("done")]
    assert max(starts) < min(ends) or max(starts) - min(starts) < 0.2
    for ticket_id in (one.id, two.id):
        log = state / "logs" / f"worker-{ticket_id}.log"
        assert log.is_file()
        assert stat.S_IMODE(log.stat().st_mode) == 0o600
        assert ticket_id in log.read_text(encoding="utf-8")


def test_kill_9_of_worker_loses_nothing(tmp_path: Path) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    ticket = queue.add("sleeps", project_id="p1")
    mode_file = tmp_path / "mode.txt"
    service = Running(
        tmp_path, mode="sleep", projects=[_project("p1", tmp_path)],
        state_dir=state, mode_file=mode_file,
    )
    service.start()
    try:
        service.wait_socket()
        claim = _wait(lambda: (service.records("claimed") or [None])[0], message="claim")
        assert claim is not None
        assert queue.get(ticket.id).state == "running"
        mode_file.write_text("done", encoding="utf-8")
        os.kill(int(claim["pid"]), signal.SIGKILL)
        _wait(
            lambda: queue.get(ticket.id).state == "done",
            message="worker reclaimed after kill -9",
        )
        assert service.stop() == 0
    finally:
        if service.proc and service.proc.poll() is None:
            service.kill()
    claims = service.records("claimed")
    assert len(claims) == 2
    assert claims[1]["attempt"] == 2


def test_kill_9_of_service_loses_nothing_and_worker_dies(tmp_path: Path) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    ticket = queue.add("work", project_id="p1")
    mode_file = tmp_path / "mode.txt"
    first = Running(
        tmp_path, mode="sleep", projects=[_project("p1", tmp_path)],
        state_dir=state, mode_file=mode_file,
    )
    first.start()
    second = None
    try:
        first.wait_socket()
        claim = _wait(lambda: (first.records("claimed") or [None])[0], message="claim")
        assert claim is not None
        worker_pid = int(claim["pid"])
        assert queue.get(ticket.id).state == "running"
        first.kill()
        _wait(lambda: not _alive(worker_pid), timeout=5, message="worker dies with service")
        # The worker released its claim or the next service reclaims it.
        assert queue.get(ticket.id).state in ("queued", "running")
        mode_file.write_text("done", encoding="utf-8")
        second = Running(
            tmp_path, mode="done", projects=[_project("p1", tmp_path)],
            state_dir=state, mode_file=mode_file,
        )
        second.start()
        second.wait_socket()
        _wait(
            lambda: queue.get(ticket.id).state == "done",
            message="ticket finishes after service restart",
        )
        assert second.stop() == 0
    finally:
        if first.proc and first.proc.poll() is None:
            first.kill()
        if second and second.proc and second.proc.poll() is None:
            second.kill()


def test_crash_loop_pauses_project_after_third_time_and_emits_notice(tmp_path: Path) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    queue.add("crashes", project_id="p1")
    service = Running(
        tmp_path, mode="fail", projects=[_project("p1", tmp_path)],
        state_dir=state,
        payload_extra={
            "backoff_delays": [0.05, 0.05, 0.05],
            "nothing_delay": 0.05,
            "pass_interval": 0.03,
        },
    )
    service.start()
    try:
        service.wait_socket()
        _wait(
            lambda: queue.project_state("p1").paused,
            message="project paused",
        )
        assert "3" in (queue.project_state("p1").pause_reason or "")
        notices = _wait(
            lambda: [
                event for event in queue.read_events(0, 1000)
                if event.kind == "notice"
                and event.data.get("code") == "project_paused"
            ],
            message="project_paused notice",
        )
        assert len(notices) == 1
        assert notices[0].data["params"]["project"] == "Tienda web"
        assert notices[0].data["level"] == "error"
        assert service.stop() == 0
    finally:
        if service.proc and service.proc.poll() is None:
            service.kill()
    assert len(service.records("spawn")) == 3


def test_canary_key_is_removed_from_child_environ_and_local_bin_prepended(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    ticket = queue.add("capture env", project_id="p1")
    config = tmp_path / "config.toml"
    config.write_text(
        '[providers.canary]\nkind = "openai"\napi_key_env = "CANARY_SECRET_KEY"\n',
        encoding="utf-8",
    )
    local_bin = tmp_path / "home" / ".local" / "bin"
    local_bin.mkdir(parents=True)
    canaries = {
        "CANARY_SECRET_KEY": "CANARY-VALUE-SECRET-123",
        "ANTHROPIC_API_KEY": "CANARY-ANTHROPIC-456",
        "ANTHROPIC_AUTH_TOKEN": "CANARY-TOKEN-789",
        "OPENCODE_API_KEY": "CANARY-OPENCODE-000",
    }
    env = dict(canaries)
    env["PATH"] = "/usr/bin:/bin"
    service = Running(
        tmp_path, mode="capture", projects=[_project("p1", tmp_path)],
        config_path=str(config), state_dir=state, env_extra=env,
    )
    service.start()
    try:
        service.wait_socket()
        _wait(lambda: queue.get(ticket.id).state == "done", message="capture done")
        captured = _wait(lambda: (service.records("env") or [None])[0], message="env record")
        assert captured is not None
        raw = base64.b64decode(captured["environ_b64"])
        for name, value in canaries.items():
            assert name.encode() not in raw
            assert value.encode() not in raw
        entries = captured["path"].split(":")
        assert entries[0] == str(local_bin)
        assert service.stop() == 0
    finally:
        if service.proc and service.proc.poll() is None:
            service.kill()


def test_sigterm_kills_stubborn_worker_and_ends_within_limit(tmp_path: Path) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    ticket = queue.add("stubborn", project_id="p1")
    service = Running(
        tmp_path, mode="ignore_term", projects=[_project("p1", tmp_path)],
        state_dir=state, payload_extra={"interrupt_grace_s": 0.3, "pass_interval": 0.03},
    )
    service.start()
    try:
        service.wait_socket()
        claim = _wait(lambda: (service.records("claimed") or [None])[0], message="claim")
        assert claim is not None
        worker_pid = int(claim["pid"])
        started = time.monotonic()
        service.proc.send_signal(signal.SIGTERM)
        code = service.proc.wait(timeout=5)
        elapsed = time.monotonic() - started
        assert code == 0
        assert elapsed < 4.0
        assert not _alive(worker_pid)
        assert not service.socket.exists()
    finally:
        if service.proc and service.proc.poll() is None:
            service.kill()


def test_retention_runs_at_service_start(tmp_path: Path) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    old = queue.add("old", project_id="p1")
    recent = queue.add("recent", project_id="p1")
    old_stamp = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(
        timespec="microseconds",
    )
    now_stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    with queue._connect(immediate=True) as conn:
        conn.execute(
            "UPDATE tickets SET state = 'done', updated_at = ? WHERE id = ?",
            (old_stamp, old.id),
        )
        conn.execute(
            "UPDATE tickets SET state = 'done', updated_at = ? WHERE id = ?",
            (now_stamp, recent.id),
        )
    queue.event("tool", {"name": "x"}, ticket_id=old.id, project_id="p1")
    queue.event("done", {}, ticket_id=old.id, project_id="p1")
    queue.event("tool", {"name": "y"}, ticket_id=recent.id, project_id="p1")

    service = Running(tmp_path, mode="done", projects=[], state_dir=state)
    service.start()
    try:
        service.wait_socket()
        _wait(
            lambda: not any(
                event.kind == "tool" and event.ticket_id == old.id
                for event in queue.read_events(0, 1000)
            ),
            message="old tool event deleted",
        )
        remaining = queue.read_events(0, 1000)
        assert any(event.kind == "done" and event.ticket_id == old.id for event in remaining)
        assert any(event.kind == "tool" and event.ticket_id == recent.id for event in remaining)
        assert service.stop() == 0
    finally:
        if service.proc and service.proc.poll() is None:
            service.kill()


def test_event_source_wait_change_wakes_all_waiters_and_filters(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    first = queue.add("one", project_id="p1")
    second = queue.add("two", project_id="p2")

    async def scenario():
        loop = asyncio.get_running_loop()
        source = QueueEventSource(queue, poll_interval=0.05)
        source.attach(loop)

        async def writer():
            await asyncio.sleep(0.05)
            queue.event("created", {"n": 1}, ticket_id=first.id, project_id="p1")
            queue.event("created", {"n": 2}, ticket_id=second.id, project_id="p2")

        started = time.monotonic()
        await asyncio.gather(
            source.wait_change(0), source.wait_change(0), writer(),
        )
        assert time.monotonic() - started < 2.0
        assert source.last_seq() >= 2
        events = source.read(
            0, 50, EventFilter(project_id="p1"),
        )
        assert events and all(event.ticket_id == first.id for event in events)
        latest = source.read(
            0, 1, EventFilter(kinds=("created",), latest=True),
        )
        assert len(latest) == 1 and latest[0].ticket_id == second.id
        await source.close()

    asyncio.run(scenario())


def test_core_reloads_config_and_counts_notify_clients(
    tmp_path: Path, monkeypatch,
) -> None:
    env = _base_env(tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("CANARY_RELOAD_KEY", "secret-value")
    config = tmp_path / "config.toml"
    config.write_text(
        "[service]\nmax_parallel = 3\nnotify = false\n",
        encoding="utf-8",
    )
    state = tmp_path / "state"
    socket = Path(env["XDG_RUNTIME_DIR"]) / "api.sock"
    service = Service(
        config_path=config, state_dir=state, socket_path=socket,
        spawn_argv=lambda ticket_id: [],
    )

    async def scenario():
        assert await service.start() == 0
        ctx = service.context
        try:
            assert ctx.config.service.max_parallel == 3
            assert ctx.config.service.notify is False
            assert service._notify_clients() == 0
            client = RpcClient(socket, notify=True)

            def hello():
                client.connect()
                return client.hello()

            await asyncio.to_thread(hello)
            assert service._notify_clients() == 1
            config.write_text(
                "[service]\nmax_parallel = 4\nnotify = true\n",
                encoding="utf-8",
            )
            reloaded = ctx.reload_config()
            assert reloaded.service.max_parallel == 4
            assert ctx.config.service.notify is True
            await asyncio.to_thread(client.close)
            deadline = asyncio.get_running_loop().time() + 2.0
            while service._notify_clients() and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.02)
            assert service._notify_clients() == 0
        finally:
            await service.shutdown()

    asyncio.run(scenario())


def test_the_event_source_never_closes_its_connection_under_a_read(tmp_path: Path) -> None:
    """A cancelled read goes on in its thread: sqlite ends the process when the connection goes away below it."""
    reading, go_on, log = threading.Event(), threading.Event(), []

    class Slow:
        def execute(self, sql: str) -> Slow:
            log.append("read")
            reading.set()
            go_on.wait(5)
            log.append("end")
            return self

        def fetchone(self) -> tuple[int]:
            return (1,)

        def close(self) -> None:
            log.append("close")

    async def scenario() -> None:
        source = QueueEventSource(TicketQueue(tmp_path / "queue.db"), poll_interval=0.01)
        source._open_read = Slow       # type: ignore[assignment]
        source.attach(asyncio.get_running_loop())
        source._watcher = asyncio.create_task(source._watch())
        await asyncio.to_thread(reading.wait, 5)
        threading.Timer(0.1, go_on.set).start()
        await source.close()

    asyncio.run(scenario())
    assert log == ["read", "end", "close"]
