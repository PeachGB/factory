"""Errors of the core as the errors of section 3.2, for every handler at once."""
from __future__ import annotations

from .. import docstore, projects, queue
from ..branchdesk import ReadsBusy
from ..chat import UnknownError
from ..config import ConfigError
from ..contracts import WorkspaceError
from ..core import Pinned
from ..mergeflow import MergeConflict, MergeError, MergeStateError
from ..trial import Busy
from .server import RpcError


def translate(exc: Exception) -> RpcError | None:
    """The client's error for `exc`, or None when it is a bug of ours."""
    match exc:
        case UnknownError():
            return RpcError("NOT_FOUND", str(exc), what=exc.what, id=exc.key)
        case docstore.NotFound():
            return RpcError("NOT_FOUND", str(exc), what=exc.what, id=exc.id)
        case docstore.Conflict():
            return RpcError("CONFLICT", str(exc), hash=exc.hash)
        case docstore.InUse():
            return RpcError("IN_USE", str(exc), by=list(exc.users))
        case docstore.Invalid():
            return RpcError(
                "INVALID_DOCUMENT", "invalid document",
                issues=[i.model_dump(mode="json", exclude_none=True) for i in exc.issues],
            )
        case docstore.BuiltIn():
            return RpcError("INVALID_DOCUMENT", str(exc), issues=[{
                "path": "id", "code": "builtin", "severity": "error",
                "message": "Es un documento incluido con la app: guardalo con otro id.",
            }])
        case projects.RepoError():
            extra = {} if exc.detail is None else {"detail": exc.detail}
            return RpcError("REPO", str(exc), reason=exc.reason, **extra)
        case projects.BadState():
            return RpcError("BAD_STATE", str(exc), state=exc.state, allowed=list(exc.allowed))
        case queue.ConflictError():
            return RpcError("CONFLICT", str(exc))
        case queue.StateError():
            # The handler looked first; the ticket moved in between.
            return RpcError("BAD_STATE", str(exc), state="changed", allowed=[])
        case Pinned():
            return RpcError("PINNED", str(exc), paths=exc.paths)
        case ConfigError():
            path, _, detail = str(exc).partition(": ")
            return RpcError("INVALID_DOCUMENT", str(exc), issues=[
                {"path": path or "$", "code": "config", "severity": "error", "message": detail or path},
            ])
        case MergeError():
            return RpcError("MERGE", str(exc), reason=exc.reason, **exc.data)
        case MergeStateError():
            return RpcError("BAD_STATE", str(exc), state=exc.state, allowed=list(exc.allowed))
        case MergeConflict():
            return RpcError("CONFLICT", "that is not the merge that is ready", hash=str(exc))
        case Busy():
            return RpcError("LIMIT", "another result of this project is running", what="try")
        case ReadsBusy():
            return RpcError("LIMIT", str(exc), what="branches")
        case WorkspaceError():
            return RpcError("BAD_STATE", str(exc), state="workspace", allowed=[])
    return None
