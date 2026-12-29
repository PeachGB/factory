"""Why a ticket stopped, and the changes that let it go on.

Two things only: tell "the code is wrong" from "the checks cannot run here", and turn a cause (or an agent's
diagnosis) into a closed list of changes that the user applies with one press. Nothing here applies a change
to the project: api/h_tickets.py does, after the press.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
import tomllib
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import _prompt_text, load_contract
from .contracts import CommandResult, Diagnosis
from .gitflow import _remove_tree
from .sandbox import Prepared, SandboxRunner

# The stops an agent looks into by itself. The rest of ON_REQUEST only when the user asks.
AUTOMATIC = frozenset({
    "checks_blocked", "check_unavailable", "round_limit", "conflict_limit", "no_changes", "retry",
    "invalid_verdict", "commit_refused", "blocked",
})
ON_REQUEST = AUTOMATIC | {"moved_limit", "integrate_error", "merge_stuck", "workspace_error"}

MIN_TIMEOUT_S = 10
MAX_TIMEOUT_S = 7200
PREPARE_TIMEOUT_S = 1800
KEEP_S = 14 * 24 * 3600
KEEP_WHY_S = 24 * 3600
KEEP_ALLOW_S = 24 * 3600
KEEP_ERROR_S = 30 * 60
MAX_MANIFEST = 32 * 1024 * 1024
MAX_FOLDERS = 5
_SKIP_DIRS = frozenset({"node_modules", ".git", ".venv", "venv", "target", "vendor", "dist", "build"})


@dataclass(frozen=True)
class Recipe:
    lock: str
    command: str
    manifests: tuple[str, ...]
    keeps: str | None = None        # a folder the command leaves in the project and the checks need


# The network is opened only for these commands: neither the repository nor an agent can write another one.
RECIPES = (
    Recipe("uv.lock", "uv sync --frozen", ("pyproject.toml", "uv.lock", "uv.toml", ".python-version")),
    Recipe("pnpm-lock.yaml", "pnpm install --frozen-lockfile",
           ("package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml", ".npmrc"), "node_modules"),
    Recipe("package-lock.json", "npm ci", ("package.json", "package-lock.json", ".npmrc"), "node_modules"),
    Recipe("Cargo.lock", "cargo fetch --locked", ("Cargo.toml", "Cargo.lock", "rust-toolchain.toml", "rust-toolchain")),
    Recipe("go.sum", "go mod download", ("go.mod", "go.sum")),
)


def _regular(path: Path) -> bytes | None:
    """The content of a plain file, or None. The folder may be an agent's: no links, no pipes."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MANIFEST:
                return None
            return handle.read(MAX_MANIFEST + 1)
    except OSError:
        return None


def _folders(root: Path) -> list[str]:
    """The project folder and what is up to two levels under it, as relative paths."""
    found, level = [""], [""]
    for _ in range(2):
        following = []
        for rel in level:
            try:
                names = sorted(e.name for e in os.scandir(root / rel) if e.is_dir(follow_symlinks=False))
            except OSError:
                continue
            following += [f"{rel}/{n}" if rel else n for n in names if n not in _SKIP_DIRS and not n.startswith(".")]
        found += following[:200]
        level = following[:200]
    return found


@dataclass(frozen=True)
class Plan:
    """What preparing the dependencies of one tree means."""
    steps: tuple[tuple[str, Recipe], ...]
    files: tuple[tuple[str, str], ...]          # relative path, hash of the content

    @property
    def command(self) -> str:
        return " && ".join(
            f"(cd {_quote(folder)} && {r.command})" if folder else r.command for folder, r in self.steps
        )

    @property
    def key(self) -> str:
        return hashlib.sha256(json.dumps([self.command, self.files]).encode()).hexdigest()[:32]


def _quote(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"


def plan(root: Path) -> Plan | None:
    """The lock files at the top of the project, or, without any there, those of its folders."""
    folders = _folders(root)
    steps: list[tuple[str, Recipe]] = []
    for folder in folders:
        if folder and steps and not steps[0][0]:
            break
        taken: set[str] = set()
        for recipe in RECIPES:
            kind = recipe.keeps or recipe.lock
            if kind not in taken and _regular(root / folder / recipe.lock) is not None:
                taken.add(kind)
                steps.append((folder, recipe))
    if not steps:
        return None
    steps = steps[:MAX_FOLDERS]
    names = {name for _f, r in steps for name in r.manifests}
    files = []
    for folder in folders:                       # members of a workspace count too
        for name in sorted(names):
            data = _regular(root / folder / name)
            if data is not None:
                files.append((f"{folder}/{name}" if folder else name, hashlib.sha256(data).hexdigest()))
    return Plan(tuple(steps), tuple(files))


# --- causes ----------------------------------------------------------------------------------------------

_NO_NETWORK = re.compile(
    r"temporary failure in name resolution|could not resolve host|name or service not known|getaddrinfo"
    r"|enotfound|eai_again|failed to lookup address|network is unreachable|dial tcp|no such host"
    r"|err_pnpm_no_offline|enotcached|unable to download|failed to download|network was disabled|--offline was specified|using offline mode",
    re.I,
)
_NO_PACKAGE = re.compile(
    r"modulenotfounderror|cannot find (?:module|package)|err_module_not_found|no module named"
    r"|node_modules missing|local package\.json exists, but node_modules missing", re.I,
)
_NO_TOOL = re.compile(
    r"^(?:/bin/sh: |sh: |bash: |/usr/bin/)?(?:line )?(?:\d+: )?(?:make: |env: )?[‘'\"]?([A-Za-z0-9._+-]{1,64})[’'\"]?"
    r": (?:command not found|not found|no such file or directory)\s*$", re.I | re.M,
)
_NESTED = re.compile(
    r"bwrap: .*(?:namespace|operation not permitted|permission denied)|unshare: .*operation not permitted"
    r"|cannot connect to the docker daemon|creating new namespace failed", re.I,
)


def _line(output: str, pattern: re.Pattern[str]) -> str:
    match = pattern.search(output)
    if match is None:
        return ""
    start = output.rfind("\n", 0, match.start()) + 1
    end = output.find("\n", match.end())
    return output[start:end if end >= 0 else len(output)].strip()[:400]


def signature(output: str, exit_code: int | None) -> str:
    """Two runs that failed the same way, whatever their times, addresses and temporary folders."""
    text = re.sub(
        r"export-[0-9a-f]+|0x[0-9a-fA-F]+|/tmp/\S+|(?<!\d)\d{4}-\d\d-\d\d|(?<!\d)\d+:\d\d(?::\d\d)?(?:\.\d+)?"
        r"|(?<!\d)\d+(?:\.\d+)?\s*(?:ms|s|secs?|seconds?|m|min|minutes?)\b", "#", output,
    )
    return hashlib.sha256(f"{exit_code}\n{text}".encode("utf-8", "replace")).hexdigest()


_OWN_SANDBOX = re.compile(rb"\b(?:bwrap|bubblewrap|unshare|docker|podman|qemu|testcontainers|sandbox)\w*", re.I)
_ONE_TEST = re.compile(rb"^\s*(?:async )?def test_|^\s*(?:it|test)(?:\.\w+)*\(|^\s*#\[(?:\w+::)?test\]|^func Test", re.M)


_SLOW = re.compile(
    rb"subprocess|Popen|child_process|os/exec|exec\.Command|Command::new|sleep\(|setTimeout|playwright|puppeteer|selenium"
)
SLOW_TEST_S, QUICK_TEST_S = 3.0, 0.2        # rough, and said to be so: only to choose a set that fits


def facts(root: Path) -> str:
    """What an agent would spend its turns counting: the tests of each file, about how long, and which need a sandbox."""
    found: list[tuple[float, str]] = []
    tests = seen = 0
    for folder, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.startswith("."))
        for name in sorted(names):
            rel = os.path.relpath(os.path.join(folder, name), root)
            if "test" not in rel.lower() and "spec" not in rel.lower():
                continue
            seen += 1
            data = _regular(Path(folder) / name) if seen <= 5000 else None
            if data is None or len(data) > 1_000_000 or not (count := len(_ONE_TEST.findall(data))):
                continue
            tests += count
            slow = _SLOW.search(data) is not None
            cost = count * (SLOW_TEST_S if slow else QUICK_TEST_S)
            words = sorted({w.decode().lower() for w in _OWN_SANDBOX.findall(data)})[:6]
            note = ("; starts programs or waits" if slow else "") + (f"; mentions {', '.join(words)}" if words else "")
            found.append((cost, f"- {json.dumps(rel, ensure_ascii=False)}: {count} tests, about {cost:.0f} s{note}"))
    if not found:
        return ""
    found.sort(key=lambda f: -f[0])
    return "\n".join((
        f"Counted by the factory: {tests} tests in {len(found)} files, about {sum(c for c, _ in found) / 60:.0f} min in all. "
        "The times are a guess from what each file starts, not a measurement; a parametrized test counts once and takes longer. "
        "A file that mentions a sandbox may only mention it.",
        *(line for _cost, line in found[:120]),
        *([f"- and {len(found) - 120} quicker files"] if len(found) > 120 else []),
    ))


def measured(output: str, limit: int) -> str:
    """How long the checks would take, from how far they got before the time limit."""
    done = [int(n) for n in re.findall(r"\[ *(\d{1,3})%\]", output) if 0 < int(n) < 100]
    if not done:
        return ""
    return (
        f"Measured: they had reached {done[-1]}% after {limit} s, so in all they need about "
        f"{limit * 100 / done[-1] / 60:.0f} min here. Trust this more than any guess."
    )


def find_tool(name: str, env: Mapping[str, str]) -> str | None:
    """The folder to show to the sandbox so that it has this tool, or None."""
    if not re.fullmatch(r"[A-Za-z0-9._+-]{1,64}", name) or name in (".", ".."):
        return None
    home = Path(os.path.realpath(env.get("HOME") or os.path.expanduser("~")))
    places = [Path(p) for p in (env.get("PATH") or "").split(":") if p.startswith("/")]
    places += [home / p for p in (".local/bin", ".cargo/bin", ".bun/bin", "go/bin", ".deno/bin")]
    places.append(Path("/usr/local/go/bin"))
    for pattern in (".nvm/versions/node/*/bin", ".local/share/mise/installs/*/*/bin", ".rustup/toolchains/*/bin"):
        places += sorted(home.glob(pattern), reverse=True)
    for place in places:
        found = place / name
        if not (found.is_file() and os.access(found, os.X_OK)):
            continue
        real = Path(os.path.realpath(found))
        folder = real.parent
        if str(folder).startswith(("/usr/", "/bin", "/sbin")) and not str(folder).startswith("/usr/local/go"):
            continue                                 # the sandbox has it already
        if real.name != name:
            # The link is what gives the tool its name; its folder only helps if the target is in it too.
            folder = Path(os.path.realpath(place))
            if folder != real.parent:
                continue
        if folder.name != "bin":
            continue
        root = folder.parent
        versioned = any(root.match(str(home / p)) for p in (
            ".nvm/versions/node/*", ".local/share/mise/installs/*/*", ".rustup/toolchains/*",
        )) or str(root) == "/usr/local/go"
        return str(root if versioned else folder)
    return None


@dataclass(frozen=True)
class Look:
    marker: Path
    known: str | None       # None: never seen to run here. "": they pass. Otherwise how the untouched code failed.
    wanted: Plan | None
    pending: bool           # there are dependencies to prepare
    changed: tuple[str, ...] = ()       # files about packages that the ticket changed
    refused: tuple[str, ...] = ()       # those that could run a command, so nothing is prepared


class Rescue:
    """One worker's view of its project. `project` is the document as it was when the worker started."""

    def __init__(
        self, project: Any, state_dir: Path, sandbox: Callable[[], Any], *, env: Mapping[str, str],
        checks: Sequence[str] | None = None,
        language: str = "es", redact: Callable[[str], str] = lambda text: text,
        valid_path: Callable[[str], bool] = lambda path: True,
    ) -> None:
        self.project = project
        self.language = language
        self.checks = None if checks is None else list(checks)      # the project's; None: the ticket has its own
        self._root = Path(state_dir) / "deps" / project.id
        self._state_dir = Path(state_dir)
        self._sandbox = sandbox
        self._env = env
        self._redact = redact
        self._valid_path = valid_path

    # --- prepared dependencies ---

    def _runner(self) -> SandboxRunner:
        return SandboxRunner(self._sandbox(), self._state_dir, self._redact)

    def _folder(self, key: str) -> Path:
        return self._root / key

    def _make_root(self) -> None:
        for folder in (self._root.parent, self._root):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)

    def prepared(self, cwd: Path) -> Prepared | None:
        """What the sandbox mounts, read-only, for a command in this folder."""
        if not self._root.is_dir():
            return None
        wanted = plan(cwd)
        if wanted is None:
            return None
        folder = self._folder(wanted.key)
        if not (folder / "ready").is_file():
            return None
        try:
            os.utime(folder / "ready")
        except OSError:
            pass
        trees = tuple(
            (rel, folder / "tree" / str(i)) for i, (rel, _name) in enumerate(_kept(wanted))
            if (folder / "tree" / str(i)).is_dir()
        )
        return Prepared(folder / "home", trees)

    def prepare(self, root: Path, tree: Path, key: str) -> CommandResult | None:
        """Run the known commands with network in `root`, the untouched code with the package lists of `tree`.

        Only for the key the user allowed. Returns None when there is nothing to do."""
        wanted = plan(tree)
        if wanted is None or wanted.key != key:
            return None
        final = self._folder(key)
        if (final / "ready").is_file():
            return None
        self._make_root()
        self._drop_old()
        lists, _changed, refused = _package_lists(tree, root, wanted)
        if refused:
            return CommandResult(exit_code=None, output="", error=f"the ticket changed {', '.join(refused)}")
        try:
            _write_lists(root, lists)
        except OSError as exc:
            return CommandResult(exit_code=None, output="", error=f"the package lists do not fit the base: {exc}")
        work = self._root / f".new-{uuid.uuid4().hex}"
        (work / "home").mkdir(mode=0o700, parents=True)
        try:
            result = self._runner().prepare(wanted.command, root, work / "home", PREPARE_TIMEOUT_S)
            if result.exit_code != 0:
                return result
            (work / "tree").mkdir(mode=0o700)
            for i, (rel, name) in enumerate(_kept(wanted)):
                made = root / rel / name
                if _through_link(root, f"{rel}/{name}" if rel else name):       # the install code could write there
                    return CommandResult(
                        exit_code=None, output=result.output, error=f"the installation replaced the folder {rel} with a link",
                    )
                try:
                    if stat.S_ISDIR(os.lstat(made).st_mode):
                        os.rename(made, work / "tree" / str(i))
                except OSError:
                    continue
            (work / "ready").write_text(wanted.command + "\n", "utf-8")
            if final.exists():
                _remove_tree(final)
            os.rename(work, final)
            return result
        finally:
            if work.exists():
                _remove_tree(work)

    def allowed(self, root: Path) -> str | None:
        """The key of this tree when the user already allowed its download, from this ticket or another one."""
        wanted = plan(root)
        if wanted is None or not _permitted(self._root, wanted.key, self._sandbox().extra_ro_paths):
            return None
        return wanted.key

    def used(self, key: str) -> None:
        """One permission is one download. Done, the packages are here; failed, the user is asked again."""
        (self._root / f"allow-{key}").unlink(missing_ok=True)

    def _drop_old(self) -> None:
        now = time.time()
        for path in self._root.iterdir():
            try:
                stamp = path / "ready" if path.is_dir() else path
                old = path.name.startswith(".new-") or now - stamp.lstat().st_mtime > KEEP_S
            except OSError:
                old = True
            if old:
                _remove_tree(path)

    # --- one diagnosis for all the tickets that stop for the same thing ---

    def _why(self, look: Look, base: str, context: Mapping[str, Any]) -> Path:
        """What stops a ticket before any build is about the project: this commit, settings and lock files."""
        cause = str(context.get("cause"))
        # Which package the checks miss first says nothing. Which tests fail does, and why a download failed.
        failed = signature(str(context.get("output") or ""), None) if cause in ("proposed", "prepare") else ""
        detail = str(context.get("detail") or "") if cause in ("tool", "prepare") else ""
        text = json.dumps([base, look.marker.name, cause, failed, detail, self.language])
        return self._root / f"why-{hashlib.sha256(text.encode()).hexdigest()[:32]}"

    def recall(self, look: Look, base: str, context: Mapping[str, Any]) -> dict[str, Any] | None:
        path = self._why(look, base, context)
        try:
            age = time.time() - path.stat().st_mtime
            found = json.loads(path.read_text("utf-8"))
            if "error" in found:
                return {"error": str(found["error"])} if age < KEEP_ERROR_S else None
            return Diagnosis.model_validate(found).model_dump(mode="json") if age < KEEP_WHY_S else None
        except (OSError, ValueError, TypeError):
            return None

    def keep(self, look: Look, base: str, context: Mapping[str, Any], found: Mapping[str, Any]) -> None:
        self._make_root()
        self._why(look, base, context).write_text(json.dumps(dict(found), ensure_ascii=False), "utf-8")

    # --- can the checks run here? ---

    def look(
        self, root: Path, checks: Sequence[str], base: Callable[[], AbstractContextManager[Path]] | None = None,
    ) -> Look:
        """Taken before the checks run: they may write in the folder. `base` gives the untouched code."""
        settings = self._sandbox()
        wanted = plan(root)
        ready = self.prepared(root) is not None
        text = json.dumps([
            list(checks), bool(settings.network), list(settings.extra_ro_paths), int(settings.command_timeout_s),
            None if wanted is None else wanted.key, ready,
        ])
        marker = self._root / f"ok-{hashlib.sha256(text.encode()).hexdigest()[:32]}"
        try:
            known = marker.read_text("utf-8")
        except OSError:
            known = None
        changed: list[str] = []
        refused: list[str] = []
        if wanted is not None and not ready and base is not None:
            with base() as untouched:
                _lists, changed, refused = _package_lists(root, Path(untouched), wanted)
        pending = wanted is not None and not ready and not refused
        return Look(marker, known, wanted, pending, tuple(changed), tuple(refused))

    def remember(self, look: Look, result: CommandResult | None = None) -> None:
        """The checks can run here. With `result`, that is how they fail on the untouched code."""
        self._make_root()
        failed = ""
        if result is not None:
            # A few words are not enough to say that two failures are the same one.
            failed = signature(result.output, result.exit_code) if len(result.output.strip()) >= 80 else "failed"
        look.marker.write_text(failed, "utf-8")

    def cause(self, look: Look, result: CommandResult) -> dict[str, Any] | None:
        """Why these checks cannot run here, with the changes that are certain. None: it is about the code."""
        if look.known is not None:              # they did run here with these same settings
            same = look.known and look.known == signature(result.output, result.exit_code)
            return {"cause": "same", "detail": "", "changes": []} if same and not result.timed_out else None
        output = f"{result.output or ''}\n{result.error or ''}"
        settings = self._sandbox()
        limit = int(settings.command_timeout_s)
        deps = self.offer(look)
        if result.timed_out:
            found = [] if limit >= MAX_TIMEOUT_S else [_timeout(limit, min(limit * 3, MAX_TIMEOUT_S))]
            return {"cause": "timeout", "detail": str(limit), "changes": found}
        if not settings.network and (line := _line(output, _NO_NETWORK)):
            return {"cause": "dependencies", "detail": line, "changes": deps}
        if (match := _NO_TOOL.search(output)) is not None:
            name = match.group(1)
            folder = self._tool_folder(name)
            if folder:
                return {"cause": "tool", "detail": name, "changes": seen_together([{"kind": "path", "tool": name, "to": folder}, *deps])}
            if deps or look.refused:
                return {"cause": "dependencies", "detail": match.group(0).strip(), "changes": deps}
            if result.exit_code == 127:
                return {"cause": "tool", "detail": name, "changes": []}
        if (deps or look.refused) and (line := _line(output, _NO_PACKAGE)):
            return {"cause": "dependencies", "detail": line, "changes": deps}
        if line := _line(output, _NESTED):
            return {"cause": "nested", "detail": line, "changes": []}
        return None

    def offer(self, look: Look) -> list[dict[str, Any]]:
        """The download of what is missing, for the user to allow."""
        if not look.pending or look.wanted is None:
            return []
        return [{
            "kind": "prepare", "to": look.wanted.command, "key": look.wanted.key,
            "files": [f for f, _h in look.wanted.files][:20],
            "changed": list(look.changed), "folders": list(self._sandbox().extra_ro_paths),
        }]

    def _tool_folder(self, name: str) -> str | None:
        folder = find_tool(name, self._env)
        if not folder or folder in self._sandbox().extra_ro_paths or not self._valid_path(folder):
            return None
        return folder

    @property
    def prompt(self) -> str:
        return load_contract().rstrip() + "\n\n" + _prompt_text("diagnose").lstrip()

    def settings_text(self) -> str:
        settings = self._sandbox()
        return "\n".join((
            f"Time limit of the checks: {int(settings.command_timeout_s)} s",
            f"Network for the checks: {'yes' if settings.network else 'no'}",
            f"Extra folders they can read: {', '.join(settings.extra_ro_paths) or 'none'}",
        ))

    # --- from a diagnosis to a list of changes ---

    def changes(
        self, kind: str, given: Sequence[Mapping[str, Any]], found: Diagnosis, checks: Sequence[str],
        look: Look | None, *, can_guide: bool,
    ) -> list[dict[str, Any]]:
        """What the agent proposed, checked and put into the closed list. What does not hold is left out."""
        result = [dict(c) for c in given]
        kinds = {c["kind"] for c in result}
        limit = int(self._sandbox().command_timeout_s)
        if kind == "no_changes" and found.already_done:
            return [{"kind": "close"}]
        if kind == "no_changes":                # the settings of the checks have no part in it
            found = found.model_copy(update={"dependencies": False, "tool": None, "checks": None, "timeout_s": None})
        if found.dependencies and "prepare" not in kinds and look is not None:
            result += self.offer(look)
        if found.tool and "path" not in kinds and (folder := self._tool_folder(found.tool)):
            result.insert(0, {"kind": "path", "tool": found.tool, "to": folder})
        proposed = [c.strip() for c in found.checks or [] if c.strip()]
        if proposed and proposed != list(checks) and all("\0" not in c for c in proposed):
            result = [c for c in result if c["kind"] != "timeout"]       # a faster check is the answer to the time
            result.append({"kind": "checks", "from": list(checks), "to": proposed})
        if found.timeout_s and limit < found.timeout_s <= MAX_TIMEOUT_S:
            result = [c for c in result if c["kind"] != "timeout"]
            result.append(_timeout(limit, int(found.timeout_s)))
        if found.guidance and found.guidance.strip() and can_guide:
            result.append({"kind": "guidance", "to": found.guidance.strip()})
        result = seen_together(result)
        # A hidden secret would come back as different text: such a change is not offered.
        return [c for c in result if self._redact(json.dumps(c, ensure_ascii=False)) == json.dumps(c, ensure_ascii=False)]


def seen_together(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The folder that this same press adds can be read by the packages too: the card has to name it."""
    added = [c["to"] for c in changes if c["kind"] == "path"]
    return [
        {**c, "folders": [*c["folders"], *(f for f in added if f not in c["folders"])]} if c["kind"] == "prepare" else c
        for c in changes
    ]


def _timeout(now: int, then: int) -> dict[str, Any]:
    return {"kind": "timeout", "from": now, "to": then}


def _kept(wanted: Plan) -> list[tuple[str, str]]:
    return [(folder, r.keeps) for folder, r in wanted.steps if r.keeps]


# What a ticket may bring to the step with network is which packages to install, and nothing that names a command.
_LISTS = frozenset({"uv.lock", "pnpm-lock.yaml", "Cargo.toml", "Cargo.lock", "go.mod", "go.sum"})
_NPM_SECTIONS = (
    "dependencies", "devDependencies", "optionalDependencies", "peerDependencies", "peerDependenciesMeta",
    "bundleDependencies", "bundledDependencies", "overrides", "resolutions",
)
_HARMLESS_TOOLS = frozenset({"ruff", "pytest", "mypy", "black", "coverage", "isort", "pyright", "pylint"})


def _package_list(name: str, ours: bytes | None, theirs: bytes | None) -> bytes | None:
    """The file to install from: the base's (`ours`) with the packages of the ticket's (`theirs`).

    ValueError when the ticket changed something in it that could run a command."""
    if theirs == ours:
        return theirs
    if theirs is not None and name in _LISTS:
        # Text only: under one of these names an archive could be installed as a package, with its scripts.
        if "\0" in theirs.decode("utf-8") or _has_tar_header(theirs):
            raise ValueError(name)
        return theirs
    if name == "package.json" and theirs is not None:
        mine, new = _table(json.loads(ours) if ours is not None else {}), _table(json.loads(theirs))
        kept = {k: v for k, v in mine.items() if k not in _NPM_SECTIONS}
        if ours is None:
            kept = {k: new[k] for k in ("name", "version") if k in new}
        return json.dumps({**kept, **{k: new[k] for k in _NPM_SECTIONS if k in new}}, indent=2).encode()
    if name == "package-lock.json" and theirs is not None:
        lock = _table(json.loads(theirs))
        _drop_scripts(lock)
        return json.dumps(lock, indent=2).encode()
    if name == "pyproject.toml" and theirs is not None and _builds(ours) == _builds(theirs):
        return theirs
    raise ValueError(name)


def _has_tar_header(data: bytes) -> bool:
    """Whether some block of 512 bytes carries its own checksum, as in a tar archive. A second barrier: archives have NUL bytes."""
    for start in range(0, len(data) - 511, 512):
        block = data[start:start + 512]
        written = re.match(rb"\s*([0-7]+)", block[148:156])
        if written and int(written.group(1), 8) == sum(block) - sum(block[148:156]) + 8 * 32:
            return True
    return False


def _table(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("not a table")
    return value


def _drop_scripts(lock: dict[str, Any]) -> None:
    """npm runs the `scripts` it finds in the entries of a lock file. npm itself never writes them."""
    lock.pop("scripts", None)
    for group in ("packages", "dependencies"):
        entries = lock.get(group)
        for entry in entries.values() if isinstance(entries, dict) else ():
            if isinstance(entry, dict):
                _drop_scripts(entry)


def _builds(data: bytes | None) -> list[Any]:
    """What decides how a Python project is built, and so what runs."""
    doc = tomllib.loads(data.decode("utf-8")) if data is not None else {}
    tools = {k: v for k, v in _table(doc.get("tool", {})).items() if k not in _HARMLESS_TOOLS}
    return [doc.get("build-system"), tools, _table(doc.get("project", {})).get("entry-points")]


def _through_link(root: Path, rel: str) -> bool:
    folder = root
    for part in Path(rel).parts[:-1]:
        folder = folder / part
        if folder.is_symlink():
            return True
    return False


def _package_lists(
    tree: Path, base: Path, wanted: Plan,
) -> tuple[dict[str, bytes | None], list[str], list[str]]:
    """What to write over the base before installing, which files the ticket changed, and which rule it out."""
    known = plan(base)
    names = sorted({n for p in (wanted, known) if p is not None for _f, r in p.steps for n in r.manifests})
    lists: dict[str, bytes | None] = {}
    changed: list[str] = []
    refused: list[str] = []
    for folder in sorted({*_folders(tree), *_folders(base)}):
        for name in names:
            rel = f"{folder}/{name}" if folder else name
            theirs = None if _through_link(tree, rel) else _regular(tree / rel)
            ours = None if _through_link(base, rel) else _regular(base / rel)
            if theirs == ours:
                continue
            changed.append(rel)
            if theirs is None and (name in _LISTS or name in ("package.json", "package-lock.json")):
                lists[rel] = None               # a folder or a package manager that the ticket removed
                continue
            try:
                lists[rel] = _package_list(name, ours, theirs)
            except (ValueError, RecursionError):
                refused.append(rel)
            if _through_link(base, rel) and rel not in refused:         # never write through a link of the repository
                refused.append(rel)
    return lists, changed, refused


def _write_lists(root: Path, lists: Mapping[str, bytes | None]) -> None:
    for rel, data in lists.items():
        path = root / rel
        if data is None:
            path.unlink(missing_ok=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        path.write_bytes(data)


def project_settings(project: Any) -> dict[str, Any]:
    """What a stop remembers of the project, besides the checks."""
    return {
        "check_timeout_s": getattr(project, "check_timeout_s", None),
        "extra_ro_paths": list(getattr(project, "extra_ro_paths", ())),
        "network": getattr(project, "network", None),
    }


def allow(state_dir: Path, project_id: str, key: str, folders: Sequence[str]) -> None:
    """The user pressed: these lock files may be downloaded, for every ticket of the project that has them,
    by packages that may read these folders."""
    if not re.fullmatch(r"[0-9a-f]{32}", key):
        raise ValueError("not a key")
    root = Path(state_dir) / "deps" / project_id
    for folder in (root.parent, root):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    (root / f"allow-{key}").write_text(json.dumps(list(folders)), "utf-8")


def _permitted(root: Path, key: str, folders: Sequence[str]) -> bool:
    """Whether the user allowed this download, not long ago, with every folder that it could read now."""
    marker = root / f"allow-{key}"
    try:
        accepted = json.loads(marker.read_text("utf-8"))
        fresh = time.time() - marker.stat().st_mtime < KEEP_ALLOW_S
    except (OSError, ValueError):
        return False
    return fresh and isinstance(accepted, list) and set(folders) <= set(accepted)


def settled(state_dir: Path, project_id: str, key: str, folders: Sequence[str]) -> bool:
    """Whether the download of a card needs no press any more: it is here, or it was allowed."""
    root = Path(state_dir) / "deps" / project_id
    return re.fullmatch(r"[0-9a-f]{32}", key) is not None and (
        (root / key / "ready").is_file() or _permitted(root, key, folders)
    )


def forget(state_dir: Path, project_id: str) -> None:
    folder = Path(state_dir) / "deps" / project_id
    if folder.is_dir():
        _remove_tree(folder)
