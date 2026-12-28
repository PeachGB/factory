import { createContext, useContext } from "react";
import { useQuery } from "../api/client";
import type { ApiError } from "../api/transport";
import type { AgentDoc, PipelineDoc } from "../api/types.gen";
import { useText } from "../text";
import { stages, type Stage } from "../pipeline/layout";

export type LoadedPipeline = { doc: PipelineDoc; agents: Record<string, AgentDoc>; stages: Stage[] };
export type PipelineState = { pipeline: LoadedPipeline | null; error: ApiError | null; reload: () => void };

/** The pipeline of a ticket is the version it started with; before that, the one its project would use now. */
export function usePipelineState(ref: { hash: string } | { id: string } | null, manual = false): PipelineState {
  const { t, pieceName, pipelineNodeLabel } = useText();
  const query = useQuery("pipeline.get", ref, (e) => e.kind === "document" && !!ref && "id" in ref);
  const data = query.data;
  if (!data) return { pipeline: null, error: query.error, reload: query.reload };
  const all = stages(data.doc, data.agents, (n) => (n.type === "group" ? pipelineNodeLabel(n.label, n.id) : pieceName(n.type)));
  const loaded = { doc: data.doc, agents: data.agents, stages: manual && data.doc.kind === "work" ? withApproval(all, t("pieceApproval")) : all };
  return { pipeline: loaded, error: query.error, reload: query.reload };
}

export function usePipeline(ref: { hash: string } | { id: string } | null, manual = false): LoadedPipeline | null {
  return usePipelineState(ref, manual).pipeline;
}

/** In manual mode the engine stops for the user before it integrates, also when the drawing has no node for it. */
function withApproval(all: Stage[], approval: string): Stage[] {
  const end = all.findIndex((b) => b.id === "integrate");
  if (end < 0 || all.some((b) => b.slots.some((s) => s.type === "approval"))) return all;
  const gate: Stage = { id: "approval", group: false, slots: [{ id: "approval", type: "approval", label: approval, optional: false }] };
  return [...all.slice(0, end), gate, ...all.slice(end)];
}

export type Toast = { id: number; text: string; bad?: boolean };
export const Toasts = createContext<(text: string, bad?: boolean) => void>(() => {});
export const useToast = () => useContext(Toasts);
