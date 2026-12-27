import type { AgentDoc, PipelineDoc, Run, Ticket } from "../api/types.gen";

type Node = PipelineDoc["nodes"][number];
export type Slot = { id: string; type: Node["type"]; agent?: AgentDoc | undefined; label: string; optional: boolean };
/** One steel bar of the table. The members of a parallel group share a bar, because they play at the same time. */
export type Bar = { id: string; slots: Slot[]; group: boolean };

const AHEAD = new Set(["ok", "accept", "pass", "yes", "no", "answered", "approved", "clean"]);

/** Bars in the order the ball travels: the longest way from the entry, ignoring the edges that send work back. */
export function bars(doc: PipelineDoc, agents: Record<string, AgentDoc>, name: (node: Node) => string): Bar[] {
  const members = new Map<string, Node[]>();
  const tops: Node[] = [];
  for (const node of doc.nodes) {
    if (node.type === "agent" && node.group) members.set(node.group, [...(members.get(node.group) ?? []), node]);
    else tops.push(node);
  }
  const depth = new Map(tops.map((n) => [n.id, 0]));
  const edges = doc.edges.filter((e) => AHEAD.has(e.on));
  // The merge pipeline goes to the resolver only on conflict; without that edge it would have no place.
  for (const e of doc.edges) if (e.on === "conflict" && !edges.some((x) => x.to === e.to)) edges.push(e);
  for (let pass = 0; pass < tops.length; pass++) {
    let moved = false;
    for (const e of edges) {
      const next = (depth.get(e.from) ?? 0) + 1;
      if (next > (depth.get(e.to) ?? 0) && next < tops.length) { depth.set(e.to, next); moved = true; }
    }
    if (!moved) break;
  }
  const slot = (n: Node): Slot => {
    const agent = n.type === "agent" ? agents[n.agent] : undefined;
    return { id: n.id, type: n.type, agent, label: agent?.name ?? name(n), optional: n.type === "agent" && n.optional };
  };
  const rows = new Map<number, Node[]>();
  for (const n of tops) rows.set(depth.get(n.id)!, [...(rows.get(depth.get(n.id)!) ?? []), n]);
  return [...rows.entries()].sort(([a], [b]) => a - b).map(([, nodes]) => {
    const group = nodes.length === 1 && nodes[0]!.type === "group";
    return { id: nodes[0]!.id, group, slots: nodes.flatMap((n) => (n.type === "group" ? (members.get(n.id) ?? []) : [n]).map(slot)) };
  });
}

export type SlotState = "waiting" | "working" | "ok" | "rejected" | "failed" | "calling" | "skipped";

/** The runs of the generation the ticket is in now; a retry starts a new one. */
export function currentRuns(ticket: Pick<Ticket, "generation">, runs: Run[]): Run[] {
  return runs.filter((run) => run.generation === ticket.generation);
}

/** What each piece shows, from the runs of the current attempt and the place of the ticket. */
export function slotStates(all: Bar[], ticket: Pick<Ticket, "state" | "stage" | "generation" | "question">, runs: Run[]): Record<string, SlotState> {
  const last = new Map<string, Run>();
  for (const run of currentRuns(ticket, runs)) last.set(run.node, run);
  const place = (id: string) => all.findIndex((bar) => bar.slots.some((s) => s.id === id));
  const asking = ticket.state === "needs_you";
  const askNode = typeof ticket.question?.context.node === "string" ? ticket.question.context.node : null;
  const stage = ticket.stage === "commit" || ticket.stage === "sync" ? "integrate" : ticket.stage;
  const furthest = Math.max(-1, ...[...last.keys(), stage ?? ""].map(place));
  const out: Record<string, SlotState> = {};
  for (const [i, bar] of all.entries()) {
    for (const { id } of bar.slots) {
      const run = last.get(id);
      if (asking && (askNode === id || (ticket.question?.kind === "approval" && id === "approval"))) out[id] = "calling";
      else if (ticket.state === "running" && (run?.state === "running" || (stage === id && !run))) out[id] = "working";
      else if (!run) out[id] = ticket.state === "done" ? (last.size && i < furthest ? "skipped" : "ok") : i < furthest && stage !== id ? "skipped" : "waiting";
      else if (run.state === "ok") out[id] = rejected(run) ? "rejected" : "ok";
      else out[id] = run.state === "interrupted" || run.state === "running" ? "waiting" : "failed";
    }
  }
  return out;
}

export const rejected = (run: Run) => run.output?.verdict === "reject" || run.output?.passed === false;
