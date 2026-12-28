"""A whole ticket that brings the user's new commits into the finished work, with files that git converts."""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from factory_graph.contracts import MergeResult
from factory_graph.fake_workspace import FakeWorkspace
from factory_graph.projects import ProjectDoc
from factory_graph.integration import Integration
from factory_graph.mergeflow import MergeDesk, MergeError, MergeWorkspace, merge_plan
from factory_graph.queue import TicketQueue
from test_engine import Run
from test_graph import Session, build_callback, make_env, report_output, requests_for, rr, verdict_output


def git(repo: Path, *args: str) -> bytes:
    done = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=a", "-c", "user.email=a@example.com", *args], capture_output=True,
    )
    assert done.returncode == 0, (args, done.stderr)
    return done.stdout


def body(first: str = "a", last: str = "z") -> str:
    return "\n".join([first, "niños", "b", "c", "d", "e", last]) + "\n"


@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("attribute, encoding, end, stored", [
    ("text eol=crlf", "utf-8", "\r\n", ""), ("working-tree-encoding=ISO-8859-1", "latin-1", "\n", ""),
    ("text eol=crlf", "utf-8", "\r\n", "user"), ("text eol=crlf", "utf-8", "\r\n", "work"),
])
def test_a_factory_merge_from_create_to_applied(
    tmp_path: Path, attribute: str, encoding: str, end: str, stored: str, conflict: bool,
) -> None:
    """`stored`: who has a file that is in the repository with CRLF."""
    repo = tmp_path / "repo"
    repo.mkdir()

    def write(root: Path, name: str, text: str) -> None:
        (root / name).write_bytes(text.replace("\n", end).encode(encoding))

    def commit(**files: str) -> None:
        for name, text in files.items():
            write(repo, f"{name}.txt", text)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "c")

    def store_crlf(side: str) -> None:
        if side == stored:
            write(repo, "dos.txt", body())
            sha = git(repo, "hash-object", "-w", "--no-filters", "dos.txt").decode().strip()
            git(repo, "update-index", "--add", "--cacheinfo", f"100644,{sha},dos.txt")
            git(repo, "commit", "-qm", "c")
    git(repo, "init", "-q", "-b", "main")
    (repo / ".gitattributes").write_text(f"*.txt {attribute}\n")
    commit(a=body(), b=body())
    git(repo, "checkout", "-qb", "factory/integration")
    commit(a=body(first="ñ work"), b=body(last="ñ work") if conflict else body(first="ñ work"))
    store_crlf("work")
    git(repo, "checkout", "-qf", "main")
    commit(a=body(last="ü user"), b=body(last="ü user"))
    store_crlf("user")

    state = tmp_path / "state"
    queue = TicketQueue(state)
    desk = MergeDesk(queue, Integration(state, queue=queue))
    project = ProjectDoc.model_construct(
        id="p", name="P", repo=str(repo), integration_branch="factory/integration", target_branch="main",
    )
    ticket_id = desk.prepare(project)["ticket_id"]
    row = queue.get_merge(ticket_id)
    assert row is not None

    def resolve(request: Any) -> Any:
        write(Path(request.cwd), "b.txt", body(last="ñ ü both"))
        return rr(request, report_output())
    env = make_env(tmp_path, workspace=MergeWorkspace(state, row))
    for i in range(4):
        env.harness.script[("resolver", i)] = resolve
        for role in ("tester", "reviewer"):
            env.harness.script[(role, i)] = lambda request: rr(request, verdict_output())
    plan = merge_plan(row, "factory/integration")
    run = Run(tmp_path, "devops", env=env, state={"kind": "merge", "plan": plan, "ticket_id": ticket_id})
    run.initial["repo"] = str(repo)
    run.start()
    assert run.pending() is None, run.pending()
    result = run.result()
    assert result is not None and result[0] == "integrated"

    claim = queue.claim(ticket_id)
    assert claim is not None
    with claim:
        claim.done({"status": "integrated", "sha": result[1]})
    done = queue.get(ticket_id)
    assert done is not None
    desk.finished(done)
    current = desk.status(project)["current"]
    assert current["state"] == "ready" and current["merge_sha"] == result[1]
    want = {"a.txt": body("ñ work", "ü user"), "b.txt": body(last="ñ ü both") if conflict else body("ñ work", "ü user")}
    if stored:
        want["dos.txt"] = body()
    for name, text in want.items():
        assert git(repo, "show", f"{result[1]}:{name}") == text.encode()
    if stored == "user":            # git itself says that this file is changed, in any checkout of that branch
        assert git(repo, "status", "--porcelain") == b" M dos.txt\n"
        with pytest.raises(MergeError, match="changes without a commit"):
            desk.apply(project, ticket_id, result[1])
        git(repo, "checkout", "-q", "--detach")
    assert desk.apply(project, ticket_id, result[1])["state"] == "merged"
    if stored == "user":
        git(repo, "checkout", "-qf", "main")
    for name, text in want.items():
        assert (repo / name).read_bytes() == text.replace("\n", end).encode(encoding)
    assert git(repo, "status", "--porcelain") == b""


@pytest.mark.parametrize("name", ["d/.gitattributes", "d/gitattributes"])
def test_the_resolver_knows_in_which_encoding_the_files_are(tmp_path: Path, name: str) -> None:
    workspace = FakeWorkspace(tmp_path / "ws", merge_results=[MergeResult(status="conflict", files=("a", name))])
    env = make_env(tmp_path, workspace=workspace)
    for i in range(2):
        env.harness.script[("build", i)] = build_callback(env.ws)
    session = Session(tmp_path, env, checks=["pytest"])
    session.start()
    told = requests_for(env, "build")[1].task
    assert "Merge conflict in:" in told
    said = "the encoding and with the line endings of the last line that matches" in told
    assert said == name.endswith("/.gitattributes")
    session.close()
