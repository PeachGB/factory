"""Handlers of section 3.4. system.hello and the event methods are part of the server."""
from __future__ import annotations

import os
import shutil
from typing import Any

from .. import db, unit
from ..app import App
from ..language import read_language, write_language
from . import schema as s
from .h_projects import unregistered
from .server import RequestContext, RpcError, handler

SETTABLE = ("limits", "harness", "sandbox", "service", "default_pipelines")


@handler("system.status")
def status(ctx: RequestContext, _params: s.SystemStatusParams) -> Any:
    core = ctx.context
    return {
        "workers": core.scheduler.running(),
        "jobs": core.scheduler.job_count(),
        "socket": str(ctx.server.socket_path),
        "db_version": db.SCHEMA_VERSION,
        "unscheduled_repos": [item["repo"] for item in unregistered(ctx)],
    }


@handler("system.doctor")
def doctor(ctx: RequestContext, _params: s.SystemDoctorParams) -> Any:
    core = ctx.context
    app = App(core.config, core.state_dir, env=os.environ)
    try:
        report = app.doctor_report()
    finally:
        app.close()
    # The service holds no keys: ask the stores a worker will ask.
    for key in report["keys"]:
        key["status"] = "present" if core.keys.present(key["env"]) else "missing"
    installed = unit.status()
    return {
        **report,
        "keyring": {"available": any(st.name == "keyring" and st.available() for st in core.keys.stores)},
        "notify": {"available": shutil.which("notify-send") is not None},
        "service": {
            "unit": str(installed["path"])
            if installed.get("installed") and installed.get("enabled")
            else None
        },
    }


@handler("system.path")
def path(ctx: RequestContext, params: s.SystemPathParams) -> Any:
    """Folders the app may open. Always one of ours or the project's repo, never a path from the client."""
    core = ctx.context
    if params.kind == "try":
        found = core.trials.path(params.id)
    else:
        project = core.projects.get(params.id).doc
        found = project.repo if params.kind == "repo" else core.integration.path(project.id)
    if not os.path.isdir(found):
        raise RpcError("NOT_FOUND", "that folder does not exist", what=params.kind, id=params.id)
    return {"path": str(found)}


@handler("language.get")
def language_get(ctx: RequestContext, _params: s.LanguageGetParams) -> Any:
    return {"language": read_language(ctx.context.config_dir, ctx.context.env)}


@handler("language.set")
def language_set(ctx: RequestContext, params: s.LanguageSetParams) -> Any:
    return {"language": write_language(ctx.context.config_dir, params.language)}


@handler("settings.get")
def settings_get(ctx: RequestContext, _params: s.SettingsGetParams) -> Any:
    return ctx.context.settings()


@handler("settings.set")
def settings_set(ctx: RequestContext, params: s.SettingsSetParams) -> Any:
    core = ctx.context
    bad = [path for path in params.changes if path.split(".")[0] not in SETTABLE or path == "sandbox.mode"]
    if bad:
        raise RpcError("INVALID_DOCUMENT", "not settable", issues=[
            {"path": p, "code": "not_settable", "severity": "error", "message": "Este ajuste no se cambia desde la app."}
            for p in bad
        ])
    core.change_settings(params.changes, base_hash=params.base_hash)
    with core.queue.transaction() as conn:
        core.queue.append_event(conn, None, "settings", {"action": "saved"})
    core.scheduler.kick()
    return core.settings()


