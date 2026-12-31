import type { AgentDoc, PipelineDoc } from "../api/types.gen";

/** Pure edits of a pipeline document. The document is the state of the editor; React Flow only draws it. */
export type Node = PipelineDoc["nodes"][number];
export type NodeType = Node["type"];
export type Outcome = PipelineDoc["edges"][number]["on"];
export type Agents = Record<string, Pick<AgentDoc, "role" | "access" | "name">>;

const VERDICT_ROLES = new Set(["qa", "security", "review"]);
export const givesVerdict = (agent: Pick<AgentDoc, "role"> | undefined) => !!agent && VERDICT_ROLES.has(agent.role);
export const writes = (agent: Pick<AgentDoc, "access"> | undefined) => agent?.access === "write";

export function outcomes(node: Node, agents: Agents): Outcome[] {
  switch (node.type) {
    case "agent": return node.group ? [] : givesVerdict(agents[node.agent]) ? ["accept", "reject"] : ["ok"];
    case "group": return ["accept", "reject"];
    case "checks": return ["pass", "fail"];
    case "condition": return ["yes", "no"];
    case "question": return ["answered"];
    case "approval": return ["approved", "rejected"];
    case "merge": return ["clean", "conflict"];
    case "integrate": return ["conflict"];
    case "report": return [];
    case "split": return [];
  }
}
const BACK = new Set<Outcome>(["reject", "fail", "rejected", "conflict"]);
/** Outcomes that send work back. They are drawn over the top, so the way forward stays readable. */
export const isBack = (on: Outcome) => BACK.has(on);
const forward = (node: Node, agents: Agents) => outcomes(node, agents).find((on) => !isBack(on));

const byId = (doc: PipelineDoc, id: string) => doc.nodes.find((n) => n.id === id);
export const members = (doc: PipelineDoc, group: string) => doc.nodes.filter((n) => n.type === "agent" && n.group === group);
export const target = (doc: PipelineDoc, from: string, on: Outcome) => doc.edges.find((e) => e.from === from && e.on === on)?.to;

export function freshId(doc: PipelineDoc, wish: string): string {
  const base = wish.replace(/[^a-z0-9-]/g, "").slice(0, 28) || "nodo";
  const taken = new Set([...doc.nodes.map((n) => n.id), "prepare", "commit", "sync", "ask", "finish", "approval", "lead", "integrate"]);
  if (!taken.has(base)) return base;
  for (let i = 2; ; i++) if (!taken.has(`${base}-${i}`)) return `${base}-${i}`;
}

export function connect(doc: PipelineDoc, from: string, on: Outcome, to: string | null): PipelineDoc {
  const edges = doc.edges.filter((e) => e.from !== from || e.on !== on);
  return { ...doc, edges: to ? [...edges, { from, on, to }] : edges };
}

export const update = (doc: PipelineDoc, id: string, change: Partial<Node>): PipelineDoc =>
  ({ ...doc, nodes: doc.nodes.map((n) => (n.id === id ? ({ ...n, ...change } as Node) : n)) });

/** Keeps only edges that their node can still take, and sends new ones back to the fixer. */
function settle(doc: PipelineDoc, id: string, agents: Agents, onward: string | undefined): PipelineDoc {
  const node = byId(doc, id)!;
  const wanted = outcomes(node, agents);
  let next: PipelineDoc = { ...doc, edges: doc.edges.filter((e) => e.from !== id || wanted.includes(e.on)) };
  for (const on of wanted) {
    if (target(next, id, on)) continue;
    const to = isBack(on) ? doc.fixer ?? undefined : onward;
    if (to && to !== id) next = connect(next, id, on, to);
  }
  return next;
}

export type NewNode = { type: "agent"; agent: string } | { type: "checks" | "question" | "approval" | "condition" | "split" };

function build(doc: PipelineDoc, spec: NewNode): Node {
  switch (spec.type) {
    case "agent": return { id: freshId(doc, spec.agent), type: "agent", agent: spec.agent, optional: false };
    case "checks": return { id: freshId(doc, "checks"), type: "checks" };
    case "question": return { id: freshId(doc, "pregunta"), type: "question", text: "" };
    case "approval": return { id: freshId(doc, "ok"), type: "approval" };
    case "condition": return { id: freshId(doc, "si"), type: "condition", test: { field: "template", op: "in", value: ["bug"] } };
    case "split": return { id: freshId(doc, "split"), type: "split" };
  }
}

/** Puts a node on the way forward out of `after`, so the drawing stays connected. */
export function insertAfter(doc: PipelineDoc, after: string, spec: NewNode, agents: Agents): { doc: PipelineDoc; id: string } {
  const from = byId(doc, after)!;
  const on = forward(from, agents);
  const onward = on && target(doc, after, on);
  const node = build(doc, spec);
  let next: PipelineDoc = { ...doc, nodes: [...doc.nodes, node], layout: {} };
  if (on) next = connect(next, after, on, node.id);
  return { doc: settle(next, node.id, agents, onward), id: node.id };
}

/** Adds an agent that runs at the same time as `beside`; the first time, both move into a new group. */
export function insertBeside(doc: PipelineDoc, beside: string, agent: string): { doc: PipelineDoc; id: string } {
  const node = byId(doc, beside)!;
  const add = (d: PipelineDoc, group: string) => {
    const id = freshId(d, agent);
    return { doc: { ...d, nodes: [...d.nodes, { id, type: "agent" as const, agent, optional: false, group }], layout: {} }, id };
  };
  if (node.type === "group") return add(doc, node.id);
  if (node.type !== "agent") return { doc, id: beside };
  if (node.group) return add(doc, node.group);
  const group = freshId(doc, "paralelo");
  const onward = target(doc, beside, "accept") ?? target(doc, beside, "ok");
  const back = target(doc, beside, "reject") ?? doc.fixer;
  let next: PipelineDoc = {
    ...doc,
    nodes: [...doc.nodes.map((n) => (n.id === beside ? { ...node, group } : n)), { id: group, type: "group", label: "En paralelo" }],
    edges: [...doc.edges.filter((e) => e.from !== beside).map((e) => (e.to === beside ? { ...e, to: group } : e))],
  };
  if (onward) next = connect(next, group, "accept", onward);
  if (back) next = connect(next, group, "reject", back);
  return add(next, group);
}

/** Takes a node out and joins what was before it to what came after it. */
export function remove(doc: PipelineDoc, id: string, agents: Agents): PipelineDoc {
  const node = byId(doc, id);
  if (!node) return doc;
  if (node.type === "agent" && node.group) {
    const rest = members(doc, node.group).filter((m) => m.id !== id);
    const without = { ...doc, nodes: doc.nodes.filter((n) => n.id !== id), layout: {} };
    return rest.length === 1 ? dissolve(without, node.group, rest[0]!, agents) : rest.length ? without : remove(without, node.group, agents);
  }
  const on = forward(node, agents);
  const onward = on && target(doc, id, on);
  const gone = new Set([id, ...members(doc, id).map((m) => m.id)]);
  const edges = doc.edges.filter((e) => e.from !== id).flatMap((e) => (e.to !== id ? [e] : onward && onward !== e.from ? [{ ...e, to: onward }] : []));
  const nodes = doc.nodes.filter((n) => !gone.has(n.id));
  const fixer = doc.fixer && gone.has(doc.fixer) ? nodes.find((n) => n.type === "agent" && writes(agents[n.agent]))?.id ?? null : doc.fixer ?? null;
  return { ...doc, nodes, edges, fixer, layout: {} };
}

function dissolve(doc: PipelineDoc, group: string, last: Node, agents: Agents): PipelineDoc {
  const onward = target(doc, group, "accept");
  const { group: _, ...alone } = last as Extract<Node, { type: "agent" }>;
  const next: PipelineDoc = {
    ...doc,
    nodes: doc.nodes.filter((n) => n.id !== group).map((n) => (n.id === last.id ? alone : n)),
    edges: doc.edges.flatMap((e) => (e.from === group ? (outcomes(alone, agents).includes(e.on) ? [{ ...e, from: last.id }] : []) : [e.to === group ? { ...e, to: last.id } : e])),
  };
  return settle(next, last.id, agents, onward);
}

export const setAgent = (doc: PipelineDoc, id: string, agent: string, agents: Agents): PipelineDoc => {
  const node = byId(doc, id)!;
  const on = forward(node, agents);
  const onward = on && target(doc, id, on);
  const next = update(doc, id, { agent } as Partial<Node>);
  return node.type === "agent" && node.group ? next : settle(next, id, agents, onward);
};

export const STEP_X = 158;
const GROUP_EXTRA = 26;
export const MEMBER_Y = 104;
export const GROUP_PAD = 34;

/** Where everything goes: saved positions win, the rest is laid out from left to right in execution order. */
export function positions(doc: PipelineDoc): Record<string, { x: number; y: number }> {
  const tops = doc.nodes.filter((n) => n.type !== "agent" || !n.group);
  const depth = new Map(tops.map((n) => [n.id, 0]));
  const ahead = doc.edges.filter((e) => !isBack(e.on) || !doc.edges.some((x) => x !== e && x.to === e.to && !isBack(x.on)));
  for (let pass = 0; pass < tops.length; pass++) {
    let moved = false;
    for (const e of ahead) {
      const next = (depth.get(e.from) ?? 0) + 1;
      if (next > (depth.get(e.to) ?? 0) && next < tops.length) { depth.set(e.to, next); moved = true; }
    }
    if (!moved) break;
  }
  const wide = new Set(tops.filter((n) => n.type === "group").map((n) => depth.get(n.id)!));
  const left = (d: number) => d * STEP_X + [...wide].filter((w) => w < d).length * GROUP_EXTRA;
  const row = new Map<number, number>();
  const out: Record<string, { x: number; y: number }> = {};
  for (const n of tops) {
    const d = depth.get(n.id)!;
    const at = row.get(d) ?? 0;
    row.set(d, at + 1);
    const height = n.type === "group" ? members(doc, n.id).length * MEMBER_Y + GROUP_PAD : MEMBER_Y;
    out[n.id] = doc.layout[n.id] ?? { x: left(d), y: Math.round(at * 150 - height / 2) };
  }
  return out;
}
