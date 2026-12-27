import { createContext, useContext } from "react";
import { useQuery } from "../api/client";
import type { AgentDoc, PipelineDoc } from "../api/types.gen";
import { PIECE } from "../text/es";
import { bars, type Bar } from "../table/layout";

export type LoadedPipeline = { doc: PipelineDoc; agents: Record<string, AgentDoc>; bars: Bar[] };

/** The pipeline of a ticket is the version it started with; before that, the one its project would use now. */
export function usePipeline(ref: { hash: string } | { id: string } | null, manual = false): LoadedPipeline | null {
  const { data } = useQuery("pipeline.get", ref, (e) => e.kind === "document" && !!ref && "id" in ref);
  if (!data) return null;
  const all = bars(data.doc, data.agents, (n) => (n.type === "group" ? n.label : PIECE[n.type] ?? n.id));
  return { doc: data.doc, agents: data.agents, bars: manual && data.doc.kind === "work" ? withApproval(all) : all };
}

/** In manual mode the engine stops for the user before it integrates, also when the drawing has no node for it. */
function withApproval(all: Bar[]): Bar[] {
  const end = all.findIndex((b) => b.id === "integrate");
  if (end < 0 || all.some((b) => b.slots.some((s) => s.type === "approval"))) return all;
  const gate: Bar = { id: "approval", group: false, slots: [{ id: "approval", type: "approval", label: PIECE.approval!, optional: false }] };
  return [...all.slice(0, end), gate, ...all.slice(end)];
}

export type Toast = { id: number; text: string; bad?: boolean };
export const Toasts = createContext<(text: string, bad?: boolean) => void>(() => {});
export const useToast = () => useContext(Toasts);
