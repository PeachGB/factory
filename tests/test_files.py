import os
import socket
import stat
import time
from pathlib import Path

import pytest

from factory_graph.harness.files import DEFAULT_SEARCH_TIMEOUT_S, FileError, Root


def _layout(tmp_path):
    root_path = tmp_path / "root"
    root_path.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("OUTSIDE-SECRET\n")
    (root_path / "file.txt").write_text("inside\n")
    return root_path, outside


def test_rejects_parent_components_absolute_outside_and_nul(tmp_path):
    root_path, outside = _layout(tmp_path)
    with Root(root_path) as root:
        assert root.read_file("file.txt").text == "inside\n"
        assert root.read_file(str(root_path / "file.txt")).text == "inside\n"
        for bad in ("../outside/secret.txt", "sub/../../outside/secret.txt",
                    str(outside / "secret.txt"), "file.txt\x00", "\x00"):
            with pytest.raises(FileError):
                root.read_file(bad)
        with pytest.raises(FileError):
            root.write_file("../evil.txt", "x")
        with pytest.raises(FileError):
            root.delete_file(str(outside / "secret.txt"))
        with pytest.raises(FileError):
            root.write_file("bad\x00name", "x")
    assert not (tmp_path / "evil.txt").exists()
    assert (outside / "secret.txt").read_text() == "OUTSIDE-SECRET\n"


def test_rejects_git_components_case_insensitively(tmp_path):
    root_path, _ = _layout(tmp_path)
    (root_path / ".git").mkdir()
    (root_path / ".git" / "config").write_text("secret\n")
    (root_path / "sub").mkdir()
    (root_path / "sub" / ".GIT").mkdir()
    (root_path / "sub" / ".GIT" / "config").write_text("secret\n")
    with Root(root_path) as root:
        for bad in (".git/config", ".GIT/config", "sub/.git/config", "sub/.GIT/config",
                    "sub/../.git/config"):
            with pytest.raises(FileError):
                root.read_file(bad)
        with pytest.raises(FileError):
            root.write_file(".git/new", "x")
        assert all(entry.name.lower() != ".git" for entry in root.list_dir("."))
        assert all(entry.name.lower() != ".git" for entry in root.list_dir("sub"))
        result = root.search("secret")
        assert result.matches == ()


def test_symlink_as_last_component_is_never_followed(tmp_path):
    root_path, outside = _layout(tmp_path)
    os.symlink(outside / "secret.txt", root_path / "link.txt")
    os.symlink(outside / "missing.txt", root_path / "dangling")
    with Root(root_path) as root:
        with pytest.raises(FileError) as excinfo:
            root.read_file("link.txt")
        assert "symlink" in str(excinfo.value).lower()
        with pytest.raises(FileError):
            root.read_file("dangling")
        with pytest.raises(FileError):
            root.write_file("link.txt", "changed")
        assert (outside / "secret.txt").read_text() == "OUTSIDE-SECRET\n"
        with pytest.raises(FileError) as excinfo:
            root.write_file("dangling", "created")
        assert "symlink" in str(excinfo.value).lower()
        assert not (outside / "missing.txt").exists()
        with pytest.raises(FileError):
            root.edit_file("link.txt", "OUTSIDE", "OWNED")
        with pytest.raises(FileError):
            root.delete_file("link.txt")
        assert os.path.islink(root_path / "link.txt")
        assert (outside / "secret.txt").read_text() == "OUTSIDE-SECRET\n"


def test_symlink_as_middle_component_is_never_followed(tmp_path):
    root_path, outside = _layout(tmp_path)
    (root_path / "sub").mkdir()
    (root_path / "sub" / "ok.txt").write_text("ok\n")
    os.symlink(outside, root_path / "mid")
    with Root(root_path) as root:
        with pytest.raises(FileError) as excinfo:
            root.read_file("mid/secret.txt")
        assert "symlink" in str(excinfo.value).lower()
        with pytest.raises(FileError):
            root.write_file("mid/new.txt", "bad")
        with pytest.raises(FileError):
            root.list_dir("mid")
        result = root.search("OUTSIDE", "mid")
        assert result.error and "symlink" in result.error.lower()
        assert result.matches == ()
    assert not (outside / "new.txt").exists()


def test_walk_uses_dirfd_when_root_or_middle_is_swapped_after_open(tmp_path):
    root_path, outside = _layout(tmp_path)
    with Root(root_path) as root:
        os.rename(root_path, tmp_path / "moved-root")
        os.symlink(outside, root_path)
        # The old directory fd still refers to the original directory, not the symlink.
        assert root.read_file("file.txt").text == "inside\n"
        with pytest.raises(FileError):
            root.read_file("secret.txt")
    root_path2 = tmp_path / "root2"
    root_path2.mkdir()
    (root_path2 / "sub").mkdir()
    (root_path2 / "sub" / "ok.txt").write_text("ok\n")
    with Root(root_path2) as root:
        os.rename(root_path2 / "sub", root_path2 / "real")
        os.symlink(outside, root_path2 / "sub")
        with pytest.raises(FileError) as excinfo:
            root.read_file("sub/secret.txt")
        assert "symlink" in str(excinfo.value).lower()
        with pytest.raises(FileError):
            root.read_file("sub/ok.txt")
    # Sanity: reading through the newly planted symlink with a fresh root must fail too.
    with Root(root_path2) as root:
        with pytest.raises(FileError):
            root.read_file("sub/secret.txt")


def test_fifo_does_not_block(tmp_path):
    root_path, _ = _layout(tmp_path)
    os.mkfifo(root_path / "pipe")
    start = time.monotonic()
    with Root(root_path) as root:
        for operation in (
            lambda: root.read_file("pipe"),
            lambda: root.write_file("pipe", "data"),
            lambda: root.edit_file("pipe", "a", "b"),
            lambda: root.delete_file("pipe"),
        ):
            with pytest.raises(FileError) as excinfo:
                operation()
            assert "regular" in str(excinfo.value).lower() or "symlink" in str(excinfo.value).lower()
        entries = {entry.name: entry.kind for entry in root.list_dir()}
        assert entries["pipe"] == "other"
        result = root.search("inside")
        assert result.matches and result.matches[0].path == "file.txt"
    assert time.monotonic() - start < 3
    assert stat.S_ISFIFO(os.stat(root_path / "pipe").st_mode)


def test_device_and_socket_are_rejected(tmp_path):
    root_path, _ = _layout(tmp_path)
    sock_path = root_path / "sock"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(sock_path))
    try:
        with Root(root_path) as root:
            with pytest.raises(FileError):
                root.read_file("sock")
            with pytest.raises(FileError):
                root.write_file("sock", "x")
            assert {e.name: e.kind for e in root.list_dir()}["sock"] == "other"
    finally:
        sock.close()
    if Path("/dev/null").exists():
        with Root("/dev") as dev:
            with pytest.raises(FileError) as excinfo:
                dev.read_file("null")
            assert "regular" in str(excinfo.value).lower()
            with pytest.raises(FileError):
                dev.write_file("null", "x")
            with pytest.raises(FileError):
                dev.edit_file("null", "a", "b")


def test_hard_linked_file_cannot_be_written(tmp_path):
    root_path, _ = _layout(tmp_path)
    target = root_path / "hard.txt"
    target.write_text("original\n")
    alias = tmp_path / "alias.txt"
    os.link(target, alias)
    with Root(root_path) as root:
        with pytest.raises(FileError) as excinfo:
            root.write_file("hard.txt", "changed\n")
        assert "hard-link" in str(excinfo.value).lower()
        with pytest.raises(FileError):
            root.edit_file("hard.txt", "original", "changed")
        assert root.read_file("hard.txt").text == "original\n"
    assert target.read_text() == "original\n"
    assert alias.read_text() == "original\n"
    alias.unlink()
    with Root(root_path) as root:
        root.write_file("hard.txt", "single link now\n")
        assert root.read_file("hard.txt").text == "single link now\n"


def test_binary_and_huge_files(tmp_path):
    root_path, _ = _layout(tmp_path)
    (root_path / "bin.dat").write_bytes(b"abc\x00\xff\xfedef")
    (root_path / "invalid.dat").write_bytes(b"\xff\xfe\xfd")
    huge = root_path / "huge.txt"
    huge.write_text("START" + "x" * (300 * 1024) + "END")
    with Root(root_path) as root:
        binary = root.read_file("bin.dat")
        assert binary.binary and binary.text is None and not binary.truncated
        invalid = root.read_file("invalid.dat")
        assert invalid.binary and invalid.text is None
        with pytest.raises(FileError):
            root.edit_file("bin.dat", "abc", "xyz")
        result = root.read_file("huge.txt")
        assert result.truncated and result.binary is False
        assert result.size == 300 * 1024 + 8
        assert len(result.text) == 256 * 1024
        assert result.text.startswith("START")
        second = root.read_file("huge.txt", offset=256 * 1024, limit=10_000_000)
        assert not second.truncated and len(second.text) == result.size - 256 * 1024
        assert second.text.endswith("END")
        assert root.read_file("huge.txt", offset=0, limit=5).text == "START"
        assert root.read_file("huge.txt", offset=500_000).text == ""
        with pytest.raises(FileError):
            root.read_file("huge.txt", offset=-1)
        # Search skips binary files and files over 2 MiB.
        (root_path / "small.txt").write_text("NEEDLE in small\n")
        (root_path / "too-big.txt").write_text("NEEDLE too big\n" + "y" * (2 * 1024 * 1024))
        found = root.search("NEEDLE")
        assert [match.path for match in found.matches] == ["small.txt"]


def test_write_file_creates_missing_parent_dirs_by_dirfd(tmp_path):
    root_path, outside = _layout(tmp_path)
    with Root(root_path) as root:
        root.write_file("new/deep/file.txt", "made\n")
        assert (root_path / "new" / "deep" / "file.txt").read_text() == "made\n"
        assert root.read_file("new/deep/file.txt").text == "made\n"
        with pytest.raises(FileError):
            root.write_file("new/.git/file.txt", "bad")
        with pytest.raises(FileError):
            root.write_file("new/.GIT/file.txt", "bad")
        with pytest.raises(FileError):
            root.write_file("new/../escape.txt", "bad")
        os.symlink(outside, root_path / "linkdir")
        with pytest.raises(FileError) as excinfo:
            root.write_file("linkdir/sub/file.txt", "bad")
        assert "symlink" in str(excinfo.value).lower()
        (root_path / "plainfile").write_text("x")
        with pytest.raises(FileError):
            root.write_file("plainfile/sub/file.txt", "bad")
    assert not (outside / "sub").exists()
    assert not (root_path / "new" / ".git").exists()


def test_read_file_multibyte_paging_reproduces_exact_content(tmp_path):
    root_path, _ = _layout(tmp_path)
    content = ("é漢🙂" * 100) + "END"
    (root_path / "multi.txt").write_text(content, encoding="utf-8")
    with Root(root_path) as root:
        offset = 0
        chunks = []
        for _ in range(1000):
            result = root.read_file("multi.txt", offset=offset, limit=17)
            assert result.binary is False
            text = result.text or ""
            assert "\ufffd" not in text
            chunks.append(text)
            offset += len(text.encode("utf-8"))
            if not result.truncated:
                break
        else:
            raise AssertionError("paging did not finish")
        assert "".join(chunks) == content


def test_write_edit_delete_keeps_mode_and_replaces_atomically(tmp_path):
    root_path, _ = _layout(tmp_path)
    with Root(root_path) as root:
        root.write_file("new.txt", "hello\n")
        assert root.read_file("new.txt").text == "hello\n"
        script = root_path / "run.sh"
        script.write_text("#!/bin/sh\n")
        script.chmod(0o751)
        root.write_file("run.sh", "#!/bin/sh\necho hi\n")
        assert stat.S_IMODE(os.stat(script).st_mode) == 0o751
        assert root.read_file("run.sh").text == "#!/bin/sh\necho hi\n"
        root.edit_file("run.sh", "echo hi", "echo bye")
        assert stat.S_IMODE(os.stat(script).st_mode) == 0o751
        assert root.read_file("run.sh").text == "#!/bin/sh\necho bye\n"
        with pytest.raises(FileError):
            root.edit_file("run.sh", "missing", "x")
        root.write_file("multi.txt", "a a\n")
        with pytest.raises(FileError):
            root.edit_file("multi.txt", "a", "b")
        assert root.read_file("multi.txt").text == "a a\n"
        root.delete_file("new.txt")
        assert not (root_path / "new.txt").exists()
        with pytest.raises(FileError):
            root.read_file("new.txt")
        (root_path / "adir").mkdir()
        with pytest.raises(FileError):
            root.write_file("adir", "x")
        with pytest.raises(FileError):
            root.read_file(".")


def test_search_matches_skips_symlinks_and_respects_truncation(tmp_path):
    root_path, outside = _layout(tmp_path)
    (root_path / "sub").mkdir()
    (root_path / "sub" / "code.py").write_text("def foo():\n    return 1\n")
    (root_path / "sub" / "other.py").write_text("def foo_again():\n    pass\n")
    os.symlink(outside, root_path / "linked")
    with Root(root_path) as root:
        result = root.search(r"def foo")
        assert result.error is None
        assert [m.path for m in result.matches] == ["sub/code.py", "sub/other.py"]
        assert result.matches[0].line == 1
        assert "def foo" in result.matches[0].text
        limited = root.search(r"def foo", max_results=1)
        assert len(limited.matches) == 1 and limited.truncated is True
        only_sub = root.search(r"def foo", "sub")
        assert [m.path for m in only_sub.matches] == ["sub/code.py", "sub/other.py"]
        single = root.search(r"def foo", "sub/code.py")
        assert [m.path for m in single.matches] == ["sub/code.py"]
        missing = root.search(r"x", "nope")
        assert missing.error and not missing.matches
        escaped = root.search(r"x", "linked")
        assert escaped.error and "symlink" in escaped.error.lower()
    assert not any("linked" in m.path for m in result.matches)


def test_search_default_timeout_and_catastrophic_regex_times_out_quickly(tmp_path):
    assert DEFAULT_SEARCH_TIMEOUT_S == 10.0
    root_path, _ = _layout(tmp_path)
    (root_path / "evil.txt").write_text("a" * 999 + "!\n")
    with Root(root_path) as root:
        start = time.monotonic()
        result = root.search(r"(a+)+$", timeout_s=0.5)
        elapsed = time.monotonic() - start
        assert elapsed < 4.0
        assert result.error is not None and "timed out" in result.error.lower()
        assert result.matches == ()
        start = time.monotonic()
        invalid = root.search("(", timeout_s=2.0)
        assert time.monotonic() - start < 3.0
        assert invalid.error and "invalid regex" in invalid.error.lower()
