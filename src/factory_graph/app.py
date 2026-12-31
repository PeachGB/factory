"""The only place that wires implementations together."""
from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

# Must happen before langgraph is imported (graph imports langgraph).
os.environ["LANGCHAIN_TRACING_V2"] = "false"
os.environ["LANGSMITH_TRACING"] = "false"
os.environ["LANGCHAIN_TRACING"] = "false"

from langgraph.checkpoint.memory import InMemorySaver

from . import graph, proc
from . import config as config_module
from .config import Config, advice_prompt, load, load_prompt
from .contracts import (
    OUTPUT_MODELS,
    Access,
    Advice,
    Checks,
    CommandResult,
    DiffResult,
    Harness,
    HarnessDeps,
    ModelRef,
    NullChanges,
    NullRecorder,
    Output,
    Progress,
    RoleRequest,
    RoleResult,
    Status,
    Usage,
    Workspace,
    WorkspaceError,
    WorkspaceInfo,
)
from .fake_workspace import FakeWorkspace
from .gitflow import GitWorkspace
from .harness import claude_code as claude_code_module
from .harness.demo import DemoHarness
from .harness.fake import FakeHarness
from .harness.fallback import FallbackHarness
from .harness.registry import build_harnesses, load_harness
from .keys import KeyStore, load_keys
from .queue import Change, Ticket, TicketQueue
from .rescue import Rescue
from .runlog import Recorder
from .sandbox import SandboxRunner, SandboxSettings
from .secrets import SecretStore
from .watch import ADVICE_TIMEOUT_S, ADVICE_TURNS, Watch


class AppError(RuntimeError):
    """Wiring or configuration error raised before work is claimed."""


_ACCESS_RANK = {Access.READ: 0, Access.VERIFY: 1, Access.WRITE: 2}


def _access_rank(access: Any) -> int:
    try:
        return _ACCESS_RANK[Access(access)]
    except (ValueError, KeyError):
        return 2


def resolve_git_repo(repo: str | Path) -> str:
    """Return the absolute real path of a git work tree or raise AppError."""
    raw = os.fspath(repo)
    try:
        raw = config_module.expand_repo_path(raw)
    except ValueError as exc:
        raise AppError(str(exc)) from None
    real = os.path.realpath(raw)
    if not os.path.isdir(real):
        raise AppError(f"not a git work tree: {raw}")
    git = shutil.which("git")
    if not git:
        raise AppError("git is not available")
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
    }
    try:
        result = proc.run(
            [git, "-C", real, "rev-parse", "--is-inside-work-tree"],
            env=env, timeout_s=10.0, max_output=4096,
        )
    except OSError as exc:
        raise AppError(f"not a git work tree: {raw}") from exc
    output = result.stdout.decode("utf-8", "replace").strip()
    if result.timed_out or result.exit_code != 0 or output != "true":
        raise AppError(f"not a git work tree: {raw}")
    return real


class _TrackingWorkspace:
    """Delegates Workspace calls and remembers prepared worktrees for harness callbacks.

    The members of a group share it from their threads. GitWorkspace keeps state during a call, so calls
    take turns. An export only locks while it is made and removed: a member that runs the tests for
    minutes must not stop the others from reading the diff.
    """

    def __init__(self, inner: Workspace) -> None:
        self.inner = inner
        self._lock = threading.RLock()
        self._prepared: dict[Path, tuple[WorkspaceInfo, Path]] = {}

    def prepare(self, ticket_id: str, title: str, repo: Path) -> WorkspaceInfo:
        with self._lock:
            info = self.inner.prepare(ticket_id, title, repo)
            self._prepared[Path(info.path)] = (info, Path(repo))
            return info

    def lookup(self, cwd: Path | str) -> tuple[WorkspaceInfo, Path] | None:
        key = Path(cwd)
        found = self._prepared.get(key)
        if found is not None:
            return found
        try:
            return self._prepared.get(key.resolve())
        except OSError:
            return None

    @contextmanager
    def export(self, ws: WorkspaceInfo, tree: str) -> Iterator[Path]:
        with self._lock:
            manager = self.inner.export(ws, tree)
            path = manager.__enter__()
        try:
            yield path
        finally:
            with self._lock:
                manager.__exit__(None, None, None)

    def __getattr__(self, name: str) -> Any:
        value = getattr(self.inner, name)
        if not callable(value):
            return value

        def locked(*args: Any, **kwargs: Any) -> Any:
            with self._lock:
                return value(*args, **kwargs)
        return locked

    def abort_merge(self, ws: WorkspaceInfo):
        abort = getattr(self.inner, "abort_merge", None)
        if callable(abort):
            with self._lock:
                return abort(ws)
        return None

    def secure_ticket(self, ticket_id: str) -> tuple[str, ...]:
        secure = getattr(self.inner, "secure_ticket", None)
        if callable(secure):
            with self._lock:
                return tuple(secure(ticket_id) or ())
        return ()

    def cleanup_exports(self) -> tuple[str, ...]:
        cleanup = getattr(self.inner, "cleanup_exports", None)
        if callable(cleanup):
            with self._lock:
                return tuple(cleanup() or ())
        return ()

    def merge_integration(self, ws: WorkspaceInfo):
        with self._lock:
            return self.inner.merge_integration(ws)


class _QueueChanges:
    """The `changes` rows of a ticket, as the engine sees them."""

    def __init__(self, queue: TicketQueue) -> None:
        self.queue = queue

    def pending(self, ticket_id: str) -> Sequence[Change]:
        return self.queue.pending_changes(ticket_id)

    def move(self, ticket_id: str, change: Any) -> None:
        self.queue.add_change_ticket(ticket_id, int(change.id), str(change.text))


class _QueueFollowUps:
    def __init__(self, queue: TicketQueue) -> None:
        self.queue = queue

    def add(self, parent_id: str, key: str, title: str, details: str) -> str:
        return self.queue.add_followup(parent_id, key, title, details)


class _QueueSubtickets:
    """The ticket queue's subtickets, as the engine sees them."""

    def __init__(self, queue: TicketQueue) -> None:
        self.queue = queue

    def add(self, parent_id: str, key: str, title: str, details: str) -> str:
        return self.queue.add_subticket(parent_id, key, title, details)


class _MemoryFollowUps:
    def __init__(self) -> None:
        self.records: list[dict[str, str]] = []

    def add(self, parent_id: str, key: str, title: str, details: str) -> str:
        ticket_id = f"dry-followup-{len(self.records) + 1}"
        self.records.append({
            "parent_id": parent_id,
            "key": key,
            "title": title,
            "details": details,
            "ticket_id": ticket_id,
        })
        return ticket_id


class _MemorySubtickets:
    def __init__(self) -> None:
        self.records: list[dict[str, str]] = []

    def add(self, parent_id: str, key: str, title: str, details: str) -> str:
        ticket_id = f"dry-subticket-{len(self.records) + 1}"
        self.records.append({
            "parent_id": parent_id,
            "key": key,
            "title": title,
            "details": details,
            "ticket_id": ticket_id,
        })
        return ticket_id


def _has_nested_git(root: Path) -> bool:
    for folder, dirs, files in os.walk(root):
        if folder != str(root) and (".git" in dirs or ".git" in files):
            return True
    return False


class _NoChecks:
    def run(self, command: str, cwd: Path, access: Access, timeout_s: int) -> CommandResult:
        return CommandResult(
            exit_code=None, output="", error="checks are not available in a dry run",
        )


class _RoutingChecks:
    """The commands of the agents. The project's own checks do not pass here and keep their longer limit."""

    def __init__(self, app: App) -> None:
        self.app = app

    def run(
        self, command: str, cwd: Path, access: Access, timeout_s: int,
        on_output: Callable[[bytes], None] | None = None,
    ) -> CommandResult:
        limit = min(timeout_s, self.app.config.sandbox.agent_command_timeout_s)
        checks = self.app._checks_for_workspace(Path(cwd))
        if on_output is not None and isinstance(checks, SandboxRunner):
            return checks.run(command, cwd, access, limit, on_output=on_output)
        return checks.run(command, cwd, access, limit)


def _primary_ref(config: Config, role: str) -> ModelRef:
    role_config = config.roles[role]
    if not role_config.models:
        raise AppError(f"role {role!r} has no models")
    first = role_config.models[0]
    return ModelRef(provider=first.provider, model=first.model, effort=role_config.effort)


class App:
    def __init__(
        self,
        config: Config,
        state_dir: str | Path,
        *,
        harness: str | Harness | None = None,
        workspace: Workspace | None = None,
        checks: Checks | None = None,
        queue: TicketQueue | None = None,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], float] | None = None,
        key_stores: Sequence[KeyStore] = (),
        prompts: Mapping[str, str] | None = None,
        app_read: Callable[[Mapping[str, Any]], str] | None = None,
        rescue: Callable[[App], Rescue] | None = None,
    ) -> None:
        """`config.roles` is keyed by whatever the graph looks agents up by: the nine roles, or the nodes
        of a ticket's own pipeline (assignment.py), and then `prompts` has their instructions."""
        self.config = config
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        for name in ("sessions", "logs"):
            directory = self.state_dir / name
            directory.mkdir(mode=0o700, exist_ok=True)
            os.chmod(directory, 0o700)
        self.env = os.environ if env is None else env
        self.queue = queue
        self._clock = clock or time.monotonic
        self._checks_override = checks
        self._sandbox_cache: dict[str, SandboxRunner] = {}
        self.rescue = None if rescue is None else rescue(self)
        self.plain_dirs: set[Path] = set()      # folders a job reads that are no ticket's worktree
        self._last_trees: dict[Path, str] = {}

        self.secrets = SecretStore()
        key_names: set[str] = set()
        for provider in config.providers.values():
            if provider.api_key_env:
                key_names.add(provider.api_key_env)
            if provider.credentials == "sdk":
                key_names.update(("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"))
        self.secrets.take(sorted(key_names))
        missing = [name for name in sorted(key_names) if not self.secrets.has(name)]
        if key_stores and missing:
            for name, value in load_keys(missing, key_stores).items():
                self.secrets.put(name, value)
        self._recorder: Recorder | None = None

        inner = workspace or GitWorkspace(self.state_dir, config.git.integration_branch)
        self.workspace = _TrackingWorkspace(inner)
        self.follow_ups = (
            _QueueFollowUps(queue) if queue is not None else _MemoryFollowUps()
        )
        self.subtickets = (
            _QueueSubtickets(queue) if queue is not None else _MemorySubtickets()
        )
        self._harness_deps = HarnessDeps(
            state_dir=self.state_dir,
            secret=self.secrets.get,
            redact=self.secrets.redact,
            diff=self._harness_diff,
            checks=_RoutingChecks(self),
            progress=self._progress,
            app_read=app_read,
            tree=self._harness_tree,
            watch=Watch(
                after_s=config.harness.watch_after_s, ask=self._ask_advice, drop=self._drop_advice,
                offline=self._offline, changes=self._last_changes, redact=self.secrets.redact,
            ),
        )
        self._filter_harness, filter_providers = self._filter_for_harness(harness)
        self._providers = filter_providers
        self._provider_harnesses = self._build_provider_harnesses(harness)
        self._role_models = self._select_role_models(filter_providers)
        self._shared_down: dict[str, float] = {}
        self.role_harnesses = {
            role: self._chain(role, models) for role, models in self._role_models.items()
        }
        self.escalated_harnesses = {
            role: self._chain(role, (*stronger, *self._role_models[role]))
            for role, role_config in config.roles.items()
            if (stronger := self._usable(role_config.escalation, filter_providers))
        }
        self.primary_models = {
            role: ModelRef(
                models[0].provider,
                models[0].model,
                effort=config.roles[role].effort,
            )
            for role, models in self._role_models.items()
        }
        self._prompts = dict(prompts) if prompts is not None else {
            role: load_prompt(role) for role in config.roles
        }
        self._validate_access()

    def _filter_for_harness(
        self, harness: str | Harness | None,
    ) -> tuple[str | None, set[str] | None]:
        if not isinstance(harness, str) or harness in ("fake", "demo"):
            return None, None
        if harness not in self.config.harnesses:
            return None, None
        used = {
            name
            for name, provider in self.config.providers.items()
            if provider.harness == harness
        }
        if used:
            return harness, used
        return None, None

    @staticmethod
    def _usable(models: Sequence[ModelRef], providers: set[str] | None) -> tuple[ModelRef, ...]:
        return tuple(m for m in models if providers is None or m.provider in providers)

    def _select_role_models(
        self, filter_providers: set[str] | None,
    ) -> dict[str, tuple[ModelRef, ...]]:
        result: dict[str, tuple[ModelRef, ...]] = {}
        for role, role_config in self.config.roles.items():
            models = self._usable(role_config.models, filter_providers)
            if not models:
                if self._filter_harness is not None:
                    raise AppError(
                        f"harness {self._filter_harness!r} leaves role {role!r} "
                        "with no models"
                    )
                raise AppError(f"role {role!r} has no models")
            result[role] = models
        return result

    def _build_provider_harnesses(
        self, harness: str | Harness | None,
    ) -> dict[str, Harness]:
        providers = self.config.providers
        if harness is not None and not isinstance(harness, str):
            return {name: harness for name in providers}
        if harness == "fake":
            fake = FakeHarness()
            return {name: fake for name in providers}
        if harness == "demo":
            demo = DemoHarness(self._harness_deps)
            return {name: demo for name in providers}
        if harness is not None:
            if harness not in self.config.harnesses:
                raise AppError(f"unknown harness: {harness}")
            used = {
                name
                for name, provider in providers.items()
                if provider.harness == harness
            }
            if used:
                try:
                    return build_harnesses(self.config, self._harness_deps)
                except Exception as exc:
                    raise AppError(self.secrets.redact(
                        f"could not build harnesses: {type(exc).__name__}: {exc}"
                    )) from exc
            spec = self.config.harnesses[harness]
            result: dict[str, Harness] = {}
            for name, provider in providers.items():
                settings = {
                    key: value
                    for key, value in dict(provider).items()
                    if value is not None
                }
                settings["harness"] = harness
                try:
                    result[name] = load_harness(spec, name, settings, self._harness_deps)
                except Exception as exc:
                    raise AppError(self.secrets.redact(
                        f"harness {harness!r} failed for provider {name!r}: "
                        f"{type(exc).__name__}: {exc}"
                    )) from exc
            return result
        try:
            return build_harnesses(self.config, self._harness_deps)
        except Exception as exc:
            raise AppError(self.secrets.redact(
                f"could not build harnesses: {type(exc).__name__}: {exc}"
            )) from exc

    def _chain(self, role: str, models: Sequence[ModelRef]) -> Harness:
        chain: list[tuple[ModelRef, Harness]] = []
        for model in dict.fromkeys(models):
            harness = self._provider_harnesses.get(model.provider)
            if harness is None:
                raise AppError(
                    f"role {role!r} uses provider {model.provider!r} with no harness"
                )
            effort = self.config.roles[role].effort
            chain.append((ModelRef(provider=model.provider, model=model.model, effort=effort), harness))
        return FallbackHarness(
            chain,
            self.config.harness.max_handovers,
            self.config.harness.limit_cooldown_s,
            records_dir=self.state_dir / "handovers",
            redact=self.secrets.redact,
            down_until=self._shared_down,
            clock=self._clock,
            progress=self._progress,
        )

    def _validate_access(self) -> None:
        for role, role_config in self.config.roles.items():
            required = role_config.access
            for model in (*self._role_models[role], *self._usable(role_config.escalation, self._providers)):
                harness = self._provider_harnesses.get(model.provider)
                if harness is None:
                    raise AppError(
                        f"role {role!r} uses provider {model.provider!r} with no harness"
                    )
                try:
                    capabilities = harness.capabilities()
                except Exception as exc:
                    raise AppError(
                        f"harness for role {role!r} failed capabilities check: "
                        f"{type(exc).__name__}: {exc}"
                    ) from exc
                if not capabilities.enforces_access:
                    raise AppError(
                        f"harness for role {role!r} cannot enforce access "
                        f"{required.value!r}"
                    )
                max_access = getattr(capabilities, "max_access", Access.WRITE)
                if _access_rank(required) > _access_rank(max_access):
                    raise AppError(
                        f"role {role!r} requires access {required.value!r}, but "
                        f"harness for provider {model.provider!r} supports at most "
                        f"{Access(max_access).value!r}"
                    )

    def redact(self, text: str) -> str:
        return self.secrets.redact(text)

    @property
    def recorder(self) -> Recorder | NullRecorder:
        """Opened on first use: doctor and dry-run never write run records."""
        if self.queue is None:
            return NullRecorder()
        if self._recorder is None:
            self._recorder = Recorder(self.queue.db_path, self.secrets)
        return self._recorder

    def _progress(self, event: Progress) -> None:
        if self._recorder is not None:
            self._recorder.progress(event)

    def close(self) -> None:
        if self._recorder is not None:
            self._recorder.close()
            self._recorder = None

    def redact_obj(self, value: Any) -> Any:
        return self.secrets.redact_obj(value)

    def _repo_key(self, repo: str | None) -> str | None:
        if not repo:
            return None
        candidates = [str(repo)]
        try:
            candidates.append(os.path.realpath(str(repo)))
        except OSError:
            pass
        for candidate in candidates:
            if candidate in self.config.repos:
                return candidate
        return None

    def _sandbox_settings(self, repo: str | None) -> SandboxSettings:
        key = self._repo_key(repo)
        global_extra = tuple(self.config.sandbox.extra_ro_paths)
        if key is not None:
            repo_config = self.config.repos[key]
            network = (
                self.config.sandbox.network
                if repo_config.network is None
                else repo_config.network
            )
            extra_ro_paths = global_extra + tuple(repo_config.extra_ro_paths)
        else:
            network = self.config.sandbox.network
            extra_ro_paths = global_extra
        return SandboxSettings(
            mode=self.config.sandbox.mode,
            network=network,
            extra_ro_paths=extra_ro_paths,
            command_timeout_s=self.config.sandbox.command_timeout_s,
            max_output_chars=self.config.sandbox.max_output_chars,
        )

    def _sandbox_for_repo(self, repo: str | None) -> SandboxRunner:
        key = self._repo_key(repo)
        cache_key = key if key is not None else "<global>"
        runner = self._sandbox_cache.get(cache_key)
        if runner is None:
            runner = SandboxRunner(
                self._sandbox_settings(repo), self.state_dir, self.secrets.redact,
                prepared=None if self.rescue is None else self.rescue.prepared,
            )
            self._sandbox_cache[cache_key] = runner
        return runner

    def checks_for(self, repo: str | None) -> Checks:
        if self._checks_override is not None:
            return self._checks_override
        return self._sandbox_for_repo(repo)

    def checks_for_ticket(self, ticket: Ticket) -> list[str]:
        if ticket.checks:
            return list(ticket.checks)
        key = self._repo_key(ticket.repo)
        if key is not None:
            return list(self.config.repos[key].checks)
        return []

    def _checks_for_workspace(self, cwd: Path) -> Checks:
        found = self.workspace.lookup(cwd)
        repo = str(found[1]) if found is not None else None
        return self.checks_for(repo)

    def _harness_diff(self, cwd: Path, path: str | None) -> DiffResult:
        if Path(cwd) in self.plain_dirs:
            return DiffResult(files=(), text="")
        found = self.workspace.lookup(cwd)
        if found is None:
            raise WorkspaceError(f"workspace was not prepared for {cwd}")
        info, _repo = found
        return self.workspace.diff(
            info, path=path, max_chars=self.config.limits.max_diff_chars,
        )

    def _harness_tree(self, cwd: Path) -> str | None:
        """The worktree between two calls of its agent. A repository an agent made inside it (a test fixture) is
        left alone: a snapshot would move it away while the agent still works with it."""
        found = None if Path(cwd) in self.plain_dirs else self.workspace.lookup(cwd)
        if found is None or _has_nested_git(Path(found[0].path)):
            return None
        try:
            tree = self.workspace.snapshot(found[0])
        except WorkspaceError:
            return None
        self._last_trees[Path(cwd)] = tree
        return tree

    # --- for watch.py: these run while a command of the agent is still writing in its worktree ---

    def _offline(self, request: RoleRequest) -> bool:
        checks = self._checks_for_workspace(request.cwd)
        return isinstance(checks, SandboxRunner) and checks.mode == "required" and not checks.network

    def _last_changes(self, request: RoleRequest) -> str:
        found, tree = self.workspace.lookup(request.cwd), self._last_trees.get(Path(request.cwd))
        diff_tree = getattr(self.workspace.inner, "diff_tree", None)
        if found is None or tree is None or diff_tree is None:
            return ""
        diff = self.workspace.diff_tree(found[0], tree, max_chars=self.config.limits.max_diff_chars)
        # Hidden before cutting: half a key no longer matches.
        return "\n".join(diff.files[:100]) + "\n" + self.secrets.redact(diff.text)[:6_000]

    def _ask_advice(self, request: RoleRequest, session: str, task: str) -> Advice | None:
        roles = self.config.roles
        key = min(roles, key=lambda k: (k != "lead", roles[k].access is Access.WRITE))
        generation = re.search(r"-g(\d+)-", session)
        recorder = self.recorder        # this may outlive the app, which must not open another one
        recorder.run_started(
            key=session, ticket_id=request.ticket_id, generation=int(generation[1]) if generation else 0,
            node="diagnose", agent=None, role=None, round=0, tree=None,
        )
        result, advice = None, None
        with tempfile.TemporaryDirectory(prefix="factory-graph-advice-") as name:
            folder = Path(name).resolve()       # not the worktree, where the command is still running
            self.plain_dirs.add(folder)
            try:
                result = self.role_harnesses[key].run(RoleRequest(
                    ticket_id=request.ticket_id, role=key, instructions=advice_prompt(), task=task, cwd=folder,
                    access=Access.READ, output=Output.ADVICE, session_id=session, model=self.primary_models[key],
                    timeout_s=ADVICE_TIMEOUT_S, max_turns=ADVICE_TURNS,
                ))
                if result.status is Status.OK:
                    advice = Advice.model_validate(result.output)
            except Exception as exc:
                error: str | None = f"{type(exc).__name__}: no valid advice"
            else:
                error = None if advice is not None else result.error or "no valid advice"
            finally:
                self.plain_dirs.discard(folder)
        recorder.run_finished(
            session, state="failed" if advice is None else "ok", model=result.model if result else None,
            handovers=result.handovers if result else (), error=error,
            output=advice.model_dump(mode="json") if advice is not None else None,
            usage=result.usage if result else None,
        )
        return advice

    def _drop_advice(self, session: str) -> None:
        self.recorder.run_finished(session, state="interrupted", error="the command ended first")

    def prepare_workspace(
        self, ticket_id: str, title: str, repo: str | Path | None,
    ) -> WorkspaceInfo:
        if repo is None or not str(repo).strip():
            raise WorkspaceError("ticket has no repository")
        return self.workspace.prepare(ticket_id, title, Path(str(repo)))

    def graph_deps(
        self, ticket: Ticket, *, approval_required: Callable[[], bool] = lambda: False,
    ) -> graph.GraphDeps:
        return graph.GraphDeps(
            harness_for=lambda role: self.role_harnesses[role],
            model_for=lambda role: self.primary_models[role],
            prompt_for=lambda role: self._prompts[role],
            workspace=self.workspace,
            checks=self.checks_for(ticket.repo),
            follow_ups=self.follow_ups,
            limits=self.config.limits,
            check_timeout_s=self.config.sandbox.command_timeout_s,
            roles=self.config.roles,
            redact=self.redact,
            recorder=self.recorder,
            changes=NullChanges() if self.queue is None else _QueueChanges(self.queue),
            approval_required=approval_required,
            escalated_harness_for=self.escalated_harnesses.get,
            rescue=self.rescue,
            max_turn_continuations=self.config.harness.max_turn_continuations,
            subtickets=self.subtickets,
        )

    def sandbox_self_test(self) -> CommandResult:
        runner = SandboxRunner(
            self._sandbox_settings(None), self.state_dir, self.secrets.redact,
        )
        return runner.self_test()

    def preflight_sandbox(self) -> None:
        if self.config.sandbox.mode != "required":
            return
        result = self.sandbox_self_test()
        if result.exit_code == 0 and result.error is None:
            return
        detail = result.error or result.output or "sandbox self-test failed"
        raise AppError(self.secrets.redact(
            f"sandbox is required but unavailable: {detail}. "
            'Fix: install bubblewrap (bwrap), or set [sandbox] mode = "off" '
            "in your config to run commands unsandboxed."
        ))

    def preflight_git(self) -> None:
        status = self._git_status()
        if not status["ok"]:
            raise AppError(self.secrets.redact(f"git check failed: {status['detail']}"))

    def preflight(self) -> None:
        self.preflight_sandbox()
        self.preflight_git()

    def _git_status(self) -> dict[str, Any]:
        path = shutil.which("git")
        if not path:
            return {"ok": False, "detail": "git not found on PATH"}
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
        }
        try:
            result = proc.run(
                [path, "--version"], env=env, timeout_s=10.0, max_output=4096,
            )
        except OSError as exc:
            return {"ok": False, "detail": self.secrets.redact(
                f"git unavailable: {type(exc).__name__}"
            )}
        if result.timed_out:
            return {"ok": False, "detail": "git --version timed out"}
        if result.exit_code != 0:
            return {"ok": False, "detail": "git --version failed"}
        lines = (result.stdout + result.stderr).decode(
            "utf-8", "replace",
        ).strip().splitlines()
        detail = lines[0] if lines else "git available"
        match = re.search(r"git version (\d+)\.(\d+)", detail)
        if match is None:
            match = re.match(r"(\d+)\.(\d+)", detail.strip())
        if match is None:
            return {
                "ok": False,
                "detail": self.secrets.redact(
                    f"could not determine git version from: {detail}"
                ),
            }
        major, minor = int(match.group(1)), int(match.group(2))
        if (major, minor) < (2, 44):
            return {
                "ok": False,
                "detail": self.secrets.redact(
                    f"git version {major}.{minor} is too old; git >= 2.44 is "
                    "required (--attr-source and GIT_NO_LAZY_FETCH)"
                ),
            }
        return {"ok": True, "detail": self.secrets.redact(detail)}

    def claude_status(self, name: str) -> dict[str, Any]:
        provider = self.config.providers[name]
        binary = provider.binary or "claude"
        path = binary if os.path.isabs(binary) else shutil.which(binary)
        exists = bool(path and os.path.isfile(path) and os.access(path, os.X_OK))
        signed_in = False
        if exists and path:
            try:
                result = proc.run(
                    [str(path), "auth", "status", "--json"],
                    env=claude_code_module._filtered_env(),
                    cwd=self.state_dir,
                    timeout_s=10.0,
                    max_output=64_000,
                )
            except OSError:
                result = None
            if result is not None and result.exit_code == 0 and not result.timed_out:
                try:
                    parsed = json.loads(
                        result.stdout.decode("utf-8", "replace").strip() or "{}",
                    )
                except ValueError:
                    parsed = {}
                signed_in = (
                    isinstance(parsed, dict)
                    and parsed.get("loggedIn") is True
                    and parsed.get("authMethod") == "claude.ai"
                )
        return {
            "provider": name,
            "binary_exists": exists,
            "signed_in": signed_in,
        }

    def doctor_report(self) -> dict[str, Any]:
        sandbox_result = self.sandbox_self_test()
        sandbox_ok = sandbox_result.exit_code == 0 and sandbox_result.error is None
        sandbox_detail = (
            sandbox_result.output if sandbox_ok
            else self.secrets.redact(
                sandbox_result.error or sandbox_result.output or "self-test failed"
            )
        )
        keys = []
        for name, provider in self.config.providers.items():
            if provider.api_key_env:
                keys.append({
                    "provider": name,
                    "env": provider.api_key_env,
                    "status": "present" if self.secrets.has(provider.api_key_env) else "missing",
                })
        claude_providers = [
            self.claude_status(name)
            for name, provider in self.config.providers.items()
            if provider.harness == "claude-code"
        ]
        roles = [
            {
                "role": name,
                "models": [str(model) for model in role.models],
                "access": role.access.value,
                "output": role.output.value,
            }
            for name, role in self.config.roles.items()
        ]
        return {
            "git": self._git_status(),
            "sandbox": {
                "mode": self.config.sandbox.mode,
                "ok": sandbox_ok,
                "detail": sandbox_detail,
            },
            "keys": keys,
            "claude_code": claude_providers,
            "roles": roles,
        }


def _dry_run_build(workspace: FakeWorkspace) -> Callable[[Any], RoleResult]:
    def build(request: Any) -> RoleResult:
        workspace.touch()
        payload = {
            "summary": f"Dry-run change for {request.ticket_id}",
            "files_changed": ["dry-run.txt"],
            "checks_run": [],
            "risks": [],
            "follow_ups": [],
        }
        model = OUTPUT_MODELS[Output.REPORT]
        output = model.model_validate(payload).model_dump(mode="json")
        return RoleResult(
            status=Status.OK,
            text=payload["summary"],
            output=output,
            session_id=request.session_id,
            usage=Usage(),
            model=request.model.model,
        )
    return build


def dry_run(title: str, config: Config, *, details: str = "") -> dict[str, Any]:
    """Run the whole graph with a fake harness and in-memory workspace."""
    workspace = FakeWorkspace()
    fake = FakeHarness(script={("build", 0): _dry_run_build(workspace)})
    follow_ups = _MemoryFollowUps()
    subtickets = _MemorySubtickets()
    deps = graph.GraphDeps(
        harness_for=lambda role: fake,
        model_for=lambda role: _primary_ref(config, role),
        prompt_for=lambda role: load_prompt(role),
        workspace=workspace,
        checks=_NoChecks(),
        follow_ups=follow_ups,
        limits=config.limits,
        check_timeout_s=config.sandbox.command_timeout_s,
        roles=config.roles,
        redact=lambda text: text,
        subtickets=subtickets,
    )
    compiled = graph.build_graph(deps, InMemorySaver())
    state = graph.initial_state("dry-run", 0, title, details, "dry-run", [])
    config_data = graph.thread_config("dry-run", 0)
    result_state = compiled.invoke(state, config_data, durability="sync")
    outcome = graph.outcome(result_state)
    result = result_state.get("result") if isinstance(result_state, dict) else None
    status = "integrated" if outcome and outcome[0] == "integrated" else "failed"
    sha = outcome[1] if outcome and outcome[0] == "integrated" else None
    return {
        "status": status,
        "sha": sha,
        "result": result,
        "requests": len(fake.requests),
        "follow_ups": follow_ups.records,
        "subtickets": subtickets.records,
    }
