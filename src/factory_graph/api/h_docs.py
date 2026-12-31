"""Handlers of section 3.8. The rules are in docstore.py, skills.py and bundle.py."""
from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from ..docstore import instructions
from . import schema as s
from .server import RequestContext, RpcError, handler


def _event(ctx: RequestContext, kind: str, doc_id: str, action: str) -> None:
    with ctx.context.queue.transaction() as conn:
        ctx.context.queue.append_event(conn, None, "document", {"id": doc_id, "action": f"{kind}.{action}"})


# --- pipelines -------------------------------------------------------------------

@handler("pipeline.list")
def pipeline_list(ctx: RequestContext, _params: s.PipelineListParams) -> Any:
    defaults = ctx.context.config.default_pipelines
    return {
        "pipelines": ctx.context.docs.list_pipelines(),
        "defaults": {
            "work": defaults.work,
            "research": defaults.research,
            "merge": defaults.merge,
            "subdivide": defaults.subdivide,
        },
    }


@handler("pipeline.get")
def pipeline_get(ctx: RequestContext, params: s.PipelineGetParams) -> Any:
    docs = ctx.context.docs
    if params.id is not None:
        doc, digest, builtin, issues = docs.get_pipeline(params.id)
        agents = docs.effective_agents()
        used = {node.agent for node in doc.nodes if node.type == "agent"}
        return {
            "doc": doc, "hash": digest, "builtin": builtin, "issues": issues,
            "agents": {key: agents[key] for key in sorted(used) if key in agents},
        }
    body = ctx.context.queue.get_document(params.hash)
    if body is None:
        raise RpcError("NOT_FOUND", "no ticket ran that version", what="pipeline", id=params.hash)
    agents = {
        key: docs.live_agent(s.AgentDoc.model_validate(value))
        for key, value in (body.get("agents") or {}).items()
    }
    # The frozen bundle leaves layout out (it is not part of the hash); the API document requires it.
    return {"doc": {"layout": {}, **body["pipeline"]}, "hash": params.hash, "builtin": False, "agents": agents, "issues": []}


@handler("pipeline.validate")
def pipeline_validate(ctx: RequestContext, params: s.PipelineValidateParams) -> Any:
    return {"issues": ctx.context.docs.validate_pipeline(params.doc)}


@handler("pipeline.save")
def pipeline_save(ctx: RequestContext, params: s.PipelineSaveParams) -> Any:
    digest, issues = ctx.context.docs.save_pipeline(params.doc, params.base_hash)
    _event(ctx, "pipeline", params.doc.id, "saved")
    return {"hash": digest, "issues": issues}


@handler("pipeline.delete")
def pipeline_delete(ctx: RequestContext, params: s.PipelineDeleteParams) -> Any:
    ctx.context.docs.delete_pipeline(params.id)
    _event(ctx, "pipeline", params.id, "deleted")
    return {}


@handler("pipeline.set_default")
def pipeline_set_default(ctx: RequestContext, params: s.PipelineSetDefaultParams) -> Any:
    doc, _, _, issues = ctx.context.docs.get_pipeline(params.id)
    if any(issue.severity == "error" for issue in issues):
        raise RpcError("INVALID_DOCUMENT", "the pipeline has errors", issues=[i.model_dump(mode="json") for i in issues])
    if doc.kind != params.kind or doc.kind == "plan":       # a plan always uses the built-in one
        raise RpcError("INVALID_DOCUMENT", "wrong kind of pipeline", issues=[{
            "path": "id", "code": "kind", "severity": "error", "message": "Ese pipeline es para otro tipo de ticket.",
        }])
    ctx.context.change_settings({f"default_pipelines.{params.kind}": params.id})
    _event(ctx, "pipeline", params.id, "default")
    return {}


# --- agents and skills --------------------------------------------------------------

@handler("agent.list")
def agent_list(ctx: RequestContext, _params: s.AgentListParams) -> Any:
    return {"agents": ctx.context.docs.list_agents()}


@handler("agent.get")
def agent_get(ctx: RequestContext, params: s.AgentGetParams) -> Any:
    if params.id is None:
        # Agents have no stored versions of their own; a ticket's are inside its pipeline (pipeline.get).
        raise RpcError("NOT_FOUND", "agents are read by id", what="agent", id=str(params.hash))
    doc, digest, builtin, issues = ctx.context.docs.get_agent(params.id)
    return {"doc": doc, "hash": digest, "builtin": builtin, "issues": issues}


@handler("agent.instructions")
def agent_instructions(ctx: RequestContext, params: s.AgentInstructionsParams) -> Any:
    docs = ctx.context.docs
    if params.pipeline_hash is not None:
        body = ctx.context.queue.get_document(params.pipeline_hash)
        if body is None:
            raise RpcError(
                "NOT_FOUND", "no ticket ran that version",
                what="pipeline", id=params.pipeline_hash,
            )
        raw = (body.get("agents") or {}).get(params.id)
        if raw is None:
            raise RpcError(
                "NOT_FOUND", f"agent not found: {params.id}",
                what="agent", id=params.id,
            )
        try:
            agent = s.AgentDoc.model_validate(raw)
        except ValidationError:
            raise RpcError(
                "NOT_FOUND", f"agent not found: {params.id}",
                what="agent", id=params.id,
            ) from None
        skills = body.get("skills") or {}
        return {"text": instructions(agent, skills)}
    agent, _, _, _ = docs.get_agent(params.id)
    return {"text": instructions(agent, docs.skills.texts())}


@handler("agent.save")
def agent_save(ctx: RequestContext, params: s.AgentSaveParams) -> Any:
    digest, issues = ctx.context.docs.save_agent(params.doc, params.base_hash)
    _event(ctx, "agent", params.doc.id, "saved")
    return {"hash": digest, "issues": issues}


@handler("agent.delete")
def agent_delete(ctx: RequestContext, params: s.AgentDeleteParams) -> Any:
    ctx.context.docs.delete_agent(params.id)
    _event(ctx, "agent", params.id, "deleted")
    return {}


@handler("skill.list")
def skill_list(ctx: RequestContext, _params: s.SkillListParams) -> Any:
    return {"skills": ctx.context.docs.list_skills()}


@handler("skill.get")
def skill_get(ctx: RequestContext, params: s.SkillGetParams) -> Any:
    return ctx.context.docs.get_skill(params.id)


@handler("skill.delete")
def skill_delete(ctx: RequestContext, params: s.SkillDeleteParams) -> Any:
    ctx.context.docs.delete_skill(params.id)
    _event(ctx, "skill", params.id, "deleted")
    return {}


# --- export and import -----------------------------------------------------------------

@handler("export.get")
def export_get(ctx: RequestContext, params: s.ExportGetParams) -> Any:
    name, content = ctx.context.bundles.export(params.kind, params.id)
    return {"name": name, "content": content}


@handler("import.preview")
def import_preview(ctx: RequestContext, params: s.ImportPreviewParams) -> Any:
    return ctx.context.bundles.preview(params.content)


@handler("import.apply")
def import_apply(ctx: RequestContext, params: s.ImportApplyParams) -> Any:
    saved = ctx.context.bundles.apply(params.content, params.preview_hash)
    for item in saved:
        _event(ctx, item.kind, item.id, "imported")
    return {"saved": saved}
