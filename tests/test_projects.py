from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from factory_graph import config as config_module
from factory_graph import docstore
from factory_graph import projects as projects_module
from factory_graph.api.schema import ProjectDoc
from factory_graph.docstore import Conflict, DocStore, Invalid, NotFound
from factory_graph.projects import BadState, ProjectStore, RepoError


@dataclass
class Env:
    base: Path
    home: Path
    config_dir: Path
    state: Path
    runtime: Path
    cfg: Any
    store: DocStore
    projects: ProjectStore
    repo: Path


class GitHelper:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "LANG": "C.UTF-8",
            "GIT_TERMINAL_PROMPT": "0",
        }
        self._count = 0

    def git(self, cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
        argv = ["git", "-c", "user.name=Test User", "-c", "user.email=test@example.test", *args]
        res = subprocess.run(argv, cwd=cwd, env=self.env, capture_output=True)
        if check and res.returncode != 0:
            raise AssertionError(
                f"git {args} failed: {res.stdout.decode(errors='replace')}{res.stderr.decode(errors='replace')}"
            )
        return res

    def init_repo(
        self,
        name: str = "repo",
        branch: str = "main",
        files: dict[str, str] | None = None,
        commit: bool = True,
    ) -> Path:
        self._count += 1
        path = self.home.parent / f"{name}"
        path.mkdir(parents=True, exist_ok=True)
        self.git(path, "init", "-q", "-b", branch)
        if commit:
            for rel, content in (files or {"a.txt": "base\n"}).items():
                target = path / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            self.git(path, "add", "-A")
            self.git(path, "commit", "-qm", "init")
        return path


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    base = tmp_path / "base"
    home = base / "home"
    config_root = base / "config"
    state = base / "state"
    runtime = base / "runtime"
    for path in (home, config_root, state, runtime):
        path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_root))
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("LANG", "C.UTF-8")
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key, raising=False)
    cfg = config_module.load(
        None,
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(config_root),
            "XDG_STATE_HOME": str(state),
            "XDG_RUNTIME_DIR": str(runtime),
        },
    )
    store = DocStore(config_root / "factory-graph", lambda: cfg)
    projects = ProjectStore(store)
    helper = GitHelper(home)
    repo = helper.init_repo("My Repo", "main")
    return Env(
        base=base,
        home=home,
        config_dir=config_root / "factory-graph",
        state=state,
        runtime=runtime,
        cfg=cfg,
        store=store,
        projects=projects,
        repo=repo,
    )


def _add_doc(env: Env, repo: Path | None = None, **updates: Any) -> Any:
    repo = repo or env.repo
    probe = env.projects.probe(repo)
    data = probe.suggested.model_dump(mode="json", exclude={"id"})
    data.update(updates)
    return data


def _add(env: Env, repo: Path | None = None, **updates: Any):
    return env.projects.add(_add_doc(env, repo, **updates))


def _fresh_repo(env: Env, label: str) -> Path:
    helper = GitHelper(env.home)
    safe = "".join(ch if ch.isalnum() else "-" for ch in label).strip("-") or "repo"
    base = f"{safe}-{abs(hash(label)) % 100000}"
    while (env.base / base).exists():
        base += "x"
    return helper.init_repo(base, "main")


def test_probe_repository_and_suggested_defaults(env: Env) -> None:
    helper = GitHelper(env.home)
    helper.git(env.repo, "branch", "dev")
    subdir = env.repo / "nested"
    subdir.mkdir()

    result = env.projects.probe(subdir)
    assert result.repo == os.path.realpath(env.repo)
    assert result.branches == ["dev", "main"]
    assert result.current_branch == "main"
    assert result.dirty is False
    suggested = result.suggested
    assert suggested.name == "My Repo"
    assert suggested.id == "my-repo"
    assert suggested.mode == "manual"
    assert suggested.integration_branch == "factory/integration"
    assert suggested.target_branch == "main"
    assert suggested.pipeline == env.cfg.default_pipelines.work
    assert suggested.research_pipeline == env.cfg.default_pipelines.research
    assert suggested.devops_pipeline == env.cfg.default_pipelines.merge
    assert suggested.subdivide_pipeline == env.cfg.default_pipelines.subdivide == "subdivide"

    (env.repo / "new.txt").write_text("dirty\n", encoding="utf-8")
    assert env.projects.probe(env.repo).dirty is True

    added = _add(env)
    assert added.doc.id == "my-repo"
    assert env.projects.probe(env.repo).suggested.id == "my-repo-2"
    long_dir = env.base / ("a-very-long-folder-" + "x" * 40)
    helper.init_repo(long_dir.name, "main")
    suggested_long = env.projects.probe(long_dir).suggested
    assert len(suggested_long.id) <= 32
    assert suggested_long.id.startswith("a-very-long-folder")
    assert docstore.valid_id(suggested_long.id)


def test_probe_default_branch_fallbacks(env: Env) -> None:
    helper = GitHelper(env.home)
    master_repo = helper.init_repo("master-only", "master")
    helper.git(master_repo, "branch", "feature")
    helper.git(master_repo, "checkout", "-q", "feature")
    assert env.projects.probe(master_repo).suggested.target_branch == "master"

    trunk_repo = helper.init_repo("trunk-only", "trunk")
    assert env.projects.probe(trunk_repo).suggested.target_branch == "trunk"

    origin_repo = helper.init_repo("origin-head", "main")
    helper.git(origin_repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
    assert env.projects.probe(origin_repo).suggested.target_branch == "develop"

    detached = helper.init_repo("detached", "main")
    helper.git(detached, "checkout", "-q", "--detach")
    assert env.projects.probe(detached).current_branch is None
    assert env.projects.probe(detached).suggested.target_branch == "main"


def test_probe_repo_errors(env: Env) -> None:
    helper = GitHelper(env.home)
    with pytest.raises(RepoError) as exc:
        env.projects.probe(env.base / "missing")
    assert exc.value.reason == "not_git"
    plain = env.base / "plain"
    plain.mkdir()
    with pytest.raises(RepoError) as exc:
        env.projects.probe(plain)
    assert exc.value.reason == "not_git"

    bare = env.base / "bare.git"
    helper.git(env.base, "init", "-q", "--bare", str(bare))
    with pytest.raises(RepoError) as exc:
        env.projects.probe(bare)
    assert exc.value.reason == "bare"

    empty = helper.init_repo("empty", "main", commit=False)
    with pytest.raises(RepoError) as exc:
        env.projects.probe(empty)
    assert exc.value.reason == "no_commits"

    lfs = helper.init_repo(
        "lfs-repo",
        "main",
        files={".gitattributes": "*.bin filter=lfs\n", "a.txt": "x\n"},
    )
    with pytest.raises(RepoError) as exc:
        env.projects.probe(lfs)
    assert exc.value.reason == "lfs"


def test_probe_does_not_run_filters_and_refuses_info_attributes(env: Env) -> None:
    helper = GitHelper(env.home)
    repo = helper.init_repo("filter-evil", "main")
    marker = env.base / "filter-ran"
    helper.git(repo, "config", "filter.x.clean", f"sh -c 'echo ran > {marker}; cat'")
    attributes = env.base / "external-attributes"
    attributes.write_text("* filter=x\n", encoding="utf-8")
    helper.git(repo, "config", "core.attributesFile", str(attributes))
    os.utime(repo / "a.txt", (1, 1))
    suggested = env.projects.probe(repo).suggested
    assert not marker.exists()

    info = repo / ".git" / "info" / "attributes"
    info.write_text("*.txt filter=x\n", encoding="utf-8")
    with pytest.raises(RepoError) as exc:
        env.projects.probe(repo)
    assert exc.value.reason == "lfs"
    with pytest.raises(RepoError) as exc:
        env.projects.add(suggested.model_dump(mode="json", exclude={"id"}))
    assert exc.value.reason == "lfs"
    assert not marker.exists()


def test_add_rules_and_validation(env: Env) -> None:
    added = _add(env)
    assert added.doc.id == "my-repo"
    path = env.config_dir / "projects" / "my-repo.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert added.hash == docstore.document_hash(added.doc)
    assert env.projects.get("my-repo").doc == added.doc
    assert [item.doc.id for item in env.projects.list()] == ["my-repo"]

    with pytest.raises(RepoError) as exc:
        env.projects.add(_add_doc(env, repo=env.repo))
    assert exc.value.reason == "duplicate"

    repo = _fresh_repo(env, "pipe-bad")
    with pytest.raises(Invalid) as exc:
        env.projects.add(_add_doc(env, repo, pipeline="research"))
    assert any(issue.path == "pipeline" for issue in exc.value.issues)
    assert all(issue.message for issue in exc.value.issues)

    with pytest.raises(Invalid) as exc:
        env.projects.add(_add_doc(env, _fresh_repo(env, "research-bad"), research_pipeline="default"))
    assert any(issue.path == "research_pipeline" for issue in exc.value.issues)
    with pytest.raises(Invalid) as exc:
        env.projects.add(_add_doc(env, _fresh_repo(env, "devops-bad"), devops_pipeline="research"))
    assert any(issue.path == "devops_pipeline" for issue in exc.value.issues)
    with pytest.raises(Invalid) as exc:
        env.projects.add(_add_doc(env, _fresh_repo(env, "missing-pipe"), pipeline="does-not-exist"))
    assert any(issue.path == "pipeline" for issue in exc.value.issues)
    with pytest.raises(Invalid) as exc:
        env.projects.add(_add_doc(env, _fresh_repo(env, "subdivide-bad"), subdivide_pipeline="default"))
    assert any(issue.path == "subdivide_pipeline" for issue in exc.value.issues)
    with pytest.raises(Invalid) as exc:
        env.projects.add(_add_doc(env, _fresh_repo(env, "subdivide-missing"), subdivide_pipeline="does-not-exist"))
    assert any(issue.path == "subdivide_pipeline" for issue in exc.value.issues)

    with pytest.raises(Invalid) as exc:
        env.projects.add(
            _add_doc(
                env, _fresh_repo(env, "same-branch"),
                integration_branch="factory/integration", target_branch="factory/integration",
            )
        )
    assert any(issue.path == "target_branch" for issue in exc.value.issues)
    assert "distinta" in " ".join(i.message for i in exc.value.issues)

    for field, bad in (
        ("integration_branch", "bad..name"),
        ("integration_branch", "-evil"),
        ("target_branch", "a b"),
        ("target_branch", "-x"),
    ):
        with pytest.raises(RepoError) as exc:
            env.projects.add(_add_doc(env, _fresh_repo(env, f"branch-{bad}"), **{field: bad}))
        assert exc.value.reason == "branch"

    for bad_path in (
        ["relative/path"],
        [str(env.home)],
        [str(env.config_dir)],
        [str(env.state)],
        [str(env.runtime)],
        ["/"],
        ["/tmp/with\0nul"],
    ):
        with pytest.raises(Invalid) as exc:
            env.projects.add(_add_doc(env, _fresh_repo(env, f"path-{len(bad_path[0])}"), extra_ro_paths=bad_path))
        assert any(issue.path.startswith("extra_ro_paths") for issue in exc.value.issues)

    ok = _add(env, repo=_fresh_repo(env, "Other"),
              extra_ro_paths=["/opt/allowed"], checks=["echo ok"], try_command="python run.py")
    assert ok.doc.extra_ro_paths == ["/opt/allowed"]
    assert ok.doc.checks == ["echo ok"]

    for index, updates in enumerate((
        {"checks": [""]},
        {"checks": ["   "]},
        {"checks": ["echo hi\0"]},
        {"try_command": ""},
        {"try_command": "   "},
        {"try_command": "echo\0"},
        {"name": "   "},
    )):
        repo = _fresh_repo(env, f"bad-field-{index}")
        with pytest.raises(Invalid) as exc:
            env.projects.add(_add_doc(env, repo=repo, **updates))
        assert any(issue.severity == "error" for issue in exc.value.issues)

    with pytest.raises(Invalid):
        env.projects.add({
            **_add_doc(env, _fresh_repo(env, "extra-field")),
            "unexpected": 1,
        })


def test_old_project_document_without_subdivide_pipeline_loads(env: Env) -> None:
    added = _add(env)
    path = env.config_dir / "projects" / f"{added.doc.id}.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw.pop("subdivide_pipeline")
    path.write_text(json.dumps(raw), encoding="utf-8")
    loaded = env.projects.get(added.doc.id)
    assert loaded.issues == []
    assert loaded.doc.subdivide_pipeline == "subdivide"
    assert loaded.doc.pipeline == added.doc.pipeline
    assert loaded.doc.research_pipeline == added.doc.research_pipeline
    assert loaded.doc.devops_pipeline == added.doc.devops_pipeline


def test_assignment_resolves_subdivide_pipeline_by_phase(env: Env) -> None:
    from factory_graph.assignment import assign
    from factory_graph.queue import TicketQueue

    added = _add(env)
    builtin = env.store.get_pipeline("subdivide")[0]
    custom = builtin.model_copy(update={"id": "split-mine", "name": "Split mine"})
    env.store.save_pipeline(custom)
    current = env.projects.get(added.doc.id)
    updated = env.projects.update(
        current.doc.model_copy(update={"subdivide_pipeline": "split-mine"}),
        current.hash,
    )
    queue = TicketQueue(env.state)
    split_ticket = queue.add(
        "split me", repo=str(env.repo), project_id=updated.doc.id, start="now",
    )
    with queue.transaction() as conn:
        conn.execute(
            "UPDATE tickets SET phase = 'subdivide' WHERE id = ?", (split_ticket.id,),
        )
    split_ticket = queue.get(split_ticket.id)
    assert split_ticket is not None and split_ticket.phase == "subdivide"
    assignment = assign(
        split_ticket, updated.doc, config=env.cfg, queue=queue, docs=env.store,
    )
    assert assignment.pipeline.doc.id == "split-mine"
    assert assignment.pipeline.doc.kind == "subdivide"
    assert assignment.pipeline.entry == "split-plan"
    assert assignment.pipeline.terminal == "split"
    frozen = queue.get(split_ticket.id)
    assert frozen is not None and frozen.pipeline_hash == assignment.pipeline_hash

    work_ticket = queue.add(
        "work", repo=str(env.repo), project_id=updated.doc.id, start="now",
    )
    work_assignment = assign(
        work_ticket, updated.doc, config=env.cfg, queue=queue, docs=env.store,
    )
    assert work_assignment.pipeline.doc.id == updated.doc.pipeline
    assert work_assignment.pipeline.doc.kind == "work"


def test_update_rules_conflict_repo_and_worktrees(env: Env) -> None:
    added = _add(env)
    doc = added.doc
    digest = added.hash
    other_repo = GitHelper(env.home).init_repo("other-repo", "main")

    with pytest.raises(NotFound):
        env.projects.update(doc.model_copy(update={"id": "missing"}), digest)

    with pytest.raises(Conflict):
        env.projects.update(doc.model_copy(update={"name": "N"}), "0" * 64)

    renamed = doc.model_copy(update={"name": "Renamed"})
    result = env.projects.update(renamed, digest)
    assert result.doc.name == "Renamed"
    assert result.hash != digest
    assert env.projects.get(doc.id).doc.name == "Renamed"
    with pytest.raises(Conflict):
        env.projects.update(doc.model_copy(update={"name": "Old hash"}), digest)

    with pytest.raises(Invalid) as exc:
        env.projects.update(doc.model_copy(update={"repo": str(other_repo)}), result.hash)
    assert any(issue.path == "repo" for issue in exc.value.issues)

    with pytest.raises(Invalid) as exc:
        env.projects.update(
            doc.model_copy(update={"target_branch": doc.integration_branch}), result.hash
        )
    assert any(issue.path == "target_branch" for issue in exc.value.issues)

    with pytest.raises(RepoError) as exc:
        env.projects.update(
            doc.model_copy(update={"integration_branch": "-bad"}), result.hash
        )
    assert exc.value.reason == "branch"

    calls: list[str] = []

    def has_worktrees(project_id: str) -> bool:
        calls.append(project_id)
        return True

    with pytest.raises(BadState):
        env.projects.update(
            doc.model_copy(update={"integration_branch": "factory/other"}),
            result.hash,
            has_worktrees,
        )
    assert calls == [doc.id]

    same_branch = doc.model_copy(update={"name": "No branch change"})
    env.projects.update(same_branch, result.hash, lambda project_id: (_ for _ in ()).throw(AssertionError()))
    current = env.projects.get(doc.id)
    changed = current.doc.model_copy(update={"integration_branch": "factory/other"})
    final = env.projects.update(changed, current.hash, lambda project_id: False)
    assert final.doc.integration_branch == "factory/other"


def test_remove_and_broken_project_file(env: Env) -> None:
    added = _add(env)
    projects_dir = env.config_dir / "projects"
    (projects_dir / "broken.json").write_text("{broken", encoding="utf-8")
    listed = env.projects.list()
    assert [item.doc.id for item in listed] == [added.doc.id]
    with pytest.raises(Invalid):
        env.projects.get("broken")

    env.projects.remove(added.doc.id)
    with pytest.raises(NotFound):
        env.projects.get(added.doc.id)
    with pytest.raises(NotFound):
        env.projects.remove(added.doc.id)
    with pytest.raises(NotFound):
        env.projects.get("../escape")


def test_hostile_repository_config_cannot_run_programs(env: Env, tmp_path: Path) -> None:
    helper = GitHelper(env.home)
    repo = helper.init_repo("hostile", "main")
    marker = tmp_path / "marker"
    script = repo / ".evil-fsmonitor.sh"
    script.write_text(f"#!/bin/sh\n: > '{marker}'\n", encoding="utf-8")
    script.chmod(0o755)
    helper.git(repo, "config", "core.fsmonitor", "./.evil-fsmonitor.sh")
    helper.git(repo, "config", "core.hooksPath", "hooks")
    for hook in ("post-checkout", "pre-commit", "post-merge", "reference-transaction"):
        path = repo / "hooks" / hook
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\n: > '{marker}'\n", encoding="utf-8")
        path.chmod(0o755)
        path2 = repo / ".git" / "hooks" / hook
        path2.parent.mkdir(parents=True, exist_ok=True)
        path2.write_text(f"#!/bin/sh\n: > '{marker}'\n", encoding="utf-8")
        path2.chmod(0o755)
    (env.home / ".gitconfig").write_text(
        "[core]\n\tfsmonitor = ./.evil-fsmonitor.sh\n\thooksPath = hooks\n",
        encoding="utf-8",
    )

    # Prove the hostile configuration really runs a program without the guard.
    subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo,
        env=helper.env,
        capture_output=True,
    )
    assert marker.exists()
    marker.unlink()

    result = env.projects.probe(repo)
    assert result.repo == os.path.realpath(repo)
    assert not marker.exists()
    added = env.projects.add(result.suggested.model_dump(exclude={"id"}))
    assert not marker.exists()
    changed = added.doc.model_copy(update={"integration_branch": "factory/other"})
    env.projects.update(changed, added.hash, lambda project_id: False)
    assert not marker.exists()


def test_probe_expands_tilde_home_for_current_user(env: Env) -> None:
    helper = GitHelper(env.home)
    helper.git(env.home, "init", "-q", "-b", "main")
    (env.home / "a.txt").write_text("base\n", encoding="utf-8")
    helper.git(env.home, "add", "-A")
    helper.git(env.home, "commit", "-qm", "init")

    home_probe = env.projects.probe("~")
    assert Path(home_probe.repo) == env.home.resolve()
    assert home_probe.suggested.repo == str(env.home.resolve())
    doc = home_probe.suggested.model_dump(mode="json", exclude={"id"})
    doc["repo"] = "~"
    stored = env.projects.add(doc)
    assert Path(stored.doc.repo) == env.home.resolve()


def test_probe_and_add_expand_tilde_subpath_and_reject_other_users(env: Env) -> None:
    helper = GitHelper(env.home)
    nested = env.home / "projects" / "inside"
    nested.mkdir(parents=True)
    helper.git(nested, "init", "-q", "-b", "main")
    (nested / "b.txt").write_text("base\n", encoding="utf-8")
    helper.git(nested, "add", "-A")
    helper.git(nested, "commit", "-qm", "init")

    nested_probe = env.projects.probe("~/projects/inside")
    assert Path(nested_probe.repo) == nested.resolve()
    doc = nested_probe.suggested.model_dump(mode="json", exclude={"id"})
    doc["repo"] = "~/projects/inside"
    stored = env.projects.add(doc)
    assert Path(stored.doc.repo) == nested.resolve()

    # An update that sends the same repo through ~ keeps pointing to the same project.
    updated = stored.doc.model_copy(update={"repo": "~/projects/inside", "name": "Renamed"})
    saved = env.projects.update(updated, stored.hash)
    assert Path(saved.doc.repo) == nested.resolve()

    with pytest.raises(RepoError) as exc:
        env.projects.probe("~other/inside")
    assert exc.value.reason == "not_git"


def test_a_pipe_as_the_attributes_of_a_repository_is_refused(env: Env) -> None:
    info = env.repo / ".git" / "info"
    info.mkdir(exist_ok=True)
    (info / "attributes").unlink(missing_ok=True)
    os.mkfifo(info / "attributes")
    script = (
        "import sys\nfrom pathlib import Path\nfrom factory_graph import projects\n"
        "projects._info_attributes_has_filter(Path(sys.argv[1]), [])\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script, str(env.repo)], capture_output=True, text=True, timeout=30,
    )
    assert done.returncode == 1 and "could not inspect repository attributes safely" in done.stderr


# --- creating a project from scratch -------------------------------------------


def _create(env: Env, **changes: Any):
    params = {"location": str(env.base), "folder": "fresh", "name": "Fresh App", **changes}
    return env.projects.create(**params)


def _snapshot(root: Path) -> dict[str, Any]:
    """Every entry under `root`, with its content, without following links."""
    found: dict[str, Any] = {}
    for path in [root, *sorted(root.rglob("*"))]:
        key = str(path.relative_to(root))
        if key.split("/")[0] == "config":      # the store's own lock files
            continue
        if path.is_symlink():
            found[key] = ("link", os.readlink(path))
        elif path.is_file():
            found[key] = ("file", path.read_bytes())
        else:
            found[key] = ("dir", None)
    return found


def _empty_commit(env: Env, repo: Path, branch: str) -> None:
    git = GitHelper(env.home).git
    assert git(repo, "symbolic-ref", "--short", "HEAD").stdout.decode().strip() == branch
    assert git(repo, "rev-list", "--count", "--all").stdout.strip() == b"1"
    assert git(repo, "ls-tree", "HEAD").stdout == b""
    assert git(repo, "rev-parse", "--is-bare-repository").stdout.strip() == b"false"
    assert sorted(p.name for p in repo.iterdir()) == [".git"]


def test_create_makes_a_repository_with_one_empty_commit(env: Env) -> None:
    stored, _new = _create(env, mode="auto", target_branch="trunk", checks=["make test"])
    repo = env.base / "fresh"
    assert stored.doc.id == "fresh-app" and stored.doc.repo == str(repo.resolve())
    assert (stored.doc.mode, stored.doc.target_branch, stored.doc.checks) == ("auto", "trunk", ["make test"])
    assert env.projects.get("fresh-app").doc == stored.doc
    _empty_commit(env, repo, "trunk")
    # No identity is configured anywhere in this HOME.
    author = GitHelper(env.home).git(repo, "log", "--format=%an <%ae>|%cn").stdout.decode().strip()
    assert author == "factory-graph <factory-graph@localhost>|factory-graph"
    assert env.projects.probe(repo).branches == ["trunk"]


def test_create_defaults_and_the_users_git_identity(env: Env) -> None:
    (env.home / ".gitconfig").write_text("[user]\n\tname = Ada\n\temail = ada@example.test\n", encoding="utf-8")
    stored, _new = _create(env)
    assert (stored.doc.mode, stored.doc.target_branch, stored.doc.checks) == ("manual", "main", [])
    author = GitHelper(env.home).git(env.base / "fresh", "log", "--format=%an <%ae>").stdout.decode().strip()
    assert author == "Ada <ada@example.test>"


def test_create_ignores_hooks_templates_and_signing_of_the_user(env: Env) -> None:
    ran = env.base / "ran"
    hooks = env.home / "hooks"
    template = env.home / "template"
    hooks.mkdir()
    (template / "hooks").mkdir(parents=True)
    (template / "from-template").write_text("x\n", encoding="utf-8")
    names = ("pre-commit", "commit-msg", "prepare-commit-msg", "post-commit", "reference-transaction")
    for folder in (hooks, template / "hooks"):
        for name in names:
            script = folder / name
            script.write_text(f"#!/bin/sh\necho {name} >> '{ran}'\n", encoding="utf-8")
            script.chmod(0o755)
    (env.home / ".gitconfig").write_text(
        f"[core]\n\thooksPath = {hooks}\n[init]\n\ttemplateDir = {template}\n"
        f"[commit]\n\tgpgSign = true\n[gpg]\n\tprogram = {hooks / 'pre-commit'}\n"
        f"[hook \"spy\"]\n\tcommand = {hooks / 'post-commit'}\n\tevent = post-commit\n"
        "\tevent = reference-transaction\n",
        encoding="utf-8",
    )
    _create(env)
    assert not ran.exists()
    assert not (env.base / "fresh" / ".git" / "from-template").exists()


def test_create_accepts_an_existing_empty_folder(env: Env) -> None:
    (env.base / "fresh").mkdir()
    _create(env)
    _empty_commit(env, env.base / "fresh", "main")


@pytest.mark.parametrize("kind", ["not_empty", "normal", "bare", "no_commits", "file", "link", "dangling"])
def test_create_leaves_a_used_target_alone(env: Env, kind: str) -> None:
    location = env.base / "place"
    location.mkdir()
    target = location / "fresh"
    git = GitHelper(env.home).git
    reason = "not_empty"
    if kind == "not_empty":
        target.mkdir()
        (target / ".hidden").write_text("keep\n", encoding="utf-8")
    elif kind == "file":
        target.write_text("keep\n", encoding="utf-8")
    elif kind == "link":
        (location / "empty").mkdir()
        target.symlink_to(location / "empty")
    elif kind == "dangling":
        target.symlink_to(location / "nowhere")
    else:
        reason = "is_repo"
        target.mkdir()
        git(target, "init", "-q", *(["--bare"] if kind == "bare" else []))
        if kind == "normal":
            git(target, "commit", "-qm", "mine", "--allow-empty")
    before = _snapshot(location)
    with pytest.raises(RepoError) as caught:
        _create(env, location=str(location))
    assert caught.value.reason == reason
    assert _snapshot(location) == before and env.projects.list() == []


@pytest.mark.parametrize(("changes", "reason"), [
    ({"location": ""}, "location"),
    ({"location": "relative/path"}, "location"),
    ({"location": "~other/x"}, "location"),
    ({"location": "/nonexistent/for/sure"}, "location"),
    ({"location": "a\0b"}, "location"),
    *[({"folder": bad}, "folder_name") for bad in ("", ".", "..", ".git", ".GIT", "a/b", "a\nb", "a\0b", "x" * 256)],
    *[({"target_branch": bad}, "branch") for bad in (
        "", "-x", "a..b", "a b", "HEAD", "@", "factory", "factory/integration/x",
    )],
])
def test_create_rejects_bad_input_before_touching_the_disk(env: Env, changes: dict[str, Any], reason: str) -> None:
    before = _snapshot(env.base)
    with pytest.raises(RepoError) as caught:
        _create(env, **changes)
    assert caught.value.reason == reason
    assert _snapshot(env.base) == before


def test_create_rejects_invalid_options_and_a_registered_path(env: Env) -> None:
    before = _snapshot(env.base)
    for changes in (
        {"name": " "}, {"checks": [""]}, {"mode": "other"}, {"target_branch": "factory/integration"},
    ):
        with pytest.raises(Invalid):
            _create(env, **changes)
        assert _snapshot(env.base) == before
    _create(env)
    # Registered, although its folder is gone.
    shutil.rmtree(env.base / "fresh")
    with pytest.raises(RepoError) as caught:
        _create(env, name="Other")
    assert caught.value.reason == "duplicate" and not (env.base / "fresh").exists()
    with pytest.raises(RepoError) as missing:
        _create(env, location=str(env.base / "missing"))
    assert missing.value.reason == "location" and not (env.base / "missing").exists()


def test_create_expands_the_home_of_the_location(env: Env) -> None:
    stored, _new = _create(env, location="~")
    assert stored.doc.repo == str((env.home / "fresh").resolve())


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("failing", ["init", "commit", "save"])
def test_create_failure_undoes_only_what_it_made(
    env: Env, monkeypatch: pytest.MonkeyPatch, existing: bool, failing: str,
) -> None:
    target = env.base / "fresh"
    if existing:
        target.mkdir()
    before = _snapshot(env.base)
    real_git = projects_module._git
    real_write = env.store.write_json_unlocked

    def git(cwd: Path, args: Any, **kwargs: Any) -> Any:
        if args[0] == failing:
            return real_git(cwd, ["no-such-command"], **kwargs)
        return real_git(cwd, args, **kwargs)

    def write(*args: Any) -> None:
        real_write(*args)           # fails after the document is on disk
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        if failing == "save":
            patch.setattr(env.store, "write_json_unlocked", write)
        else:
            patch.setattr(projects_module, "_git", git)
        with pytest.raises(RepoError) as caught:
            _create(env)
    assert caught.value.reason == "create_failed" and caught.value.detail
    assert _snapshot(env.base) == before and env.projects.list() == []
    _create(env)
    _empty_commit(env, target, "main")


def test_create_rollback_keeps_files_of_others(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    target = env.base / "fresh"
    real_git = projects_module._git

    def git(cwd: Path, args: Any, **kwargs: Any) -> Any:
        if args[0] == "commit":
            (target / "theirs.txt").write_text("keep\n", encoding="utf-8")
            return real_git(cwd, ["no-such-command"], **kwargs)
        return real_git(cwd, args, **kwargs)

    monkeypatch.setattr(projects_module, "_git", git)
    with pytest.raises(RepoError) as caught:
        _create(env)
    assert caught.value.reason == "create_failed"
    assert _snapshot(target) == {".": ("dir", None), "theirs.txt": ("file", b"keep\n")}
