"""The user's side of merging branches: the list, the ticket, and the only click that moves a branch."""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from factory_graph import branchdesk
from factory_graph.api.schema import BranchList, ProjectDoc
from factory_graph.api.schema import BranchMerge as BranchMergeView
from factory_graph.branchdesk import BranchDesk
from factory_graph.branchmerge import BranchMergeWorkspace
from factory_graph.contracts import WorkspaceError, shown
from factory_graph.integration import Integration, ProjectGit
from factory_graph.mergeflow import MergeConflict, MergeDesk, MergeError, MergeStateError, proposal_ref
from factory_graph.queue import ConflictError, Source, TicketQueue
from test_branch_engine import GIT_ENV, HOSTILE, advance, commit, fast_git, git, in_time, make_repo  # noqa: F401

PINS = "refs/factory-graph/pins/"


class Desk:
    """A project whose tickets are worked on by hand, with the real workspace."""

    def __init__(self, tmp_path: Path) -> None:
        self.repo, self.target, self.tips = make_repo(tmp_path)
        self.state = tmp_path / "state"
        self.queue = TicketQueue(self.state)
        self.integration = Integration(self.state, queue=self.queue)
        self.desk = BranchDesk(self.queue, self.integration)
        self.project = ProjectDoc.model_construct(
            id="p", name="P", repo=str(self.repo), integration_branch="factory/integration", target_branch="main",
        )

    def tip(self, name: str) -> str:
        return git(self.repo, "rev-parse", "--verify", "-q", f"refs/heads/{name}", check=False)

    def refs(self, prefix: str = "refs/heads") -> str:
        return git(self.repo, "for-each-ref", "--format=%(refname) %(objectname)", prefix)

    def pins(self) -> set[str]:
        return {line.split()[1] for line in self.refs(PINS).splitlines()}

    def merge_state(self, ticket_id: str) -> str:
        row = self.queue.get_branch_merge(ticket_id)
        assert row is not None
        return row.state

    def rows(self, target: str | None = None) -> dict[str, dict[str, Any]]:
        listed = self.desk.branches(self.project, target)
        BranchList.model_validate(listed)
        return {row["name"]: row for row in listed["branches"]}

    def create(self, *names: str, key: str = "k", target: str = "main") -> dict[str, Any]:
        view = self.desk.create(
            self.project, Source(target, self.tip(target)), [Source(n, self.tip(n)) for n in names], key,
        )
        BranchMergeView.model_validate(view)
        return view

    def refused(self, *sources: Source, target: Source | None = None) -> dict[str, str]:
        with pytest.raises(MergeError) as caught:
            self.desk.create(self.project, target or Source("main", self.tip("main")), sources, "refused")
        assert caught.value.reason == "branches"
        assert self.queue.list(project_id="p") == [] and self.pins() == set()
        return {item["name"]: item["reason"] for item in caught.value.data["branches"]}

    def work(self, ticket_id: str, *, say: bool = True, steps: int | None = None) -> str | None:
        """What the engine does, with every review accepted. `say=False`: the worker died before `finished`."""
        row = self.queue.get_branch_merge(ticket_id)
        assert row is not None
        ws = BranchMergeWorkspace(self.state, row)
        info = ws.prepare(ticket_id, "t", self.repo)
        while (step := ws.merge_step(info)) is not None:
            if steps == 0:
                return None
            steps = None if steps is None else steps - 1
            assert ws.merge_integration(info).status == "merged"
            ws.commit(info, step.plan["commit_message"], ws.snapshot(info))
        result = ws.integrate(info)
        claim = self.queue.claim(ticket_id)
        assert claim is not None and result.sha is not None
        with claim:
            claim.done({
                "status": "integrated", "sha": result.sha, "diff": {"base": result.base, "head": result.sha},
            })
        ws.cleanup(info, result.sha)
        if say:
            ticket = self.queue.get(ticket_id)
            assert ticket is not None
            self.desk.finished(ticket)
        return result.sha

    def ready(self, *names: str, key: str = "k", target: str = "main") -> tuple[str, str]:
        ticket_id = self.create(*names, key=key, target=target)["ticket_id"]
        sha = self.work(ticket_id)
        assert sha is not None and self.get(ticket_id)["state"] == "ready"
        return ticket_id, sha

    def get(self, ticket_id: str) -> dict[str, Any]:
        view = self.desk.get(self.project, ticket_id)
        BranchMergeView.model_validate(view)
        return view

    def apply(self, ticket_id: str, sha: str) -> dict[str, Any]:
        return self.desk.apply(self.project, ticket_id, sha)

    def apply_fails(self, ticket_id: str, sha: str, reason: str) -> MergeError:
        before = self.refs()
        with pytest.raises(MergeError) as caught:
            self.apply(ticket_id, sha)
        assert caught.value.reason == reason and self.refs() == before
        return caught.value


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    return Desk(tmp_path)


# --- the list ---------------------------------------------------------------------------

def test_list_shows_every_branch_with_its_reason(desk: Desk) -> None:
    repo, clean = desk.repo, desk.tips["clean"]
    raw = b"refs/heads/raw\xff".decode("utf-8", "surrogateescape")
    names = [name for name in HOSTILE if name != "-x"]
    for ref in [*(f"refs/heads/{name}" for name in ("-x", *names)), raw, "refs/heads/factory/mine", "refs/heads/old"]:
        git(repo, "update-ref", ref, f"{desk.target}~1" if ref.endswith("/old") else clean)
    ticket = desk.queue.add("t", repo=str(repo), project_id="p")
    git(repo, "update-ref", f"refs/heads/factory/{ticket.id}", clean)
    git(repo, "update-ref", "refs/heads/factory/integration", clean)
    git(repo, "symbolic-ref", "refs/heads/alias", "refs/heads/main")
    blob = git(repo, "hash-object", "-w", "--stdin", input=b"x")
    (repo / ".git/refs/heads/blob").write_text(blob + "\n")
    (repo / ".git/refs/heads/lost").write_text("d" * 40 + "\n")

    listed = desk.desk.branches(desk.project)
    assert listed["target"] == {"name": "main", "sha": desk.target} and not listed["truncated"]
    rows = desk.rows()
    assert {name: rows[name]["source_reason"] for name in rows if rows[name]["source_reason"]} == {
        "main": "destination", "old": "contained", "-x": "name", "raw\\xff": "encoding", "alias": "symbolic",
        "blob": "not_commit", "lost": "not_commit", f"factory/{ticket.id}": "ticket",
        "factory/integration": "integration",
    }
    assert rows["main"]["target_reason"] is None and rows["old"]["target_reason"] is None
    assert rows["alias"]["target_reason"] == "symbolic" and rows["factory/mine"]["target_reason"] is None
    assert all(rows[name]["sha"] == clean for name in names)
    assert (rows["clean"]["ahead"], rows["clean"]["behind"], rows["clean"]["subject"]) == (1, 1, "clean")
    assert rows["lost"]["sha"] is None


@pytest.mark.parametrize("target", ["gone", "alias", "main~1", "factory/integration", "--all", ""])
def test_list_without_a_usable_destination(desk: Desk, target: str) -> None:
    git(desk.repo, "symbolic-ref", "refs/heads/alias", "refs/heads/main")
    listed = desk.desk.branches(desk.project, target)
    assert listed["target"] is None
    assert all(row["ahead"] is None and row["source_reason"] != "contained" for row in listed["branches"])


def test_list_tells_where_a_branch_is_checked_out_and_if_it_is_dirty(desk: Desk, tmp_path: Path) -> None:
    git(desk.repo, "worktree", "add", "-q", str(tmp_path / "wt"), "clean")
    git(desk.repo, "checkout", "-q", "main")
    (tmp_path / "wt" / "one").write_text("changed")
    rows = desk.rows()
    assert (rows["clean"]["checked_out"], rows["clean"]["dirty"]) == (str(tmp_path / "wt"), True)
    assert (rows["main"]["checked_out"], rows["main"]["dirty"]) == (str(desk.repo), False)
    assert rows["clean"]["source_reason"] is None and rows["last"]["checked_out"] is None


def test_list_is_bounded_and_fast(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    desk = Desk(tmp_path)
    tip = desk.target
    for _ in range(20):
        tip = git(desk.repo, "commit-tree", f"{tip}^{{tree}}", "-p", tip, "-m", "x")
    git(desk.repo, "update-ref", "--stdin", input="".join(
        f"create refs/heads/many/{i} {tip}\n" for i in range(600)
    ).encode())
    started = time.monotonic()
    listed = desk.desk.branches(desk.project)
    assert time.monotonic() - started < 5
    assert listed["truncated"] and len(listed["branches"]) == branchdesk.MAX_LISTED
    assert {row["ahead"] for row in listed["branches"] if row["name"].startswith("many/")} == {20}


def test_an_empty_list_of_branches(desk: Desk) -> None:
    for name in ("main", *desk.tips):
        git(desk.repo, "update-ref", "-d", f"refs/heads/{name}")
    assert desk.desk.branches(desk.project) == {"target": None, "branches": [], "truncated": False}


# --- the ticket ---------------------------------------------------------------------------

def test_create_leaves_a_ticket_that_starts_and_pinned_commits(desk: Desk) -> None:
    before = desk.refs()
    view = desk.create("clean", "conf")
    ticket = desk.queue.get(view["ticket_id"])
    assert ticket is not None
    assert (ticket.kind, ticket.priority, ticket.start, ticket.state) == ("merge", "high", "now", "queued")
    assert ticket.title == "Merge de 2 ramas en main"
    assert f'    {{"branch": "clean", "commit": "{desk.tips["clean"]}"}}\n' in ticket.details
    assert ticket.details.endswith(f'    {{"destination": "main", "commit": "{desk.target}"}}')
    assert [(s["name"], s["state"], s["now"]) for s in view["sources"]] == [
        ("clean", "current", "same"), ("conf", "waiting", "same"),
    ]
    assert (view["state"], view["ticket_state"], view["merge_sha"]) == ("preparing", "queued", None)
    assert desk.pins() == {desk.target, desk.tips["clean"], desk.tips["conf"]}
    assert desk.refs() == before and desk.tip("factory/integration") == ""


def test_the_same_client_key_is_the_same_ticket_even_if_the_branch_moved(desk: Desk) -> None:
    seen = Source("clean", desk.tips["clean"])
    first = desk.create("clean")
    advance(desk.repo, "clean")
    again = desk.desk.create(desk.project, Source("main", desk.target), [seen], "k")
    assert again["ticket_id"] == first["ticket_id"] and again["sources"][0]["now"] == "moved"
    assert len(desk.queue.list(project_id="p")) == 1
    desk.queue.add("other", repo=str(desk.repo), project_id="p", client_key="other")
    with pytest.raises(ConflictError):
        desk.create("last", key="other")


def test_two_clicks_at_once_make_one_ticket(desk: Desk) -> None:
    found: list[str] = []
    threads = [threading.Thread(target=lambda: found.append(desk.create("clean")["ticket_id"])) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(found) == 4 and len(set(found)) == 1


def test_create_refuses_everything_wrong_at_once(desk: Desk) -> None:
    repo, clean = desk.repo, desk.tips["clean"]
    ticket_ref = "factory/t-1"
    git(repo, "update-ref", "refs/heads/-x", clean)
    git(repo, "update-ref", f"refs/heads/{ticket_ref}", clean)
    git(repo, "update-ref", "refs/heads/factory/integration", clean)
    git(repo, "update-ref", "refs/heads/old", f"{desk.target}~1")
    git(repo, "symbolic-ref", "refs/heads/alias", "refs/heads/clean")
    (repo / ".git/refs/heads/lost").write_text("d" * 40 + "\n")
    alone = git(repo, "commit-tree", f"{desk.target}^{{tree}}", "-m", "alone")
    git(repo, "update-ref", "refs/heads/alone", alone)
    git(repo, "checkout", "-qb", "lfs", "main")
    lfs = commit(repo, {".gitattributes": "*.x filter=lfs\n"})
    git(repo, "checkout", "-q", "--detach", "main")
    reasons = desk.refused(
        Source("-x", clean), Source("factory/integration", clean), Source("old", desk.tip("old")),
        Source("alias", clean), Source("lost", "d" * 40), Source("alone", alone), Source("lfs", lfs),
        Source("main", desk.target), Source("clean~0", clean), Source("conf", clean),
    )
    assert reasons == {
        "-x": "name", "factory/integration": "integration", "old": "contained", "alias": "symbolic",
        "lost": "not_commit", "alone": "unrelated", "lfs": "filters", "main": "destination", "clean~0": "missing",
        "conf": "moved",
    }
    assert desk.refused(Source("clean", clean), Source("clean", clean)) == {"clean": "duplicate"}
    raw = "raw\\xff"
    git(repo, "update-ref", "refs/heads/raw\udcff", clean)
    assert desk.refused(Source(raw, clean)) == {raw: "missing"}
    for target, reason in (
        (Source("alias", clean), "symbolic"), (Source("factory/integration", clean), "integration"),
        (Source("main", clean), "moved"), (Source("HEAD", clean), "missing"),
    ):
        assert desk.refused(Source("last", desk.tips["last"]), target=target) == {target.name: reason}


def test_a_branch_of_a_ticket_is_refused_and_one_that_looks_like_it_is_not(desk: Desk) -> None:
    ticket = desk.queue.add("t", repo=str(desk.repo), project_id="p")
    for name in (f"factory/{ticket.id}", "factory/mine"):
        git(desk.repo, "update-ref", f"refs/heads/{name}", desk.tips["clean"])
    with pytest.raises(MergeError) as caught:
        desk.create(f"factory/{ticket.id}")
    assert caught.value.data["branches"] == [{"name": f"factory/{ticket.id}", "reason": "ticket"}]
    assert desk.create("factory/mine")["state"] == "preparing"


def test_open_merges_have_a_limit(desk: Desk) -> None:
    views = [desk.create("clean", key=f"k{i}") for i in range(branchdesk.MAX_OPEN)]
    with pytest.raises(MergeError) as caught:
        desk.create("clean", key="one more")
    assert caught.value.reason == "too_many"
    desk.queue.cancel(views[0]["ticket_id"])
    assert desk.create("clean", key="now it fits")["state"] == "preparing"


@pytest.mark.parametrize("name", [name for name in HOSTILE if name != "-x"])
def test_hostile_names_go_all_the_way(desk: Desk, name: str) -> None:
    git(desk.repo, "update-ref", f"refs/heads/{name}", desk.tips["clean"])
    git(desk.repo, "update-ref", f"refs/heads/to {name}".replace(" ", "/"), desk.target)
    ticket_id, sha = desk.ready(name, target=f"to/{name}")
    ticket = desk.queue.get(ticket_id)
    assert ticket is not None and not any(c in ticket.title + ticket.details for c in "\u202e\u200b")
    assert len(ticket.title) < 100
    assert desk.apply(ticket_id, sha)["state"] == "merged"
    assert desk.tip(f"to/{name}") == sha and desk.tip(name) == desk.tips["clean"]
    assert shown(name) == name


# --- progress and state ---------------------------------------------------------------------

def test_progress_is_read_from_git(desk: Desk) -> None:
    ticket_id = desk.create("clean", "same", "last")["ticket_id"]
    desk.work(ticket_id, steps=1)
    assert [s["state"] for s in desk.get(ticket_id)["sources"]] == ["done", "done", "current"]
    git(desk.repo, "update-ref", "-d", "refs/heads/last")
    advance(desk.repo, "clean")
    assert [s["now"] for s in desk.get(ticket_id)["sources"]] == ["moved", "same", "gone"]
    assert [m["ticket_id"] for m in desk.desk.active(desk.project)] == [ticket_id]


def test_deleted_sources_survive_gc_while_the_ticket_waits(desk: Desk) -> None:
    ticket_id = desk.create("clean", "last")["ticket_id"]
    for name in ("clean", "same", "last"):
        git(desk.repo, "update-ref", "-d", f"refs/heads/{name}")
    git(desk.repo, "reflog", "expire", "--expire=now", "--all")
    git(desk.repo, "gc", "-q", "--prune=now")
    sha = desk.work(ticket_id)
    assert sha is not None and desk.apply(ticket_id, sha)["state"] == "merged"


def test_a_worker_that_died_before_saying_it_finished(desk: Desk) -> None:
    ticket_id = desk.create("clean")["ticket_id"]
    sha = desk.work(ticket_id, say=False)
    view = desk.get(ticket_id)
    assert (view["state"], view["merge_sha"], view["blocked"]) == ("ready", sha, None)
    assert desk.merge_state(ticket_id) == "preparing"       # reading does not write
    assert sha is not None and desk.apply(ticket_id, sha)["state"] == "merged"
    events = [e.data["state"] for e in desk.queue.read_events(kinds=["merge"])]
    assert events == ["ready", "merged"]


def test_discard_lets_go_of_everything_and_a_late_finish_does_not_bring_it_back(desk: Desk) -> None:
    before = desk.refs()
    ticket_id = desk.create("clean")["ticket_id"]
    desk.work(ticket_id, say=False)
    desk.desk.discard(desk.project, ticket_id)
    git(desk.repo, "update-ref", proposal_ref(ticket_id), desk.target)      # the worker stored it a moment later
    ticket = desk.queue.get(ticket_id)
    assert ticket is not None
    desk.desk.finished(ticket)
    assert desk.get(ticket_id)["state"] == "discarded"
    assert desk.refs("refs/factory-graph") == "" and desk.refs() == before
    assert desk.desk.active(desk.project) == []
    with pytest.raises(MergeStateError):
        desk.desk.discard(desk.project, ticket_id)
    with pytest.raises(MergeStateError):
        desk.apply(ticket_id, desk.target)


def test_cancelling_the_ticket_discards_the_merge(desk: Desk) -> None:
    ticket_id = desk.create("clean")["ticket_id"]
    desk.queue.cancel(ticket_id)
    assert desk.get(ticket_id)["state"] == "discarded" and desk.desk.active(desk.project) == []
    other = desk.create("last", key="other")["ticket_id"]
    assert desk.merge_state(ticket_id) == "discarded" and ticket_id not in desk.refs(PINS)
    assert desk.pins() == {desk.target, desk.tips["last"]} and other in desk.refs(PINS)


def test_pins_of_a_create_that_died_are_swept_and_shared_ones_stay(desk: Desk) -> None:
    git(desk.repo, "update-ref", f"{PINS}new-p/{desk.tips['conf']}", desk.tips["conf"])
    first = desk.create("clean", key="a")["ticket_id"]
    second = desk.create("clean", "last", key="b")["ticket_id"]
    assert desk.pins() == {desk.target, desk.tips["clean"], desk.tips["last"]}
    desk.desk.discard(desk.project, second)
    assert desk.pins() == {desk.target, desk.tips["clean"]}
    desk.desk.discard(desk.project, first)
    assert desk.pins() == set()


# --- the click ----------------------------------------------------------------------------

def test_apply_moves_only_the_destination_to_the_commit_the_user_saw(desk: Desk) -> None:
    before = desk.refs()
    ticket_id, sha = desk.ready("clean", "last")
    assert desk.refs() == before
    with pytest.raises(MergeConflict):
        desk.apply(ticket_id, desk.target)
    assert desk.refs() == before
    view = desk.apply(ticket_id, sha)
    assert view["state"] == "merged" and all(s["state"] == "done" for s in view["sources"])
    assert desk.refs() == before.replace(f"refs/heads/main {desk.target}", f"refs/heads/main {sha}")
    assert desk.apply(ticket_id, sha)["state"] == "merged"       # clicked twice
    assert desk.pins() == set() and desk.tip("factory/integration") == ""


def test_apply_waits_for_the_work(desk: Desk) -> None:
    ticket_id = desk.create("clean")["ticket_id"]
    with pytest.raises(MergeStateError):
        desk.apply(ticket_id, desk.tips["clean"])
    assert desk.tip("main") == desk.target


def test_apply_on_a_checkout(desk: Desk) -> None:
    git(desk.repo, "checkout", "-q", "main")
    ticket_id, sha = desk.ready("clean")
    (desk.repo / "f").write_text("mine\n")
    view = desk.get(ticket_id)
    assert view["blocked"] is None and view["kept"] == 1
    (desk.repo / "one").write_text("mine too\n")
    assert desk.apply_fails(ticket_id, sha, "untracked").data["files"] == ["one"]
    assert (desk.repo / "one").read_text() == "mine too\n"
    (desk.repo / "one").unlink()
    assert desk.apply(ticket_id, sha)["state"] == "merged"
    assert (desk.repo / "one").read_text() == "1\n" and (desk.repo / "f").read_text() == "mine\n"
    assert git(desk.repo, "status", "--porcelain") == "M f"           # the helper strips it


def test_apply_works_on_a_destination_that_is_not_the_one_of_the_project(desk: Desk) -> None:
    git(desk.repo, "branch", "release", "main")
    ticket_id, sha = desk.ready("clean", target="release")
    desk.project.target_branch = "other"
    assert desk.apply(ticket_id, sha)["state"] == "merged"
    assert desk.tip("release") == sha and desk.tip("main") == desk.target


def test_a_destination_that_moved_is_prepared_again_in_one_step(desk: Desk) -> None:
    ticket_id, sha = desk.ready("clean", "last")
    with pytest.raises(MergeStateError):
        desk.desk.renew(desk.project, ticket_id)
    tip = advance(desk.repo)
    desk.apply_fails(ticket_id, sha, "target_moved")
    view = desk.get(ticket_id)
    assert view["state"] == "stale" and view["blocked"] == {"reason": "target_moved"}
    new = desk.desk.renew(desk.project, ticket_id)
    assert new["ticket_id"] != ticket_id and all(s["state"] == "done" for s in new["sources"])
    assert desk.desk.renew(desk.project, ticket_id)["ticket_id"] == new["ticket_id"]
    assert desk.get(ticket_id)["state"] == "discarded"
    again = desk.work(new["ticket_id"])
    assert again is not None
    assert git(desk.repo, "rev-list", "--parents", "-1", again).split()[1:] == [sha, tip]
    assert desk.apply(new["ticket_id"], again)["state"] == "merged" and desk.tip("main") == again


def test_a_rewritten_destination_never_gets_its_removed_commits_back(desk: Desk) -> None:
    ticket_id, sha = desk.ready("clean")
    back = git(desk.repo, "rev-parse", f"{desk.target}~1")
    git(desk.repo, "update-ref", "refs/heads/main", back)
    assert subprocess.run(
        ["git", "-C", str(desk.repo), "merge-base", "--is-ancestor", back, sha], env=GIT_ENV,
    ).returncode == 0                   # a plain fast-forward check would let it through
    desk.apply_fails(ticket_id, sha, "target_rewritten")
    assert desk.get(ticket_id)["blocked"] == {"reason": "target_rewritten"}
    new = desk.desk.renew(desk.project, ticket_id)["ticket_id"]
    again = desk.work(new)
    assert again is not None and desk.apply(new, again)["state"] == "merged"
    assert git(desk.repo, "rev-list", again).split().count(desk.target) == 0


def test_a_destination_rewound_while_the_ticket_was_working(desk: Desk) -> None:
    """The proposal was built on a commit newer than the one the user saw; it must count too."""
    ticket_id = desk.create("clean")["ticket_id"]
    advance(desk.repo)
    sha = desk.work(ticket_id)
    assert sha is not None
    git(desk.repo, "update-ref", "refs/heads/main", desk.target)
    desk.apply_fails(ticket_id, sha, "target_rewritten")


def test_a_destination_that_became_an_alias_or_is_gone(desk: Desk) -> None:
    ticket_id, sha = desk.ready("clean")
    git(desk.repo, "branch", "real", "main")
    git(desk.repo, "symbolic-ref", "refs/heads/main", "refs/heads/real")
    assert desk.get(ticket_id)["blocked"] == {"reason": "no_target"}
    desk.apply_fails(ticket_id, sha, "no_target")
    git(desk.repo, "symbolic-ref", "--delete", "refs/heads/main")
    desk.apply_fails(ticket_id, sha, "no_target")
    view = desk.get(ticket_id)
    assert view["state"] == "stale" and view["blocked"] == {"reason": "no_target"}


def test_the_user_can_merge_it_by_hand(desk: Desk) -> None:
    ticket_id, sha = desk.ready("clean")
    git(desk.repo, "update-ref", "refs/heads/main", sha)
    assert desk.get(ticket_id)["state"] == "merged" and desk.desk.active(desk.project) == []


def test_a_merge_of_the_factory_and_one_of_branches_do_not_see_each_other(desk: Desk) -> None:
    factory = MergeDesk(desk.queue, desk.integration)
    git(desk.repo, "update-ref", "refs/heads/factory/integration", desk.tips["last"])
    ours = desk.create("clean")["ticket_id"]
    theirs = factory.prepare(desk.project)["ticket_id"]
    assert factory.status(desk.project)["current"]["ticket_id"] == theirs
    assert [m["ticket_id"] for m in desk.desk.active(desk.project)] == [ours]
    factory.discard(desk.project, theirs)
    assert desk.get(ours)["state"] == "preparing" and desk.pins()


def test_another_project_cannot_reach_it(desk: Desk) -> None:
    ticket_id = desk.create("clean")["ticket_id"]
    other = desk.project.model_copy(update={"id": "q"})
    for call in (desk.desk.get, desk.desk.discard, desk.desk.renew):
        with pytest.raises(LookupError):
            call(other, ticket_id)
    with pytest.raises(ConflictError):
        desk.desk.create(other, Source("main", desk.target), [Source("clean", desk.tips["clean"])], "k")


def test_a_repository_that_is_gone_has_no_open_merges_to_show(desk: Desk, tmp_path: Path) -> None:
    desk.create("clean")
    desk.repo.rename(tmp_path / "elsewhere")
    assert desk.desk.active(desk.project) == []


# --- findings of the security review --------------------------------------------------------

def test_a_result_nobody_can_accept_any_more_leaves_no_refs(desk: Desk) -> None:
    ticket_id, sha = desk.ready("clean")
    assert desk.refs(proposal_ref(ticket_id))
    desk.apply(ticket_id, sha)
    assert desk.refs("refs/factory-graph") == ""


def test_a_result_stored_after_the_discard_goes_with_the_next_merge(desk: Desk) -> None:
    ticket_id = desk.create("clean")["ticket_id"]
    desk.desk.discard(desk.project, ticket_id)
    git(desk.repo, "update-ref", proposal_ref(ticket_id), desk.target)      # and the worker died right after
    desk.create("last", key="next")
    assert desk.refs(proposal_ref(ticket_id)) == ""


def test_removing_the_project_ends_its_open_merges(desk: Desk) -> None:
    before = desk.refs()
    ready, _sha = desk.ready("clean")
    queued = desk.create("last", key="b")["ticket_id"]
    desk.desk.removed(desk.project)
    assert [desk.merge_state(ready), desk.merge_state(queued)] == ["discarded", "discarded"]
    assert [desk.queue.get(ready).state, desk.queue.get(queued).state] == ["done", "cancelled"]
    assert desk.refs("refs/factory-graph") == "" and desk.refs() == before


def test_removing_a_project_whose_repository_is_gone(desk: Desk, tmp_path: Path) -> None:
    ticket_id = desk.create("clean")["ticket_id"]
    desk.repo.rename(tmp_path / "elsewhere")
    desk.desk.removed(desk.project)
    assert desk.merge_state(ticket_id) == "discarded"


def test_two_projects_on_one_repository_keep_their_own_pins(desk: Desk, tmp_path: Path) -> None:
    git(desk.repo, "worktree", "add", "-q", "--detach", str(tmp_path / "linked"), "main")
    other = desk.project.model_copy(update={"id": "q", "repo": str(tmp_path / "linked")})
    # Another state directory: its tickets are in no table of ours.
    git(desk.repo, "update-ref", f"{PINS}t-ffffffff/{desk.tips['last']}", desk.tips["last"])
    git(desk.repo, "update-ref", proposal_ref("t-ffffffff"), desk.tips["last"])
    ours = desk.create("clean", "conf")["ticket_id"]
    theirs = desk.desk.create(
        other, Source("main", desk.target), [Source("clean", desk.tips["clean"])], "theirs",
    )["ticket_id"]
    desk.desk.discard(other, theirs)
    assert desk.pins() == {desk.target, desk.tips["clean"], desk.tips["conf"], desk.tips["last"]}
    assert desk.refs(proposal_ref("t-ffffffff"))
    git(desk.repo, "update-ref", "-d", "refs/heads/conf")
    git(desk.repo, "reflog", "expire", "--expire=now", "--all")
    git(desk.repo, "gc", "-q", "--prune=now")
    assert git(desk.repo, "cat-file", "-t", desk.tips["conf"]) == "commit"
    assert desk.get(ours)["state"] == "preparing"


def test_lost_pins_come_back_and_progress_does_not_depend_on_them(desk: Desk) -> None:
    ticket_id = desk.create("clean", "last")["ticket_id"]
    desk.work(ticket_id, steps=1)
    for line in desk.refs(PINS).splitlines():
        git(desk.repo, "update-ref", "-d", line.split()[0])
    assert [s["state"] for s in desk.get(ticket_id)["sources"]] == ["done", "current"]
    desk.create("conf", key="other")
    assert desk.refs(f"{PINS}{ticket_id}").count("\n") == 2


def switch_before(monkeypatch: pytest.MonkeyPatch, desk: Desk, moment: str) -> None:
    """The user switches to `clean`: after the checks and before HEAD is read, or right before git merges."""
    switch = lambda: git(desk.repo, "checkout", "-q", "clean")      # noqa: E731
    if moment == "after the checks":
        check = MergeDesk._check_checkout

        def checked(*args: Any) -> Any:
            found = check(*args)
            if found is not None:
                switch()
            return found
        monkeypatch.setattr(MergeDesk, "_check_checkout", checked)
        return
    run = ProjectGit._run

    def running(self: ProjectGit, ctx: Any, args: list[str], **kwargs: Any) -> Any:
        if args[0] == "merge":
            switch()
        return run(self, ctx, args, **kwargs)
    monkeypatch.setattr(ProjectGit, "_run", running)


def test_switching_branch_after_the_checks_moves_nothing(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    git(desk.repo, "checkout", "-q", "main")
    ticket_id, sha = desk.ready("clean", "last")
    switch_before(monkeypatch, desk, "after the checks")
    assert desk.apply_fails(ticket_id, sha, "in_progress").data["path"] == str(desk.repo)


def test_switching_branch_right_before_git_moves_is_told(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    """The window that stays open: git moves what is checked out. It is never called merged."""
    git(desk.repo, "checkout", "-q", "main")
    ticket_id, sha = desk.ready("clean", "last")
    switch_before(monkeypatch, desk, "right before git")
    with pytest.raises(MergeError) as caught:
        desk.apply(ticket_id, sha)
    assert caught.value.reason == "failed" and "refs/heads/clean" in str(caught.value)
    assert desk.tip("main") == desk.target and desk.merge_state(ticket_id) == "ready"


def test_a_destination_that_becomes_an_alias_after_the_check_moves_no_other_branch(
    desk: Desk, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket_id, sha = desk.ready("clean")
    git(desk.repo, "branch", "other", "main")
    check = MergeDesk._check_checkout

    def checked(*args: Any) -> Any:
        found = check(*args)
        git(desk.repo, "symbolic-ref", "refs/heads/main", "refs/heads/other")
        return found
    monkeypatch.setattr(MergeDesk, "_check_checkout", checked)
    desk.apply(ticket_id, sha)
    assert desk.tip("other") == desk.target and desk.tip("main") == sha


def test_options_a_branch_adds_to_its_merges_do_not_count(desk: Desk) -> None:
    git(desk.repo, "checkout", "-q", "main")
    git(desk.repo, "config", "branch.main.mergeOptions", "--squash")
    ticket_id, sha = desk.ready("clean")
    assert desk.apply(ticket_id, sha)["state"] == "merged"
    assert desk.tip("main") == sha and git(desk.repo, "status", "--porcelain") == ""


def test_a_deleted_destination_is_not_looked_up_elsewhere(desk: Desk) -> None:
    ticket_id, sha = desk.ready("clean")
    git(desk.repo, "update-ref", "refs/tags/refs/heads/main", sha)
    git(desk.repo, "update-ref", "-d", "refs/heads/main")
    desk.apply_fails(ticket_id, sha, "no_target")
    assert desk.get(ticket_id)["state"] == "stale"


def hostile_commit(desk: Desk, name: str, date: str = "1700000000 +0000", *, tree: str = "", message: str = "x") -> str:
    tree = tree or git(desk.repo, "rev-parse", f"{desk.target}^{{tree}}")
    text = f"tree {tree}\nparent {desk.target}\nauthor a <a@x> {date}\ncommitter a <a@x> {date}\n\n{message}\n"
    sha = git(desk.repo, "hash-object", "-t", "commit", "-w", "--stdin", "--literally", input=text.encode())
    (desk.repo / ".git/refs/heads" / name).write_text(sha + "\n")
    return sha


def test_no_commit_can_make_the_list_fail(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(branchdesk, "_LIST_CAP", 1_000_000)
    dated = hostile_commit(desk, "dated", "-5 +0000")
    long = hostile_commit(desk, "long", message="s" * 3_000_000)
    broken = hostile_commit(desk, "broken", tree="not a tree")
    rows = desk.rows()
    assert {rows[n]["sha"] for n in ("dated", "long", "broken")} == {dated, long, broken}
    assert (rows["dated"]["date"], rows["dated"]["subject"], rows["dated"]["ahead"]) == (None, "x", 1)
    assert (rows["long"]["subject"], rows["long"]["ahead"]) == ("", 1) and rows["long"]["date"]
    assert (rows["broken"]["date"], rows["broken"]["subject"], rows["broken"]["ahead"]) == (None, "", None)
    assert (rows["clean"]["subject"], rows["clean"]["ahead"], rows["clean"]["behind"]) == ("clean", 1, 1)
    assert rows["main"]["source_reason"] == "destination" and rows["main"]["date"]


def test_only_what_is_shown_is_looked_up_by_name(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    git(desk.repo, "update-ref", "--stdin", input="".join(
        f"create refs/heads/factory/{i} {desk.tips['clean']}\n" for i in range(1500)
    ).encode())
    asked: list[int] = []
    run = ProjectGit._run

    def running(self: ProjectGit, ctx: Any, args: list[str], **kwargs: Any) -> Any:
        if "--stdin" in args and args[0] == "for-each-ref":
            asked.append(kwargs["input"].count(b"\n"))
        return run(self, ctx, args, **kwargs)
    monkeypatch.setattr(ProjectGit, "_run", running)
    assert len(desk.rows()) == branchdesk.MAX_LISTED and asked == [branchdesk.MAX_LISTED + 1] * 2


def test_reads_do_not_wait_for_the_lock(desk: Desk) -> None:
    ticket_id = desk.create("clean")["ticket_id"]
    found: list[Any] = []

    def read() -> None:
        found.append(desk.get(ticket_id))
        found.append(desk.desk.active(desk.project))
        found.append(desk.desk.branches(desk.project))
        found.append(desk.create("clean"))              # a repeated click
    reader = threading.Thread(target=read, daemon=True)
    with desk.integration.locked("p"):
        reader.start()
        reader.join(20)
        assert len(found) == 4


def test_the_content_of_the_branches_is_checked_without_the_lock_and_not_for_long(
    desk: Desk, monkeypatch: pytest.MonkeyPatch,
) -> None:
    git(desk.repo, "checkout", "-qb", "lfs", "main")
    commit(desk.repo, {".gitattributes": "*.x filter=lfs\n"})
    check, looked = ProjectGit._find_filter_attribute, []

    def checked(self: ProjectGit, ctx: Any, sha: str) -> Any:
        def lock() -> None:
            with desk.integration.locked("p"):
                looked.append(sha)
        other = threading.Thread(target=lock, daemon=True)
        other.start()
        other.join(5)
        return check(self, ctx, sha)
    monkeypatch.setattr(ProjectGit, "_find_filter_attribute", checked)
    with pytest.raises(MergeError):
        desk.create("clean", "lfs")
    assert looked == [desk.tips["clean"], desk.tip("lfs")]
    monkeypatch.setattr(branchdesk, "FILTERS_S", 0.0)
    ticket_id = desk.create("clean", "lfs")["ticket_id"]
    with pytest.raises(WorkspaceError, match="filter"):     # the ticket looks again before it merges it
        desk.work(ticket_id)


def test_one_deadline_covers_every_git_call(desk: Desk) -> None:
    project = desk.integration.git(desk.project)
    with project._within(60):
        assert project._time_left() <= 60
        with project._within(0.05), pytest.raises(WorkspaceError, match="too long"):
            while True:
                project._tip(project.repo, "refs/heads/main")
        assert project._tip(project.repo, "refs/heads/main") == desk.target
    assert project._time_left() == project._timeout_s


def test_a_branch_that_came_inside_an_earlier_one_says_so(desk: Desk) -> None:
    git(desk.repo, "checkout", "-qb", "greedy", "last")
    git(desk.repo, "merge", "-q", "-s", "ours", "--no-edit", "clean")
    view = desk.create("greedy", "clean", "conf")
    assert [s["inside"] for s in view["sources"]] == [None, "greedy", None]
    view = desk.create("clean", "greedy", "same", key="other")
    assert [s["inside"] for s in view["sources"]] == [None, None, "clean"]


# --- second security review -----------------------------------------------------------------

def slow_history(monkeypatch: pytest.MonkeyPatch, seconds: float) -> list[tuple[str, str]]:
    """Every comparison of two commits takes that long, as in a deep history without a commit-graph."""
    real, asked = ProjectGit._is_ancestor, []

    def slow(self: ProjectGit, ctx: Any, older: str, newer: str) -> bool:
        self._time_left()
        time.sleep(seconds)
        asked.append((older, newer))
        self._time_left()
        return real(self, ctx, older, newer)
    monkeypatch.setattr(ProjectGit, "_is_ancestor", slow)
    return asked


def test_what_came_inside_is_found_out_once(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    ticket_id = desk.create("clean", "same", "conf")["ticket_id"]
    row = desk.queue.get_branch_merge(ticket_id)
    assert row is not None and [source.inside for source in row.sources] == [None, "clean", None]
    asked = slow_history(monkeypatch, 0)
    fresh = BranchDesk(desk.queue, desk.integration)
    assert [s["inside"] for s in fresh.get(desk.project, ticket_id)["sources"]] == [None, "clean", None]
    assert {newer for _older, newer in asked} == {desk.target}      # only against HEAD of the ticket


def test_a_create_that_takes_too_long_is_refused(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    slow_history(monkeypatch, 0.1)
    monkeypatch.setattr(branchdesk, "CREATE_S", 0.35)
    start = time.monotonic()
    with pytest.raises(MergeError, match="too long.*commit-graph write --reachable") as caught:
        desk.create("clean", "conf", "last")
    assert caught.value.reason == "failed" and time.monotonic() - start < 5
    assert desk.queue.list(project_id="p") == [] and desk.pins() == set()


def test_the_open_merges_count_in_the_time_of_a_create(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    ticket_id = desk.create("clean")["ticket_id"]
    desk.work(ticket_id)
    monkeypatch.setattr(branchdesk, "CREATE_S", 1.5)
    monkeypatch.setattr(branchdesk, "LAST_LOOK_S", 0.0)
    real, limited = BranchDesk._current, []

    def slow(self: BranchDesk, git_: ProjectGit, row: Any) -> Any:
        limited.append(git_._deadline is not None and git_._deadline - time.monotonic() <= 1.5)
        time.sleep(1.6)
        return real(self, git_, row)
    monkeypatch.setattr(BranchDesk, "_current", slow)
    with pytest.raises(MergeError, match="too long"):
        desk.create("conf", key="other")
    assert len(desk.queue.list(project_id="p")) == 1 and limited == [True]


def test_a_read_without_time_says_only_what_is_stored(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    ticket_id = desk.create("clean", "same")["ticket_id"]
    asked = slow_history(monkeypatch, 0.3)
    monkeypatch.setattr(branchdesk, "VIEW_S", 0.25)
    fresh = BranchDesk(desk.queue, desk.integration)
    for view in (fresh.get(desk.project, ticket_id), *fresh.active(desk.project)):
        BranchMergeView.model_validate(view)
        assert view["state"] == "preparing" and view["checked"] is False and view["blocked"] is None
        assert [(s["state"], s["now"], s["inside"]) for s in view["sources"]] == [
            (None, None, None), (None, None, "clean"),
        ]
    assert asked
    monkeypatch.setattr(branchdesk, "VIEW_S", 30)
    view = fresh.get(desk.project, ticket_id)
    assert view["checked"] is True and [s["state"] for s in view["sources"]] == ["current", "waiting"]


def test_only_a_few_reads_use_git_at_once(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    ticket_id = desk.create("clean")["ticket_id"]
    other = desk.project.model_copy(update={"id": "q"})
    theirs = desk.desk.create(
        other, Source("main", desk.target), [Source("clean", desk.tips["clean"])], "q",
    )["ticket_id"]
    monkeypatch.setattr(branchdesk, "VIEW_WAIT_S", 0.01)
    monkeypatch.setattr(branchdesk, "LIST_WAIT_S", 0.01)
    go, inside = threading.Event(), threading.Semaphore(0)
    real = BranchDesk._current

    def wait(self: BranchDesk, git_: ProjectGit, row: Any) -> Any:
        inside.release()
        assert go.wait(20)
        return real(self, git_, row)
    monkeypatch.setattr(BranchDesk, "_current", wait)
    found: list[Any] = []
    readers = [
        threading.Thread(target=lambda: found.append(desk.get(ticket_id)), daemon=True)
        for _ in range(branchdesk.PROJECT_READS)
    ]
    for reader in readers:
        reader.start()
    for _ in readers:
        assert inside.acquire(timeout=20)
    try:
        assert desk.get(ticket_id)["checked"] is False
        assert [view["checked"] for view in desk.desk.active(desk.project)] == [False]
        assert desk.create("clean")["checked"] is False     # a repeated click
        with pytest.raises(branchdesk.ReadsBusy):
            desk.desk.branches(desk.project)
        # The other projects have a place left, and only that one.
        assert desk.desk.branches(other)["branches"]
        readers.append(threading.Thread(
            target=lambda: found.append(desk.desk.get(other, theirs)), daemon=True,
        ))
        readers[-1].start()
        assert inside.acquire(timeout=20)
        with pytest.raises(branchdesk.ReadsBusy):
            desk.desk.branches(other)
    finally:
        go.set()
    for reader in readers:
        reader.join(20)
    assert [view["checked"] for view in found] == [True] * branchdesk.READS
    assert desk.desk.branches(desk.project)["branches"]


def test_the_project_is_read_again_with_its_lock(desk: Desk) -> None:
    clean = [Source("clean", desk.tips["clean"])]

    def create(again: Any) -> Any:
        return desk.desk.create(desk.project, Source("main", desk.target), clean, "k", again)

    def gone() -> Any:
        raise LookupError("p")
    with pytest.raises(LookupError):
        create(gone)
    with pytest.raises(MergeError) as caught:
        create(lambda: desk.project.model_copy(update={"integration_branch": "clean"}))
    assert caught.value.data["branches"] == [{"name": "clean", "reason": "integration"}]
    with pytest.raises(MergeError, match="changed"):
        create(lambda: desk.project.model_copy(update={"repo": "/elsewhere"}))
    assert desk.queue.list(project_id="p") == [] and desk.pins() == set()
    assert create(lambda: desk.project)["state"] == "preparing"


def test_crafted_refs_do_not_get_in_the_way_of_the_pins(desk: Desk) -> None:
    git(desk.repo, "update-ref", f"{PINS}new-p", desk.target)       # where the folder of the new pins goes
    ticket_id = desk.create("clean")["ticket_id"]
    odd = [f"{PINS}{ticket_id}/x\u2028y", f"{PINS}{ticket_id}/x\u0085y"]
    for ref in odd:
        git(desk.repo, "update-ref", ref, desk.target)
    assert len(desk.refs(PINS).split("\n")) == 4
    desk.desk.discard(desk.project, ticket_id)
    assert desk.refs("refs/factory-graph") == ""


# --- third security review ------------------------------------------------------------------

@pytest.mark.parametrize("state", ["rebase-merge", "rebase-apply"])
def test_a_pipe_in_the_repository_does_not_take_the_reads_away(desk: Desk, state: str) -> None:
    ticket_id, sha = desk.ready("clean")
    folder = desk.repo / ".git" / state
    folder.mkdir()
    fifo = folder / "head-name"
    os.mkfifo(fifo)
    for _ in range(branchdesk.READS + 1):
        view = in_time(lambda: desk.get(ticket_id), fifo)
        assert view["checked"] is True and view["state"] == "ready"
    assert in_time(lambda: desk.desk.apply(desk.project, ticket_id, sha), fifo)["state"] == "merged"
    fifo.unlink()
    fifo.write_text("refs/heads/conf\n")            # a real one still counts
    assert desk.create("last", target="conf", key="other")["state"] == "preparing"


def test_refs_are_written_whole_or_not_at_all(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    real, writes = ProjectGit._run, []

    def run(self: ProjectGit, ctx: Any, args: Any, **kwargs: Any) -> Any:
        if args[0] == "update-ref":
            writes.append(self._deadline)
        return real(self, ctx, args, **kwargs)
    monkeypatch.setattr(ProjectGit, "_run", run)
    desk.create("clean")
    assert writes and set(writes) == {None}         # no deadline can end git in the middle

    writes.clear()
    refusals, times = BranchDesk._refusals, []

    def slow(self: BranchDesk, *args: Any) -> Any:
        found = refusals(self, *args)
        times.append(1)
        if len(times) == 2:                         # the last look, with the project locked
            time.sleep(1.1)
        return found
    monkeypatch.setattr(BranchDesk, "_refusals", slow)
    monkeypatch.setattr(branchdesk, "CREATE_S", 1.0)
    with pytest.raises(MergeError, match="too long"):
        desk.create("conf", key="other")
    assert writes == [] and len(times) == 2 and len(desk.queue.list(project_id="p")) == 1

    late = desk.integration.git(desk.project)
    late._deadline = 0.0
    with pytest.raises(WorkspaceError):
        desk.desk._move_refs(late, ["create refs/factory-graph/pins/x/y " + "1" * 40])
    assert writes == []
    late._deadline = until = time.monotonic() + 60
    desk.desk._move_refs(late, [f"create refs/factory-graph/pins/x/{desk.target} {desk.target}"])
    assert writes == [None] and late._deadline == until


def test_finding_the_repository_counts_in_the_time_of_a_read(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    ticket_id = desk.create("clean")["ticket_id"]
    real = ProjectGit._discover

    def slow(self: ProjectGit, repo: Path) -> Any:
        time.sleep(0.3)
        return real(self, repo)
    monkeypatch.setattr(ProjectGit, "_discover", slow)
    monkeypatch.setattr(branchdesk, "VIEW_S", 0.2)
    monkeypatch.setattr(branchdesk, "READ_S", 0.2)
    assert desk.get(ticket_id)["checked"] is False
    assert [view["checked"] for view in desk.desk.active(desk.project)] == [False]
    with pytest.raises(WorkspaceError, match="too long"):
        desk.desk.branches(desk.project)


# --- third engine review --------------------------------------------------------------------

def test_the_wait_for_the_project_is_not_told_as_slow_history(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(branchdesk, "CREATE_S", 3.0)
    found: list[Any] = []

    def create() -> None:
        try:
            found.append(desk.create("clean"))
        except MergeError as exc:
            found.append(exc)
    creator = threading.Thread(target=create, daemon=True)
    with desk.integration.locked("p"):
        creator.start()
        time.sleep(3.3)
    creator.join(20)
    assert isinstance(found[0], MergeError) and found[0].reason == "failed" and "busy" in str(found[0])
    assert desk.queue.list(project_id="p") == [] and desk.pins() == set()
    assert desk.create("clean")["state"] == "preparing"


def test_an_error_that_is_not_slowness_is_not_told_as_slowness(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    ticket_id = desk.create("clean")["ticket_id"]

    def broken(*_args: Any) -> Any:
        raise WorkspaceError("a broken object")
    for name in ("_unfit", "_refusals", "_view"):
        with monkeypatch.context() as patch:
            patch.setattr(BranchDesk, name, broken)
            with pytest.raises(WorkspaceError, match="a broken object"):
                if name == "_view":
                    desk.get(ticket_id)
                else:
                    desk.create("conf", key="other")


def test_slow_filters_leave_time_for_the_last_look(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    def endless(self: ProjectGit, *_args: Any) -> Any:
        while True:
            self._time_left()
            time.sleep(0.01)
    monkeypatch.setattr(ProjectGit, "_find_filter_attribute", endless)
    monkeypatch.setattr(branchdesk, "CREATE_S", 4.0)
    monkeypatch.setattr(branchdesk, "LAST_LOOK_S", 3.5)
    assert desk.create("clean")["state"] == "preparing"


@pytest.mark.parametrize("in_time", [0, 1, 2])
def test_the_merges_without_time_are_all_there_once(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, in_time: int,
) -> None:
    ids = [desk.create(name, key=name)["ticket_id"] for name in ("clean", "conf", "last")]
    real, seen = BranchDesk._current, []

    def slow(self: BranchDesk, git_: ProjectGit, row: Any) -> Any:
        if len(seen) == in_time:
            git_._deadline = 0.0
            monkeypatch.setattr(branchdesk.time, "monotonic", lambda: float("inf"))
        seen.append(row.ticket_id)
        git_._time_left()
        return real(self, git_, row)
    monkeypatch.setattr(BranchDesk, "_current", slow)
    views = desk.desk.active(desk.project)
    assert sorted(view["ticket_id"] for view in views) == sorted(ids)
    assert [view["checked"] for view in views] == [True] * in_time + [False] * (3 - in_time)


def test_renew_reads_the_project_again_with_its_lock(desk: Desk) -> None:
    ticket_id, _sha = desk.ready("clean")
    advance(desk.repo)

    def gone() -> Any:
        raise LookupError("p")
    with pytest.raises(LookupError):
        desk.desk.renew(desk.project, ticket_id, gone)
    assert len(desk.queue.list(project_id="p")) == 1
    assert desk.desk.renew(desk.project, ticket_id, lambda: desk.project)["state"] == "preparing"


# --- the user's uncommitted changes in the same lines ----------------------------------------------------------

def _clash(desk: Desk) -> tuple[str, str]:
    """A merge that is ready and changes the line that the user is changing."""
    git(desk.repo, "checkout", "-q", "-b", "lines", "main")
    (desk.repo / "f").write_text("from the branch\n")
    git(desk.repo, "commit", "-qam", "lines")
    git(desk.repo, "checkout", "-q", "main")
    desk.tips["lines"] = desk.tip("lines")
    ticket_id, sha = desk.ready("lines")
    (desk.repo / "f").write_text("mine\n")
    assert desk.get(ticket_id)["blocked"]["reason"] == "dirty"
    desk.apply_fails(ticket_id, sha, "dirty")
    return ticket_id, sha


def _joined(desk: Desk, ticket_id: str, text: str) -> str:
    """What the resolver, the commit node and the worker do."""
    row = desk.queue.get_branch_merge(ticket_id)
    ticket = desk.queue.get(ticket_id)
    assert row is not None and ticket is not None and ticket.checks == ["true"]
    workspace = BranchMergeWorkspace(desk.state, row)
    ws = workspace.prepare(ticket_id, "Join", desk.repo)
    step = workspace.merge_step(ws)
    assert step is not None and "uncommitted" in step.plan["summary"] and step.index == 1
    assert workspace.merge_branch(ws, step).files == ("f",)
    assert "mine" in (ws.path / "f").read_text() and "from the branch" in (ws.path / "f").read_text()
    (ws.path / "f").write_text(text)
    workspace.commit(ws, step.plan["commit_message"], workspace.snapshot(ws))
    assert workspace.merge_step(ws) is None
    done = workspace.integrate(ws)
    assert done.status == "integrated" and done.sha is not None
    claim = desk.queue.claim(ticket_id)
    assert claim is not None
    with claim:
        claim.done({"status": "integrated", "sha": done.sha, "diff": {"base": done.base, "head": done.sha}})
    ended = desk.queue.get(ticket_id)
    assert ended is not None
    desk.desk.finished(ended)
    return done.sha


def test_devops_joins_the_uncommitted_changes_and_they_stay_uncommitted(desk: Desk) -> None:
    ticket_id, sha = _clash(desk)
    join = desk.desk.join(desk.project, ticket_id, sha)
    BranchMergeView.model_validate(join)
    assert desk.desk.join(desk.project, ticket_id, sha)["ticket_id"] == join["ticket_id"]          # clicked twice
    assert (desk.repo / "f").read_text() == "mine\n" and desk.tip("main") == desk.target            # nothing moved
    result = _joined(desk, join["ticket_id"], "from the branch and mine\n")
    view = desk.get(join["ticket_id"])
    assert view["state"] == "ready" and view["blocked"] is None and view["kept"] == 1
    assert view["sources"][0]["now"] == "same"
    with pytest.raises(MergeConflict):
        desk.apply(join["ticket_id"], sha)
    assert desk.apply(join["ticket_id"], result)["state"] == "merged"
    # The branch has the merge and not the user's changes, which are in the files with the merge.
    assert desk.tip("main") == sha and git(desk.repo, "show", "main:f") == "from the branch"
    assert (desk.repo / "f").read_text() == "from the branch and mine\n"
    assert git(desk.repo, "status", "--porcelain") == "M f"
    assert desk.get(ticket_id)["state"] == "merged"
    assert desk.apply(join["ticket_id"], result)["state"] == "merged"
    assert desk.pins() == set()


def test_edits_after_devops_joined_are_kept_or_joined_again(desk: Desk) -> None:
    ticket_id, sha = _clash(desk)
    join = desk.desk.join(desk.project, ticket_id, sha)["ticket_id"]
    result = _joined(desk, join, "from the branch and mine\n")
    (desk.repo / "f").write_text("mine, changed again\n")
    assert desk.get(join)["blocked"]["reason"] == "dirty"
    desk.apply_fails(join, result, "dirty")
    again = desk.desk.join(desk.project, join, result)["ticket_id"]
    assert again != join and desk.get(join)["state"] == "discarded" and desk.tip("main") == desk.target
    second = _joined(desk, again, "mine, changed again, and from the branch\n")
    (desk.repo / "g").write_text("new\n")               # and something else meanwhile, which fits
    git(desk.repo, "add", "g")
    assert desk.get(again)["blocked"] is None
    assert desk.apply(again, second)["state"] == "merged" and desk.tip("main") == sha
    assert (desk.repo / "f").read_text() == "mine, changed again, and from the branch\n"
    assert git(desk.repo, "status", "--porcelain").split("\n") == ["M f", "A  g"]


def test_a_join_ends_when_the_branch_moves(desk: Desk) -> None:
    ticket_id, sha = _clash(desk)
    join = desk.desk.join(desk.project, ticket_id, sha)["ticket_id"]
    _joined(desk, join, "both\n")
    git(desk.repo, "commit", "-qam", "the user commits it")
    assert desk.get(join)["state"] == "discarded" and desk.get(ticket_id)["state"] == "stale"
    with pytest.raises(MergeError) as caught:
        desk.desk.join(desk.project, ticket_id, sha)
    assert caught.value.reason == "target_moved"


def test_nothing_to_join(desk: Desk) -> None:
    git(desk.repo, "checkout", "-q", "main")
    ticket_id, sha = desk.ready("clean")
    with pytest.raises(MergeError) as caught:
        desk.desk.join(desk.project, ticket_id, sha)
    assert caught.value.reason == "nothing"
    with pytest.raises(LookupError):
        desk.desk.join(desk.project, "t-00000000", sha)


@pytest.mark.parametrize("how", ["stash", "branch"])
def test_the_result_of_devops_is_not_thrown_away_when_the_changes_are_gone(desk: Desk, how: str) -> None:
    ticket_id, sha = _clash(desk)
    join = desk.desk.join(desk.project, ticket_id, sha)["ticket_id"]
    result = _joined(desk, join, "both\n")
    git(desk.repo, *(["stash", "-q"] if how == "stash" else ["checkout", "-q", "-b", "elsewhere"]))
    assert desk.get(join)["blocked"]["reason"] == "changes_gone"
    desk.apply_fails(join, result, "changes_gone")
    assert desk.tip("main") == desk.target and desk.get(join)["state"] == "ready"
    git(desk.repo, *(["stash", "pop", "-q"] if how == "stash" else ["checkout", "-q", "main"]))
    assert desk.apply(join, result)["state"] == "merged" and (desk.repo / "f").read_text() == "both\n"


def test_the_result_of_devops_does_not_replace_an_ignored_file(desk: Desk) -> None:
    git(desk.repo, "checkout", "-q", "-b", "lines", "main")
    (desk.repo / "f").write_text("from the branch\n")
    git(desk.repo, "commit", "-qam", "lines")
    git(desk.repo, "checkout", "-q", "main")
    desk.tips["lines"] = desk.tip("lines")
    ticket_id, sha = desk.ready("lines")
    git(desk.repo, "rm", "-q", "--cached", "f")
    (desk.repo / ".git/info/exclude").write_text("f\n")
    (desk.repo / "f").write_text("a secret\n")
    assert desk.get(ticket_id)["blocked"]["reason"] == "dirty"
    join = desk.desk.join(desk.project, ticket_id, sha)["ticket_id"]
    row = desk.queue.get_branch_merge(join)
    assert row is not None
    workspace = BranchMergeWorkspace(desk.state, row)
    ws = workspace.prepare(join, "Join", desk.repo)
    step = workspace.merge_step(ws)
    assert step is not None
    workspace.merge_branch(ws, step)
    (ws.path / "f").write_text("from the branch\n")
    workspace.commit(ws, step.plan["commit_message"], workspace.snapshot(ws))
    done = workspace.integrate(ws)
    assert done.sha is not None
    claim = desk.queue.claim(join)
    assert claim is not None
    with claim:
        claim.done({"status": "integrated", "sha": done.sha, "diff": {"base": done.base, "head": done.sha}})
    blocked = desk.get(join)["blocked"]
    assert blocked["reason"] == "untracked" and blocked["files"] == ["f"]
    desk.apply_fails(join, done.sha, "untracked")
    assert (desk.repo / "f").read_text() == "a secret\n" and desk.tip("main") == desk.target
