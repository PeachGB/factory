from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import time
from pathlib import Path

from factory_graph import config as config_module
from factory_graph import trial as trial_module
from factory_graph.api.schema import ProjectDoc
from factory_graph.gitflow import GitWorkspace
from factory_graph.integration import Integration
from factory_graph.queue import TicketQueue
from factory_graph.trial import Trials


def _git(cwd: Path, *args: str) -> None:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, env=env)


def test_try_command_never_leaves_a_hostile_git_in_the_try_folder(
    tmp_path: Path, monkeypatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "-c", "user.name=U", "-c", "user.email=u@example.invalid", "add", "a.txt")
    _git(repo, "-c", "user.name=U", "-c", "user.email=u@example.invalid", "commit", "-qm", "init")

    state = tmp_path / "state"
    queue = TicketQueue(state)
    ticket = queue.add("Try", repo=str(repo), project_id="web")
    git = GitWorkspace(state, "factory/integration")
    info = git.prepare(ticket.id, ticket.title, repo)
    tree = git.snapshot(info)

    for name in ("home", "config", "runtime"):
        (tmp_path / name).mkdir()
    env = {
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state-xdg"),
        "XDG_RUNTIME_DIR": str(tmp_path / "runtime"),
        "LANG": "C.UTF-8",
    }
    cfg = config_module.load(None, env)
    command = (
        "mkdir -p .git nested/.git && echo 'x' > .git/HEAD && "
        "echo 'x' > nested/.git/HEAD && echo ran > ran.txt"
    )
    project = ProjectDoc.model_construct(
        id="web", repo=str(repo), integration_branch="factory/integration",
        target_branch="main", try_command=command, try_network=False, extra_ro_paths=[],
    )

    class _Runner:
        def __init__(self, settings, state_dir):
            pass

        def argv(self, command, cwd, access):
            return ["/bin/sh", "-c", f"cd {shlex.quote(str(cwd))} && {command}"]

    monkeypatch.setattr(trial_module, "SandboxRunner", _Runner)
    trials = Trials(state, Integration(state, queue=queue), lambda: cfg, queue, max_s=10.0)

    async def scenario() -> Path:
        path, running = await trials.start(ticket, project, tree, run=True)
        assert running is True
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            ended = [
                event for event in queue.read_events(0, 200)
                if event.kind == "try" and event.data.get("state") in ("ended", "timeout")
            ]
            if ended:
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("the try command did not end")
        await trials.stop(ticket.id)
        return path

    path = asyncio.run(scenario())
    assert not (path / ".git").exists() and not (path / "nested" / ".git").exists()
    assert not (path / "ran.txt").exists()
    assert not (state / "try-runs" / ticket.id).exists()
    qroot = state / "quarantine" / ticket.id
    moved = set()
    for call in qroot.iterdir():
        for folder in call.iterdir():
            os.chmod(folder, 0o700)
            moved.add(json.loads((folder / "log").read_text(encoding="utf-8").strip()))
    assert moved == {".git", "nested/.git"}
