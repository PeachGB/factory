import source from "../../../src/factory_graph/builtin/pipelines/default.json";
import { describe, expect, it } from "vitest";
import type { PipelineDoc } from "../api/types.gen";
import { connect, insertAfter, insertBeside, isBack, members, outcomes, positions, remove, setAgent, target, type Agents } from "./model";

const doc = source as unknown as PipelineDoc;
const roles = { lead: "read", product: "read", architect: "read", design: "read", build: "write", release: "write", qa: "verify", security: "verify", review: "verify" } as const;
const agents = Object.fromEntries(Object.entries(roles).map(([role, access]) => [role, { role, access, name: role, look: {} }])) as unknown as Agents;

/** What the server also asks for: every node has exactly the edges of its outcomes, and they go somewhere. */
function wellFormed(d: PipelineDoc) {
  const ids = new Set(d.nodes.map((n) => n.id));
  expect(ids.size).toBe(d.nodes.length);
  for (const n of d.nodes) expect(d.edges.filter((e) => e.from === n.id).map((e) => e.on).sort(), n.id).toEqual([...outcomes(n, agents)].sort());
  for (const e of d.edges) {
    expect(ids.has(e.to), `${e.from} ${e.on} ${e.to}`).toBe(true);
    const to = d.nodes.find((n) => n.id === e.to)!;
    expect(to.type === "agent" && !!to.group).toBe(false);
  }
}

describe("pipeline edits", () => {
  it("starts from a well formed document", () => wellFormed(doc));

  it("inserts on the way forward and sends rejections to the fixer", () => {
    const { doc: next, id } = insertAfter(doc, "build", { type: "agent", agent: "qa" }, agents);
    wellFormed(next);
    expect(target(next, "build", "ok")).toBe(id);
    expect(target(next, id, "accept")).toBe("checks");
    expect(target(next, id, "reject")).toBe("build");
  });

  it("removing what was inserted gives the same connections back", () => {
    for (const spec of [{ type: "agent", agent: "review" }, { type: "approval" }, { type: "condition" }, { type: "question" }] as const) {
      const { doc: more, id } = insertAfter(doc, "checks", spec, agents);
      wellFormed(more);
      const back = remove(more, id, agents);
      wellFormed(back);
      const sort = (d: PipelineDoc) => d.edges.map((e) => `${e.from} ${e.on} ${e.to}`).sort();
      expect(sort(back)).toEqual(sort(doc));
    }
  });

  it("makes a group, grows it, and dissolves it when one member is left", () => {
    const { doc: single } = { doc: remove(remove(doc, "qa", agents), "security", agents) };
    wellFormed(single);
    expect(single.nodes.some((n) => n.type === "group")).toBe(false);
    expect(target(single, "release", "ok")).toBe("review");
    expect(target(single, "review", "reject")).toBe("build");
    const { doc: pair, id } = insertBeside(single, "review", "qa");
    wellFormed(pair);
    const group = target(pair, "release", "ok")!;
    expect(members(pair, group).map((m) => m.id)).toEqual(["review", id]);
    wellFormed(remove(pair, group, agents));
  });

  it("keeps the edges right when the agent of a node changes its kind of result", () => {
    const next = setAgent(doc, "architect", "qa", agents);
    wellFormed(next);
    expect(target(next, "architect", "accept")).toBe("design");
    wellFormed(setAgent(next, "architect", "product", agents));
  });

  it("names another writer as fixer when the fixer goes away", () => {
    const next = remove(doc, "build", agents);
    expect(next.fixer).toBe("release");
  });

  it("one outcome has one target", () => {
    const next = connect(connect(doc, "checks", "fail", "plan"), "checks", "fail", "build");
    expect(next.edges.filter((e) => e.from === "checks" && e.on === "fail")).toHaveLength(1);
  });

  it("lays the table out from left to right and respects moved pieces", () => {
    const at = positions({ ...doc, layout: { plan: { x: -500, y: 7 } } });
    expect(at.plan).toEqual({ x: -500, y: 7 });
    for (const e of doc.edges) if (!isBack(e.on) && e.from !== "plan") expect(at[e.from]!.x).toBeLessThan(at[e.to]!.x);
  });
});
