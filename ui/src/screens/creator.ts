import type { AgentDoc, PipelineDoc } from "../api/types.gen";
import type { ApiError } from "../api/transport";
import starterData from "../pipeline/starterPipelines.json";

export type PipelineKind = PipelineDoc["kind"];
export type PipelineRole = Exclude<AgentDoc["role"], "chat" | "intake">;

export const PIPELINE_ROLES: readonly PipelineRole[] = [
  "lead", "product", "architect", "design", "build", "qa", "security", "release", "review",
];

export function slugify(name: string, fallback: string): string {
  return name.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase()
    .replace(/[^a-z0-9]+/g, "-").replace(/^[^a-z]+|-+$/g, "").slice(0, 32) || fallback;
}

export const agentIdFor = (name: string) => slugify(name, "agente");
export const pipelineIdFor = (name: string) => slugify(name, "pipeline");

export function accessCeiling(role: AgentDoc["role"]): 1 | 2 | 3 {
  return role === "build" ? 3 : role === "qa" ? 2 : 1;
}

export function ceilingAccess(role: AgentDoc["role"]): AgentDoc["access"] {
  const ceiling = accessCeiling(role);
  return ceiling === 3 ? "write" : ceiling === 2 ? "verify" : "read";
}

export type AgentDraft = Omit<AgentDoc, "role"> & { role: AgentDoc["role"] | "" };
export type AgentField =
  | "name" | "description" | "models" | "escalation" | "effort" | "prompt"
  | "access" | "escalate_after" | "timeout_s" | "max_turns" | "skills";

const TEMPLATE_FIELDS: readonly AgentField[] = [
  "models", "escalation", "escalate_after", "effort", "access", "timeout_s", "max_turns", "prompt",
];
const ACCESS_RANK: Record<AgentDoc["access"], number> = { read: 1, verify: 2, write: 3 };

export function emptyAgent(): AgentDraft {
  return {
    schema: 1, id: "", name: "", description: "", role: "", prompt: null,
    models: [], escalation: [], escalate_after: 2, effort: null, access: "read",
    timeout_s: 3600, max_turns: 150, skills: [],
  };
}

/** Every setting that the user has not edited comes from the role. The access never goes above what the role's own agent has. */
export function chooseRole(
  current: AgentDraft,
  role: PipelineRole,
  templates: Partial<Record<PipelineRole, AgentDoc>>,
  touched: ReadonlySet<AgentField>,
): AgentDraft {
  const template = templates[role];
  if (!template) return { ...current, role };
  const fresh = Object.fromEntries(TEMPLATE_FIELDS.filter((field) => !touched.has(field)).map((field) => [field, template[field]]));
  const next: AgentDraft = { ...current, ...fresh, role };
  if (ACCESS_RANK[next.access] > ACCESS_RANK[template.access]) next.access = template.access;
  if (accessCeiling(role) !== 3) next.escalation = [];
  return next;
}

export function starterPipeline(kind: PipelineKind, id: string, name: string): PipelineDoc {
  const source = (starterData as unknown as Record<PipelineKind, Omit<PipelineDoc, "id" | "name" | "layout">>)[kind];
  return { ...source, id, name, layout: {} } as PipelineDoc;
}

export function isNameTaken(error: ApiError | null): boolean {
  return error?.kind === "CONFLICT";
}
