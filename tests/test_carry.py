"""The user's uncommitted changes stay in their folder when a merge lands on their branch."""
from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from factory_graph import carry
from factory_graph.integration import Integration, Tips
from factory_graph.mergeflow import MergeDesk, MergeError
from factory_graph.projects import ProjectDoc
from factory_graph.queue import TicketQueue


def git(repo: Path, *args: str, check: bool = True) -> str:
    names = ("-c", "user.name=a", "-c", "user.email=a@example.invalid")
    done = subprocess.run(["git", "-C", str(repo), *names, *args], capture_output=True, text=True)
    assert not check or done.returncode == 0, (args, done.stderr)
    return done.stdout


BODY = "".join(f"line {n}\n" for n in range(1, 21))


class Case:
    """A repository whose finished work changes a, adds new.txt, removes old.txt and renames moved.txt."""

    def __init__(self, tmp: Path, *, rename: bool = True) -> None:
        self.repo = tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        for name in ("a.txt", "b.txt", "old.txt", "moved.txt", "c.txt"):
            (self.repo / name).write_text(f"{name}\n{BODY}")
        self.commit("first")
        git(self.repo, "checkout", "-q", "-b", "factory/integration")
        self.edit("a.txt", "line 2\n", "line 2 by the factory\n")
        (self.repo / "new.txt").write_text("new\n")
        (self.repo / "old.txt").unlink()
        if rename:
            git(self.repo, "mv", "moved.txt", "there.txt")
        self.commit("work")
        git(self.repo, "checkout", "-q", "main")
        state = tmp / "state"
        self.queue = TicketQueue(state)
        self.desk = MergeDesk(self.queue, Integration(state, queue=self.queue))
        self.project = ProjectDoc.model_construct(
            id="p", name="P", repo=str(self.repo), integration_branch="factory/integration", target_branch="main",
        )
        self.before = git(self.repo, "rev-parse", "main").strip()
        view = self.desk.prepare(self.project)
        self.id, self.sha = view["ticket_id"], view["merge_sha"]

    def commit(self, text: str) -> None:
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", text)

    def edit(self, name: str, old: str, new: str) -> None:
        path = self.repo / name
        text = path.read_text()
        assert old in text
        path.write_text(text.replace(old, new))

    def view(self) -> dict[str, Any]:
        return self.desk.status(self.project)["current"]

    def apply(self) -> dict[str, Any]:
        return self.desk.apply(self.project, self.id, self.sha)

    def status(self) -> list[str]:
        return git(self.repo, "status", "--porcelain").splitlines()

    def tip(self) -> str:
        return git(self.repo, "rev-parse", "main").strip()

    def saved(self) -> list[str]:
        return git(self.repo, "for-each-ref", "--format=%(refname)", carry.SAVED).split()

    def everything(self) -> tuple[Any, ...]:
        files = {p.name: p.read_bytes() for p in self.repo.iterdir() if p.is_file()}
        return files, self.status(), self.tip(), git(self.repo, "ls-files", "-s")


@pytest.fixture
def case(tmp_path: Path) -> Case:
    return Case(tmp_path)


def test_changes_in_other_files_stay_as_they_are(case: Case) -> None:
    case.edit("b.txt", "line 5\n", "mine\n")
    (case.repo / "loose.txt").write_text("git does not know this one\n")
    view = case.view()
    assert view["blocked"] is None and view["kept"] == 1
    assert case.apply()["state"] == "merged"
    assert case.tip() == case.sha and case.status() == [" M b.txt", "?? loose.txt"]
    assert "mine\n" in (case.repo / "b.txt").read_text() and (case.repo / "new.txt").read_text() == "new\n"
    assert case.saved() == []


def test_changes_in_the_same_files_are_joined_and_stay_uncommitted(case: Case) -> None:
    case.edit("a.txt", "line 18\n", "mine\n")
    case.edit("b.txt", "line 5\n", "mine too\n")
    (case.repo / "c.txt").unlink()
    was = git(case.repo, "diff")
    objects = git(case.repo, "count-objects", "-v")
    view = case.view()
    assert view["blocked"] is None and view["kept"] == 3
    assert git(case.repo, "count-objects", "-v") == objects         # looking writes nothing in the repository
    assert case.apply()["state"] == "merged"
    assert case.tip() == case.sha and case.status() == [" M a.txt", " M b.txt", " D c.txt"]
    text = (case.repo / "a.txt").read_text()
    assert "line 2 by the factory\n" in text and "mine\n" in text
    assert not (case.repo / "old.txt").exists() and (case.repo / "there.txt").exists()
    assert "-line 18" in git(case.repo, "diff", "a.txt") and "line 2" not in git(case.repo, "diff", "-U0", "a.txt")
    # The way back: the copy from before, which git reads like a stash.
    (ref,) = case.saved()
    git(case.repo, "checkout", "-q", "-f", "--detach", case.before)
    git(case.repo, "stash", "apply", ref)
    assert git(case.repo, "diff") == was


def test_what_was_staged_stays_staged(case: Case) -> None:
    case.edit("a.txt", "line 18\n", "staged\n")
    (case.repo / "added.txt").write_text("added\n")
    git(case.repo, "add", "a.txt", "added.txt")
    case.edit("a.txt", "line 12\n", "not staged\n")
    assert case.apply()["state"] == "merged"
    assert case.status() == ["MM a.txt", "A  added.txt"]
    staged = git(case.repo, "diff", "--cached", "-U0", "a.txt")
    assert "+staged" in staged and "not staged" not in staged and "factory" not in staged
    assert "+not staged" in git(case.repo, "diff", "-U0", "a.txt")


def test_a_change_in_a_renamed_file_follows_it(case: Case) -> None:
    case.edit("moved.txt", "line 7\n", "mine\n")
    assert case.view()["blocked"] is None
    case.apply()
    assert case.status() == [" M there.txt"] and "mine\n" in (case.repo / "there.txt").read_text()
    assert not (case.repo / "moved.txt").exists()


def test_a_new_file_that_both_have_equal(case: Case) -> None:
    (case.repo / "new.txt").write_text("new\n")
    git(case.repo, "add", "new.txt")
    assert case.view()["blocked"] is None
    case.apply()
    assert case.status() == [] and case.tip() == case.sha


@pytest.mark.parametrize("staged", [False, True])
def test_the_same_lines_stop_it_and_nothing_changes(case: Case, staged: bool) -> None:
    case.edit("a.txt", "line 2\n", "line 2 by me\n")
    case.edit("b.txt", "line 5\n", "mine\n")
    if staged:
        git(case.repo, "add", "a.txt")
        case.edit("a.txt", "line 2 by me\n", "line 2 by the factory\n")     # only what is staged does not fit
    was = case.everything()
    view = case.view()
    assert view["blocked"]["reason"] == "dirty" and view["blocked"]["files"] == ["a.txt"] and view["kept"] == 0
    with pytest.raises(MergeError) as caught:
        case.apply()
    assert caught.value.reason == "dirty" and caught.value.data["files"] == ["a.txt"]
    assert case.everything() == was and case.saved() == [] and not (case.repo / ".git/index.lock").exists()


def test_a_deleted_file_that_the_merge_changes_stops_it(case: Case) -> None:
    (case.repo / "a.txt").unlink()
    assert case.view()["blocked"]["files"] == ["a.txt"]


def test_conflicts_of_a_stash_are_not_taken_as_work(case: Case) -> None:
    case.edit("a.txt", "line 18\n", "mine\n")
    git(case.repo, "stash")
    case.edit("a.txt", "line 18\n", "other\n")
    case.commit("user")
    git(case.repo, "stash", "pop", check=False)
    case.id = case.desk.prepare(case.project)["ticket_id"]
    row = case.queue.get_merge(case.id)
    assert row is not None and case.status() == ["UU a.txt"]
    with pytest.raises(MergeError) as caught:
        case.desk._check_checkout(
            case.desk.integration.git(case.project), replace(row, merge_sha=case.sha), Tips("", case.tip()),
        )
    assert caught.value.reason == "in_progress" and caught.value.data["files"] == ["a.txt"]


def test_a_file_with_a_filter_stops_it(case: Case) -> None:
    (case.repo / ".git/info/attributes").write_text("a.txt filter=lfs\n")
    case.edit("a.txt", "line 18\n", "mine\n")
    assert case.view()["blocked"]["reason"] == "failed" and case.view()["blocked"]["files"] == ["a.txt"]


def _joinable(case: Case) -> tuple[Any, ...]:
    case.edit("a.txt", "line 18\n", "mine\n")
    git(case.repo, "add", "a.txt")
    case.edit("a.txt", "line 12\n", "mine too\n")
    return case.everything()


def test_somebody_else_is_using_the_index(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    was = _joinable(case)
    real = carry.os.open

    def taken(path: Any, *args: Any, **kwargs: Any) -> int:
        if str(path).endswith("index.lock"):
            raise FileExistsError(path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(carry.os, "open", taken)
    with pytest.raises(MergeError) as caught:
        case.apply()
    assert caught.value.reason == "in_progress" and case.everything() == was


def _before(case: Case, monkeypatch: pytest.MonkeyPatch, wanted: str, act: Any) -> None:
    """Call `act` just before the first git call whose arguments start like this, with the files of the user."""
    from factory_graph.gitflow import GitWorkspace
    real = GitWorkspace._run
    left = [1]

    def run(self: Any, ctx: Any, args: list[str], **kwargs: Any) -> Any:
        if left[0] and " ".join(args).startswith(wanted):
            left[0] = 0
            act()
        return real(self, ctx, args, **kwargs)

    monkeypatch.setattr(GitWorkspace, "_run", run)


def test_an_edit_while_it_lands_is_not_lost(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    _joinable(case)
    _before(case, monkeypatch, "read-tree -u -m", lambda: case.edit("a.txt", "line 15\n", "typed just now\n"))
    with pytest.raises(MergeError) as caught:
        case.apply()
    assert caught.value.reason == "failed" and case.tip() == case.before
    assert "typed just now\n" in (case.repo / "a.txt").read_text() and not (case.repo / "new.txt").exists()
    assert case.apply()["state"] == "merged"
    assert "typed just now\n" in (case.repo / "a.txt").read_text() and case.status() == ["MM a.txt"]


def test_a_commit_while_it_lands_puts_everything_back(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    was = _joinable(case)
    other = git(case.repo, "commit-tree", f"{case.before}^{{tree}}", "-p", case.before, "-m", "x").strip()
    _before(case, monkeypatch, "update-ref -m", lambda: git(case.repo, "update-ref", "refs/heads/main", other))
    with pytest.raises(MergeError):
        case.apply()
    files, status, tip, index = case.everything()
    assert (files, status, index) == (was[0], was[1], was[3]) and tip == other
    assert not (case.repo / ".git/index.lock").exists()


class Killed(BaseException):
    pass


@pytest.mark.parametrize("at", ["read-tree -i -m", "read-tree -u -m", "update-index", "update-ref -m"])
def test_killed_half_way_the_next_press_ends_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: str) -> None:
    case = Case(tmp_path, rename=at != "read-tree -u -m")       # STATUS: a rename cut there needs a hand
    _joinable(case)

    def die() -> None:
        raise Killed

    _before(case, monkeypatch, at, die)
    with pytest.raises(Killed):
        case.apply()
    monkeypatch.undo()
    (case.repo / ".git/index.lock").unlink(missing_ok=True)
    assert case.apply()["state"] == "merged"
    assert case.tip() == case.sha and (case.repo / "new.txt").exists()
    text = (case.repo / "a.txt").read_text()
    assert all(part in text for part in ("line 2 by the factory\n", "mine\n", "mine too\n"))
    left = ["?? old.txt"] if at == "read-tree -u -m" else []        # one the merge removes, and git forgot first
    assert [line for line in case.status() if line[3:] != "a.txt"] == left


# --- it fails while git writes the files -----------------------------------------------------------------------

def _cut(case: Case, monkeypatch: pytest.MonkeyPatch, act: Any) -> None:
    """Git writes the files, and then `act` and a failure, as with a full disk."""
    from factory_graph.contracts import WorkspaceError
    from factory_graph.gitflow import GitWorkspace
    real = GitWorkspace._run

    def run(self: Any, ctx: Any, args: list[str], **kwargs: Any) -> Any:
        if args[:3] != ["read-tree", "-u", "-m"]:
            return real(self, ctx, args, **kwargs)
        index = Path(kwargs["env_extra"]["GIT_INDEX_FILE"])
        was = index.read_bytes()
        real(self, ctx, args, **kwargs)
        index.write_bytes(was)                  # git writes it last
        index.parent.chmod(0o500)               # and now nothing else can be written there
        act()
        raise WorkspaceError("unable to write file a.txt")

    monkeypatch.setattr(GitWorkspace, "_run", run)


@pytest.mark.parametrize("size", [None, 0, 40])
def test_a_write_that_fails_puts_the_files_back(
    case: Case, monkeypatch: pytest.MonkeyPatch, size: int | None,
) -> None:
    was = _joinable(case)

    def cut() -> None:
        if size is not None:
            (case.repo / "a.txt").write_bytes((case.repo / "a.txt").read_bytes()[:size])

    _cut(case, monkeypatch, cut)
    with pytest.raises(MergeError) as caught:
        case.apply()
    assert caught.value.reason == "failed" and "saved" not in caught.value.data
    assert case.everything() == was
    monkeypatch.undo()
    assert case.apply()["state"] == "merged"
    text = (case.repo / "a.txt").read_text()
    assert "mine\n" in text and "mine too\n" in text and "line 20\n" in text


def test_a_file_that_becomes_a_folder_is_put_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = Case(tmp_path)
    case.desk.discard(case.project, case.id)
    git(case.repo, "checkout", "-q", "factory/integration")
    git(case.repo, "mv", "b.txt", "x")
    (case.repo / "b.txt").mkdir()
    git(case.repo, "mv", "x", "b.txt/main")
    case.commit("a folder")
    git(case.repo, "checkout", "-q", "main")
    view = case.desk.prepare(case.project)
    case.id, case.sha = view["ticket_id"], view["merge_sha"]
    case.edit("b.txt", "line 9\n", "mine\n")
    was = case.everything()
    _cut(case, monkeypatch, lambda: None)
    with pytest.raises(MergeError) as caught:
        case.apply()
    assert "saved" not in caught.value.data and case.everything() == was
    monkeypatch.undo()
    assert case.apply()["state"] == "merged" and "mine\n" in (case.repo / "b.txt/main").read_text()


def test_an_edit_while_the_write_fails_is_not_lost(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    _joinable(case)
    _cut(case, monkeypatch, lambda: (case.repo / "a.txt").write_text("typed just now\n"))
    with pytest.raises(MergeError):
        case.apply()
    assert (case.repo / "a.txt").read_text() == "typed just now\n" and not (case.repo / "new.txt").exists()


def test_when_it_cannot_be_put_back_it_says_where_the_changes_are(
    case: Case, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _joinable(case)

    def full(*_args: Any) -> None:
        raise OSError(28, "No space left on device")

    _cut(case, monkeypatch, lambda: None)
    monkeypatch.setattr(carry, "_put_back", full)
    with pytest.raises(MergeError) as caught:
        case.apply()
    assert [caught.value.data["saved"]] == case.saved() and case.tip() == case.before
    assert "mine too\n" in git(case.repo, "show", f"{case.saved()[0]}:a.txt")


def test_a_folder_that_cannot_be_written(tmp_path: Path) -> None:
    case = Case(tmp_path)
    git(case.repo, "checkout", "-q", "factory/integration")
    git(case.repo, "checkout", "-q", "main")
    (case.repo / "locked").mkdir()
    (case.repo / "locked/x").write_text("x\n")
    case.commit("a folder")
    git(case.repo, "checkout", "-q", "-B", "factory/integration")
    (case.repo / "locked/x").write_text("y\n")
    case.edit("b.txt", "line 2\n", "line 2 by the factory\n")
    case.commit("more work")
    git(case.repo, "checkout", "-q", "main")
    view = case.desk.prepare(case.project)
    case.id, case.sha = view["ticket_id"], view["merge_sha"]
    case.edit("b.txt", "line 18\n", "mine\n")
    was = case.everything()
    (case.repo / "locked").chmod(0o555)
    try:
        with pytest.raises(MergeError):
            case.apply()
        assert case.everything() == was
    finally:
        (case.repo / "locked").chmod(0o755)
    assert case.apply()["state"] == "merged" and case.status() == [" M b.txt"]


# --- a repository that somebody else prepared ------------------------------------------------------------------

def test_the_config_of_a_submodule_runs_nothing(case: Case, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q", "-b", "main")
    (other / "s").write_text("s\n")
    (other / ".gitattributes").write_text("s filter=evil\n")
    git(other, "add", "-A")
    git(other, "commit", "-qm", "s")
    git(case.repo, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(other), "sub")
    case.commit("a submodule")
    case.desk.discard(case.project, case.id)
    git(case.repo, "checkout", "-q", "factory/integration")
    git(case.repo, "merge", "-q", "--no-edit", "main")
    git(case.repo, "checkout", "-q", "main")
    view = case.desk.prepare(case.project)
    case.id, case.sha = view["ticket_id"], view["merge_sha"]
    ran = tmp_path / "ran"
    git(case.repo / "sub", "config", "filter.evil.clean", f"touch {ran}; cat")
    (case.repo / "sub/s").write_text("other\n")
    case.edit("a.txt", "line 18\n", "mine\n")
    assert case.view()["blocked"] is None and not ran.exists()
    assert case.apply()["state"] == "merged" and not ran.exists()
    assert "mine\n" in (case.repo / "a.txt").read_text()


def test_the_index_is_not_written_through_a_link(case: Case, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keys\n")
    monkeypatch.setattr(carry.os, "urandom", lambda n: b"0" * n)
    (case.repo / f".git/index.factory-{(b'0' * 8).hex()}").symlink_to(victim)
    _joinable(case)
    with pytest.raises(MergeError):
        case.apply()
    assert victim.read_text() == "keys\n" and case.tip() == case.before
