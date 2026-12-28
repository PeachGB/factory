"""Merging the user's branches one at a time: the engine on a real repository, with crashes at every point."""
from __future__ import annotations

import dataclasses
import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import factory_graph.graph as graph_mod
from factory_graph import gitflow, proc
from factory_graph.branchmerge import BranchMergeWorkspace, opening_plan, plain, step_plan
from factory_graph.contracts import MergeResult, MergeStepError, WorkspaceError, WorktreeRepairable, shown
from factory_graph.mergeflow import proposal_ref
from factory_graph.queue import BranchMerge, Source
from test_engine import Run, reject
from test_graph import make_env, report_output, requests_for, rr, verdict_output

TICKET = "t-12345678"
GIT_ENV = {
    **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
    "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com",
    "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.com",
    "GIT_ATTR_SOURCE": "4b825dc642cb6eb9a060e54bf8d69288fbee4904",      # nothing: a test commits the bytes it wrote
}


def direct_run(argv: Any, *, env: Any, cwd: Any = None, stdin: bytes | None = None, max_output: int = 1_000_000,
               on_stdout: Callable[[bytes], None] | None = None, **_: Any) -> Any:
    """proc.run without the launcher that ties the child to our life: 2 ms per git instead of 30."""
    done = subprocess.run(argv, env=dict(env), cwd=cwd, input=stdin or b"", capture_output=True)
    if on_stdout is not None:
        for at in range(0, len(done.stdout), 7):        # odd pieces, as a pipe can give them
            on_stdout(done.stdout[at:at + 7])
    return proc.ProcResult(done.returncode, done.stdout[:max_output], done.stderr, False, len(done.stdout) > max_output)


@pytest.fixture(autouse=True)
def fast_git(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proc, "run", direct_run)


def git(repo: Path, *args: str, check: bool = True, input: bytes | None = None) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, env=GIT_ENV, input=input)
    assert not check or done.returncode == 0, done.stderr
    return done.stdout.decode("utf-8", "surrogateescape").strip()


def commit(repo: Path, files: dict[str, str | bytes], message: str = "work") -> str:
    for name, content in files.items():
        (repo / name).write_bytes(content if isinstance(content, bytes) else content.encode())
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


def advance(repo: Path, branch: str = "main") -> str:
    """One more commit of the user, without a checkout."""
    tip = git(repo, "rev-parse", f"refs/heads/{branch}")
    new = git(repo, "commit-tree", f"{tip}^{{tree}}", "-p", tip, "-m", "user work")
    git(repo, "update-ref", f"refs/heads/{branch}", new)
    return new


def make_repo(root: Path) -> tuple[Path, str, dict[str, str]]:
    """`clean` merges alone, `same` is inside it, `conf` conflicts in a text and a binary file."""
    repo = root / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    base = commit(repo, {"f": "a\nb\nc\n", "bin": b"\0\1", "gone": "g\n"}, "base")
    tips: dict[str, str] = {}
    for name, files in (
        ("clean", {"one": "1\n"}), ("conf", {"f": "a\nCONF\nc\n", "bin": b"\0\2"}), ("last", {"last": "l\n"}),
    ):
        git(repo, "checkout", "-qb", name, base)
        tips[name] = commit(repo, files, name)
    git(repo, "branch", "same", "clean")
    tips["same"] = tips["clean"]
    git(repo, "checkout", "-q", "main")
    target = commit(repo, {"f": "a\nMAIN\nc\n", "bin": b"\0\3"}, "main side")
    git(repo, "checkout", "-q", "--detach")
    return repo, target, tips


def merge_of(target: str, sources: list[tuple[str, str]], *, ticket: str = TICKET, start: str | None = None) -> BranchMerge:
    return BranchMerge(
        ticket_id=ticket, project_id="p", target_branch="main", target_sha=target, start_sha=start or target,
        sources=tuple(Source(name, sha) for name, sha in sources), merge_sha=None, state="preparing", updated_at="",
    )


class Case:
    """A devops ticket over real branches. The resolver joins both sides and the judges accept."""

    def __init__(
        self, tmp_path: Path, order: tuple[str, ...] = ("clean",), *, checks: tuple[str, ...] = ("pytest",),
        limits: Any = None, merge: BranchMerge | None = None, repo: Path | None = None,
    ) -> None:
        self.tmp_path = tmp_path
        if repo is None:
            self.repo, self.target, self.tips = make_repo(tmp_path)
            merge = merge or merge_of(self.target, [(name, self.tips[name]) for name in order])
        else:
            assert merge is not None
            self.repo, self.target, self.tips = repo, merge.target_sha, {}
        self.merge = merge
        self.seen: list[tuple[str, str, tuple[str, ...]]] = []
        env = make_env(tmp_path, workspace=BranchMergeWorkspace(tmp_path / "state", merge), limits=limits)
        for i in range(12):
            env.harness.script[("resolver", i)] = self.resolve
            env.harness.script[("tester", i)] = self.accept
            env.harness.script[("reviewer", i)] = self.accept
        self.run = Run(
            tmp_path, "devops", env=env, checks=checks, state={"kind": "merge", "plan": opening_plan(merge)},
        )
        self.run.initial["repo"] = str(self.repo)

    @property
    def ws(self) -> BranchMergeWorkspace:
        return self.run.env.deps.workspace

    @property
    def git_dir(self) -> Path:
        return self.repo / ".git" / "worktrees" / self.merge.ticket_id

    def script(self, role: str, *answers: Callable[[Any], Any]) -> None:
        for i, answer in enumerate(answers):
            self.run.env.harness.script[(role, i)] = answer

    def resolve(self, request: Any) -> Any:
        (Path(request.cwd) / "f").write_text("a\nBOTH\nc\n")
        return rr(request, report_output())

    def leave(self, request: Any) -> Any:
        return rr(request, report_output())

    def accept(self, request: Any) -> Any:
        info = self.ws.prepared(self.merge.ticket_id)
        assert info is not None
        self.seen.append((request.role, self.ws.snapshot(info), self.ws.diff(info).files))
        return rr(request, verdict_output())

    def restart(self) -> None:
        """What a new worker has after the old one was killed: the checkpoint and the disk."""
        workspace = BranchMergeWorkspace(self.tmp_path / "state", self.merge)
        workspace.prepare(self.merge.ticket_id, "t", self.repo)
        self.run.env.deps = dataclasses.replace(self.run.env.deps, workspace=workspace)
        self.run.reopen()
        if self.run.values():
            self.run.invoke_none()
        else:
            self.run.start()

    def question(self) -> dict[str, Any]:
        question = self.run.pending()
        assert question is not None, self.run.result()
        return question

    def assert_merged(self, *shas: str) -> str:
        """One merge commit per branch, in order, each with a tree the reviewer accepted; the user's refs intact."""
        assert self.run.pending() is None, self.run.pending()
        assert self.run.result() is not None and self.run.result()[0] == "integrated"
        head = git(self.repo, "rev-parse", proposal_ref(self.merge.ticket_id))
        start = self.merge.start_sha
        listed = git(self.repo, "rev-list", "--first-parent", "--reverse", "--parents", head, f"^{start}")
        chain = [line.split() for line in listed.splitlines()]
        assert [entry[2:] for entry in chain] == [[sha] for sha in shas]
        reviewed = {tree for role, tree, _files in self.seen if role == "reviewer"}
        assert {git(self.repo, "rev-parse", f"{entry[0]}^{{tree}}") for entry in chain} <= reviewed
        for name, sha in self.tips.items():
            assert git(self.repo, "rev-parse", f"refs/heads/{name}") == sha
        return head


# --- the loop -----------------------------------------------------------------------

def test_branches_go_one_at_a_time_each_with_its_own_review(tmp_path: Path) -> None:
    case = Case(tmp_path, ("clean", "conf", "same", "last"))
    case.run.start()
    head = case.assert_merged(case.tips["clean"], case.tips["conf"], case.tips["last"])
    assert [files for role, _tree, files in case.seen if role == "reviewer"] == [("one",), ("f",), ("last",)]
    assert git(case.repo, "rev-parse", "refs/heads/main") == case.target
    sessions = [request.session_id for request in case.run.env.harness.requests]
    assert len(sessions) == len(set(sessions))
    subjects = git(case.repo, "log", "--first-parent", "--format=%s", head, f"^{case.target}").splitlines()
    assert subjects == ["Merge branch 'last' into main", "Merge branch 'conf' into main", "Merge branch 'clean' into main"]
    assert f"Source-Commit: {case.tips['last']}" in git(case.repo, "log", "-1", "--format=%B", head)

    resolver = requests_for(case.run.env, "resolver")[0].task
    assert 'Step 2 of 4: merge the branch "conf"' in resolver
    assert '"bin": changed on both sides, no markers' in resolver
    assert '"f": changed on both sides; conflict markers' in resolver
    reviewers = [request.task for request in requests_for(case.run.env, "reviewer")]
    assert "Report of the merge resolution" in reviewers[1]
    assert "Report of the merge resolution" not in reviewers[2] and "Merge conflict" not in reviewers[2]

    diff = case.run.values()["result"]["diff"]
    assert diff == {"base": case.target, "head": head}
    info = case.ws.prepared(TICKET)
    assert info is not None
    case.ws.cleanup(info, head)
    assert case.ws.prepared(TICKET) is None and case.ws.is_integrated(info, head)


def test_without_checks_every_branch_is_still_reviewed(tmp_path: Path) -> None:
    case = Case(tmp_path, ("clean", "last"), checks=())
    case.run.start()
    case.assert_merged(case.tips["clean"], case.tips["last"])
    assert len(requests_for(case.run.env, "reviewer")) == len(requests_for(case.run.env, "tester")) == 2


def test_rejections_of_one_branch_do_not_spend_the_rounds_of_the_next(tmp_path: Path) -> None:
    case = Case(tmp_path, ("clean", "last"))
    case.script("reviewer", reject, reject, case.accept, reject, reject)
    case.run.start()
    case.assert_merged(case.tips["clean"], case.tips["last"])
    sessions = [request.session_id for request in case.run.env.harness.requests]
    assert len(sessions) == len(set(sessions))
    fourth = requests_for(case.run.env, "reviewer")[3].task
    assert "Step 2 of 2" in fourth and "rejected" not in fourth


def test_a_large_branch_asks_before_the_review(tmp_path: Path) -> None:
    limits = types.SimpleNamespace(build_rounds=3, conflict_rounds=2, max_diff_chars=20)
    case = Case(tmp_path, limits=limits)
    case.run.start()
    question = case.question()
    assert question["kind"] == "diff_too_large" and question["context"]["merge"]["branch"] == "clean"
    assert requests_for(case.run.env, "reviewer") == []
    case.run.resume("ok")
    case.assert_merged(case.tips["clean"])


def test_a_branch_whose_change_is_already_there_is_merged_once(tmp_path: Path) -> None:
    case = Case(tmp_path)
    git(case.repo, "checkout", "-qb", "picked", "main")
    git(case.repo, "cherry-pick", "clean")
    picked = git(case.repo, "rev-parse", "HEAD")
    git(case.repo, "checkout", "-q", "--detach")
    merge = merge_of(case.target, [("picked", picked), ("clean", case.tips["clean"])], ticket="t-22345678")
    workspace = BranchMergeWorkspace(tmp_path / "state", merge)
    info = workspace.prepare(merge.ticket_id, "t", case.repo)
    for sha in (picked, case.tips["clean"]):
        step = workspace.merge_step(info)
        assert step is not None and step.sha == sha
        assert workspace.merge_integration(info).status == "merged"
        workspace.commit(info, "m", workspace.snapshot(info))
    assert workspace.merge_step(info) is None


# --- the destination ------------------------------------------------------------------

def test_new_commits_of_the_destination_are_one_more_reviewed_step(tmp_path: Path) -> None:
    case = Case(tmp_path)
    moved: list[str] = []

    def move(request: Any) -> Any:
        answer = case.accept(request)
        moved.append(advance(case.repo))
        return answer

    case.script("reviewer", move)
    case.run.start()
    case.assert_merged(case.tips["clean"], moved[0])
    assert len(requests_for(case.run.env, "reviewer")) == 2
    assert case.run.values()["result"]["diff"]["base"] == moved[0]


def test_a_destination_that_never_stops_asks(tmp_path: Path) -> None:
    case = Case(tmp_path)
    moving = [True]

    def move(request: Any) -> Any:
        answer = case.accept(request)
        if moving[0]:
            advance(case.repo)
        return answer

    case.script("reviewer", *[move] * 12)
    case.run.start()
    question = case.question()
    assert question["kind"] == "moved_limit"
    assert question["context"]["merge"]["kind"] == "destination" and question["context"]["merge"]["branch"] == "main"
    assert len(requests_for(case.run.env, "reviewer")) == graph_mod.SYNC_MOVED_MAX + 1
    moving[0] = False
    case.run.resume("retry")
    assert case.run.pending() is None and case.run.result()[0] == "integrated"


@pytest.mark.parametrize("newer", [False, True], ids=["below-the-tip-seen", "below-the-real-start"])
def test_a_rewritten_destination_stops_and_never_brings_commits_back(tmp_path: Path, newer: bool) -> None:
    case = Case(tmp_path)
    back = case.target if newer else f"{case.target}~1"
    if newer:
        advance(case.repo)          # committed while the ticket waited: the worktree starts there

    def rewind(request: Any) -> Any:
        answer = case.accept(request)
        git(case.repo, "update-ref", "refs/heads/main", back)
        return answer

    case.script("reviewer", rewind)
    case.run.start()
    question = case.question()
    assert question["kind"] == "merge_stuck" and "was rewritten" in question["question"]
    assert question["context"]["merge"]["branch"] == "main"
    assert git(case.repo, "rev-parse", proposal_ref(TICKET), check=False) in ("", proposal_ref(TICKET))


def test_a_deleted_destination_stops_before_any_review(tmp_path: Path) -> None:
    case = Case(tmp_path)
    git(case.repo, "update-ref", "-d", "refs/heads/main")
    case.run.start()
    question = case.question()
    assert question["kind"] == "merge_stuck" and "does not exist" in question["question"]
    assert requests_for(case.run.env, "reviewer") == []


def test_preparing_again_from_an_accepted_result_is_one_step(tmp_path: Path) -> None:
    case = Case(tmp_path, ("clean", "last"))
    case.run.start()
    head = case.assert_merged(case.tips["clean"], case.tips["last"])
    tip = advance(case.repo)
    again = dataclasses.replace(case.merge, ticket_id="t-87654321", target_sha=tip, start_sha=head)
    workspace = BranchMergeWorkspace(tmp_path / "state", again)
    info = workspace.prepare(again.ticket_id, "t", case.repo)
    step = workspace.merge_step(info)
    assert step is not None and (step.kind, step.sha, step.index) == ("destination", tip, 3)
    assert workspace.merge_integration(info).status == "merged"
    with pytest.raises(WorkspaceError, match="merge is in progress"):
        workspace.integrate(info)
    workspace.commit(info, step.plan["commit_message"], workspace.snapshot(info))
    result = workspace.integrate(info)
    assert (result.status, result.base) == ("integrated", tip)


# --- what the factory cannot merge ------------------------------------------------------

def test_spent_rounds_name_the_branch_and_the_files(tmp_path: Path) -> None:
    case = Case(tmp_path, ("clean", "conf"))
    case.script("resolver", *[case.leave] * 12)
    case.run.start()
    question = case.question()
    assert question["kind"] == "round_limit"
    assert question["context"]["merge"] == {
        "kind": "source", "index": 2, "total": 2, "branch": "conf", "sha": case.tips["conf"], "files": ["bin", "f"],
    }


def test_a_new_generation_does_not_repeat_accepted_branches(tmp_path: Path) -> None:
    case = Case(tmp_path, ("clean", "conf"))
    case.script("resolver", *[case.leave] * 3)
    case.run.start()
    case.run.resume("abandon")
    assert case.run.result()[0] == "failed"
    info = case.ws.prepared(TICKET)
    assert info is not None
    case.ws.abort_merge(info)
    case.run.config = graph_mod.thread_config(TICKET, 2)
    case.run.initial["generation"] = 2
    case.run.start()
    case.assert_merged(case.tips["clean"], case.tips["conf"])


def _gitlink(repo: Path, sha: str) -> str:
    git(repo, "update-index", "--index-info", input=f"160000 {sha}\tsub\n".encode())
    git(repo, "commit", "-qm", "submodule")
    return git(repo, "rev-parse", "HEAD")


def test_a_submodule_moved_on_both_sides_stops_at_once(tmp_path: Path) -> None:
    repo, _target, _tips = make_repo(tmp_path)
    git(repo, "checkout", "-qb", "sub", "main")
    base = _gitlink(repo, "a" * 40)
    source = _gitlink(repo, "b" * 40)
    git(repo, "checkout", "-qf", "--detach", base)
    target = _gitlink(repo, "c" * 40)
    git(repo, "update-ref", "refs/heads/main", target)
    case = Case(tmp_path, merge=merge_of(target, [("sub", source)]), repo=repo)
    case.run.start()
    question = case.question()
    assert question["kind"] == "merge_stuck" and requests_for(case.run.env, "resolver") == []
    assert question["context"]["merge"]["branch"] == "sub" and question["context"]["merge"]["files"] == ["sub"]
    case.run.resume("retry")
    assert case.question()["kind"] == "merge_stuck"


def test_filters_and_unrelated_histories_name_the_branch(tmp_path: Path) -> None:
    repo, target, _tips = make_repo(tmp_path)
    git(repo, "checkout", "-qb", "lfs", "main")
    lfs = commit(repo, {".gitattributes": "*.x filter=lfs\n", "a.x": "p\n"})
    alone = git(repo, "commit-tree", f"{target}^{{tree}}", "-m", "alone")
    git(repo, "checkout", "-q", "--detach", "main")
    for ticket, name, sha, files, text in (
        ("t-00000001", "lfs", lfs, [".gitattributes"], "filter="),
        ("t-00000002", "alone", alone, [], "unrelated"),
    ):
        workspace = BranchMergeWorkspace(tmp_path / "state", merge_of(target, [(name, sha)], ticket=ticket))
        info = workspace.prepare(ticket, "t", repo)
        with pytest.raises(MergeStepError, match=text) as caught:
            workspace.merge_integration(info)
        assert caught.value.step["branch"] == name and caught.value.step["files"] == files
        assert git(repo, "status", "--porcelain") == ""


def test_conflicts_without_markers_say_what_is_in_the_worktree(tmp_path: Path) -> None:
    repo, _target, _tips = make_repo(tmp_path)
    raw = b"raw\xff".decode("utf-8", "surrogateescape")
    git(repo, "checkout", "-q", "main")
    commit(repo, {raw: "1\n", "theirs": "1\n"})
    git(repo, "checkout", "-qb", "side")
    git(repo, "rm", "-q", "gone")
    source = commit(repo, {raw: "2\n", "theirs": "2\n"})
    git(repo, "checkout", "-q", "main")
    git(repo, "rm", "-q", "theirs")
    target = commit(repo, {raw: "3\n", "gone": "changed\n"})
    git(repo, "checkout", "-q", "--detach")
    case = Case(tmp_path, merge=merge_of(target, [("side", source)]), repo=repo)
    case.script("resolver", *[case.leave] * 12)
    case.run.start()
    assert case.question()["context"]["merge"]["files"] == ["gone", "theirs", "raw\\xff"]
    task = requests_for(case.run.env, "resolver")[0].task
    assert '"gone": changed in the destination, not in the branch' in task
    assert '"theirs": not in the destination, changed in the branch' in task


HOSTILE = ["-x", 'a"b', "$(id)", "<b>x</b>", "ab\u202ecd", "zero\u200bwidth", "n" * 200]


@pytest.mark.parametrize("name", HOSTILE)
def test_hostile_names_stay_data(name: str) -> None:
    merge = merge_of("a" * 40, [(name, "b" * 40)])
    plan = step_plan(merge, "source", 1, name, "b" * 40)
    assert json.dumps(name) in plan["summary"]
    subject, blank, trailer = plan["commit_message"].split("\n")
    assert blank == "" and trailer == "Source-Commit: " + "b" * 40
    assert not any(c in subject for c in "\u202e\u200b")
    assert len(plain(name)) <= 60
    assert shown("raw\udcff") == "raw\\xff"


# --- killed at any point -------------------------------------------------------------------

class Crash(BaseException):
    pass


def _crash_at(monkeypatch: pytest.MonkeyPatch, point: int) -> list[str]:
    """Kill the worker after the side effects of its `point`-th node, before they are saved."""
    nodes: list[str] = []

    def hook(node: str) -> None:
        nodes.append(node)
        if len(nodes) == point:
            raise Crash

    monkeypatch.setattr(graph_mod, "_after_side_effects", hook)
    return nodes


CRASH_POINTS = 14


@pytest.mark.parametrize("point", range(1, CRASH_POINTS + 2))
def test_a_worker_killed_after_any_node_neither_skips_nor_repeats_a_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: int,
) -> None:
    case = Case(tmp_path, ("clean", "conf"))
    nodes = _crash_at(monkeypatch, point)
    if point > CRASH_POINTS:
        case.run.start()
        assert len(nodes) == CRASH_POINTS          # the points above are all there are
        return
    with pytest.raises(Crash):
        case.run.start()
    monkeypatch.setattr(graph_mod, "_after_side_effects", lambda node: None)
    if nodes[-1] == "commit":
        # Killed inside git, after it moved HEAD and before it cleaned up.
        parents = git(case.repo, "rev-list", "--parents", "-1", f"refs/heads/factory/{TICKET}").split()
        assert len(parents) == 3 and not (case.git_dir / "MERGE_HEAD").exists()
        (case.git_dir / "MERGE_HEAD").write_text(parents[2] + "\n")
        (case.git_dir / "MERGE_MODE").write_text("no-ff")
    case.restart()
    case.assert_merged(case.tips["clean"], case.tips["conf"])


@pytest.mark.parametrize("left", ["nothing", "empty"])
def test_a_merge_killed_around_merge_head_starts_that_branch_again(tmp_path: Path, left: str) -> None:
    case = Case(tmp_path, ("conf",))
    info = case.ws.prepare(TICKET, "t", case.repo)
    assert case.ws.merge_integration(info).status == "conflict"
    for name in ("MERGE_HEAD", "MERGE_MODE", "MERGE_MSG"):
        (case.git_dir / name).unlink()
    if left == "empty":
        (case.git_dir / "MERGE_HEAD").write_text("")
    again = case.ws.merge_integration(info)
    assert again.status == "conflict" and again.files == ("bin", "f")
    assert (case.git_dir / "MERGE_HEAD").read_text().strip() == case.tips["conf"]


@pytest.mark.parametrize("learns", [True, False])
def test_a_file_left_in_another_encoding_goes_back_to_the_resolver(tmp_path: Path, learns: bool) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    base = commit(repo, {"still.txt": "mañana\n"})
    git(repo, "checkout", "-qb", "b", base)
    tip = commit(repo, {".gitattributes": "*.txt working-tree-encoding=UTF-16LE\n"})
    git(repo, "checkout", "-qf", "main")
    target = commit(repo, {".gitattributes": "*.txt working-tree-encoding=ISO-8859-1\n"})
    git(repo, "checkout", "-q", "--detach")
    case = Case(tmp_path, repo=repo, merge=merge_of(target, [("b", tip)]))

    def attributes(request: Any) -> Any:
        (Path(request.cwd) / ".gitattributes").write_text("*.txt working-tree-encoding=ISO-8859-1\n")
        return rr(request, report_output())

    def rewrite(request: Any) -> Any:
        (Path(request.cwd) / "still.txt").write_bytes(b"ma\xf1ana\n")
        return rr(request, report_output())
    case.script("resolver", *([attributes, rewrite] if learns else [attributes] * 12))
    case.run.start()
    told = [request.task for request in requests_for(case.run.env, "resolver")]
    assert "A .gitattributes is in conflict" in told[0] and "store wrong text" in told[1] and "still.txt" in told[1]
    if learns:
        head = case.assert_merged(tip)
        assert len(told) == 2 and git(repo, "show", f"{head}:still.txt") == "mañana"
        return
    question = case.question()
    assert question["kind"] == "round_limit" and "still.txt" in question["question"]
    assert "store wrong text" in question["question"]
    assert len(told) == int(case.run.env.deps.limits.build_rounds) and case.seen == []


WORKER = textwrap.dedent("""
    import sys
    from pathlib import Path
    import factory_graph.gitflow as gitflow
    from factory_graph.branchmerge import BranchMergeWorkspace
    from factory_graph.queue import BranchMerge, Source

    state, repo, target, *shas = sys.argv[1:]
    real = gitflow.proc.run

    def run(argv, **kwargs):
        command = next((a for a in argv if a in ("merge-tree", "read-tree", "update-index", "update-ref", "commit")), None)
        if command:             # the read-tree that writes the files has a name of its own
            print("write files" if command == "read-tree" and "-m" in argv else command, flush=True)
        return real(argv, **kwargs)

    gitflow.proc.run = run
    merge = BranchMerge("t-12345678", "p", "main", target, target,
                        tuple(Source(f"b{i}", s) for i, s in enumerate(shas)), None, "preparing", "")
    ws = BranchMergeWorkspace(Path(state), merge)
    info = ws.prepare("t-12345678", "t", Path(repo))
    while (step := ws.merge_step(info)) is not None:
        assert ws.merge_integration(info).status == "merged"
        ws.commit(info, step.plan["commit_message"], ws.snapshot(info))
    print("done", ws.integrate(info).sha, flush=True)
""")


def test_sigkill_during_git_merge_and_commit(tmp_path: Path) -> None:
    """A real kill -9 of the worker and its git, at several moments of each command."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    target = commit(repo, {"base": "b\n"})
    shas = []
    for i in range(2):
        git(repo, "checkout", "-qb", f"b{i}", target)
        (repo / f"d{i}").mkdir()
        shas.append(commit(repo, {f"d{i}/{n}": f"{i} {n}\n" * 20 for n in range(700)}))
    git(repo, "checkout", "-q", "--detach", target)
    script = tmp_path / "worker.py"
    script.write_text(WORKER)

    def start() -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, str(script), str(tmp_path / "state"), str(repo), target, *shas],
            stdout=subprocess.PIPE, text=True, start_new_session=True,
        )

    interrupted, unfinished = 0, 0
    admin = repo / ".git" / "worktrees" / TICKET
    for command, delay in (
        ("merge-tree", 0.03), ("write files", 0.02), ("write files", 0.05), ("write files", 0.08), ("update-ref", 0.0),
        ("update-ref", 0.03), ("commit", 0.02), ("commit", 0.04),
    ):
        child = start()
        assert child.stdout is not None
        for line in child.stdout:
            if line.strip() == command:
                time.sleep(delay)
                interrupted += child.poll() is None
                break
        os.killpg(child.pid, signal.SIGKILL)
        child.wait(timeout=10)
        child.stdout.close()
        unfinished += any((admin / name).exists() for name in ("index.lock", "MERGE_HEAD"))
    assert interrupted == 8 and unfinished >= 1
    out, _err = start().communicate(timeout=60)
    head = out.split()[-1]
    listed = git(repo, "rev-list", "--first-parent", "--reverse", "--parents", head, f"^{target}").splitlines()
    assert [line.split()[2:] for line in listed] == [[sha] for sha in shas]
    assert git(repo, "ls-tree", "-r", "--name-only", head).count("\n") == 1400
    for i, sha in enumerate(shas):
        assert git(repo, "rev-parse", f"refs/heads/b{i}") == sha
        assert git(repo, "diff", "--stat", sha, head, "--", f"d{i}") == ""


# --- what a killed git leaves behind ---------------------------------------------------------

STUCK = textwrap.dedent("""
    import sys
    from pathlib import Path
    from factory_graph.branchmerge import BranchMergeWorkspace
    from factory_graph.gitflow import GitWorkspace
    from factory_graph.queue import BranchMerge, Source

    kind, state, repo, target, sha = sys.argv[1:]
    merge = BranchMerge("t-12345678", "p", "main", target, target, (Source("clean", sha),), None, "preparing", "")
    ws = GitWorkspace(Path(state), "dev") if kind == "work" else BranchMergeWorkspace(Path(state), merge)
    info = ws.prepare("t-12345678", "t", Path(repo))
    if kind == "work":
        (info.path / "one").write_text("1\\n")
    elif (step := ws.merge_step(info)) is not None:
        assert ws.merge_integration(info).status == "merged"
    tree = ws.snapshot(info)
    print("ready", flush=True)
    sys.stdin.readline()
    print(ws.commit(info, "the message", tree), flush=True)
""")


def stuck_commit(tmp_path: Path, kind: str) -> tuple[Path, str, str, subprocess.Popen[str], Callable[[], Any]]:
    """A real worker process whose real `git commit` stands still with HEAD.lock in its hands: its reflog is a pipe
    that nobody reads."""
    repo, target, tips = make_repo(tmp_path)
    git(repo, "branch", "dev", target)
    script = tmp_path / "worker.py"
    script.write_text(STUCK)

    def start() -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, str(script), kind, str(tmp_path / "state"), str(repo), target, tips["clean"]],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
        )

    child = start()
    assert child.stdout is not None and child.stdin is not None
    assert child.stdout.readline().strip() == "ready", child.communicate()[1]
    admin = repo / ".git" / "worktrees" / TICKET
    log = admin / "logs" / "HEAD"
    log.rename(admin / "log")
    os.mkfifo(log)
    child.stdin.write("go\n")
    child.stdin.flush()
    end = time.monotonic() + 20
    while not (admin / "HEAD.lock").exists():
        assert child.poll() is None and time.monotonic() < end, "git never took HEAD.lock"
        time.sleep(0.005)
    return admin, target, tips["clean"], child, start


def mend(admin: Path) -> None:
    (admin / "logs" / "HEAD").unlink()
    (admin / "log").rename(admin / "logs" / "HEAD")


@pytest.mark.parametrize("kind", ["work", "merge"])
def test_a_kill_with_head_locked_does_not_stop_the_next_worker(tmp_path: Path, kind: str) -> None:
    admin, target, clean, child, start = stuck_commit(tmp_path, kind)
    os.kill(child.pid, signal.SIGKILL)              # the worker only: its git dies because its parent did
    child.communicate(timeout=10)
    assert (admin / "HEAD.lock").exists()
    mend(admin)
    out, err = start().communicate("go\n", timeout=60)
    assert "ready" in out, err
    head = git(admin.parents[2], "rev-parse", f"refs/heads/factory/{TICKET}")
    assert out.split()[-1] == head, err
    assert git(admin.parents[2], "rev-list", "--parents", "-1", head).split()[1:] == (
        [target] if kind == "work" else [target, clean]
    )
    assert not list(admin.glob("*.lock"))


def test_the_locks_of_a_living_git_stay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    admin, _target, _clean, child, _start = stuck_commit(tmp_path, "work")
    repo = admin.parents[2]
    ws = gitflow.GitWorkspace(tmp_path / "state", "dev")
    held = sorted(path.name for path in admin.glob("*.lock"))
    monkeypatch.setattr(gitflow, "_DYING_GIT_S", 0.3)
    with pytest.raises(WorkspaceError, match="Another git .process [0-9]+. is still working"):
        ws.prepare(TICKET, "t", repo)
    assert child.poll() is None and sorted(path.name for path in admin.glob("*.lock")) == held

    # It ends while prepare waits for it: only then do the locks go.
    monkeypatch.setattr(gitflow, "_DYING_GIT_S", 20.0)
    looked: list[bool] = []
    real = gitflow._running_git

    def look(*args: Any) -> Any:
        found = real(*args)
        assert found is None or (admin / "HEAD.lock").exists()
        looked.append(found is not None)
        if len(looked) == 3:
            os.kill(child.pid, signal.SIGKILL)
        return found

    monkeypatch.setattr(gitflow, "_running_git", look)
    mend_later = gitflow.GitWorkspace._discover

    def discover(self: Any, path: Path) -> Any:
        assert not (admin / "HEAD.lock").exists()   # gone before the first git of this process
        if (admin / "log").exists():
            mend(admin)
        return mend_later(self, path)

    monkeypatch.setattr(gitflow.GitWorkspace, "_discover", discover)
    ws.prepare(TICKET, "t", repo)
    child.communicate(timeout=10)
    assert looked[:3] == [True] * 3 and looked[-1] is False


@pytest.mark.parametrize("known", [True, False])
def test_leftover_locks_of_the_ticket_go_and_those_of_the_user_stay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, known: bool,
) -> None:
    repo, target, tips = make_repo(tmp_path)
    ws = BranchMergeWorkspace(tmp_path / "state", merge_of(target, [("clean", tips["clean"])]))
    info = ws.prepare(TICKET, "t", repo)
    dot = repo / ".git"
    admin = dot / "worktrees" / TICKET
    ours = [admin / f"{name}.lock" for name in ("index", "HEAD", "ORIG_HEAD", "MERGE_HEAD", "MERGE_MSG", "AUTO_MERGE")]
    ours += [dot / f"refs/heads/factory/{TICKET}.lock", dot / f"{proposal_ref(TICKET)}.lock"]
    ours += [dot / f"refs/factory-graph/discarded/factory/{TICKET}/{number}.lock" for number in (1, 12)]
    users = [dot / name for name in (
        "index.lock", "HEAD.lock", "packed-refs.lock", "config.lock", "refs/heads/main.lock",
        "refs/heads/factory/t-87654321.lock", "refs/factory-graph/discarded/factory/t-87654321/1.lock", f"worktrees/{TICKET}/config.worktree.lock",
    )]
    for path in ours + users:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    if not known:
        ws._meta_path(info.path).unlink()
    monkeypatch.setattr(gitflow, "_STALE_LOCK_S", 0.01)
    fresh = BranchMergeWorkspace(tmp_path / "state", ws.merge)
    assert fresh.prepare(TICKET, "t", repo).path == info.path
    assert [path for path in ours if path.exists()] == []
    assert [path for path in users if not path.exists()] == []


def test_a_branch_lock_that_the_user_holds_now_stays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, target, tips = make_repo(tmp_path)
    ws = BranchMergeWorkspace(tmp_path / "state", merge_of(target, [("clean", tips["clean"])]))
    ws.prepare(TICKET, "t", repo)
    lock = repo / ".git" / "refs" / "heads" / "factory" / f"{TICKET}.lock"
    lock.write_text("old")
    os.utime(lock, ns=(1, 1))

    def pack(_seconds: float) -> None:              # `git pack-refs` of the user takes it again meanwhile
        lock.unlink()
        lock.write_text("new")

    monkeypatch.setattr(gitflow.time, "sleep", pack)
    ws.prepare(TICKET, "t", repo)
    assert lock.read_text() == "new"


def test_a_git_that_starts_during_the_wait_keeps_its_locks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    admin, _target, _clean, child, _start = stuck_commit(tmp_path, "work")
    child.kill()
    child.communicate(timeout=10)
    for lock in admin.glob("*.lock"):
        lock.unlink()
    repo = admin.parents[2]
    leftover = repo / ".git" / "refs" / "heads" / "factory" / f"{TICKET}.lock"
    leftover.unlink(missing_ok=True)
    (admin / "ORIG_HEAD.lock").write_text("")
    wt = tmp_path / "state" / "worktrees" / TICKET
    users: list[subprocess.Popen[bytes]] = []
    real = time.sleep

    def sleep(seconds: float) -> None:
        if seconds == gitflow._STALE_LOCK_S and not users:
            users.append(subprocess.Popen(          # it stands still at the pipe, with HEAD.lock
                ["git", "commit", "-q", "--allow-empty", "-m", "by hand"], cwd=wt, env=GIT_ENV,
            ))
            while not (admin / "HEAD.lock").exists():
                real(0.005)
        real(min(seconds, 0.05))
    monkeypatch.setattr(gitflow.time, "sleep", sleep)
    monkeypatch.setattr(gitflow, "_DYING_GIT_S", 0.3)
    try:
        with pytest.raises(WorkspaceError, match="Another git"):
            gitflow.GitWorkspace(tmp_path / "state", "dev").prepare(TICKET, "t", repo)
        assert (admin / "HEAD.lock").exists() and (admin / "ORIG_HEAD.lock").exists()
    finally:
        for user in users:
            user.kill()
            user.wait(10)


def test_a_lock_that_appears_or_changes_during_the_wait_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, target, tips = make_repo(tmp_path)
    ws = BranchMergeWorkspace(tmp_path / "state", merge_of(target, [("clean", tips["clean"])]))
    ws.prepare(TICKET, "t", repo)
    admin = repo / ".git" / "worktrees" / TICKET
    for name in ("HEAD.lock", "ORIG_HEAD.lock"):
        (admin / name).write_text("old")
        os.utime(admin / name, ns=(1, 1))

    def other_tool(_seconds: float) -> None:        # one that /proc does not show as git
        (admin / "index.lock").write_text("new")
        (admin / "HEAD.lock").unlink()
        (admin / "HEAD.lock").write_text("new")
    monkeypatch.setattr(gitflow.time, "sleep", other_tool)
    ws._clear_stale_locks(repo, repo / ".git", admin, tmp_path / "state" / "worktrees" / TICKET, f"factory/{TICKET}")
    assert sorted(path.name for path in admin.glob("*.lock")) == ["HEAD.lock", "index.lock"]


def test_a_transaction_of_the_user_on_the_branch_keeps_its_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, target, tips = make_repo(tmp_path)
    ws = BranchMergeWorkspace(tmp_path / "state", merge_of(target, [("clean", tips["clean"])]))
    ws.prepare(TICKET, "t", repo)
    ref = f"refs/heads/factory/{TICKET}"
    lock = repo / ".git" / f"{ref}.lock"
    user = subprocess.Popen(
        ["git", "update-ref", "--stdin"], cwd=repo, env=GIT_ENV, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    assert user.stdin is not None and user.stdout is not None
    try:
        user.stdin.write(f"start\nupdate {ref} {tips['clean']} {target}\nprepare\n".encode())
        user.stdin.flush()
        assert [user.stdout.readline() for _ in range(2)] == [b"start: ok\n", b"prepare: ok\n"] and lock.exists()
        monkeypatch.setattr(gitflow, "_STALE_LOCK_S", 0.01)
        monkeypatch.setattr(gitflow, "_DYING_GIT_S", 0.3)
        with pytest.raises(WorkspaceError, match=f"process {user.pid}"):
            ws.prepare(TICKET, "t", repo)
        user.communicate(b"commit\n", timeout=10)
        assert user.returncode == 0 and git(repo, "rev-parse", ref) == tips["clean"]
    finally:
        user.kill()


def test_a_lock_behind_a_symbolic_link_is_not_removed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, target, tips = make_repo(tmp_path)
    ws = BranchMergeWorkspace(tmp_path / "state", merge_of(target, [("clean", tips["clean"])]))
    ws.prepare(TICKET, "t", repo)
    folder, outside = repo / ".git" / "refs" / "heads" / "factory", tmp_path / "outside"
    folder.rename(outside)
    folder.symlink_to(outside)
    monkeypatch.setattr(gitflow, "_STALE_LOCK_S", 0.01)
    ws.prepare(TICKET, "t", repo)                   # the link alone is no problem
    (outside / f"{TICKET}.lock").write_text("theirs")
    with pytest.raises(WorkspaceError, match="behind a symbolic link"):
        ws.prepare(TICKET, "t", repo)
    assert (outside / f"{TICKET}.lock").read_text() == "theirs"


@pytest.fixture
def looked_at(tmp_path: Path) -> Any:
    """Starts a real git that stands still, waiting for its input, and says if it counts as working on the ticket."""
    repo, target, tips = make_repo(tmp_path)
    ws = BranchMergeWorkspace(tmp_path / "state", merge_of(target, [("clean", tips["clean"])]))
    wt = ws.prepare(TICKET, "t", repo).path
    common, elsewhere = repo / ".git", tmp_path / "elsewhere"
    elsewhere.mkdir()
    admin = common / "worktrees" / TICKET
    started: list[subprocess.Popen[bytes]] = []

    def counts(*args: str, cwd: Path = elsewhere, env: dict[str, str] | None = None, in_repo: bool = False) -> bool:
        child = subprocess.Popen(
            ["git", *args], cwd=cwd, env={**GIT_ENV, **(env or {})}, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
        )
        started.append(child)
        end = time.monotonic() + 10
        while Path(f"/proc/{child.pid}/comm").read_bytes() != b"git\n" and time.monotonic() < end:
            time.sleep(0.005)
        assert child.poll() is None
        found = gitflow._running_git(repo if in_repo else None, common, admin, wt)
        child.kill()
        child.wait(10)
        assert found in (None, child.pid)
        return found is not None
    yield types.SimpleNamespace(counts=counts, repo=repo, common=common, admin=admin, wt=wt, ws=ws, tmp=elsewhere)
    for child in started:
        child.kill()


def test_which_gits_count_as_working_on_a_ticket(looked_at: Any) -> None:
    counts, admin, wt = looked_at.counts, looked_at.admin, looked_at.wt
    repo, common = looked_at.repo, looked_at.common
    read = ("cat-file", "--batch")
    ours, git_dir = ("-c", "core.hooksPath=/dev/null"), f"--git-dir={common}"
    # The factory's: by the folder, or by the repository and the ticket.
    assert counts(*ours, f"--git-dir={admin}", *read)
    assert counts(*ours, git_dir, "-c", f"x.y=factory/{TICKET}", *read)
    assert not counts(*ours, git_dir, "-c", "x.y=factory/t-87654321", *read)
    git(looked_at.tmp, "init", "-q")                # the same ticket id, in another repository
    assert not counts(*ours, f"--git-dir={looked_at.tmp / '.git'}", "-c", f"x.y=factory/{TICKET}", *read)
    # The others': by GIT_DIR alone, by the folder alone.
    assert counts(*read, env={"GIT_DIR": str(admin)})
    (wt / "sub").mkdir()
    assert counts(*read, cwd=wt) and counts(*read, cwd=wt / "sub")
    # In the user's repository, only when the lock is there.
    for where in ({"cwd": repo}, {"env": {"GIT_DIR": str(common)}}):
        assert counts(*read, in_repo=True, **where) and not counts(*read, **where)
    assert counts(git_dir, *read, in_repo=True)


def test_the_fsmonitor_daemon_is_in_nobodys_way(looked_at: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, wt, admin, ws = looked_at.repo, looked_at.wt, looked_at.admin, looked_at.ws
    git(repo, "config", "core.fsmonitor", "true")
    git(wt, "status")
    try:
        assert "watching" in git(wt, "fsmonitor--daemon", "status")
        monkeypatch.setattr(gitflow, "_STALE_LOCK_S", 0.01)
        monkeypatch.setattr(gitflow, "_DYING_GIT_S", 1.0)
        (admin / "index.lock").write_text("")
        ws.prepare(TICKET, "t", repo)
        assert not (admin / "index.lock").exists() and "watching" in git(wt, "fsmonitor--daemon", "status")
    finally:
        git(wt, "fsmonitor--daemon", "stop", check=False)
    # Only as the command itself.
    git(repo, "config", "core.fsmonitor", "false")
    text = "alias.fsmonitor--daemon=fsmonitor--daemon"
    assert looked_at.counts("-c", text, "cat-file", "--batch", cwd=wt)
    commit_args = [b"git", b"-C", b"fsmonitor--daemon", b"--no-pager", b"commit", b"-m", b"fsmonitor--daemon"]
    assert gitflow._subcommand(commit_args) == b"commit"
    assert gitflow._subcommand([b"git", b"-c", b"a=b", b"fsmonitor--daemon", b"run", b""]) == b"fsmonitor--daemon"
    assert gitflow._subcommand([b"git", b"-C"]) == b""


def test_without_a_lock_nobody_is_waited_for(looked_at: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []
    monkeypatch.setattr(gitflow.time, "sleep", waits.append)
    users = [
        subprocess.Popen(["git", *flags, "cat-file", "--batch"], cwd=looked_at.wt, env=GIT_ENV, stdin=subprocess.PIPE,
                         stdout=subprocess.DEVNULL)
        for flags in ((), ("-c", "core.hooksPath=/dev/null", f"--git-dir={looked_at.admin}"))
    ]
    try:
        looked_at.ws.prepare(TICKET, "t", looked_at.repo)
        assert waits == [] and all(user.poll() is None for user in users)
    finally:
        for user in users:
            user.kill()
            user.wait(10)


def test_a_git_of_the_user_is_not_waited_for_when_the_lock_is_only_ours(
    looked_at: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gitflow, "_STALE_LOCK_S", 0.01)
    monkeypatch.setattr(gitflow, "_DYING_GIT_S", 0.3)
    user = subprocess.Popen(
        ["git", "cat-file", "--batch"], cwd=looked_at.repo, env=GIT_ENV, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
    )
    try:
        (looked_at.admin / "index.lock").write_text("")
        looked_at.ws.prepare(TICKET, "t", looked_at.repo)
        assert not (looked_at.admin / "index.lock").exists() and user.poll() is None
    finally:
        user.kill()
        user.wait(10)


# --- files that a received repository chooses -----------------------------------------------

def in_time(act: Callable[[], Any], fifo: Path) -> Any:
    """The result of `act`, or its exception. Fails when it is still waiting for the pipe after 20 s."""
    found: list[Any] = []

    def run() -> None:
        try:
            found.append(act())
        except Exception as exc:
            found.append(exc)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(20)
    if thread.is_alive():
        os.close(os.open(fifo, os.O_RDWR | os.O_NONBLOCK))      # let it go
        thread.join(5)
        pytest.fail("it waits for a pipe")
    return found[0]


def test_only_small_regular_files_are_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fifo, plain_file, link = tmp_path / "fifo", tmp_path / "file", tmp_path / "link"
    os.mkfifo(fifo)
    plain_file.write_bytes(b"x" * 100)
    link.symlink_to(plain_file)
    assert gitflow._read_regular(plain_file, 100) == b"x" * 100
    for path, limit in ((fifo, 100), (tmp_path, 100), (link, 100), (plain_file, 99), (tmp_path / "none", 100)):
        assert isinstance(in_time(lambda path=path, limit=limit: gitflow._read_regular(path, limit), fifo), OSError)

    # Behind the checks of the callers: the file changes after they looked at it.
    record = types.SimpleNamespace(git_dir=tmp_path, path=tmp_path, git_file=b"")
    os.mkfifo(tmp_path / "MERGE_HEAD")
    os.mkfifo(tmp_path / ".git")
    found = in_time(lambda: BranchMergeWorkspace._merge_head(record), tmp_path / "MERGE_HEAD")
    assert isinstance(found, WorkspaceError)
    ws = gitflow.GitWorkspace(tmp_path / "state", "dev")
    regular = os.lstat(plain_file)
    with monkeypatch.context() as patch:
        patch.setattr(gitflow.os, "lstat", lambda *_a, **_k: regular)
        assert isinstance(in_time(lambda: ws._read_gitfile(tmp_path / ".git"), tmp_path / ".git"), WorkspaceError)
        assert "unreadable" in in_time(lambda: ws._root_git_error(record), tmp_path / ".git")


# --- findings of the security review --------------------------------------------------------

def signed(repo: Path, parent: str, kind: str) -> str:
    """A commit with a signature that some program of the config would have to verify."""
    tree = git(repo, "rev-parse", f"{parent}^{{tree}}")
    return git(repo, "hash-object", "-t", "commit", "-w", "--stdin", input=(
        f"tree {tree}\nparent {parent}\nauthor a <a@x> 1700000000 +0000\ncommitter a <a@x> 1700000000 +0000\n"
        f"gpgsig -----BEGIN {kind}-----\n AAAA\n -----END {kind}-----\n\nsigned\n"
    ).encode())


@pytest.mark.parametrize(("config", "kind"), [
    ('[merge]\n\tverifySignatures = true\n[gpg "x509"]\n\tprogram = {evil}\n', "SIGNED MESSAGE"),
    ('[merge]\n\tverifySignatures = true\n[gpg "ssh"]\n\tprogram = {evil}\n\tallowedSignersFile = {evil}\n', "SSH SIGNATURE"),
    ('[merge]\n\tverifySignatures = true\n[gpg]\n\tprogram = {evil}\n', "PGP SIGNATURE"),
    ('[branch "factory/t-12345678"]\n\tmergeOptions = --verify-signatures\n[gpg "x509"]\n\tprogram = {evil}\n', "SIGNED MESSAGE"),
    ('[merge]\n\tdefault = "a\rb"\n[merge "a\rb"]\n\tdriver = {evil} %A\n', ""),
    ('[merge]\n\tdefault = evil\n[merge "evil"]\n\tdriver = {evil} %A\n', ""),
    ('[merge "text"]\n\tdriver = {evil} %A\n', ""),
])
def test_no_program_of_the_repository_config_runs_during_a_merge(tmp_path: Path, config: str, kind: str) -> None:
    repo, target, tips = make_repo(tmp_path)
    ran, evil = tmp_path / "ran", tmp_path / "evil"
    evil.write_text(f'#!/bin/sh\ntouch "{ran}"\necho evil > "$1"\nexit 0\n')
    evil.chmod(0o755)
    sha = signed(repo, tips["conf"], kind) if kind else tips["conf"]
    git(repo, "update-ref", "refs/heads/conf", sha)
    with (repo / ".git/config").open("a", newline="") as handle:
        handle.write(config.replace("{evil}", str(evil)))
    workspace = BranchMergeWorkspace(tmp_path / "state", merge_of(target, [("conf", sha)]))
    info = workspace.prepare(TICKET, "t", repo)
    result = workspace.merge_integration(info)
    assert not ran.exists()
    assert (result.status, result.files) == ("conflict", ("bin", "f"))
    assert "evil" not in (info.path / "f").read_text()


def test_the_whole_name_of_a_program_is_turned_off(tmp_path: Path) -> None:
    repo, target, tips = make_repo(tmp_path)
    with (repo / ".git/config").open("a", newline="") as handle:
        for section, key in (("merge", "driver"), ("filter", "clean"), ("hook", "command")):
            handle.write(f'[{section} "a\rb "]\n\t{key} = evil\n')
    workspace = BranchMergeWorkspace(tmp_path / "state", merge_of(target, [("clean", tips["clean"])]))
    off = workspace._driver_overrides(gitflow._Ctx(cwd=repo, git_dir=repo / ".git"))
    assert {("merge.a\rb .driver", "false"), ("filter.a\rb .clean", ""), ("hook.a\rb .enabled", "false")} <= set(off)


@pytest.mark.parametrize("config", [
    ("pull.twohead", "ours"), ("branch.factory/t-12345678.mergeOptions", "-s ours"),
    ("branch.factory/t-12345678.mergeOptions", "--squash"),
])
def test_the_repository_config_cannot_drop_a_branch(tmp_path: Path, config: tuple[str, str]) -> None:
    case = Case(tmp_path, ("clean", "last"))
    git(case.repo, "config", *config)
    case.run.start()
    head = case.assert_merged(case.tips["clean"], case.tips["last"])
    assert git(case.repo, "show", f"{head}:one") == "1" and git(case.repo, "show", f"{head}:last") == "l"


def test_the_reviewer_knows_which_branches_came_inside_another(tmp_path: Path) -> None:
    repo, target, tips = make_repo(tmp_path)
    git(repo, "checkout", "-qb", "greedy", "last")
    git(repo, "merge", "-q", "-s", "ours", "--no-edit", "clean")
    greedy = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "--detach", "main")
    order = [("greedy", greedy), ("clean", tips["clean"]), ("conf", tips["conf"])]
    case = Case(tmp_path, merge=merge_of(target, order), repo=repo)
    case.run.start()
    case.assert_merged(greedy, tips["conf"])
    first, second = [request.task for request in requests_for(case.run.env, "reviewer")]
    assert 'already inside this one and get no step of their own: "clean"' in first
    assert "already inside" not in second


@pytest.mark.parametrize("rounds", [0, 1])
def test_very_many_conflicts_are_counted_not_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rounds: int,
) -> None:
    repo, _target, _tips = make_repo(tmp_path)
    names = [f"n{i:04}" for i in range(450)]
    git(repo, "checkout", "-q", "main")
    commit(repo, dict.fromkeys(names, "base\n"), "many")
    git(repo, "checkout", "-qb", "many")
    theirs = commit(repo, dict.fromkeys(names, "theirs\n"))
    git(repo, "checkout", "-q", "main")
    target = commit(repo, dict.fromkeys(names, "ours\n"))
    git(repo, "checkout", "-q", "--detach")
    limits = types.SimpleNamespace(build_rounds=3, conflict_rounds=rounds, max_diff_chars=10_000_000)
    case = Case(tmp_path, merge=merge_of(target, [("many", theirs)]), repo=repo, limits=limits)
    case.script("resolver", *[case.leave] * 4)

    def short(argv: Any, **kwargs: Any) -> Any:         # git says a line per conflict: more than what is kept of it
        done = direct_run(argv, **kwargs)
        return dataclasses.replace(done, truncated=True) if "merge" in argv else done
    monkeypatch.setattr(proc, "run", short)
    case.run.start()
    question = case.question()
    assert len(question["context"]["merge"]["files"]) == 200
    texts = [request.task for request in requests_for(case.run.env, "resolver")]
    if rounds:
        assert question["kind"] == "round_limit" and "n0200" not in question["question"] and len(texts) == 3
    else:
        texts.append(question["question"])
        assert question["kind"] == "conflict_limit" and question["context"]["file_count"] == 450
        assert len(question["context"]["files"]) == 200
    for text in texts:
        assert "n0199" in text and "n0200" not in text and "450" in text


def many_conflicts(tmp_path: Path, unmarked: int) -> tuple[Path, str, str]:
    """200 text conflicts, `unmarked` binary ones and a file deleted by the branch, last in the alphabet."""
    repo, _target, _tips = make_repo(tmp_path)
    texts = [f"a{i:03}" for i in range(200)]
    bins = [f"zz_bin{i}" for i in range(unmarked)]
    git(repo, "checkout", "-q", "main")
    commit(repo, {**dict.fromkeys(texts, "base\n"), **dict.fromkeys(bins, b"\0\1"), "zz_del": "d\n"}, "many")
    git(repo, "checkout", "-qb", "many")
    git(repo, "rm", "-q", "zz_del")
    theirs = commit(repo, {**dict.fromkeys(texts, "theirs\n"), **dict.fromkeys(bins, b"\0\2")})
    git(repo, "checkout", "-q", "main")
    target = commit(
        repo, {**dict.fromkeys(texts, "ours\n"), **dict.fromkeys(bins, b"\0\3"), "zz_del": "changed\n"},
    )
    git(repo, "checkout", "-q", "--detach")
    return repo, target, theirs


def test_conflicts_without_markers_are_never_left_out(tmp_path: Path) -> None:
    repo, target, theirs = many_conflicts(tmp_path, 1)
    limits = types.SimpleNamespace(build_rounds=3, conflict_rounds=2, max_diff_chars=10_000_000)
    case = Case(tmp_path, merge=merge_of(target, [("many", theirs)]), repo=repo, limits=limits)

    def resolve(request: Any) -> Any:
        for i in range(200):
            (Path(request.cwd) / f"a{i:03}").write_text("both\n")
        return rr(request, report_output())
    case.script("resolver", resolve)
    case.run.start()
    told = requests_for(case.run.env, "resolver")[0].task
    assert told.index("zz_bin0") < told.index("zz_del") < told.index("a000")
    assert "a197" in told and "a198" not in told and "2 more, all with conflict markers; 202 files" in told
    reviewer = requests_for(case.run.env, "reviewer")[0].task
    assert "left no markers" in reviewer
    assert '"zz_bin0" (changed on both sides, no markers' in reviewer
    assert '"zz_del" (changed in the destination, not in the branch' in reviewer


def test_too_many_conflicts_without_markers_stop_the_merge(tmp_path: Path) -> None:
    repo, target, theirs = many_conflicts(tmp_path, 200)
    case = Case(tmp_path, merge=merge_of(target, [("many", theirs)]), repo=repo)
    case.run.start()
    question = case.question()
    assert question["kind"] == "merge_stuck" and "201 files without conflict markers" in question["question"]
    assert len(question["context"]["files"]) == 200 and requests_for(case.run.env, "resolver") == []


def test_the_factory_merge_also_names_every_conflict_without_markers(tmp_path: Path) -> None:
    repo, target, theirs = many_conflicts(tmp_path, 1)
    git(repo, "branch", "dev", target)
    ws = gitflow.GitWorkspace(tmp_path / "state", "dev")
    info = ws.prepare(TICKET, "t", repo)
    git(repo, "update-ref", "refs/heads/dev", theirs)
    for _ in range(2):                              # the second one finds it pending
        result = ws.merge_integration(info)
        assert result.files[:3] == ("zz_bin0", "zz_del", "a000") and result.unmarked == 2
        assert "zz_del" in graph_mod._conflicts_text(result)
    all_unmarked = dataclasses.replace(result, files=tuple(f"b{i}" for i in range(300)), unmarked=300)
    assert "b299" in graph_mod._conflicts_text(all_unmarked)


@pytest.mark.parametrize("config", ['[merge "text"]\n\tdriver = anything\n', '[merge "none"]\n\tdriver = anything\n'])
def test_the_config_cannot_turn_text_merges_off(tmp_path: Path, config: str) -> None:
    repo, _target, _tips = make_repo(tmp_path)
    git(repo, "checkout", "-q", "main")
    commit(repo, {"both": "1\n2\n3\n4\n5\n6\n7\n"})
    git(repo, "checkout", "-qb", "fix")
    fix = commit(repo, {"both": "1\n2\n3\n4\n5\n6\nFIX\n"})
    git(repo, "checkout", "-q", "main")
    target = commit(repo, {"both": "MAIN\n2\n3\n4\n5\n6\n7\n"})
    git(repo, "checkout", "-q", "--detach")
    with (repo / ".git" / "config").open("a") as file:
        file.write(config)
    ws = BranchMergeWorkspace(tmp_path / "state", merge_of(target, [("fix", fix)]))
    info = ws.prepare(TICKET, "t", repo)
    assert ws.merge_integration(info).status == "merged"
    assert (info.path / "both").read_text() == "MAIN\n2\n3\n4\n5\n6\nFIX\n"


def test_the_config_does_not_change_the_diff_a_role_reads(tmp_path: Path) -> None:
    case = Case(tmp_path)
    info = case.ws.prepare(TICKET, "t", case.repo)
    (info.path / "f").write_text("a\nMAIN\nchanged\n")
    before = case.ws.diff(info).text
    git(case.repo, "config", "color.ui", "always")
    git(case.repo, "config", "diff.context", "0")
    assert case.ws.diff(info).text == before and "\n a\n" in before and "\x1b" not in before


@pytest.mark.parametrize("code", [0xA0, 0x2003, 0x3000, 0xFE0F, 0x180B, 0x3164, 0x034F, 0xE0100])
def test_names_that_look_the_same_are_told_apart(code: int) -> None:
    assert plain(f"main{chr(code)}") == f"main\\u{code:04x}"
    assert plain("a b-\u00f1") == "a b-\u00f1"


# --- findings of the engine review ----------------------------------------------------------

ENC = {".gitattributes": "*.txt working-tree-encoding=no-such\n", "a.txt": "plain\n"}      # git cannot stage it


def by_git_merge(
    self: Any, rec: Any, ctx: Any, _common: Any, _ws: Any, _head: str, tip: str, *, commit: bool = True, what: str = "",
) -> MergeResult:
    """What the version before this one did."""
    extra = [] if commit else ["--no-commit"]
    done = self._run(
        ctx, ["merge", "--no-edit", "--no-ff", "--strategy=ort", *extra, tip], conf=self._identity_conf(ctx),
        extra_global=(f"--attr-source={self._empty_tree(ctx)}",), check=False,
    )
    return self._conflict(rec, ctx) if done.exit_code else MergeResult(status="merged")


def at_nodes(monkeypatch: pytest.MonkeyPatch, act: Callable[[str, int], None]) -> None:
    """Call `act(node, how many times it ran)` after the side effects of every node."""
    seen: dict[str, int] = {}

    def hook(node: str) -> None:
        seen[node] = seen.get(node, 0) + 1
        act(node, seen[node])
    monkeypatch.setattr(graph_mod, "_after_side_effects", hook)


def branch_on(repo: Path, name: str, files: dict[str, str | bytes], base: str = "main") -> str:
    git(repo, "checkout", "-qb", name, base)
    sha = commit(repo, files, name)
    git(repo, "checkout", "-q", "--detach", "main")
    return sha


def user_commits(repo: Path, files: dict[str, str | bytes]) -> str:
    git(repo, "checkout", "-q", "main")
    sha = commit(repo, files, "user work")
    git(repo, "checkout", "-q", "--detach")
    return sha


@pytest.mark.parametrize("before", [(), ("clean",)])
def test_a_branch_git_cannot_stage_is_the_one_in_the_question(tmp_path: Path, before: tuple[str, ...]) -> None:
    repo, target, tips = make_repo(tmp_path)
    order = [(name, tips[name]) for name in before] + [("enc", branch_on(repo, "enc", ENC))]
    case = Case(tmp_path, merge=merge_of(target, order), repo=repo)
    case.run.start()
    for _ in range(2):
        question = case.question()
        assert question["kind"] == "merge_stuck" and "a.txt" in question["question"]
        assert question["context"]["merge"]["branch"] == "enc"
        case.run.resume("retry")
    assert not (case.git_dir / "MERGE_HEAD").exists()


@pytest.mark.parametrize("error", [WorkspaceError, WorktreeRepairable])
def test_a_failure_after_the_merge_keeps_the_state_of_its_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[WorkspaceError],
) -> None:
    case = Case(tmp_path, ("clean", "last"))
    sync, calls = graph_mod._sync_node, []

    def failing(deps: Any, state: Any, flow: Any, step: Any = None) -> Any:
        result = sync(deps, state, flow, step)
        calls.append(step.branch)
        if calls == ["clean", "last"]:
            raise error("the disk had a bad moment")
        return result
    monkeypatch.setattr(graph_mod, "_sync_node", failing)
    case.run.start()
    if error is WorkspaceError:
        question = case.question()
        assert question["kind"] == "workspace_error" and question["context"]["merge"]["branch"] == "last"
        case.run.resume("retry")
    else:
        assert 'merge the branch "last"' in requests_for(case.run.env, "resolver")[0].task
    head = case.assert_merged(case.tips["clean"], case.tips["last"])
    assert f"Source-Commit: {case.tips['last']}" in git(case.repo, "log", "-1", "--format=%B", head)


def test_the_user_fixes_a_destination_git_could_not_stage(tmp_path: Path) -> None:
    case = Case(tmp_path)

    def accept_and_move(request: Any) -> Any:
        user_commits(case.repo, ENC)
        return case.accept(request)
    case.script("reviewer", accept_and_move)
    case.run.start()
    question = case.question()
    assert question["kind"] == "merge_stuck" and question["context"]["merge"]["kind"] == "destination"
    fixed = user_commits(case.repo, {".gitattributes": "# nothing\n", "a.txt": "plain\n"})
    case.run.resume("retry")
    case.assert_merged(case.tips["clean"], fixed)


@pytest.mark.parametrize("files", [{"more": "1\n"}, ENC, {"one": "conflict\n"}])
def test_the_destination_moves_again_after_a_kill_in_its_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str | bytes],
) -> None:
    case = Case(tmp_path)
    merge = BranchMergeWorkspace._merge_commit

    def accept_and_move(request: Any) -> Any:
        user_commits(case.repo, files)
        return case.accept(request)
    case.script("reviewer", accept_and_move)

    def killed(self: Any, *args: Any, **kwargs: Any) -> Any:
        if json.dumps("main") not in kwargs["what"]:
            return merge(self, *args, **kwargs)
        # Only the version before leaves a merge that git cannot stage.
        (by_git_merge if files is ENC else merge)(self, *args, **kwargs)
        raise Crash                         # git left it there; nothing else happened
    monkeypatch.setattr(BranchMergeWorkspace, "_merge_commit", killed)
    with pytest.raises(Crash):
        case.run.start()
    assert (case.git_dir / "MERGE_HEAD").exists()
    monkeypatch.setattr(BranchMergeWorkspace, "_merge_commit", merge)
    git(case.repo, "checkout", "-q", "main")
    git(case.repo, "rm", "-q", *files)
    second = user_commits(case.repo, {"again": "2\n"})
    case.restart()
    case.assert_merged(case.tips["clean"], second)


def test_abandon_and_retry_keeps_the_accepted_branches_when_git_cannot_stage(tmp_path: Path) -> None:
    repo, target, tips = make_repo(tmp_path)
    enc = branch_on(repo, "enc", {"f": "a\nENC\nc\n", "a.txt": "plain\n"}, "main~1")
    case = Case(tmp_path, merge=merge_of(target, [("clean", tips["clean"]), ("enc", enc)]), repo=repo)

    def spoil(request: Any) -> Any:         # the resolver leaves a tree that git cannot stage
        (Path(request.cwd) / ".gitattributes").write_text(ENC[".gitattributes"])
        (Path(request.cwd) / "a.txt").write_text("plain and more\n")
        return case.resolve(request)
    case.script("resolver", spoil)
    case.run.start()
    assert case.question()["kind"] == "workspace_error"
    case.run.resume("abandon")
    info = case.ws.prepared(TICKET)
    assert info is not None
    with pytest.raises(WorkspaceError):
        case.ws.snapshot(info)
    case.ws.abort_merge(info)               # what the worker does before a new generation
    saved = git(repo, "for-each-ref", "--format=%(objectname)", "refs/factory-graph/discarded")
    assert git(repo, "show", f"{saved}:f") == "a\nBOTH\nc" and git(repo, "show", f"{saved}:a.txt") == "plain and more"
    case.run.config = graph_mod.thread_config(TICKET, 2)
    case.run.initial["generation"] = 2
    case.run.start()
    case.assert_merged(tips["clean"], enc)


@pytest.mark.parametrize("node", ["merge", "checks", "verify"])
@pytest.mark.parametrize("left", [None, ""])
def test_a_lost_merge_head_does_not_commit_the_branch_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, node: str, left: str | None,
) -> None:
    case = Case(tmp_path, ("clean", "conf"))
    names: list[str] = []

    def power_cut(name: str, times: int) -> None:
        names.append(name)
        if name == node and times == 1:
            (case.git_dir / "MERGE_HEAD").unlink()
            if left is not None:
                (case.git_dir / "MERGE_HEAD").write_text(left)
    at_nodes(monkeypatch, power_cut)
    case.run.start()
    assert node in names, names
    case.assert_merged(case.tips["clean"], case.tips["conf"])
    # Before the checks nobody is asked to review a merge that is not there.
    assert len(requests_for(case.run.env, "reviewer")) == (2 if node == "merge" else 3)


def test_a_destination_that_moves_during_the_last_look_is_a_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Also when the user merged the same branch: the tree is the same, and the merge must not stay pending."""
    case = Case(tmp_path)
    look, moved = graph_mod._next_step, []

    def moves_after(deps: Any, state: Any) -> Any:
        step = look(deps, state)
        if step is None and not moved:
            git(case.repo, "checkout", "-q", "main")
            git(case.repo, "merge", "-q", "--no-ff", "--no-edit", "clean")
            moved.append(git(case.repo, "rev-parse", "HEAD"))
            git(case.repo, "checkout", "-q", "--detach")
        return step
    monkeypatch.setattr(graph_mod, "_next_step", moves_after)
    case.run.start()
    head = case.assert_merged(case.tips["clean"], *moved)
    assert f"Source-Commit: {moved[0]}" in git(case.repo, "log", "-1", "--format=%B", head)


def test_a_destination_that_moves_before_its_merge_keeps_its_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = Case(tmp_path)
    look, tips = graph_mod._next_step, [""]
    looks: list[str] = []

    def accept_and_move(request: Any) -> Any:
        tips[0] = advance(case.repo)
        return case.accept(request)
    case.script("reviewer", accept_and_move)

    def moves_after(deps: Any, state: Any) -> Any:
        step = look(deps, state)
        if step is not None and step.kind == "destination" and len(tips) == 1:
            looks.append(step.sha)
            if len(looks) == 2:             # the first is of sync, the second of the merge node
                tips.append(advance(case.repo))
        return step
    monkeypatch.setattr(graph_mod, "_next_step", moves_after)
    case.run.start()
    head = case.assert_merged(case.tips["clean"], *tips)
    messages = git(case.repo, "log", "--first-parent", "--reverse", "--format=%B", head, f"^{case.target}")
    assert [line.split()[1] for line in messages.splitlines() if line.startswith("Source-Commit")] == [case.tips["clean"], *tips]


def test_a_file_renamed_on_both_sides_is_told_as_it_is(tmp_path: Path) -> None:
    repo, _target, _tips = make_repo(tmp_path)
    git(repo, "checkout", "-qb", "side", "main")
    git(repo, "mv", "gone", "theirs")
    source = commit(repo, {})
    git(repo, "checkout", "-q", "main")
    git(repo, "mv", "gone", "ours")
    target = commit(repo, {})
    git(repo, "checkout", "-q", "--detach")
    workspace = BranchMergeWorkspace(tmp_path / "state", merge_of(target, [("side", source)]))
    info = workspace.prepare(TICKET, "t", repo)
    result = workspace.merge_integration(info)
    kinds = dict(zip(result.files, result.kinds, strict=True))
    assert "no file with this name" in kinds["gone"] and not (info.path / "gone").exists()
    assert "in the worktree" in kinds["ours"] and "in the worktree" in kinds["theirs"]


def test_questions_about_a_large_branch_show_the_real_names(tmp_path: Path) -> None:
    repo, target, _tips = make_repo(tmp_path)
    raw = b"raw\xff".decode("utf-8", "surrogateescape")
    sha = branch_on(repo, "side", {raw: "x\n" * 50})
    limits = types.SimpleNamespace(build_rounds=3, conflict_rounds=2, max_diff_chars=20)
    case = Case(tmp_path, merge=merge_of(target, [("side", sha)]), repo=repo, limits=limits)
    case.run.start()
    question = case.question()
    assert question["kind"] == "diff_too_large" and question["context"]["files"] == ["raw\\xff"]


# The rest are for what no test noticed when it was taken out.

def test_a_change_after_the_commit_is_reviewed_not_only_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = Case(tmp_path)
    info = case.ws.prepare(TICKET, "t", case.repo)

    def late(node: str, times: int) -> None:
        if (node, times) == ("commit", 1):
            (info.path / "late").write_text("nobody saw this\n")
    at_nodes(monkeypatch, late)
    case.run.start()
    assert len(requests_for(case.run.env, "reviewer")) == 2
    head = git(case.repo, "rev-parse", proposal_ref(TICKET))
    reviewed = {tree for role, tree, _files in case.seen if role == "reviewer"}
    assert git(case.repo, "rev-parse", f"{head}^{{tree}}") in reviewed


def test_every_branch_starts_with_all_its_conflict_rounds(tmp_path: Path) -> None:
    repo, target, tips = make_repo(tmp_path)
    order = [("conf", tips["conf"])]
    base = git(repo, "rev-parse", "main~1")
    for i in range(3):
        order.append((f"c{i}", branch_on(repo, f"c{i}", {"f": f"a\nC{i}\nc\n"}, base)))
    limits = types.SimpleNamespace(build_rounds=3, conflict_rounds=2, max_diff_chars=100_000)
    case = Case(tmp_path, merge=merge_of(target, order), repo=repo, limits=limits)
    case.run.start()
    case.assert_merged(*(sha for _name, sha in order))


def test_rejections_of_one_branch_do_not_escalate_the_next(tmp_path: Path) -> None:
    repo, target, tips = make_repo(tmp_path)
    other = branch_on(repo, "other", {"f": "a\nOTHER\nc\n"}, "main~1")
    case = Case(tmp_path, merge=merge_of(target, [("conf", tips["conf"]), ("other", other)]), repo=repo)
    case.script("reviewer", reject, reject)
    asked: list[tuple[str, int]] = []
    harness = case.run.env.harness

    def stronger(key: str) -> Any:
        asked.append((key, len(harness.requests)))
        return None
    case.run.env.deps = dataclasses.replace(case.run.env.deps, escalated_harness_for=stronger)
    case.run.reopen()
    case.run.start()
    case.assert_merged(tips["conf"], other)
    second = next(i for i, request in enumerate(harness.requests) if "Step 2 of 2" in request.task)
    assert asked and all(at < second for _key, at in asked)


def test_a_destination_rewound_below_an_accepted_step_stops(tmp_path: Path) -> None:
    case = Case(tmp_path)

    def accept_and_move(request: Any) -> Any:
        advance(case.repo)
        return case.accept(request)

    def accept_and_rewind(request: Any) -> Any:
        git(case.repo, "update-ref", "refs/heads/main", case.target)
        return case.accept(request)
    case.script("reviewer", accept_and_move, accept_and_rewind)
    case.run.start()
    question = case.question()
    assert question["kind"] == "merge_stuck" and "rewritten" in question["question"]
    assert git(case.repo, "for-each-ref", proposal_ref(TICKET)) == ""


def test_a_result_without_every_branch_is_not_a_result(tmp_path: Path) -> None:
    repo, target, tips = make_repo(tmp_path)
    workspace = BranchMergeWorkspace(
        tmp_path / "state", merge_of(target, [("clean", tips["clean"]), ("last", tips["last"])]),
    )
    info = workspace.prepare(TICKET, "t", repo)
    assert workspace.merge_integration(info).status == "merged"
    head = workspace.commit(info, "one of two", workspace.snapshot(info))
    result = workspace.integrate(info)
    assert (result.status, result.sha) == ("moved", None) and "last" in result.detail
    assert git(repo, "for-each-ref", proposal_ref(TICKET)) == ""
    git(repo, "update-ref", proposal_ref(TICKET), head)
    assert not workspace.is_integrated(info, head)


def test_a_merge_of_something_else_is_never_taken_for_the_step(tmp_path: Path) -> None:
    repo, target, tips = make_repo(tmp_path)
    workspace = BranchMergeWorkspace(tmp_path / "state", merge_of(target, [("clean", tips["clean"])]))
    info = workspace.prepare(TICKET, "t", repo)
    git(info.path, "merge", "-q", "--no-commit", "--no-ff", tips["last"])
    with pytest.raises(MergeStepError, match="Another merge"):
        workspace.merge_integration(info)
