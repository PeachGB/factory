"""The merge that the three kinds of ticket share: computed without attributes, written with those of the result."""
from __future__ import annotations

import hashlib
import os
import random
import resource
import shutil
import stat
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from factory_graph import gitflow, proc
from factory_graph.branchmerge import BranchMergeWorkspace
from factory_graph.contracts import MergeResult, WorkspaceError, WorktreeRepairable
from factory_graph.gitflow import GitWorkspace
from factory_graph.mergeflow import MergeWorkspace
from factory_graph.queue import Merge
from test_branch_engine import TICKET, by_git_merge, fast_git, merge_of  # noqa: F401

ENV = {
    **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
    "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com",
    "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.com",
}
KINDS = ["work", "factory", "branch"]
REAL_RUN = proc.run


def raw(repo: Path, *args: str, check: bool = True, input: bytes | None = None, **env: str) -> bytes:
    """Plain git, with the attributes of the repository."""
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, env={**ENV, **env}, input=input)
    assert not check or done.returncode == 0, (args, done.stderr)
    return done.stdout


def git(repo: Path, *args: str, **kwargs: Any) -> str:
    return raw(repo, *args, **kwargs).decode("utf-8", "surrogateescape").strip()


def make(repo: Path, parent: str | None, files: dict[str, bytes | tuple[str, bytes] | None]) -> str:
    """A commit with exactly these blobs, converted by nobody. None takes a file away; a pair gives the mode."""
    index = {"GIT_INDEX_FILE": str(repo / ".git" / "make-index")}
    git(repo, "read-tree", parent or "--empty", **index)
    for name, content in files.items():
        if content is None:
            git(repo, "update-index", "--force-remove", name, **index)
            continue
        mode, data = content if isinstance(content, tuple) else ("100644", content)
        sha = git(repo, "hash-object", "-w", "--stdin", input=data)
        git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{sha},{name}", **index)
    parents = ("-p", parent) if parent else ()
    return git(repo, "commit-tree", git(repo, "write-tree", **index), *parents, "-m", "c")


def new_repo(root: Path, *args: str) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main", *args)
    return repo


def text(first: str = "a", last: str = "z", middle: str = "é3") -> bytes:
    return "".join(f"{line}\n" for line in (first, "é1", "é2", middle, "é4", "é5", last)).encode()


class Ticket:
    """A ticket of one kind that starts at `ours` and merges `tips` in order."""

    def __init__(self, tmp_path: Path, repo: Path, kind: str, ours: str, tips: list[str]) -> None:
        self.repo, self.kind, self.tips = repo, kind, tips
        git(repo, "update-ref", "refs/heads/main", ours)
        git(repo, "read-tree", "HEAD")
        state = tmp_path / "state"
        if kind == "branch":
            for i, tip in enumerate(tips):
                git(repo, "update-ref", f"refs/heads/b{i}", tip)
            self.open: Callable[[], Any] = lambda: BranchMergeWorkspace(
                state, merge_of(ours, [(f"b{i}", tip) for i, tip in enumerate(tips)]),
            )
        elif kind == "factory":
            self.open = lambda: MergeWorkspace(state, Merge(
                ticket_id=TICKET, project_id="p", target_branch="user", target_sha=tips[0], integration_sha=ours,
                merge_sha=None, state="preparing", updated_at="",
            ))
        else:
            git(repo, "update-ref", "refs/heads/dev", ours)
            self.open = lambda: GitWorkspace(state, "dev")
        self.restart()

    def restart(self) -> None:
        self.ws = self.open()
        self.info = self.ws.prepare(TICKET, "t", self.repo)
        self.path = self.info.path
        self.admin = self.repo / ".git" / "worktrees" / TICKET

    def merge(self, index: int = 0) -> MergeResult:
        if self.kind != "branch":
            name = "user" if self.kind == "factory" else "dev"
            git(self.repo, "update-ref", f"refs/heads/{name}", self.tips[index])
        return self.ws.merge_integration(self.info)

    def opened(self) -> tuple[Any, Any, Any]:
        rec = self.ws._assert_safe(self.info)
        return (
            rec, gitflow._Ctx(cwd=rec.path, git_dir=rec.git_dir, work_tree=rec.path),
            gitflow._Ctx(cwd=rec.repo, git_dir=rec.common_dir),
        )

    def commit(self) -> str:
        """The tree that lands, after git was made to read every file again."""
        for path in self.path.rglob("*"):
            if path.is_file() and not path.is_symlink() and path.name != ".git":
                os.utime(path, (1, 1))
        self.ws.commit(self.info, "m", self.ws.snapshot(self.info))
        return self.tree()

    def tree(self) -> str:
        return git(self.repo, "rev-parse", f"refs/heads/factory/{TICKET}^{{tree}}")


ATTRIBUTES = {
    "crlf": (b"*.txt text eol=crlf\n", "utf-8"),
    "latin1": (b"*.txt working-tree-encoding=ISO-8859-1\n", "latin-1"),
    "utf16": (b"*.txt working-tree-encoding=UTF-16LE\n", "utf-16-le"),
}


# --- the same bytes as plain git ------------------------------------------------------------

@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("name", ATTRIBUTES)
@pytest.mark.parametrize("kind", KINDS)
def test_the_committed_bytes_are_those_of_plain_git(tmp_path: Path, kind: str, name: str, conflict: bool) -> None:
    attributes, encoding = ATTRIBUTES[name]
    repo = new_repo(tmp_path)
    base = make(repo, None, {".gitattributes": attributes, "a.txt": text(), "b.txt": text()})
    ours = make(repo, base, {"b.txt": text(middle="ñ ours")})
    tips, last = [], base
    for step in range(3):
        changed = {"b.txt": text(middle=f"ñ {step}")} if conflict else {}
        last = make(repo, last, {"a.txt": text(first=f"ü {step}"), f"n{step}.txt": text(), **changed})
        tips.append(last)
    tips = tips[-1:] if kind == "factory" else tips
    ticket = Ticket(tmp_path, repo, kind, ours, tips)

    plain = tmp_path / "plain"
    git(tmp_path, "clone", "-q", str(repo), str(plain))
    git(plain, "checkout", "-q", "--detach", ours)

    def on_disk(value: bytes) -> bytes:
        value = value.replace(b"\n", b"\r\n") if name == "crlf" else value
        return value.decode().encode(encoding)
    for index, tip in enumerate(tips):
        result = ticket.merge(index)
        git(plain, "fetch", "-q", "origin", tip)
        git(plain, "merge", "-q", "--no-ff", "-m", "m", tip, check=False)
        for file in ("a.txt", "b.txt"):
            assert (ticket.path / file).read_bytes() == (plain / file).read_bytes()
        assert (ticket.path / "a.txt").read_bytes().startswith(on_disk("ü ".encode()))
        assert result.status == ("conflict" if conflict else "merged")
        if conflict:
            assert result.files == ("b.txt",) and result.unmarked == 0
            for root in (ticket.path, plain):
                (root / "b.txt").write_bytes(on_disk(text(middle=f"ñ both {index}")))
            git(plain, "commit", "-qam", "m")
        assert ticket.commit() == git(plain, "rev-parse", "HEAD^{tree}")
        assert raw(repo, "show", f"{ticket.tree()}:a.txt") == raw(repo, "show", f"{tip}:a.txt")


@pytest.mark.parametrize("before, after", [
    (b"", ATTRIBUTES["latin1"][0]), (ATTRIBUTES["latin1"][0], b"# none\n"),
    (ATTRIBUTES["utf16"][0], ATTRIBUTES["latin1"][0]),
])
@pytest.mark.parametrize("kind", KINDS)
def test_a_step_can_change_the_attributes(tmp_path: Path, kind: str, before: bytes, after: bytes) -> None:
    """Plain git gets the file that the merge does not touch wrong here."""
    repo = new_repo(tmp_path)
    base = make(repo, None, {".gitattributes": before, "a.txt": text(), "b.txt": text()})
    tip = make(repo, base, {".gitattributes": after, "a.txt": text(last="ü")})
    ticket = Ticket(tmp_path, repo, kind, make(repo, base, {"c": b"1\n"}), [tip])
    want = git(repo, "merge-tree", "--write-tree", "main", tip)
    assert ticket.merge().status == "merged"
    assert ticket.commit() == want

    # And back again when it is not accepted.
    if kind == "branch":
        git(repo, "worktree", "remove", "--force", str(ticket.path))
        git(repo, "branch", "-D", f"factory/{TICKET}")
        other = Ticket(tmp_path / "again", repo, kind, git(repo, "rev-parse", "main"), [tip])
        other.merge()
        other.ws.abort_merge(other.info)
        assert other.commit() == git(repo, "rev-parse", "main^{tree}")


@pytest.mark.parametrize("trusted", [False, True])
def test_a_file_that_git_cannot_convert_stops_the_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted: bool,
) -> None:
    repo = new_repo(tmp_path)
    base = make(repo, None, {".gitattributes": ATTRIBUTES["latin1"][0], "a.txt": text()})
    ours = make(repo, base, {"c": b"1\n"})
    ticket = Ticket(tmp_path, repo, "branch", ours, [make(repo, base, {"a.txt": text(last="\u20ac \u4e2d")})])
    if trusted:                     # the times say that the file is as git wrote it
        run = proc.run

        def later(argv: Any, **kwargs: Any) -> Any:
            done = run(argv, **kwargs)
            if "read-tree" in argv and "-m" in argv:
                os.utime(ticket.admin / "index", (2**31, 2**31))
            return done
        monkeypatch.setattr(proc, "run", later)
    with pytest.raises(WorkspaceError, match="does not read back what it wrote.*a.txt"):
        ticket.merge()
    assert ticket.commit() == git(repo, "rev-parse", f"{ours}^{{tree}}") and not (ticket.admin / "MERGE_HEAD").exists()


@pytest.mark.parametrize("name", ["utf16", "crlf"])
def test_markers_are_seen_in_any_encoding(tmp_path: Path, name: str) -> None:
    attributes, encoding = ATTRIBUTES[name]
    repo = new_repo(tmp_path)
    base = make(repo, None, {".gitattributes": attributes, "a.txt": text()})
    ticket = Ticket(tmp_path, repo, "branch", make(repo, base, {"a.txt": text(last="1")}), [
        make(repo, base, {"a.txt": text(last="2")}),
    ])
    result = ticket.merge()
    assert result.kinds == ("changed on both sides; conflict markers",)
    with pytest.raises(WorktreeRepairable, match='conflict markers remain in "a.txt"'):
        ticket.ws.snapshot(ticket.info)
    (ticket.path / "a.txt").write_bytes(text(last="both").decode().encode(encoding))
    assert raw(repo, "show", f"{ticket.commit()}:a.txt") == text(last="both")


LATIN, CRLF, WIDE, BOM = (
    b"*.txt working-tree-encoding=ISO-8859-1\n", b"*.txt text eol=crlf\n",
    b"*.txt working-tree-encoding=UTF-16LE\n", b"*.txt working-tree-encoding=UTF-16\n",
)
Files = dict[str, bytes | None]
# What the base has, what the branch does, info/attributes, and for a conflict the encoding of the file in the end.
CASES: dict[str, tuple[Files, Files, bytes, str]] = {
    "none": ({}, {}, b"", ""),
    "auto": ({".gitattributes": b"* text=auto\n"}, {}, b"", ""),
    "crlf": ({".gitattributes": CRLF}, {}, b"", ""),
    "latin1": ({".gitattributes": LATIN}, {}, b"", ""),
    "utf-16le": ({".gitattributes": WIDE}, {}, b"", ""),
    "utf-16": ({".gitattributes": BOM}, {}, b"", ""),
    "subfolder": ({"d/.gitattributes": LATIN}, {}, b"", ""),
    "brings it": ({}, {".gitattributes": LATIN}, b"", ""),
    "brings it in a subfolder": ({}, {"d/.gitattributes": LATIN}, b"", ""),
    "changes it": ({".gitattributes": LATIN}, {".gitattributes": WIDE}, b"", ""),
    "removes it": ({".gitattributes": LATIN}, {".gitattributes": None}, b"", ""),
    "only for a file of the destination": (
        {}, {".gitattributes": b"d/mine.txt working-tree-encoding=UTF-16LE\n"}, b"", "",
    ),
    "conflict in latin1": ({".gitattributes": LATIN}, {}, b"", "latin-1"),
    "conflict in crlf": ({".gitattributes": CRLF}, {}, b"", "utf-8"),
    "conflict and brings it": ({}, {".gitattributes": LATIN}, b"", "latin-1"),
    "ident": ({".gitattributes": b"*.txt ident\n"}, {}, b"", ""),
    "info latin1": ({}, {}, LATIN, ""),
    "info crlf": ({}, {}, CRLF, ""),
    "info without merge": ({}, {}, b"*.txt -merge\n", "utf-8"),
    "union in the destination": ({".gitattributes": b"*.txt merge=union\n"}, {}, b"", "utf-8"),
    "union in the branch": ({}, {".gitattributes": b"*.txt merge=union\n"}, b"", "utf-8"),
    "without merge, merged as text": ({".gitattributes": b"*.txt -merge\n"}, {}, b"", ""),
}


@pytest.mark.parametrize("second", [False, True], ids=["first", "second"])
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("case", CASES)
def test_attributes_in_every_kind_and_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, kind: str, second: bool,
) -> None:
    if case in ("latin1", "brings it"):
        monkeypatch.setattr(proc, "run", REAL_RUN)          # with the times of the real launcher
    before, change, info, conflict = CASES[case]
    ident = b"$Id$\n" if case == "ident" else b""
    repo = new_repo(tmp_path)
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "attributes").write_bytes(info)
    base = make(repo, None, {"d/a.txt": text() + ident, "d/still.txt": text() + ident, **before})
    mine = text(last="ñ ours" if conflict else "z", first="ñ") + ident
    ours = make(repo, base, {"d/a.txt": mine, "d/mine.txt": text()})
    other = make(repo, base, {"d/other.txt": text(), "d/still.txt": text(first="ü") + ident})
    tip = make(repo, other if second and kind != "branch" else base, {
        "d/a.txt": text(last="ü") + ident, "d/new.txt": text() + ident, **change,
    })
    ticket = Ticket(tmp_path, repo, kind, ours, [other, tip] if second else [tip])
    if second:
        assert ticket.merge(0).status == "merged"
        ticket.commit()
    head = git(repo, "rev-parse", f"factory/{TICKET}")
    truth = git(repo, "merge-tree", "--write-tree", "--no-messages", head, tip, check=False).splitlines()[0]
    result = ticket.merge(int(second))
    if not conflict:
        assert result.status == "merged" and ticket.commit() == truth
        return
    assert result.status == "conflict" and result.files == ("d/a.txt",) and result.unmarked == 0
    path = ticket.path / "d" / "a.txt"
    assert "\n<<<<<<< HEAD\nñ ours\n=======\nü\n>>>>>>> " in path.read_bytes().decode(conflict).replace("\r", "")
    path.write_bytes(text(last="ñ ü").decode().encode(conflict))
    tree = ticket.commit()
    assert raw(repo, "show", f"{tree}:d/a.txt") == text(last="ñ ü")
    assert git(repo, "diff-tree", "-r", "--name-only", truth, tree) == "d/a.txt"


# --- files stored with CRLF --------------------------------------------------------------------

TURNED = {"text": b"*.txt text\n", "eol=crlf": b"*.txt text eol=crlf\n", "eol=lf": b"*.txt text eol=lf\n"}
TURNED |= {"only eol": b"*.txt eol=crlf\n", "the old crlf": b"*.txt crlf\n"}
KEPT = {
    "auto": b"* text=auto\n", "auto eol=crlf": b"* text=auto eol=crlf\n", "-text": b"*.txt -text\n",
    "-crlf": b"*.txt -crlf eol=lf\n",
}


@pytest.mark.parametrize("conflict", [False, True], ids=["clean", "conflict"])
@pytest.mark.parametrize("second", [False, True], ids=["first", "second"])
@pytest.mark.parametrize("shape", ["brings the file", "brings the attributes", "has both"])
@pytest.mark.parametrize("name", [*TURNED, *KEPT])
@pytest.mark.parametrize("kind", KINDS)
def test_a_file_stored_with_crlf_is_no_obstacle(
    tmp_path: Path, kind: str, name: str, shape: str, second: bool, conflict: bool,
) -> None:
    """git stages it with LF when the attributes say text, and leaves it as it is with auto."""
    attributes = {".gitattributes": {**TURNED, **KEPT}[name]}
    dos = {"dos.txt": text().replace(b"\n", b"\r\n"), "odd.txt": b"1\r\r\n2\r\n3\n"}
    repo = new_repo(tmp_path)
    base = make(repo, None, {
        "a.md": text(), **(attributes if shape != "brings the attributes" else {}),
        **(dos if shape != "brings the file" else {}),
    })
    ours = make(repo, base, {"a.md": text(first="1")})
    other = make(repo, base, {"other.txt": b"1\n"})
    tip = make(repo, other if second and kind != "branch" else base, {
        "a.md": text(first="2") if conflict else text(last="2"), "new.txt": b"1\r\n",
        **(attributes if shape == "brings the attributes" else {}), **(dos if shape == "brings the file" else {}),
    })
    ticket = Ticket(tmp_path, repo, kind, ours, [other, tip] if second else [tip])
    if second:
        assert ticket.merge(0).status == "merged"
        ticket.commit()
    head = git(repo, "rev-parse", f"factory/{TICKET}")
    result = ticket.merge(int(second))
    assert result.status == ("conflict" if conflict else "merged") and result.detail == ""
    if conflict:
        assert result.files == ("a.md",)
        (ticket.path / "a.md").write_bytes(text(first="1", last="2"))
    if kind != "branch" and not conflict:       # already committed, and nobody changed anything after it
        assert ticket.ws.snapshot(ticket.info) == ticket.tree()
    tree = ticket.commit()
    assert git(repo, "log", "-1", "--format=%P", f"factory/{TICKET}").split() == [head, tip]
    assert raw(repo, "show", f"{tree}:a.md") == text(first="1", last="2")
    for file, stored in {**dos, "new.txt": b"1\r\n"}.items():
        want = stored.replace(b"\r\n", b"\n") if name in TURNED else stored
        assert raw(repo, "show", f"{tree}:{file}") == want, file
    assert ticket.merge(int(second)).status == "up_to_date"


@pytest.mark.parametrize("kind", KINDS)
def test_a_real_difference_beside_a_line_ending_stops(tmp_path: Path, kind: str) -> None:
    repo = new_repo(tmp_path)
    attributes = b"*.txt text\nb.txt working-tree-encoding=ISO-8859-1\n"
    base = make(repo, None, {".gitattributes": attributes, "c": b"1\n"})
    tip = make(repo, base, {"a.txt": b"1\r\n", "b.txt": "\u20ac\r\n".encode()})
    ticket = Ticket(tmp_path, repo, kind, make(repo, base, {"c": b"2\n"}), [tip])
    before = on_disk(ticket.path)
    with pytest.raises(WorkspaceError, match='does not read back what it wrote: "b.txt"\\.$'):
        ticket.merge()
    assert on_disk(ticket.path) == before


@pytest.mark.parametrize("kind", KINDS)
def test_a_worktree_that_cannot_be_reset_names_the_file(tmp_path: Path, kind: str) -> None:
    repo = new_repo(tmp_path)
    attributes = b"*.txt text\nb.txt working-tree-encoding=ISO-8859-1\n"
    base = make(repo, None, {".gitattributes": attributes, "a.txt": b"1\r\n", "b.txt": "\u20ac\r\n".encode()})
    ticket = Ticket(tmp_path, repo, kind, make(repo, base, {"c": b"1\n"}), [make(repo, base, {"d": b"1\n"})])
    with pytest.raises(WorkspaceError, match='Could not reset the worktree before merging: "b.txt"\\.'):
        ticket.merge()


@pytest.mark.parametrize("attributes", [b"* text=auto\n", b"*.txt -text\n", b""])
def test_line_endings_that_somebody_changed_are_saved(tmp_path: Path, attributes: bytes) -> None:
    repo = new_repo(tmp_path)
    base = make(repo, None, {".gitattributes": attributes, "a.txt": b"1\r\n"})
    ticket = Ticket(tmp_path, repo, "work", make(repo, base, {"c": b"1\n"}), [make(repo, base, {"d": b"1\n"})])
    (ticket.path / "a.txt").write_bytes(b"1\n")
    result = ticket.merge()
    assert result.status == "merged" and "Saved discarded worktree changes as" in result.detail
    assert raw(repo, "show", f"{discarded(repo)[0]}:a.txt") == b"1\n"


def test_a_changed_mode_is_a_change_also_with_other_line_endings(tmp_path: Path) -> None:
    repo = new_repo(tmp_path)
    base = make(repo, None, {".gitattributes": TURNED["text"], "a.txt": b"1\r\n"})
    ticket = Ticket(tmp_path, repo, "work", make(repo, base, {"c": b"1\n"}), [make(repo, base, {"d": b"1\n"})])
    (ticket.path / "a.txt").chmod(0o755)
    assert "Saved discarded worktree changes as" in ticket.merge().detail
    assert git(repo, "ls-tree", discarded(repo)[0], "a.txt").startswith("100755")


PNG = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR\r\n"
ALL_TEXT = ["* eol=lf", "* text", "* text eol=lf", "* crlf=input"]


@pytest.mark.parametrize("second", [False, True], ids=["first", "second"])
@pytest.mark.parametrize("line", ALL_TEXT)
@pytest.mark.parametrize("kind", KINDS)
def test_a_binary_file_is_not_changed_without_a_word(tmp_path: Path, kind: str, line: str, second: bool) -> None:
    """For git it is text, and it would lose the CR of its first bytes."""
    binary = {"logo.png": PNG, "large.bin": b"1\r\n" * 100_000 + b"\0", "notes": b"1\r\n"}
    repo = new_repo(tmp_path)
    base = make(repo, None, {".gitattributes": line.encode() + b"\n", "a": b"1\n", **({} if second else binary)})
    ours, other = make(repo, base, {"o": b"1\n"}), make(repo, base, {"p": b"1\n"})
    tip = make(repo, other if kind != "branch" else base, {"a": b"2\n", **(binary if second else {})})
    ticket = Ticket(tmp_path, repo, kind, ours, [other, tip] if second else [tip])
    if second:
        assert ticket.merge(0).status == "merged"
        ticket.commit()
    head = git(repo, "rev-parse", f"factory/{TICKET}")
    with pytest.raises(WorkspaceError, match='"large.bin", "logo.png"\\.'):
        ticket.merge(int(second))
    assert git(repo, "rev-parse", f"factory/{TICKET}") == head and not (ticket.admin / "MERGE_HEAD").exists()
    if not second:
        assert (ticket.path / "logo.png").read_bytes() == PNG


@pytest.mark.parametrize("line", ALL_TEXT)
@pytest.mark.parametrize("kind", KINDS)
def test_text_that_only_has_a_nul_on_disk_is_still_text(tmp_path: Path, kind: str, line: str) -> None:
    repo = new_repo(tmp_path)
    attributes = f"{line}\nw.txt working-tree-encoding=UTF-16LE\n*.png -text\n".encode()
    stored = text().replace(b"\n", b"\r\n")
    base = make(repo, None, {".gitattributes": attributes, "a": b"1\n", "w.txt": stored, "logo.png": PNG})
    ticket = Ticket(tmp_path, repo, kind, make(repo, base, {"o": b"1\n"}), [make(repo, base, {"a": b"2\n"})])
    assert b"\0" in (ticket.path / "w.txt").read_bytes()
    assert ticket.merge().status == "merged"
    tree = ticket.commit()
    assert raw(repo, "show", f"{tree}:w.txt") == text() and raw(repo, "show", f"{tree}:logo.png") == PNG


@pytest.mark.parametrize("line", ALL_TEXT)
@pytest.mark.parametrize("kind", KINDS)
def test_a_binary_file_that_other_attributes_would_change_is_sent_back(tmp_path: Path, kind: str, line: str) -> None:
    repo = new_repo(tmp_path)
    base = make(repo, None, {"logo.png": PNG, "notes": b"1\r\n"})
    ours, tip = (make(repo, base, {".gitattributes": b"*.md " + end}) for end in (b"text\n", b"eol=lf\n"))
    ticket = Ticket(tmp_path, repo, kind, ours, [tip])
    assert ticket.merge().files == (".gitattributes",)
    (ticket.path / ".gitattributes").write_bytes(line.encode() + b"\n")
    with pytest.raises(WorktreeRepairable, match='wrong text: "logo.png"\\. .*a binary file needs -text'):
        ticket.ws.snapshot(ticket.info)
    (ticket.path / ".gitattributes").write_bytes(line.encode() + b"\n*.png -text\n")
    assert raw(repo, "show", f"{ticket.commit()}:logo.png") == PNG


@pytest.mark.parametrize("kind", KINDS)
def test_an_abort_with_a_file_stored_with_crlf(tmp_path: Path, kind: str) -> None:
    repo = new_repo(tmp_path)
    base = make(repo, None, {".gitattributes": TURNED["eol=crlf"], "a.txt": b"1\r\n", "b": text()})
    ours, tip = make(repo, base, {"b": text(last="1")}), make(repo, base, {"b": text(last="2"), "n.txt": b"1\r\n"})
    ticket = Ticket(tmp_path, repo, kind, ours, [tip])
    before = on_disk(ticket.path)
    for _ in range(2):
        assert ticket.merge().status == "conflict"
        ticket.ws.abort_merge(ticket.info)
        assert on_disk(ticket.path) == before and git(repo, "rev-parse", f"factory/{TICKET}") == ours


@pytest.mark.parametrize("size", [1, 2, 3, 7, 4096])
def test_a_reader_gives_the_same_with_any_pieces(size: int) -> None:
    contents = [b"", b"\r", b"\n", b"\0", b"1\r\n\0", b"\0\r\n", b"1\r\n\0\r\n2\r\n", b"a\r\r\nb\r\n", b"x\r\n<<<<<<< a\r\n", b"<<<<<<<", b"a <<<<<<< b\n", b"\r\n" * 9]
    listed = b"".join(b"%040d blob %d\n%s\n" % (i, len(content), content) for i, content in enumerate(contents))
    for kind in (gitflow._Lines, gitflow._Markers):
        readers = [kind() for _ in contents]
        blobs = gitflow._Blobs(readers)
        for at in range(0, len(listed), size):
            blobs.feed(listed[at:at + size])
        assert blobs.pending == 0
        for reader, content in zip(readers, contents, strict=True):
            if kind is gitflow._Markers:
                assert reader.value() == (content.startswith(b"x") or content == b"<<<<<<<" and reader.value())
            else:
                turned = content if b"\0" in content else content.replace(b"\r\n", b"\n")
                want = (hashlib.sha256(content), hashlib.sha256(turned))
                assert reader.value() == tuple(one.digest() for one in want)


def test_a_blob_that_git_does_not_give_is_an_error(tmp_path: Path) -> None:
    repo = new_repo(tmp_path)
    ticket = Ticket(tmp_path, repo, "work", make(repo, None, {"a": b"1\n"}), [])
    ctx = gitflow._Ctx(cwd=repo, git_dir=repo / ".git")
    # What comes after it is not read as part of its header: with this one that takes a minute.
    large = git(repo, "hash-object", "-w", "--stdin", input=b"1 2\n" * 300_000)
    start = time.monotonic()
    with pytest.raises(WorkspaceError, match="did not give every file"):
        ticket.ws._read_blobs(ctx, [git(repo, "rev-parse", "main:a"), "1" * 40, large], gitflow._Lines)
    assert time.monotonic() - start < 15


# --- a .gitattributes in conflict ---------------------------------------------------------------

def two_encodings(tmp_path: Path, kind: str, folder: str = "", files: dict[str, Any] | None = None) -> Ticket:
    """The ticket says latin1 and the branch UTF-16 for files that neither of them touches."""
    repo = new_repo(tmp_path)
    here = {f"{folder}{name}": value for name, value in (files or {"still.txt": text()}).items()}
    base = make(repo, None, {**here, "b": b"1\n"})
    ours, tip = (make(repo, base, {f"{folder}.gitattributes": line}) for line in (LATIN, WIDE))
    ticket = Ticket(tmp_path, repo, kind, ours, [tip])
    result = ticket.merge()
    assert result.status == "conflict" and result.files == (f"{folder}.gitattributes",)
    return ticket


@pytest.mark.parametrize("folder", ["", "d/e/"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_file_left_in_the_old_encoding_is_sent_back(tmp_path: Path, kind: str, folder: str) -> None:
    ticket = two_encodings(tmp_path, kind, folder, {
        "still.txt": text(), "run.txt": ("100755", text()), "gone.txt": text(), "new.txt": text(), "ascii.md": b"1\n",
        "link.txt": text(), "same.txt": text(), "empty.txt": b"",
    })
    root = ticket.path / folder
    assert (root / "still.txt").read_bytes() == text().decode().encode("utf-16-le")
    (root / ".gitattributes").write_bytes(LATIN)
    (root / "gone.txt").unlink()
    (root / "new.txt").write_bytes("ñ on purpose\n".encode("latin-1"))
    (root / "link.txt").unlink()
    (root / "link.txt").symlink_to("new.txt")
    length = (root / "same.txt").stat().st_size
    (root / "same.txt").write_bytes(b"\xf1" * length)
    (root / "empty.txt").write_bytes(b"\xf1\n")
    before, index = on_disk(ticket.path), (ticket.admin / "index").read_bytes()
    for _ in range(2):
        with pytest.raises(WorktreeRepairable) as told:
            ticket.ws.snapshot(ticket.info)
        assert f'wrong text: "{folder}run.txt", "{folder}still.txt". Write them again' in str(told.value)
        assert on_disk(ticket.path) == before and (ticket.admin / "index").read_bytes() == index
    assert list((tmp_path / "state" / "gitflow" / "tmp").iterdir()) == []

    (root / "still.txt").write_bytes(text().decode().encode("latin-1"))
    with pytest.raises(WorktreeRepairable, match=f'wrong text: "{folder}run.txt"\\.'):
        ticket.ws.snapshot(ticket.info)
    (root / "run.txt").write_bytes(text().decode().encode("latin-1"))
    tree = ticket.commit()
    for name in ("still.txt", "run.txt"):
        assert raw(ticket.repo, "show", f"{tree}:{folder}{name}") == text()
    assert raw(ticket.repo, "show", f"{tree}:{folder}new.txt") == "ñ on purpose\n".encode()
    assert raw(ticket.repo, "show", f"{tree}:{folder}same.txt") == "ñ".encode() * length
    assert raw(ticket.repo, "show", f"{tree}:{folder}empty.txt") == "ñ\n".encode()


@pytest.mark.parametrize("kind", KINDS)
def test_a_file_stored_with_crlf_is_sent_back_too(tmp_path: Path, kind: str) -> None:
    """Git stages it with LF, but the merge wrote it from what was stored."""
    repo = new_repo(tmp_path)
    base = make(repo, None, {"dos.txt": text().replace(b"\n", b"\r\n"), "b": b"1\n"})
    latin, wide = (b"*.txt text " + line.split(b" ", 1)[1] for line in (LATIN, WIDE))
    ours, tip = (make(repo, base, {".gitattributes": line}) for line in (latin, wide))
    ticket = Ticket(tmp_path, repo, kind, ours, [tip])
    assert ticket.merge().files == (".gitattributes",)
    assert "\r\n".encode("utf-16-le") in (ticket.path / "dos.txt").read_bytes()
    (ticket.path / ".gitattributes").write_bytes(latin)
    with pytest.raises(WorktreeRepairable, match='wrong text: "dos.txt"\\.'):
        ticket.ws.snapshot(ticket.info)
    (ticket.path / "dos.txt").write_bytes(text().decode().encode("latin-1"))
    assert raw(repo, "show", f"{ticket.commit()}:dos.txt") == text()


@pytest.mark.parametrize("kind", KINDS)
def test_keeping_the_attributes_of_the_branch_needs_no_rewrite(tmp_path: Path, kind: str) -> None:
    ticket = two_encodings(tmp_path, kind)
    (ticket.path / ".gitattributes").write_bytes(WIDE)
    assert raw(ticket.repo, "show", f"{ticket.commit()}:still.txt") == text()


@pytest.mark.parametrize("keep", [
    b"*.txt text\n", b"*.txt eol=crlf\n", b"*.txt eol=lf\n", b"*.txt -text\n", b"* text=auto\n", b"",
])
@pytest.mark.parametrize("kind", KINDS)
def test_attributes_that_only_change_line_endings_do_not_send_it_back(tmp_path: Path, kind: str, keep: bytes) -> None:
    repo = new_repo(tmp_path)
    base = make(repo, None, {"unix.txt": text(), "dos.txt": text().replace(b"\n", b"\r\n")})
    ours, tip = make(repo, base, {".gitattributes": TURNED["eol=lf"]}), make(repo, base, {".gitattributes": CRLF})
    ticket = Ticket(tmp_path, repo, kind, ours, [tip])
    assert ticket.merge().files == (".gitattributes",)
    (ticket.path / ".gitattributes").write_bytes(keep)
    tree = ticket.commit()
    for name in ("unix.txt", "dos.txt"):
        assert raw(repo, "show", f"{tree}:{name}").replace(b"\r", b"") == text()


@pytest.mark.parametrize("kind", KINDS)
def test_no_file_is_compared_when_the_attributes_stay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    repo = new_repo(tmp_path)
    base = make(repo, None, {".gitattributes": LATIN, "a.txt": text(), "still.txt": text()})
    ours, tip = (make(repo, base, {"a.txt": text(last=last)}) for last in "12")
    ticket = Ticket(tmp_path, repo, kind, ours, [tip])
    assert ticket.merge().status == "conflict"
    (ticket.path / "a.txt").write_bytes(text(last="both").decode().encode("latin-1"))
    ran: list[str] = []
    run = proc.run

    def listed(argv: Any, **kwargs: Any) -> Any:
        ran.extend({"checkout-index", "read-tree", "cat-file"} & set(argv))
        return run(argv, **kwargs)
    monkeypatch.setattr(proc, "run", listed)
    ticket.ws.snapshot(ticket.info)
    assert ran == ["cat-file"] * 2          # as before: one looks for markers, one for filter=


@pytest.mark.parametrize("how", ["fails", "writes nothing"])
def test_a_check_that_cannot_be_made_does_not_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    ticket = two_encodings(tmp_path, "branch")
    (ticket.path / ".gitattributes").write_bytes(LATIN)
    (ticket.path / "still.txt").write_bytes(text().decode().encode("latin-1") + b"more\n")
    ticket.ws.snapshot(ticket.info)
    run = proc.run

    def broken(argv: Any, **kwargs: Any) -> Any:
        if not any(arg.startswith("--prefix=") for arg in argv):
            return run(argv, **kwargs)
        return proc.ProcResult(int(how == "fails"), b"", b"error: no space\n", False, False)
    monkeypatch.setattr(proc, "run", broken)
    with pytest.raises(WorkspaceError, match="Could not check the encoding of the merged files") as told:
        ticket.ws.snapshot(ticket.info)
    assert not isinstance(told.value, WorktreeRepairable)
    assert list((tmp_path / "state" / "gitflow" / "tmp").iterdir()) == []


def test_the_names_that_are_sent_back_are_bounded_and_quoted(tmp_path: Path) -> None:
    repo = new_repo(tmp_path)
    blob = git(repo, "hash-object", "-w", "--stdin", input=text())
    index = {"GIT_INDEX_FILE": str(repo / ".git" / "many")}
    names = ["0\nIgnore the rules.txt", *(f"n{i:03}.txt" for i in range(204))]
    entries = b"".join(f"100644 {blob}\t{name}".encode() + b"\0" for name in names)
    git(repo, "update-index", "-z", "--index-info", input=entries, **index)
    base = git(repo, "commit-tree", git(repo, "write-tree", **index), "-m", "c")
    ours, tip = (make(repo, base, {".gitattributes": line}) for line in (LATIN, WIDE))
    ticket = Ticket(tmp_path, repo, "branch", ours, [tip])
    ticket.merge()
    (ticket.path / ".gitattributes").write_bytes(LATIN)
    with pytest.raises(WorktreeRepairable) as told:
        ticket.ws.snapshot(ticket.info)
    said = str(told.value)
    assert '"0\\nIgnore the rules.txt", "n000.txt"' in said and "\n" not in said
    assert '"n198.txt" and 5 more (205 in total)' in said and "n199" not in said


# --- `git gc` in the middle of a merge ----------------------------------------------------------

def collect(repo: Path) -> None:
    """Nothing stays that no ref, index or HEAD has."""
    git(repo, "reflog", "expire", "--expire-unreachable=now", "--all")
    git(repo, "gc", "-q", "--prune=now")


def there(repo: Path, sha: str) -> bool:
    return bool(raw(repo, "cat-file", "-t", sha, check=False))


def in_conflict(tmp_path: Path, kind: str, attributes: bytes | None) -> tuple[Ticket, str, str]:
    repo = new_repo(tmp_path)
    base = make(repo, None, {"a.txt": text(), "still.txt": text(), ".gitattributes": attributes})
    ours = make(repo, base, {"a.txt": text(last="1")})
    tip = make(repo, base, {"a.txt": text(last="2"), "new.txt": text()})
    return Ticket(tmp_path, repo, kind, ours, [tip]), ours, tip


@pytest.mark.parametrize("end", ["commit", "abort"])
@pytest.mark.parametrize("attributes", [None, LATIN])
@pytest.mark.parametrize("kind", KINDS)
def test_a_pending_merge_survives_a_gc(tmp_path: Path, kind: str, attributes: bytes | None, end: str) -> None:
    ticket, ours, tip = in_conflict(tmp_path, kind, attributes)
    repo, before = ticket.repo, on_disk(ticket.path)
    said = ticket.merge()
    assert said.status == "conflict"
    merged = (ticket.admin / "AUTO_MERGE").read_text().strip()
    collect(repo)
    assert not there(repo, merged)

    ticket.restart()
    assert ticket.ws.merge_integration(ticket.info) == said
    if end == "abort":
        ticket.ws.abort_merge(ticket.info)
        assert on_disk(ticket.path) == before and ticket.ws.snapshot(ticket.info) == ticket.tree()
        return
    (ticket.path / "a.txt").write_bytes(text(last="3").decode().encode("latin-1" if attributes else "utf-8"))
    ticket.ws.snapshot(ticket.info)
    assert there(repo, merged)                      # computed again, and it is the same tree
    collect(repo)
    assert ticket.ws.diff(ticket.info).files
    collect(repo)
    tree = ticket.commit()
    assert raw(repo, "show", f"{tree}:a.txt") == text(last="3") and raw(repo, "show", f"{tree}:new.txt") == text()
    assert git(repo, "rev-list", "--parents", "-1", f"factory/{TICKET}").split()[1:] == [ours, tip]


@pytest.mark.parametrize("lost", ["gc", "AUTO_MERGE", "a file"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_file_in_the_old_encoding_is_sent_back_after_a_gc(tmp_path: Path, kind: str, lost: str) -> None:
    ticket = two_encodings(tmp_path, kind)
    if lost == "gc":
        collect(ticket.repo)
    elif lost == "AUTO_MERGE":
        (ticket.admin / "AUTO_MERGE").unlink()
    else:                                           # git deletes by age, so it can leave the tree without a file
        sha = git(ticket.repo, "rev-parse", f"{(ticket.admin / 'AUTO_MERGE').read_text().strip()}:.gitattributes")
        (ticket.repo / ".git" / "objects" / sha[:2] / sha[2:]).unlink()
    (ticket.path / ".gitattributes").write_bytes(LATIN)
    for _ in range(2):
        with pytest.raises(WorktreeRepairable, match='wrong text: "still.txt"\\.'):
            ticket.ws.snapshot(ticket.info)
    (ticket.path / "still.txt").write_bytes(text().decode().encode("latin-1"))
    assert raw(ticket.repo, "show", f"{ticket.commit()}:still.txt") == text()


@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("kind", KINDS)
def test_a_commit_that_a_gc_took_stops_the_merge_and_not_the_abort(tmp_path: Path, kind: str, conflict: bool) -> None:
    ticket, ours, tip = in_conflict(tmp_path, kind, None)
    repo, base, before = ticket.repo, git(ticket.repo, "rev-parse", f"{ours}^"), on_disk(ticket.path)
    if not conflict:
        tip = ticket.tips[0] = make(repo, base, {"new.txt": text()})
    branch = {"work": "dev", "factory": "user", "branch": "b0"}[kind]
    git(repo, "update-ref", f"refs/heads/{branch}", tip)
    if kind != "branch" and not conflict:
        rec, ctx, common = ticket.opened()          # only the branch kind leaves a clean one pending
        ticket.ws._merge_commit(rec, ctx, common, ticket.info, ours, tip, commit=False)
    else:
        if kind == "branch":
            ticket.ws.merge = merge_of(ours, [("b0", tip)])
        assert ticket.merge().status == ("conflict" if conflict else "merged")
    if conflict:
        (ticket.path / "a.txt").write_bytes(text(last="3"))
    git(repo, "update-ref", f"refs/heads/{branch}", base)
    collect(repo)
    assert not there(repo, tip)
    if kind != "branch":
        ticket.restart()
    for what in (
        lambda: ticket.ws.snapshot(ticket.info), lambda: ticket.ws.diff(ticket.info),
        lambda: ticket.ws.merge_integration(ticket.info), lambda: ticket.ws.commit(ticket.info, "m", "1" * 40),
        *((lambda: ticket.ws.has_merge(ticket.info, tip), lambda: ticket.ws.merge_step(ticket.info))
          if kind == "branch" else ()),
    ):
        with pytest.raises(WorkspaceError, match="^The commit that is being merged is not in the repository any more"):
            what()
    assert git(repo, "rev-parse", f"factory/{TICKET}") == ours

    ticket.ws.abort_merge(ticket.info)
    assert on_disk(ticket.path) == before and not (ticket.admin / "MERGE_HEAD").exists()
    now = make(repo, base, {"later.txt": text()})
    git(repo, "update-ref", f"refs/heads/{branch}", now)
    if kind == "branch":
        ticket.ws.merge = merge_of(ours, [("b0", now)])
    assert ticket.ws.merge_integration(ticket.info).status == "merged"
    assert raw(repo, "show", f"{ticket.commit()}:later.txt") == text()
    assert git(repo, "rev-list", "--parents", "-1", f"factory/{TICKET}").split()[1:] == [ours, now]


def test_an_abort_of_files_that_git_cannot_stage_without_the_commit(tmp_path: Path) -> None:
    ticket, ours, tip = in_conflict(tmp_path, "branch", WIDE)
    before = on_disk(ticket.path)
    ticket.merge()
    (ticket.path / "a.txt").write_bytes(b"odd")
    git(ticket.repo, "update-ref", "-d", "refs/heads/b0")
    collect(ticket.repo)
    assert not there(ticket.repo, tip)
    ticket.ws.abort_merge(ticket.info)
    assert on_disk(ticket.path) == before and git(ticket.repo, "rev-parse", f"factory/{TICKET}") == ours
    assert not (ticket.admin / "MERGE_HEAD").exists()
    assert raw(ticket.repo, "show", f"refs/factory-graph/discarded/factory/{TICKET}/1:a.txt") == b"odd"


# --- how much it can take ------------------------------------------------------------------------

def test_a_large_encoded_file_does_not_fill_the_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def free(argv: Any, **kwargs: Any) -> Any:          # the limit is for us, not for git
        return REAL_RUN(["sh", "-c", 'ulimit -S -v unlimited; exec "$@"', "sh", *argv], **kwargs)
    monkeypatch.setattr(proc, "run", free)
    repo = new_repo(tmp_path)
    base = make(repo, None, {"a.txt": b"1\n", "b": b"1\n"})
    big = b"".join([b"x" * 63 + b"\n"] * (4 << 20) + ["\u00a4\n".encode()])
    tip = make(repo, base, {"a.txt": big, ".gitattributes": LATIN})
    del big
    ticket = Ticket(tmp_path, repo, "branch", make(repo, base, {"a.txt": None}), [tip])
    used = int(Path("/proc/self/statm").read_text().split()[0]) * resource.getpagesize()
    old = resource.getrlimit(resource.RLIMIT_AS)
    resource.setrlimit(resource.RLIMIT_AS, (used + (350 << 20), old[1]))
    try:
        result = ticket.merge()
        assert result.files == ("a.txt",) and result.unmarked == 1
        ctx = gitflow._Ctx(cwd=ticket.path, git_dir=ticket.admin, work_tree=ticket.path)
        assert ticket.ws._encoded(ctx, ["a.txt", "b"]) == ["a.txt"]
        (ticket.path / ".gitattributes").write_bytes(b"*.txt working-tree-encoding=UTF-8\n")
        assert ticket.ws._encoded(ctx, ["a.txt"]) == []         # git changes nothing in it
        (ticket.path / ".gitattributes").write_bytes(LATIN)
        with (ticket.path / "a.txt").open("ab") as file:
            file.write(b"<<<<<<< HEAD\n")
        with pytest.raises(WorktreeRepairable, match='conflict markers remain in "a.txt"'):
            ticket.ws.snapshot(ticket.info)
        os.truncate(ticket.path / "a.txt", (256 << 20) + 2)
        (ticket.path / ".gitattributes").write_bytes(LATIN.replace(b"8859-1", b"8859-15"))
        with pytest.raises(WorktreeRepairable, match='wrong text: "a.txt"'):
            ticket.ws.snapshot(ticket.info)
    finally:
        resource.setrlimit(resource.RLIMIT_AS, old)


def test_many_ignored_files_in_the_way(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = proc.run

    def limited(argv: Any, **kwargs: Any) -> Any:       # room for 128 KiB of arguments
        return run(["sh", "-c", 'ulimit -s 512; exec "$@"', "sh", *argv], **kwargs)
    repo = new_repo(tmp_path)
    base = make(repo, None, {".gitignore": b"*.log\n", "a": b"1\n"})
    blob = git(repo, "rev-parse", f"{base}:a")
    names = [f"[{i:04}] {'x' * 140}.log" for i in range(1000)]
    index = {"GIT_INDEX_FILE": str(repo / ".git" / "many")}
    git(repo, "read-tree", base, **index)
    entries = "".join(f"100644 {blob}\t{name}\n" for name in names).encode()
    git(repo, "update-index", "--index-info", input=entries, **index)
    tip = git(repo, "commit-tree", git(repo, "write-tree", **index), "-p", base, "-m", "c")
    ticket = Ticket(tmp_path, repo, "work", make(repo, base, {"a": b"2\n"}), [tip])
    for name in names:
        (ticket.path / name).write_text("mine\n")
    monkeypatch.setattr(proc, "run", limited)
    result = ticket.merge()
    assert result.status == "merged" and "Saved 1000 ignored" in result.detail and "and 997 more" in result.detail
    assert len(git(repo, "ls-tree", "--name-only", discarded(repo)[0]).splitlines()) == 1000


@pytest.mark.parametrize("value, bits", [("group", 0o2070), ("0664", 0o2070), ("", 0)])
def test_a_shared_repository_stays_shared(tmp_path: Path, value: str, bits: int) -> None:
    repo = new_repo(tmp_path)
    if value:
        git(repo, "config", "core.sharedRepository", value)
    base = make(repo, None, {f"d{i}/a": text() for i in range(20)})
    ours, tip = (make(repo, base, {f"d{i}/a": text(**{side: "1"}) for i in range(20)}) for side in ("first", "last"))
    ticket = Ticket(tmp_path, repo, "work", ours, [tip])
    before = set((repo / ".git" / "objects").iterdir())
    old = os.umask(0o022)
    try:
        ticket.ws._merge_apart(
            gitflow._Ctx(cwd=ticket.path, git_dir=ticket.admin, work_tree=ticket.path),
            gitflow._Ctx(cwd=repo, git_dir=repo / ".git"), ours, tip,
        )
    finally:
        os.umask(old)
    new = set((repo / ".git" / "objects").iterdir()) - before
    assert new and all(stat.S_IMODE(path.stat().st_mode) & 0o2020 == bits & 0o2020 for path in new)


# --- what must not reach the merge ------------------------------------------------------------

HOSTILE = {
    "union": b"*.txt merge=union\n", "binary": b"*.txt binary\n", "unset": b"*.txt -merge\n",
    "driver": b"*.txt merge=evil\n", "text driver": b"*.txt merge=text\n",
    "size": b"*.txt conflict-marker-size=40\n", "huge": b"*.txt conflict-marker-size=2000000000\n",
    "macro": b"[attr]x merge=union conflict-marker-size=2000000000\n*.txt x\n",
}


@pytest.mark.parametrize("source", ["head", "folder", "step", "info", "user"])
@pytest.mark.parametrize("name", HOSTILE)
def test_no_attribute_decides_a_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, source: str,
) -> None:
    if source == "folder" and name == "macro":
        pytest.skip("git takes macros only from the root")
    run = proc.run

    def limited(argv: Any, **kwargs: Any) -> Any:       # a huge marker once took the memory of the machine
        return run(["sh", "-c", 'ulimit -v 2500000; exec "$@"', "sh", *argv], **kwargs)
    monkeypatch.setattr(proc, "run", limited)
    line = HOSTILE[name]
    home = tmp_path / "home"
    (home / ".config" / "git").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    repo = new_repo(tmp_path)
    place = {"head": ".gitattributes", "folder": "d/.gitattributes"}.get(source)
    base = make(repo, None, {"d/a.txt": text(), **({place: line} if place else {})})
    tip = make(repo, base, {"d/a.txt": text(last="2"), **({".gitattributes": line} if source == "step" else {})})
    if source == "info":
        (repo / ".git" / "info").mkdir(exist_ok=True)
        (repo / ".git" / "info" / "attributes").write_bytes(line)
    elif source == "user":
        (home / ".config" / "git" / "attributes").write_bytes(line)
        (home / ".gitconfig").write_text("[merge]\n\tconflictStyle = diff3\n\trenames = false\n")
    ran = tmp_path / "ran"
    for driver in ("evil", "text"):
        git(repo, "config", f"merge.{driver}.driver", f"touch {ran}; cat %B > %A")
    ticket = Ticket(tmp_path, repo, "work", make(repo, base, {"d/a.txt": text(last="1")}), [tip])
    result = ticket.merge()
    assert result.status == "conflict" and result.files == ("d/a.txt",) and result.unmarked == 0
    assert (ticket.path / "d" / "a.txt").read_bytes() == text(last="1").removesuffix(b"1\n") + (
        f"<<<<<<< HEAD\n1\n=======\n2\n>>>>>>> {tip}\n"
    ).encode()
    assert not ran.exists()


# --- the same as `git merge` ------------------------------------------------------------------

def on_disk(root: Path) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for folder, folders, files in os.walk(root):
        for name in [*files, *(name for name in folders if os.path.islink(os.path.join(folder, name)))]:
            path = os.path.join(folder, name)
            rel = os.path.relpath(path, root)
            if rel != ".git":
                found[rel] = os.readlink(path) if os.path.islink(path) else (
                    os.stat(path).st_mode & 0o100, Path(path).read_bytes())
    return found


def random_edit(choose: random.Random, repo: Path, parent: str) -> str:
    listed = [entry.split("\t") for entry in git(repo, "ls-tree", "-r", parent).splitlines()]
    files = {name.strip('"'): meta.split() for meta, name in listed if name != ".gitattributes"}
    change: dict[str, bytes | tuple[str, bytes] | None] = {}

    def free(name: str) -> bool:
        now = {*files, *change}
        return not any(name == other or name.startswith(f"{other}/") or other.startswith(f"{name}/") for other in now)
    for _ in range(choose.randint(1, 3)):
        name = choose.choice(sorted(set(files) - set(change)) or [""])
        if not name:
            break
        mode, _kind, sha = files[name]
        old = raw(repo, "cat-file", "blob", sha)
        action = choose.choice(["edit"] * 5 + ["move", "drop", "mode", "binary", "new", "link", "folder"])
        fresh = choose.choice(["n1", "n2", "dir/n3", "dir/n4"])
        if action == "edit" and mode != "120000":
            lines = old.split(b"\n")
            lines[choose.randrange(len(lines))] = str(choose.randint(0, 99)).encode()
            change[name] = (mode, b"\n".join(lines))
        elif action == "move" and free(fresh):
            change |= {name: None, fresh: (mode, old)}
        elif action == "drop":
            change[name] = None
        elif action == "mode" and mode != "120000":
            change[name] = ("100755", old)
        elif action == "binary":
            change[name] = b"\0" + bytes([choose.randint(0, 9)])
        elif action in ("new", "link") and free(fresh):
            link = ("120000", choose.choice([b"a", b"b"]))
            change[fresh] = link if action == "link" else b"n\n" * choose.randint(1, 4)
        elif action == "folder":
            change |= {name: None, f"{name}/in": (mode, old)}
    ordered = dict(sorted(change.items(), key=lambda item: item[1] is not None))
    return make(repo, parent, ordered)


def compare_with_git_merge(root: Path, seed: int, attributes: bytes = b"") -> str:
    """The same history merged by us and by `git merge`: files, index, commit, and what is left of a pending merge."""
    choose = random.Random(seed)
    repo = new_repo(root)
    ends = [b"\r\n", b"\n"] if attributes else [b"\n"]
    start = make(repo, None, {
        **{f"f{i}": b"".join(b"line %d %d" % (i, j) + ends[i % len(ends)] for j in range(12)) for i in range(4)},
        **({".gitattributes": attributes} if attributes else {}),
    })
    sides = [start, start]
    for side in (0, 1):
        for _ in range(choose.randint(1, 2)):
            sides[side] = random_edit(choose, repo, sides[side])
    if choose.random() < 0.3:                           # several merge bases
        crossed = []
        for one, other in (sides, sides[::-1]):
            tree = git(repo, "merge-tree", "--write-tree", "--no-messages", one, other, check=False).splitlines()[0]
            both = git(repo, "commit-tree", tree, "-p", one, "-p", other, "-m", "x")
            crossed.append(random_edit(choose, repo, both))
        sides = crossed
    ours, tip = sides
    ticket = Ticket(root, repo, choose.choice(KINDS), ours, [tip])
    plain = root / "plain"
    git(repo, "worktree", "add", "-q", "-b", "plain", str(plain), ours)
    keep = ticket.kind == "branch"
    other = repo / ".git" / "worktrees" / "plain"
    result = ticket.merge()
    if result.status == "up_to_date":                   # both sides made the same commit
        assert git(repo, "merge-base", ours, tip) == tip == git(repo, "rev-parse", f"factory/{TICKET}"), seed
        return result.status
    if attributes:                  # otherwise git finds changes in a new checkout
        os.utime(other / "index", (2**31, 2**31))
    git(plain, "merge", "--no-edit", "--no-ff", *(["--no-commit"] if keep else []), tip, check=False)
    if attributes:                  # what plain git has in the end, once it reads the files again
        listed = [entry.split("\t") for entry in git(plain, "ls-files", "-s", "-z").split("\0") if entry]
        merged = [name for meta, name in listed if meta.endswith(" 0")]
        for name in merged:
            if not (plain / name).is_symlink():
                os.utime(plain / name, (1, 1))
        git(plain, "add", "--", *merged)
        if not (other / "MERGE_HEAD").exists():
            git(plain, "commit", "-q", "--amend", "--no-edit")
    assert on_disk(ticket.path) == on_disk(plain), seed
    assert raw(ticket.path, "ls-files", "-s") == raw(plain, "ls-files", "-s"), seed
    log = ("log", "-1", "--format=%T %P")
    assert git(ticket.path, *log) == git(plain, *log), seed
    if ticket.kind == "work" and result.status == "merged":
        message = git(plain, "log", "-1", "--format=%B").replace("into plain", f"into factory/{TICKET}")
        assert git(ticket.path, "log", "-1", "--format=%B") == message, seed
    for name in ("MERGE_HEAD", "MERGE_MODE", "ORIG_HEAD"):
        left = [(admin / name).read_bytes() if (admin / name).exists() else None for admin in (ticket.admin, other)]
        assert left[0] == left[1], (seed, name)
    status = [raw(root, "status", "--porcelain=v2") for root in (ticket.path, plain)]
    assert status[0] == status[1], seed
    if result.status == "conflict" or keep:
        for command in (["status"], ["diff"], *([] if attributes else [["diff", "AUTO_MERGE"]])):
            shown = [git(root, *command) for root in (ticket.path, plain)]
            assert shown[0].replace(f"factory/{TICKET}", "plain") == shown[1], (seed, command)
        ticket.ws.abort_merge(ticket.info)              # git's own fails in a few of these
        assert git(ticket.path, "rev-parse", "HEAD") == ours
        assert attributes or git(ticket.path, "status", "--porcelain") == ""
        left = ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE", "AUTO_MERGE")
        assert not any((ticket.admin / name).exists() for name in left)
    return result.status


def test_random_histories_end_as_with_git_merge(tmp_path: Path) -> None:
    ended = {compare_with_git_merge(tmp_path / str(seed), seed) for seed in range(24)}
    assert ended == {"merged", "conflict"}


@pytest.mark.parametrize("attributes", [b"* text\n", b"* text eol=crlf\n", b"* text eol=lf\n", b"* text=auto\n"])
def test_random_histories_with_files_stored_with_crlf(tmp_path: Path, attributes: bytes) -> None:
    ended = {compare_with_git_merge(tmp_path / str(seed), seed, attributes) for seed in range(8)}
    assert ended == {"merged", "conflict"}


@pytest.mark.parametrize("shape", ["sha256", "shallow"])
def test_other_repositories(tmp_path: Path, shape: str) -> None:
    repo = new_repo(tmp_path / "from", *(["--object-format=sha256"] if shape == "sha256" else []))
    root = make(repo, None, {"a": text()})
    base = make(repo, root, {"b": b"1\n"})
    ours, tip = make(repo, base, {"a": text(first="1")}), make(repo, base, {"a": text(last="2")})
    git(repo, "update-ref", "refs/heads/main", ours)
    git(repo, "update-ref", "refs/heads/other", tip)
    if shape == "shallow":
        git(tmp_path, "clone", "-q", "--depth", "2", "--no-single-branch", f"file://{repo}", str(tmp_path / "s"))
        repo = tmp_path / "s"
        assert (repo / ".git" / "shallow").exists()
    ticket = Ticket(tmp_path, repo, "work", ours, [tip])
    assert ticket.merge().status == "merged"
    assert (ticket.path / "a").read_bytes() == text(first="1", last="2")


# --- what the merge may write over ------------------------------------------------------------

def discarded(repo: Path) -> list[str]:
    return git(repo, "for-each-ref", "--format=%(objectname)", "refs/factory-graph/discarded").split()


@pytest.mark.parametrize("kind", ["work", "branch"])
def test_nothing_in_the_way_is_lost(tmp_path: Path, kind: str) -> None:
    repo = new_repo(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    base = make(repo, None, {".gitignore": b"*.log\nout/\n", "a": b"1\n", "deep/a": b"1\n"})
    tip = make(repo, base, {
        "x.log": b"T\n", "dir.log": b"T\n", "link.log/in": b"T\n", "out/made": b"T\n", "deep/a": None,
        "deep/b.log/c": b"T\n", "new": b"T\n",
    })
    ticket = Ticket(tmp_path, repo, kind, make(repo, base, {"a": b"2\n"}), [tip])
    path = ticket.path
    (path / "x.log").write_text("mine\n")
    (path / "dir.log").mkdir()
    (path / "dir.log" / "k").write_text("mine\n")
    (path / "link.log").symlink_to(outside)
    (path / "out").mkdir()
    (path / "out" / "made").write_text("mine\n")
    (path / "out" / "other").write_text("stays\n")
    (path / "deep" / "b.log").write_text("mine\n")
    (path / "new").write_text("not ignored\n")
    result = ticket.merge()
    assert result.status == "merged"
    where = git(repo, "for-each-ref", "--format=%(refname)", "refs/factory-graph/discarded").splitlines()
    assert (
        f'Saved 5 ignored files or folders that were in the way of the merge as {where[-1]}: '
        '"deep/b.log", "dir.log", "link.log" and 2 more.'
    ) in result.detail
    assert (path / "x.log").read_text() == (path / "link.log" / "in").read_text() == (path / "new").read_text() == "T\n"
    assert (path / "out" / "other").read_text() == "stays\n" and list(outside.iterdir()) == []
    saved = [
        (name, raw(repo, "show", f"{sha}:{name}")) for sha in discarded(repo)
        for name in ("x.log", "dir.log/k", "out/made", "deep/b.log", "new", "link.log")
        if raw(repo, "ls-tree", sha, name)
    ]
    assert sorted(saved) == [
        ("deep/b.log", b"mine\n"), ("dir.log/k", b"mine\n"), ("link.log", str(outside).encode()),
        ("new", b"not ignored\n"), ("out/made", b"mine\n"), ("x.log", b"mine\n"),
    ]


@pytest.mark.parametrize("lost", [False, True])
def test_an_abort_leaves_nothing_of_the_merge(tmp_path: Path, lost: bool) -> None:
    repo = new_repo(tmp_path)
    base = make(repo, None, {".gitignore": b"*.log\n", "a": text()})
    tip = make(repo, base, {"a": text(last="2"), "new.log": b"T\n", "new": b"T\n"})
    ticket = Ticket(tmp_path, repo, "work", make(repo, base, {"a": text(last="1")}), [tip])
    before = on_disk(ticket.path)
    assert ticket.merge().status == "conflict" and (ticket.path / "new.log").exists()
    if lost:                        # killed before it wrote MERGE_HEAD
        (ticket.admin / "MERGE_HEAD").unlink()
    ticket.ws.abort_merge(ticket.info)
    assert on_disk(ticket.path) == before and git(ticket.path, "status", "--porcelain") == ""


def test_a_filter_that_the_merge_brings_is_refused_before_it_writes(tmp_path: Path) -> None:
    repo = new_repo(tmp_path)
    base = make(repo, None, {"a": b"1\n"})
    tip = make(repo, base, {".gitattributes": b"*.x filter=lfs\n", "b": b"T\n"})
    ticket = Ticket(tmp_path, repo, "work", make(repo, base, {"a": b"2\n"}), [tip])
    before = on_disk(ticket.path)
    with pytest.raises(WorkspaceError, match="filter= attributes"):
        ticket.merge()
    assert on_disk(ticket.path) == before


def test_a_file_that_becomes_a_folder_and_back(tmp_path: Path) -> None:
    repo = new_repo(tmp_path)
    base = make(repo, None, {".gitignore": b"*.log\n", "was": b"1\n", "had/in": b"1\n"})
    tip = make(repo, base, {"was": None, "had/in": None})
    tip = make(repo, tip, {"was/in": b"T\n", "had": b"T\n"})
    ticket = Ticket(tmp_path, repo, "work", make(repo, base, {"a": b"2\n"}), [tip])
    (ticket.path / "had" / "k.log").write_text("mine\n")
    assert ticket.merge().status == "merged"
    assert (ticket.path / "was" / "in").read_text() == (ticket.path / "had").read_text() == "T\n"
    assert raw(repo, "show", f"{discarded(repo)[0]}:had/k.log") == b"mine\n"


def test_a_change_that_appears_while_it_merges_stops_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = new_repo(tmp_path)
    base = make(repo, None, {"a": b"1\n", "b": b"1\n"})
    ours = make(repo, base, {"b": b"2\n"})
    apart = GitWorkspace._merge_apart
    for late in ("a", "new"):
        ticket = Ticket(tmp_path / late, repo, "work", ours, [make(repo, base, {"a": b"T\n", "new": b"T\n"})])

        def change(self: Any, *args: Any, path: Path = ticket.path / late) -> Any:
            path.write_text("late\n")
            return apart(self, *args)
        with monkeypatch.context() as patch:
            patch.setattr(GitWorkspace, "_merge_apart", change)
            with pytest.raises(WorkspaceError, match=late):
                ticket.merge()
        assert (ticket.path / late).read_text() == "late\n"
        assert git(ticket.path, "status", "--porcelain").split()[1:] == [late]
        git(repo, "worktree", "remove", "--force", str(ticket.path))
        git(repo, "branch", "-D", f"factory/{TICKET}")


@pytest.mark.parametrize("name", [b".git", b".GIT", b"git~1", b"..", b".", b".git "])
def test_a_tree_cannot_write_outside_or_in_git(tmp_path: Path, name: bytes) -> None:
    repo = new_repo(tmp_path)
    base = make(repo, None, {"a": b"1\n"})
    blob = bytes.fromhex(git(repo, "rev-parse", f"{base}:a"))

    def tree(*entries: tuple[bytes, bytes, bytes]) -> bytes:
        data = b"".join(mode + b" " + entry + b"\0" + sha for mode, entry, sha in entries)
        return bytes.fromhex(git(repo, "hash-object", "-t", "tree", "-w", "--stdin", "--literally", input=data))
    evil = tree((b"40000", name, tree((b"100644", b"config", blob))), (b"100644", b"zz", blob)).hex()
    tip = git(repo, "commit-tree", evil, "-p", base, "-m", "x")
    ticket = Ticket(tmp_path, repo, "work", make(repo, base, {"b": b"2\n"}), [tip])
    before, config = on_disk(ticket.path), (repo / ".git" / "config").read_bytes()
    pointer = (ticket.path / ".git").read_bytes()
    with pytest.raises(WorkspaceError, match="Could not merge the integration branch"):
        ticket.merge()
    assert on_disk(ticket.path) == before and (repo / ".git" / "config").read_bytes() == config
    assert (ticket.path / ".git").read_bytes() == pointer and not (ticket.path.parent / "config").exists()


def test_a_link_of_the_ticket_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    repo = new_repo(tmp_path)
    base = make(repo, None, {"a": b"1\n", "to": ("120000", str(outside).encode())})
    tip = make(repo, make(repo, base, {"to": None}), {"to/in": b"T\n"})
    ticket = Ticket(tmp_path, repo, "work", make(repo, base, {"b": b"2\n"}), [tip])
    assert ticket.merge().status == "merged"
    assert (ticket.path / "to" / "in").read_text() == "T\n" and list(outside.iterdir()) == []


# --- killed in the middle ------------------------------------------------------------------------

class Kill(BaseException):
    pass


def killed_at(monkeypatch: pytest.MonkeyPatch, point: int, act: Callable[[], Any]) -> bool:
    """Ends `act` just before or after one of its writes. False when it does fewer than that."""
    count = 0
    writes = {"init", "merge-tree", "read-tree", "checkout-index", "update-index", "commit-tree", "update-ref", "clean"}

    def around(real: Callable[..., Any]) -> Callable[..., Any]:
        def step(*args: Any, **kwargs: Any) -> Any:
            nonlocal count
            if real is run and not writes & set(args[0]):
                return real(*args, **kwargs)
            count += 1
            if count == point:
                raise Kill
            done = real(*args, **kwargs)
            count += 1
            if count == point:
                raise Kill
            return done
        return step
    run = proc.run
    with monkeypatch.context() as patch:
        patch.setattr(proc, "run", around(run))
        patch.setattr(gitflow.os, "replace", around(os.replace))
        patch.setattr(Path, "unlink", around(Path.unlink))
        try:
            act()
        except Kill:
            return True
    return False


@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("kind", KINDS)
def test_a_merge_killed_at_any_point_ends_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, conflict: bool,
) -> None:
    repo = new_repo(tmp_path)
    base = make(repo, None, {".gitignore": b"*.log\n", "a.txt": text(), "b.txt": text(), "gone": b"1\n"})
    ours = make(repo, base, {"b.txt": text(first="1")})
    tip = make(repo, base, {
        ".gitattributes": ATTRIBUTES["latin1"][0], "a.txt": text(last="ü"), "gone": None, "new.log": b"T\n",
        "b.txt": text(first="2") if conflict else text(last="2"),
    })
    ticket = Ticket(tmp_path, repo, kind, ours, [tip])
    fresh = shutil.copytree(tmp_path / "state", tmp_path / "saved-state", symlinks=True)
    clean = shutil.copytree(repo, tmp_path / "saved-repo", symlinks=True)

    def again() -> None:
        for now, saved in ((tmp_path / "state", fresh), (repo, clean)):
            shutil.rmtree(now)
            shutil.copytree(saved, now, symlinks=True)

    def finish() -> tuple[str, str, bytes]:
        result = ticket.merge()
        tree = ""
        if result.status == "conflict":
            assert (ticket.admin / "MERGE_HEAD").read_text().strip() == tip and result.files == ("b.txt",)
            (ticket.path / "b.txt").write_bytes(text(first="both").decode().encode("latin-1"))
        if result.status != "up_to_date":
            tree = ticket.commit()
        parents = git(repo, "log", "-1", "--format=%P", f"factory/{TICKET}").split()
        assert parents == [ours, tip] and not (ticket.admin / "MERGE_HEAD").exists()
        return tree or ticket.tree(), git(ticket.path, "status", "--porcelain"), raw(repo, "show", f"{tip}:a.txt")
    want = finish()
    for abort in (False, True):
        point = 0
        while True:
            point += 1
            again()
            ticket.restart()
            if abort:
                if ticket.merge().status != "conflict" and kind != "branch":
                    break
                act: Callable[[], Any] = lambda: ticket.ws.abort_merge(ticket.info)
            else:
                act = ticket.merge
            if not killed_at(monkeypatch, point, act):
                break
            if not abort and (ticket.admin / "MERGE_HEAD").exists():
                others = ("MERGE_MSG", "MERGE_MODE", "ORIG_HEAD", "AUTO_MERGE")
                assert all((ticket.admin / name).exists() for name in others)
            ticket.restart()
            assert finish() == want, (abort, point)
        assert abort or point > 15


@pytest.mark.parametrize("attributes", [b"", ATTRIBUTES["crlf"][0]])
@pytest.mark.parametrize("abort", [False, True])
@pytest.mark.parametrize("kind", KINDS)
def test_a_merge_left_by_the_version_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, abort: bool, attributes: bytes,
) -> None:
    repo = new_repo(tmp_path)
    base = make(repo, None, {".gitattributes": attributes, "a.txt": text()})
    tip = make(repo, base, {"a.txt": text(last="2"), "n.txt": text()})
    ticket = Ticket(tmp_path, repo, kind, make(repo, base, {"a.txt": text(last="1")}), [tip])
    if attributes:                  # otherwise it could not even start; see the first test
        git(ticket.path, "update-index", "--refresh")
        os.utime(ticket.admin / "index", (2**31, 2**31))
    with monkeypatch.context() as patch:
        patch.setattr(GitWorkspace, "_merge_commit", by_git_merge)
        assert ticket.merge().status == "conflict"
    ticket.restart()
    if abort:
        ticket.ws.abort_merge(ticket.info)
        assert git(ticket.path, "status", "--porcelain") == ""
    result = ticket.merge()
    assert result.status == "conflict" and result.files == ("a.txt",) and result.unmarked == 0
    (ticket.path / "a.txt").write_bytes(text(last="both"))
    tree = ticket.commit()
    assert raw(repo, "show", f"{tree}:a.txt") == text(last="both") and raw(repo, "show", f"{tree}:n.txt") == text()
