"""What the handlers of the API work with: one object per service, shared by all connections."""
from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import config as config_module
from .app import App
from .branchdesk import BranchDesk
from .bundle import BundleStore
from .docstore import Conflict, DocStore, atomic_write
from .integration import Integration
from .keys import KeyRing
from .mergeflow import MergeDesk
from .modellist import ModelList
from .providerusage import UsageList
from .projects import ProjectStore
from .queue import TicketQueue
from .stops import Stops
from .trial import Trials

CLAUDE_STATUS_S = 30.0


class Pinned(Exception):
    """Set in config.toml, which the app never writes."""

    def __init__(self, paths: list[str]) -> None:
        super().__init__("set in config.toml: " + ", ".join(paths))
        self.paths = paths


class Core:
    """`scheduler` is anything with kick(), running(), job_count(), interrupt(id) and cancel_job(id)."""

    def __init__(
        self, queue: TicketQueue, config: config_module.Config, *, config_path: str | None, state_dir: Path,
        scheduler: Any = None, env: Mapping[str, str] | None = None,
        on_config: Callable[[config_module.Config], None] | None = None,
    ) -> None:
        self.queue = queue
        self.config = config
        self.config_path = config_path              # as given; None means the default place
        self.state_dir = Path(state_dir)
        self.env = os.environ if env is None else env
        self.config_dir = config_module.resolve_config_path(config_path, self.env).parent
        self.scheduler = scheduler
        self._on_config = on_config
        self.docs = DocStore(self.config_dir, lambda: self.config)
        self.projects = ProjectStore(self.docs, queue)
        self.bundles = BundleStore(self.docs)
        self.keys = KeyRing.default_stores(self.config_dir)
        self.models = ModelList(
            lambda: self.config.providers, lambda: self.keys, self.state_dir, env=self.env,
        )
        self.usage = UsageList(
            lambda: self.config.providers, lambda: self.keys, self.state_dir, env=self.env,
        )
        self.integration = Integration(self.state_dir, queue=queue)
        self.merges = MergeDesk(queue, self.integration)
        self.branches = BranchDesk(queue, self.integration)
        self.trials = Trials(self.state_dir, self.integration, lambda: self.config, queue)
        self.stops = Stops(self)
        self._settings_lock = threading.Lock()
        self._claude: dict[str, tuple[float, dict[str, Any]]] = {}

    # --- settings ----------------------------------------------------------------

    def reload_config(self) -> config_module.Config:
        new = config_module.load(self.config_path, self.env)
        if new.sandbox.mode == "off":
            raise config_module.ConfigError("sandbox.mode: the service refuses mode 'off'")
        if self._on_config is not None:
            self._on_config(new)
        self.config = new
        return new

    def settings(self) -> dict[str, Any]:
        return config_module.load_settings(self.config_path, self.env).to_dict()

    def change_settings(self, changes: Mapping[str, Any], *, base_hash: str | None = None) -> None:
        """Write dotted paths to settings.json; None goes back to the default. All or nothing."""
        with self._settings_lock, self.docs.locked():
            snapshot = config_module.load_settings(self.config_path, self.env)
            if base_hash is not None and base_hash != snapshot.hash:
                raise Conflict(snapshot.hash)
            pinned = [
                path for path in changes
                if any(p == path or p.startswith(path + ".") or path.startswith(p + ".") for p in snapshot.pinned)
            ]
            if pinned:
                raise Pinned(pinned)
            data = config_module.read_settings_file(self.config_path, self.env)
            for path, value in changes.items():
                _put(data, path.split("."), value)
            config_module.check_settings(data, self.config_path, self.env)
            atomic_write(
                config_module.resolve_settings_path(self.config_path, self.env),
                (json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode(),
            )
            self.reload_config()

    # --- providers -----------------------------------------------------------------

    def claude_status(self, name: str) -> dict[str, Any]:
        """Asks the claude binary, at most every 30 s."""
        at, found = self._claude.get(name, (0.0, {}))
        if not found or time.monotonic() - at > CLAUDE_STATUS_S:
            app = App(self.config, self.state_dir, env=self.env)
            found = app.claude_status(name)
            self._claude[name] = (time.monotonic(), found)
        return {"binary_exists": found["binary_exists"], "signed_in": found["signed_in"]}


def _put(data: dict[str, Any], keys: list[str], value: Any) -> None:
    *parents, last = keys
    chain = [data]
    for key in parents:
        if value is None and not isinstance(chain[-1].get(key), dict):
            return
        chain.append(chain[-1].setdefault(key, {}))
    if value is not None:
        chain[-1][last] = value
        return
    chain[-1].pop(last, None)
    for parent, key in zip(reversed(chain[:-1]), reversed(parents), strict=True):
        if not parent[key]:
            del parent[key]
