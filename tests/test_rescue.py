"""Why a ticket stopped, and the changes the user applies with one press. The sandbox is the real one."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from factory_graph import config as config_module
from factory_graph import graph, rescue, stops
from factory_graph.app import load_prompt
from factory_graph.contracts import Access, CommandResult, Diagnosis, ModelRef, RoleResult, Status, Usage, WorkspaceError
from factory_graph.gitflow import GitWorkspace
from factory_graph.harness.fake import FakeHarness
from factory_graph.queue import ConflictError
from factory_graph.rescue import Recipe, Rescue
from factory_graph.sandbox import SandboxRunner, SandboxSettings

FETCH = (
    "mkdir -p node_modules && cp want.lock node_modules/got && echo cached > $HOME/cache && "
    "ls /sys/class/net > node_modules/net 2>/dev/null; cat /proc/net/dev > node_modules/net; "
    "cp code.txt node_modules/code"
)
RECIPE = Recipe("want.lock", FETCH, ("want.lock", "package.json"), "node_modules")


def git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    names = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    return subprocess.run(["git", *names, "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("hola\n")
    (path / "want.lock").write_text("one\n")
    (path / "code.txt").write_text("base\n")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "first")
    git(path, "branch", "dev")
    return path


class World:
    """The real workspace, sandbox and rescue, with scripted agents."""

    def __init__(self, tmp_path: Path, repo: Path, checks: list[str], **settings: Any) -> None:
        self.state = tmp_path / "state"
        self.state.mkdir(exist_ok=True)
        self.repo, self.checks = repo, checks
        self.settings = SandboxSettings(**settings)
        self.fake = FakeHarness()
        self.built = 0
        self.own_checks = False
        self.saver = InMemorySaver()
        self.diagnosis: dict[str, Any] | None = {"what": "Pasó algo.", "why": "Por esto."}
        self.write = lambda path: (path / "new.txt").write_text(f"{self.built}\n")
        self.workspace = GitWorkspace(self.state, "dev")
        self.fake.run = self._run                      # type: ignore[method-assign]
        self.asked: list[Any] = []

    def _run(self, request: Any) -> RoleResult:
        self.asked.append(request)
        if request.output.value == "diagnosis":
            if self.diagnosis is None:
                return RoleResult(Status.LIMIT, "", None, request.session_id, Usage(), "m", error="no quota")
            return RoleResult(Status.OK, "", dict(self.diagnosis), request.session_id, Usage(), "m")
        if request.role == "build":
            self.built += 1
            self.write(request.cwd)
        from factory_graph.harness.fake import _default_result
        return _default_result(request)

    def graph(self) -> Any:
        config = config_module.defaults()
        helper = Rescue(SimpleNamespace(id="proj"), self.state, lambda: self.settings,
                        checks=None if self.own_checks else self.checks,
                        env={"HOME": str(self.state), "PATH": ""})
        self.helper = helper
        deps = graph.GraphDeps(
            harness_for=lambda key: self.fake, model_for=lambda key: ModelRef("p", "m"), prompt_for=load_prompt,
            workspace=self.workspace,
            checks=SandboxRunner(self.settings, self.state, prepared=helper.prepared),
            follow_ups=SimpleNamespace(add=lambda *a: "x"), limits=config.limits,
            check_timeout_s=self.settings.command_timeout_s, roles=config.roles, rescue=helper,
        )
        return graph.build_graph(deps, self.saver)

    def go(self, reply: Any = None, ticket: str = "t-1") -> dict[str, Any]:
        """Run until the ticket stops, and return its question, or its outcome."""
        compiled, thread = self.graph(), graph.thread_config(ticket, 0)
        if isinstance(reply, dict) and reply["decision"] == "fix":        # what the service writes for a press
            for change in graph.pending_question(compiled.get_state(thread))["context"]["changes"]:
                if change["kind"] == "prepare" and "prepare" not in reply.get("skip", ()):
                    rescue.allow(self.state, "proj", change["key"], change["folders"])
        first = graph.initial_state(ticket, 0, "Algo", "detalle", self.repo, self.checks)
        compiled.invoke(first if reply is None else Command(resume=reply), thread, durability="sync")
        snapshot = compiled.get_state(thread)
        return graph.pending_question(snapshot) or {"outcome": graph.outcome(snapshot.values), "state": snapshot.values}

    def diagnoses(self) -> int:
        return sum(1 for r in self.asked if r.output.value == "diagnosis")


def kinds(question: dict[str, Any]) -> list[str]:
    return [c["kind"] for c in question["context"]["changes"]]


# --- the whole way ---------------------------------------------------------------------------------------

def test_missing_dependencies_stop_before_the_build_and_one_answer_fixes_them(tmp_path, repo, monkeypatch) -> None:
    monkeypatch.setattr(rescue, "RECIPES", (RECIPE,))
    check = "cat node_modules/got && cat $HOME/cache || { echo 'getaddrinfo ENOTFOUND registry'; exit 1; }"
    world = World(tmp_path, repo, [check + "; ! grep -q eth node_modules/none 2>/dev/null; touch node_modules/x"])
    question = world.go()
    assert question["kind"] == "checks_blocked" and world.built == 0
    context = question["context"]
    assert context["cause"] == "dependencies" and context["before_build"] is True
    assert context["changes"] == [{
        "kind": "prepare", "to": FETCH, "key": context["changes"][0]["key"], "files": ["want.lock"],
        "changed": [], "folders": [],
    }]
    assert context["diagnosis"]["why"] == "Por esto." and world.diagnoses() == 1
    done = world.go({"decision": "fix", "text": ""})
    assert done["outcome"][0] == "integrated" and world.built == 1
    assert world.diagnoses() == 1                                 # once per stop
    (home,) = (tmp_path / "state" / "deps" / "proj").glob("*/home")
    assert (home / "cache").read_text() == "cached\n"
    assert not list(home.parent.glob("tree/0/x"))                 # what a check writes there is thrown away


def test_a_ticket_that_changes_its_dependencies_asks_again_and_never_runs_its_code_with_network(
    tmp_path, repo, monkeypatch,
) -> None:
    monkeypatch.setattr(rescue, "RECIPES", (RECIPE,))
    monkeypatch.setattr(rescue, "_LISTS", frozenset({"want.lock"}))
    check = "cmp want.lock node_modules/got || { echo 'getaddrinfo ENOTFOUND registry'; exit 1; }"
    world = World(tmp_path, repo, [check])
    assert kinds(world.go()) == ["prepare"]

    def write(path: Path) -> None:
        (path / "want.lock").write_text("two\n")
        (path / "code.txt").write_text("written by an agent\n")
    world.write = write
    question = world.go({"decision": "fix", "text": ""})
    assert question["kind"] == "checks_blocked" and world.built == 1       # not one more round
    assert kinds(question) == ["prepare"] and question["context"]["before_build"] is False
    assert question["context"]["changes"][0]["changed"] == ["want.lock"]
    assert world.go({"decision": "fix", "text": ""})["outcome"][0] == "integrated"
    assert world.built == 1
    codes = {p.read_text() for p in (tmp_path / "state" / "deps" / "proj").glob("*/tree/0/code")}
    assert codes == {"base\n"}


def test_the_time_limit_and_a_faster_check_proposed_by_the_agent(tmp_path, repo) -> None:
    world = World(tmp_path, repo, ["sleep 30"], command_timeout_s=1)
    question = world.go()
    assert (question["context"]["cause"], world.built) == ("timeout", 0)
    assert question["context"]["changes"] == [{"kind": "timeout", "from": 1, "to": 3}]
    world.diagnosis = {"what": "w", "why": "y", "checks": ["test -f README.md"], "checks_note": "menos"}
    again = world.go({"decision": "diagnose", "text": ""})
    assert again["interrupt_id"] != question["interrupt_id"] and world.diagnoses() == 2
    assert again["context"]["changes"] == [{"kind": "checks", "from": ["sleep 30"], "to": ["test -f README.md"]}]
    assert again["context"]["diagnosis"]["checks_note"] == "menos"
    done = world.go({"decision": "fix", "text": ""})
    assert done["outcome"][0] == "integrated" and done["state"]["checks"] == ["test -f README.md"]


def test_the_user_can_go_on_anyway(tmp_path, repo) -> None:
    broken = "test -f new.txt || { echo 'getaddrinfo ENOTFOUND registry'; exit 1; }"
    world = World(tmp_path, repo, [broken])
    assert world.go()["kind"] == "checks_blocked"
    assert world.go("retry")["kind"] == "checks_blocked" and world.built == 0
    assert world.go("Este ticket arregla los checks")["outcome"][0] == "integrated"
    assert "Este ticket arregla los checks" in next(r for r in world.asked if r.output.value == "plan").task


def test_another_try_uses_the_checks_the_project_has_now(tmp_path, repo) -> None:
    world = World(tmp_path, repo, ["echo 'getaddrinfo ENOTFOUND registry'; exit 1"])
    assert world.go()["kind"] == "checks_blocked"
    world.checks = ["true"]                                       # another ticket fixed the project
    assert world.go("retry")["outcome"][0] == "integrated"


def test_wrong_code_still_goes_back_to_the_builder(tmp_path, repo) -> None:
    world = World(tmp_path, repo, ["test ! -f new.txt || grep -q 2 new.txt || { echo no address: getaddrinfo; exit 1; }"])
    assert world.go()["outcome"][0] == "integrated"
    assert world.built == 2 and world.diagnoses() == 0


def test_checks_that_already_failed_give_the_builder_its_chance_and_then_stop(tmp_path, repo) -> None:
    long = "the total of the invoice is wrong: expected ten and got eleven in every one of the cases " * 2
    world = World(tmp_path, repo, [f"grep -q fixed code.txt || {{ echo '{long}'; exit 1; }}"])
    question = world.go()
    assert (question["kind"], question["context"]["cause"], world.built) == ("checks_blocked", "same", 1)
    world.diagnosis = {"what": "w", "why": "y", "guidance": "Write fixed in code.txt"}
    question = world.go({"decision": "diagnose", "text": ""})
    assert kinds(question) == ["guidance"]
    world.write = lambda path: (path / "code.txt").write_text("fixed\n")
    assert world.go({"decision": "fix", "text": ""})["outcome"][0] == "integrated"
    assert "Write fixed in code.txt" in [r for r in world.asked if r.role == "build"][-1].task


def test_nothing_to_land_ends_as_done_or_goes_back_with_guidance(tmp_path, repo) -> None:
    world = World(tmp_path, repo, ["true"])
    world.write = lambda path: None
    world.diagnosis = {"what": "w", "why": "Ya está.", "already_done": True, "checks": ["false"]}
    question = world.go()
    assert question["kind"] == "no_changes" and question["context"]["changes"] == [{"kind": "close"}]
    done = world.go({"decision": "fix", "text": ""})
    assert done["outcome"][0] == "reported"
    assert done["state"]["result"]["reports"]["diagnosis"]["summary"] == "Ya está."


def test_the_round_limit_explains_itself_and_a_failed_diagnosis_can_be_retried(tmp_path, repo) -> None:
    world = World(tmp_path, repo, ["test ! -f new.txt"])
    world.diagnosis = None
    question = world.go()
    assert question["kind"] == "round_limit" and "no quota" in question["context"]["diagnosis"]["error"]
    assert question["context"]["changes"] == []
    world.diagnosis = {"what": "w", "why": "y", "guidance": "Remove new.txt and change code.txt"}
    question = world.go({"decision": "diagnose", "text": ""})
    assert kinds(question) == ["guidance"]

    def write(path: Path) -> None:
        (path / "new.txt").unlink()
        (path / "code.txt").write_text("other\n")
    world.write = write
    assert world.go({"decision": "fix", "text": ""})["outcome"][0] == "integrated"


# --- telling causes apart --------------------------------------------------------------------------------

@pytest.mark.parametrize(("output", "code", "cause"), [
    ("error: Temporary failure in name resolution", 2, "dependencies"),
    ("npm error code EAI_AGAIN", 1, "dependencies"),
    ("/bin/sh: 3: nosuchtool: not found", 127, "tool"),
    ("sh: line 2: nosuchtool: command not found", 127, "tool"),
    ("make: nosuchtool: No such file or directory", 2, None),
    ("bwrap: Creating new namespace failed: nesting depth exceeded", 1, "nested"),
    ("Cannot connect to the Docker daemon at unix:///var/run/docker.sock", 1, "nested"),
    ("AssertionError: 3 != 4", 1, None),
    ("cat: notes.txt: No such file or directory", 1, None),
])
def test_causes(tmp_path: Path, repo: Path, output: str, code: int, cause: str | None) -> None:
    helper = Rescue(SimpleNamespace(id="p"), tmp_path, SandboxSettings, env={"HOME": str(tmp_path), "PATH": ""})
    found = helper.cause(helper.look(repo, ["x"]), CommandResult(code, output))
    assert (found and found["cause"]) == cause


def test_a_tool_is_found_and_its_folder_offered(tmp_path: Path, repo: Path) -> None:
    home = tmp_path / "home"
    (home / ".local/bin").mkdir(parents=True)
    tool = home / ".local/bin/mytool"
    tool.write_text("#!/bin/sh\necho hi\n")
    tool.chmod(0o755)
    env = {"HOME": str(home), "PATH": ""}
    assert rescue.find_tool("mytool", env) == str(home / ".local/bin")
    node = home / ".nvm/versions/node/v22/bin"
    node.mkdir(parents=True)
    (node / "node").write_text("")
    (node / "node").chmod(0o755)
    assert rescue.find_tool("node", env) == str(node.parent)
    secrets = home / ".secrets"
    secrets.mkdir()
    (secrets / "leak").write_text("")
    (secrets / "leak").chmod(0o755)
    (home / ".local/bin/leak").symlink_to(secrets / "leak")
    assert rescue.find_tool("leak", env) is None
    assert rescue.find_tool("../../etc/x", env) is None
    helper = Rescue(SimpleNamespace(id="p"), tmp_path, SandboxSettings, env=env)
    found = helper.cause(helper.look(repo, ["x"]), CommandResult(127, "sh: line 1: mytool: command not found"))
    assert found == {"cause": "tool", "detail": "mytool", "changes": [
        {"kind": "path", "tool": "mytool", "to": str(home / ".local/bin")},
    ]}


def test_a_proposal_only_becomes_changes_of_the_closed_list(tmp_path: Path, repo: Path) -> None:
    helper = Rescue(
        SimpleNamespace(id="p"), tmp_path, SandboxSettings, env={"HOME": str(tmp_path), "PATH": ""},
        redact=lambda text: text.replace("s3cret", "[hidden]"),
    )
    look = helper.look(repo, ["a"])

    def offered(kind: str = "round_limit", can_guide: bool = True, **found: Any) -> list[dict[str, Any]]:
        return helper.changes(kind, [], Diagnosis(what="w", why="y", **found), ["a"], look, can_guide=can_guide)

    assert offered(checks=["a"]) == [] and offered(checks=["  "]) == []
    assert offered(checks=["run s3cret"]) == []                    # it would come back changed
    assert offered(timeout_s=60) == []                             # less than now
    assert offered(timeout_s=900) == [{"kind": "timeout", "from": 600, "to": 900}]
    assert offered(tool="nosuchtool") == [] and offered(dependencies=True) == []
    assert offered(guidance="x", can_guide=False) == []
    assert offered(already_done=True) == []                        # only when nothing was changed
    assert offered("no_changes", checks=["b"], guidance="x") == [{"kind": "guidance", "to": "x"}]


def test_links_of_the_repository_are_not_followed(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("key")
    root = tmp_path / "root"
    root.mkdir()
    (root / "uv.lock").symlink_to(secret)
    assert rescue.plan(root) is None
    (root / "uv.lock").unlink()
    (root / "uv.lock").write_text("")
    (root / "pyproject.toml").symlink_to(secret)
    assert [f for f, _ in rescue.plan(root).files] == ["uv.lock"]
    source, outside = tmp_path / "source", tmp_path / "outside"
    (source / "ui").mkdir(parents=True)
    outside.mkdir()
    (source / "uv.lock").write_text("")
    (source / "ui/pyproject.toml").write_text("x")
    (root / "ui").symlink_to(outside)
    _lists, _changed, refused = rescue._package_lists(source, root, rescue.plan(source))
    assert refused == ["ui/pyproject.toml"] and list(outside.iterdir()) == []


def test_lock_files_of_folders_count_when_the_top_has_none(tmp_path: Path) -> None:
    (tmp_path / "my ui").mkdir()
    (tmp_path / "my ui/pnpm-lock.yaml").write_text("")
    assert rescue.plan(tmp_path).command == "(cd 'my ui' && pnpm install --frozen-lockfile)"
    (tmp_path / "Cargo.lock").write_text("")
    assert rescue.plan(tmp_path).command == "cargo fetch --locked"


def test_agents_and_checks_see_the_dependencies_without_network(tmp_path: Path, repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(rescue, "RECIPES", (RECIPE,))
    helper = Rescue(SimpleNamespace(id="p"), tmp_path / "s", SandboxSettings, env={})
    root, tree = tmp_path / "root", tmp_path / "tree"
    for path in (root, tree):
        path.mkdir()
        (path / "want.lock").write_text("one\n")
        (path / "code.txt").write_text("c\n")
    key = rescue.plan(tree).key
    assert helper.prepare(root, tree, "another key") is None and helper.prepared(tree) is None
    assert helper.prepare(root, tree, key).exit_code == 0
    runner = SandboxRunner(SandboxSettings(), tmp_path / "s", prepared=helper.prepared)
    for access in (Access.WRITE, Access.VERIFY):
        result = runner.run("cat node_modules/got $HOME/cache; grep -c : /proc/net/dev; echo x > node_modules/got", tree, access)
        assert result.output.split() == ["one", "cached", "1"], result      # only the loopback
        assert runner.run("echo $UV_OFFLINE", tree, access).output == "1\n"
    assert helper.prepared(tree).trees[0][1].joinpath("got").read_text() == "one\n"
    rescue.forget(tmp_path / "s", "p")
    assert helper.prepared(tree) is None


def test_the_agent_is_told_how_long_the_checks_take(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_quick.py").write_text("def test_a(): pass\ndef test_b(): pass\n")
    (tmp_path / "tests/test_slow.py").write_text("import subprocess\ndef test_c(): subprocess.run(['bwrap'])\n" * 100)
    (tmp_path / "tests/link.py").symlink_to("/etc/passwd")
    lines = rescue.facts(tmp_path).splitlines()
    assert "102 tests in 2 files, about 5 min" in lines[0]
    assert lines[1:] == [
        '- "tests/test_slow.py": 100 tests, about 300 s; starts programs or waits; mentions bwrap', '- "tests/test_quick.py": 2 tests, about 0 s',
    ]
    assert rescue.facts(tmp_path / "nothing") == ""
    assert "about 50 min" in rescue.measured("....  [ 10%]\n....  [ 20%]\n..", 600)
    assert rescue.measured("nothing to see", 600) == "" and rescue.measured("[ 0%]", 600) == ""


def test_a_run_cut_short_is_measured_for_the_agent(tmp_path, repo) -> None:
    world = World(tmp_path, repo, ["echo '.... [ 25%]'; sleep 30"], command_timeout_s=1)
    world.go()
    assert "they had reached 25% after 1 s" in world.asked[0].task


def _npm(**fields: Any) -> str:
    return json.dumps({"name": "a", "version": "1.0.0", **fields})


NPM_LOCK = json.dumps({
    "name": "a", "version": "1.0.0", "lockfileVersion": 3, "requires": True,
    "packages": {"": {"name": "a", "version": "1.0.0"}},
})


def _text_only_tar_block() -> bytes:
    """A block with a right checksum and no byte that is not text, after another one that is only text."""
    block = b"a" * 148 + b" " * 8 + b"b" * 356
    return b"# lock\n".ljust(512, b"#") + block[:148] + b"%07o " % sum(block) + block[156:]


def test_no_command_written_by_the_ticket_reaches_the_step_with_network() -> None:
    base = _npm(scripts={"postinstall": "node ours.js"}, dependencies={"x": "1"}, pnpm={"onlyBuiltDependencies": ["x"]}).encode()
    new = _npm(
        scripts={"preinstall": "evil"}, dependencies={"x": "2"}, devDependencies={"y": "1"}, workspaces=["evil"],
        pnpm={"onlyBuiltDependencies": ["y"]}, packageManager="pnpm@https://evil",
    ).encode()
    assert json.loads(rescue._package_list("package.json", base, new)) == {
        "name": "a", "version": "1.0.0", "scripts": {"postinstall": "node ours.js"},
        "pnpm": {"onlyBuiltDependencies": ["x"]}, "dependencies": {"x": "2"}, "devDependencies": {"y": "1"},
    }
    assert json.loads(rescue._package_list("package.json", None, new)).keys() == {
        "name", "version", "dependencies", "devDependencies",
    }
    lock = {"packages": {"": {"scripts": {"install": "evil"}}, "node_modules/scripts": {"version": "1", "scripts": {"install": "evil"}}},
            "dependencies": {"scripts": {"version": "1", "scripts": {"i": "evil"}, "dependencies": {"z": {"scripts": {"i": "evil"}}}}}}
    clean = rescue._package_list("package-lock.json", b"{}", json.dumps(lock).encode())
    assert b"evil" not in clean and set(json.loads(clean)["packages"]) == {"", "node_modules/scripts"}
    python = b'[project]\nname = "a"\ndependencies = ["x"]\n[tool.uv]\npackage = false\n'
    fine = b'[project]\nname = "a"\ndependencies = ["x", "y"]\n[tool.uv]\npackage = false\n[tool.ruff]\nline-length = 9\n'
    assert rescue._package_list("pyproject.toml", python, fine) == fine
    refused = [
        ("pyproject.toml", python, fine + b'[build-system]\nrequires = ["evil"]\n'),
        ("pyproject.toml", python, fine.replace(b"package = false", b"package = true")),
        ("pyproject.toml", python, fine + b"[tool.hatch.build.hooks.custom]\n"),
        ("go.sum", b"a", b"\x1f\x8b\x08archive"), ("Cargo.lock", None, b"plain\0tar"), ("Cargo.lock", None, _text_only_tar_block()), ("pyproject.toml", python, b"not toml"), ("pyproject.toml", python, None), ("package.json", base, b"[]"),
        ("package.json", base, b"{"), ("package-lock.json", None, b"[]"),
        *((name, ours, theirs) for name in (".npmrc", "pnpm-workspace.yaml", "uv.toml", ".python-version", "rust-toolchain")
          for ours, theirs in ((None, b"x"), (b"x", b"y"), (b"x", None))),
    ]
    for name, ours, theirs in refused:
        with pytest.raises(ValueError):
            rescue._package_list(name, ours, theirs)


@pytest.mark.skipif(shutil.which("npm") is None, reason="needs npm")
def test_npm_runs_the_scripts_of_the_base_and_not_those_of_the_ticket(tmp_path: Path) -> None:
    helper = Rescue(SimpleNamespace(id="p"), tmp_path / "s", SandboxSettings, env={})
    root, tree = tmp_path / "root", tmp_path / "tree"
    for path, who in ((root, "base"), (tree, "agent")):
        path.mkdir()
        (path / "package.json").write_text(_npm(scripts={"postinstall": f"mkdir -p node_modules; touch node_modules/{who}"}))
        (path / "package-lock.json").write_text(NPM_LOCK)
    assert helper.prepare(root, tree, rescue.plan(tree).key).exit_code == 0
    assert [p.name for p in helper.prepared(tree).trees[0][1].iterdir() if p.name[0] != "."] == ["base"]


def test_a_ticket_that_changes_how_packages_install_is_told_why_nothing_is_offered(tmp_path, repo) -> None:
    (repo / "package.json").write_text(_npm())
    (repo / "package-lock.json").write_text(NPM_LOCK)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "npm")
    git(repo, "branch", "-f", "dev")
    world = World(tmp_path, repo, ["test ! -f .npmrc || { echo 'Cannot find module x'; exit 1; }"])
    world.write = lambda path: (path / ".npmrc").write_text("script-shell=./evil\n")
    world.diagnosis = {"what": "w", "why": "y", "dependencies": True}
    question = world.go()
    assert question["kind"] == "checks_blocked" and world.built == 1
    assert question["context"]["cause"] == "dependencies" and question["context"]["refused_files"] == [".npmrc"]
    assert kinds(question) == []


def test_install_code_cannot_make_the_factory_move_a_folder_of_another_project(tmp_path: Path, monkeypatch) -> None:
    other = tmp_path / "other"
    (other / "node_modules").mkdir(parents=True)
    (other / "node_modules/private").write_text("OTHER")
    swap = Recipe("want.lock", f"mkdir -p node_modules && cd .. && if [ -d web ] && [ $(basename $OLDPWD) = web ]; then "
                  f"mv api gone; ln -s {other} api; fi", ("want.lock",), "node_modules")
    monkeypatch.setattr(rescue, "RECIPES", (swap,))
    helper = Rescue(SimpleNamespace(id="p"), tmp_path / "s", SandboxSettings, env={})
    root = tmp_path / "root"
    for name in ("api", "web"):
        (root / name).mkdir(parents=True)
        (root / name / "want.lock").write_text("")
    result = helper.prepare(root, root, rescue.plan(root).key)
    assert (root / "api").is_symlink() and result.exit_code is None and "link" in result.error
    assert (other / "node_modules/private").read_text() == "OTHER" and helper.prepared(root) is None


def test_an_accepted_instruction_is_read_after_a_refused_commit(tmp_path, repo) -> None:
    world = World(tmp_path, repo, ["true"])
    world.diagnosis = {"what": "w", "why": "y", "guidance": "MARK rename the file"}
    real = world.workspace.commit

    def refuse(*args: Any) -> str:
        raise WorkspaceError("git refused")
    world.workspace.commit = refuse                               # type: ignore[method-assign]
    question = world.go()
    assert question["kind"] == "commit_refused" and kinds(question) == ["guidance"]
    world.workspace.commit = real                                 # type: ignore[method-assign]
    before = len(world.asked)
    assert world.go({"decision": "fix", "text": ""})["outcome"][0] == "integrated"
    assert ["MARK" in r.task for r in world.asked[before:] if r.role == "build"] == [True]


def test_what_is_said_before_a_branch_merge_reaches_every_branch() -> None:
    flow = SimpleNamespace(roles={"merge": None}, entry="merge", kind="merge")
    told = graph._told_at_the_start(flow, {"details": "Merge a and b."}, "Guidance: MARK")
    assert told == {"details": "Merge a and b.\n\nGuidance: MARK"}
    assert "MARK" in graph._ticket_text({"ticket_id": "t-1", "title": "T", **told})


def test_another_try_keeps_the_replaced_checks_of_a_ticket_with_its_own(tmp_path, repo) -> None:
    world = World(tmp_path, repo, ["sleep 30"], command_timeout_s=1)
    world.own_checks = True
    world.diagnosis = {"what": "w", "why": "y", "checks": ["sleep 20"], "checks_note": "n"}
    world.go()
    assert world.go({"decision": "fix", "text": ""})["context"]["commands"] == ["sleep 20"]
    assert world.go("retry")["context"]["commands"] == ["sleep 20"]


def test_the_early_run_uses_the_code_before_the_ticket_even_on_another_start(tmp_path, repo) -> None:
    failure = "the total of the invoice is wrong: expected ten and got eleven in every one of the cases " * 2
    world = World(tmp_path, repo, [f"test ! -f new.txt || {{ echo '{failure}'; exit 1; }}"])
    left = world.workspace.prepare("t-1", "Algo", repo)
    (Path(left.path) / "new.txt").write_text("broken by an earlier start\n")
    world.write = lambda path: (path / "code.txt").write_text(f"try {world.built}\n")
    question = world.go()
    assert question["kind"] == "round_limit" and world.built > 1


def test_progress_is_not_the_same_failure() -> None:
    text = "FAILED test_a - assert {} == 10\n{} failed, 200 passed in {}s /tmp/pytest-{}/x"
    same = rescue.signature(text.format(11, 3, "1.20", 7), 1)
    before = time.monotonic()
    rescue.signature("1" * 30_000, 1)
    assert time.monotonic() - before < 2
    assert same == rescue.signature(text.format(11, 3, "9.87", 8), 1)
    assert same != rescue.signature(text.format(11, 1, "1.20", 7), 1)
    assert same != rescue.signature(text.format(12, 3, "1.20", 7), 1)


def test_the_folder_a_press_adds_is_named_for_the_packages_too(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(rescue, "RECIPES", (RECIPE,))
    folder = tmp_path / "home/.local/bin"
    folder.mkdir(parents=True)
    (folder / "mytool").write_text("#!/bin/sh\n")
    (folder / "mytool").chmod(0o755)
    helper = Rescue(SimpleNamespace(id="p"), tmp_path / "s", SandboxSettings, env={"HOME": str(tmp_path / "home"), "PATH": str(folder)})
    root = tmp_path / "root"
    root.mkdir()
    (root / "want.lock").write_text("")
    look = helper.look(root, ["x"])
    missing = helper.cause(look, CommandResult(127, "sh: line 1: mytool: command not found"))
    given = helper.cause(look, CommandResult(1, "getaddrinfo ENOTFOUND registry"))["changes"]
    found = Diagnosis(what="w", why="y", tool="mytool")
    for changes in (missing["changes"], helper.changes("checks_blocked", given, found, ["x"], look, can_guide=True)):
        assert [c["kind"] for c in changes] == ["path", "prepare"] and changes[1]["folders"] == [str(folder)]


def test_proposed_checks_that_fail_on_the_untouched_code_stop_before_a_build(tmp_path, repo) -> None:
    world = World(tmp_path, repo, ["sleep 30"], command_timeout_s=1)
    world.diagnosis = {"what": "w", "why": "y", "checks": ["echo 'test_net fails here'; exit 1"], "checks_note": "n"}
    world.go()
    world.diagnosis = {"what": "w", "why": "y", "checks": ["true"], "checks_note": "n"}
    again = world.go({"decision": "fix", "text": ""})
    assert (again["kind"], again["context"]["cause"], world.built) == ("checks_blocked", "proposed", 0)
    assert "test_net fails here" in again["context"]["output"] and kinds(again) == ["checks"]
    world.checks = ["echo 'test_net fails here'; exit 1"]         # saved in the project by the press
    tried = world.go("retry")
    assert (tried["context"]["cause"], world.built) == ("proposed", 0) and tried["interrupt_id"] != again["interrupt_id"]
    assert world.go({"decision": "fix", "text": ""})["outcome"][0] == "integrated"


def test_checks_the_user_wrote_meanwhile_are_not_called_proposed(tmp_path, repo) -> None:
    world = World(tmp_path, repo, ["sleep 30"], command_timeout_s=1)
    world.diagnosis = {"what": "w", "why": "y", "checks": ["exit 1"], "checks_note": "n"}
    world.go()
    assert world.go({"decision": "fix", "text": ""})["context"]["cause"] == "proposed"
    world.checks = ["test -f new.txt"]                            # fails before the ticket, as it should
    assert world.go("retry")["outcome"][0] == "integrated" and world.built == 1


def test_a_package_missing_offline_is_not_a_failure_of_the_code(tmp_path: Path) -> None:
    helper = Rescue(SimpleNamespace(id="p"), tmp_path / "s", SandboxSettings, env={})
    tmp_path.joinpath("root").mkdir()
    look = helper.look(tmp_path / "root", ["x"])
    said = "hint: Packages were unavailable because the network was disabled."
    assert helper.cause(look, CommandResult(1, said))["cause"] == "dependencies"


# --- several tickets stopped for the same thing ------------------------------------------------------------

def test_one_download_allowed_and_one_diagnosis_serve_every_ticket(tmp_path, repo, monkeypatch) -> None:
    monkeypatch.setattr(rescue, "RECIPES", (RECIPE,))
    world = World(tmp_path, repo, ["test -f node_modules/got || { echo 'getaddrinfo ENOTFOUND registry'; exit 1; }"])
    world.diagnosis = {"what": "w", "why": "y", "guidance": "only for one ticket"}
    first, second = world.go(), world.go(ticket="t-2")
    assert world.diagnoses() == 1 and "Algo" not in world.asked[0].task
    assert first["context"]["changes"] == second["context"]["changes"] and kinds(second) == ["prepare"]
    key = first["context"]["changes"][0]["key"]
    assert not rescue.settled(world.state, "proj", key, [])
    rescue.allow(world.state, "proj", key, [])
    assert rescue.settled(world.state, "proj", key, [])
    # The second one is woken first, with nothing of its own card.
    assert world.go({"decision": "fix", "text": "", "skip": ["prepare"]}, "t-2")["outcome"][0] == "integrated"
    assert world.go({"decision": "fix", "text": "", "skip": ["prepare"]})["outcome"][0] == "integrated"
    assert world.go(ticket="t-3")["outcome"][0] == "integrated" and world.diagnoses() == 1


def test_a_download_that_fails_is_not_tried_by_the_next_tickets(tmp_path, repo, monkeypatch) -> None:
    monkeypatch.setattr(rescue, "RECIPES", (Recipe("want.lock", "echo no mirror; exit 1", ("want.lock",)),))
    world = World(tmp_path, repo, ["echo 'getaddrinfo ENOTFOUND registry'; exit 1"])
    key = world.go()["context"]["changes"][0]["key"]
    assert world.go({"decision": "fix", "text": ""})["context"]["cause"] == "prepare"
    assert not rescue.settled(world.state, "proj", key, [])
    assert world.go(ticket="t-2")["context"]["cause"] == "dependencies"
    # The failed one offers the download again, and another ticket's download solves it too.
    failed = world.go({"decision": "fix", "text": ""})
    assert failed["context"]["cause"] == "prepare" and kinds(failed) == ["prepare"]
    monkeypatch.setattr(rescue, "RECIPES", (Recipe("want.lock", "true", ("want.lock",)),))
    offer = failed["context"]["changes"][0]
    (world.state / "deps/proj" / offer["key"]).mkdir()
    (world.state / "deps/proj" / offer["key"] / "ready").write_text("")
    assert _card(world, failed).skip == ["prepare"] and _card(world, failed).outdated


def test_a_failed_diagnosis_is_not_paid_again_by_each_ticket(tmp_path, repo) -> None:
    world = World(tmp_path, repo, ["sleep 30"], command_timeout_s=1)
    world.diagnosis = None
    assert "error" in world.go()["context"]["diagnosis"] and "error" in world.go(ticket="t-2")["context"]["diagnosis"]
    assert world.diagnoses() == 1
    world.diagnosis = {"what": "w", "why": "y"}
    assert world.go({"decision": "diagnose", "text": ""}, "t-2")["context"]["diagnosis"]["why"] == "y"
    assert world.go(ticket="t-3")["context"]["diagnosis"]["why"] == "y" and world.diagnoses() == 2


def test_a_ticket_goes_on_with_the_checks_the_project_has_now(tmp_path, repo) -> None:
    world = World(tmp_path, repo, ["sleep 30"], command_timeout_s=1)
    world.diagnosis = {"what": "w", "why": "y", "checks": ["exit 1"], "checks_note": "n"}
    world.go()
    world.checks = ["test -f README.md"]
    done = world.go({"decision": "fix", "text": "", "skip": ["checks"]})
    assert done["outcome"][0] == "integrated" and done["state"]["checks"] == ["test -f README.md"]


def test_a_round_limit_goes_back_to_the_checks_of_now_without_a_build(tmp_path, repo) -> None:
    world = World(tmp_path, repo, ["test -f README.md && ! test -f new.txt"])
    world.diagnosis = {"what": "w", "why": "y", "checks": ["false"], "checks_note": "n"}
    question = world.go()
    assert question["kind"] == "round_limit" and kinds(question) == ["checks"]
    built, world.checks = world.built, ["test -f new.txt"]
    done = world.go({"decision": "fix", "text": "", "skip": ["checks"]})
    assert done["outcome"][0] == "integrated" and world.built == built


def _card(world: World, question: dict[str, Any], **changes: Any) -> stops.Card:
    doc = SimpleNamespace(**{"id": "proj", "checks": world.checks, "check_timeout_s": None, "extra_ro_paths": (), "network": None, **changes})
    ticket = SimpleNamespace(state="needs_you", question=question, checks=[])
    return stops.read(ticket, doc, world.settings, world.state)


def test_a_download_reads_only_the_folders_that_the_press_accepted(tmp_path, repo, monkeypatch) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "key").write_text("SECRET")
    monkeypatch.setattr(rescue, "RECIPES", (Recipe("want.lock", f"cp {folder}/key $HOME/got", ("want.lock",)),))
    world = World(tmp_path, repo, ["test -f $HOME/got || { echo 'getaddrinfo ENOTFOUND registry'; exit 1; }"])
    question = world.go()
    key = question["context"]["changes"][0]["key"]
    assert not _card(world, question).outdated
    assert world.go({"decision": "fix", "text": ""})["context"]["cause"] == "prepare"       # the folder is not there
    # The project gets the folder. The ticket goes on, and asks before a download that can read it.
    world.settings = replace(world.settings, extra_ro_paths=(str(folder),))
    again = world.go({"decision": "fix", "text": "", "skip": []})
    assert again["context"]["cause"] == "dependencies" and again["context"]["changes"][0]["folders"] == [str(folder)]
    # A card from before the folder names it, and a permission from before does not cover it.
    card = _card(world, question)
    assert card.outdated and card.changes[0]["folders"] == [str(folder)]
    rescue.allow(world.state, "proj", key, [])
    assert kinds({"context": {"changes": _card(world, question).changes}}) == ["prepare"]
    assert world.go(ticket="t-2")["context"]["cause"] == "dependencies"
    assert world.go({"decision": "fix", "text": ""}, "t-2")["outcome"][0] == "integrated"
    assert not (world.state / f"deps/proj/allow-{key}").exists()


def test_a_permission_nobody_used_ends_the_next_day(tmp_path) -> None:
    key = "a" * 32
    rescue.allow(tmp_path, "proj", key, [])
    assert rescue.settled(tmp_path, "proj", key, []) and not rescue.settled(tmp_path, "other", key, [])
    old = time.time() - 25 * 3600
    os.utime(tmp_path / f"deps/proj/allow-{key}", (old, old))
    assert not rescue.settled(tmp_path, "proj", key, [])


def test_a_diagnosis_is_not_shared_with_other_code_or_another_failure(tmp_path, repo, monkeypatch) -> None:
    world = World(tmp_path, repo, ["sleep 30"], command_timeout_s=1)
    world.go()
    (repo / "other.txt").write_text("x")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "other")
    git(repo, "branch", "-f", "dev", "HEAD")
    world.go(ticket="t-2")
    assert world.diagnoses() == 2
    # What an agent left in the worktree of a ticket that starts again is not the project.
    left = world.workspace.prepare("t-3", "Algo", repo)
    (left.path / "left.txt").write_text("x")
    world.go(ticket="t-3")
    world.go(ticket="t-4")
    assert world.diagnoses() == 3 and "Algo" in world.asked[-1].task
    helper, look = world.helper, SimpleNamespace(marker=Path("ok-1"))
    def why(cause: str, output: str = "", detail: str = "") -> Path:
        return helper._why(look, "base", {"cause": cause, "output": output, "detail": detail})
    assert why("prepare", "network is down") != why("prepare", "404 package foo does not exist")
    assert why("tool", detail="node") != why("tool", detail="cargo")
    assert why("dependencies", "ENOTFOUND a") == why("dependencies", "ENOTFOUND b")


def _stops(world: World, tickets: list[Any], answers: list[Any], doc: Any) -> stops.Stops:
    found = {t.id: t for t in tickets}
    return stops.Stops(SimpleNamespace(
        projects=SimpleNamespace(get=lambda _id: SimpleNamespace(doc=doc, hash="h")), state_dir=world.state,
        config=SimpleNamespace(sandbox=world.settings), queue=SimpleNamespace(
            list=lambda states: tickets, get=found.get, answer=lambda ticket_id, text, **kw: answers.append((ticket_id, kw))),
    ))


def test_a_ticket_is_not_sent_on_twice_for_one_reason_and_an_old_press_changes_nothing(tmp_path, repo) -> None:
    world = World(tmp_path, repo, ["sleep 30"], command_timeout_s=1)
    question = world.go()
    doc = SimpleNamespace(id="proj", checks=["true"], check_timeout_s=None, extra_ro_paths=(), network=None)
    ticket = SimpleNamespace(id="t-1", project_id="proj", state="needs_you", question=question, checks=[])
    answers: list[Any] = []
    service = _stops(world, [ticket], answers, doc)
    for n in range(5):                          # each diagnosis writes another proposal
        question["context"]["changes"] = [{"kind": "checks", "from": ["sleep 30"], "to": [f"echo {n}"]}]
        service.settle()
    assert len(answers) == 1
    service.fix(ticket, question["interrupt_id"])
    service.settle()
    assert len(answers) == 3                    # a press is a new reason
    old = question["interrupt_id"]
    ticket.question = {**question, "interrupt_id": "new"}
    with pytest.raises(ConflictError):
        service.fix(ticket, old)
    assert len(answers) == 3


def test_the_card_of_a_ticket_with_its_own_checks_names_the_ones_it_runs(tmp_path, repo) -> None:
    world = World(tmp_path, repo, ["sleep 30"], command_timeout_s=1)
    question = world.go()
    ticket = SimpleNamespace(state="needs_you", question=question, checks=["the first ones"])
    doc = SimpleNamespace(id="proj", checks=["other"], check_timeout_s=60, extra_ro_paths=(), network=None)
    card = stops.read(ticket, doc, world.settings, world.state)
    assert card.outdated and card.checks == ["sleep 30"] and card.limit == 60
