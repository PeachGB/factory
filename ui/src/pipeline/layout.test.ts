import { describe, expect, it } from "vitest";
import type { Run } from "../api/types.gen";
import { currentRuns, slotStates, type Stage } from "./layout";

const run = (over: Partial<Run>): Run => ({
  id: 1, generation: 0, node: "build", agent: "build", role: "build", round: 0, tree: null,
  state: "failed", resumes: 0, started_at: "2026-12-27T00:00:00Z", ended_at: null,
  model: null, handovers: [], output: null, error: null, usage: [], ...over,
});

const stages: Stage[] = [{ id: "build", group: false, slots: [{ id: "build", type: "agent", label: "Builder", optional: false }] }];

describe("attempt generations", () => {
  it("keeps only the runs of the current generation", () => {
    const runs = [run({ id: 1, generation: 0, state: "failed" }), run({ id: 2, generation: 1, state: "ok" })];
    expect(currentRuns({ generation: 1 }, runs).map((r) => r.id)).toEqual([2]);
    expect(currentRuns({ generation: 2 }, runs)).toEqual([]);
  });

  it("does not show a previous failed attempt in the stages after retry", () => {
    const ticket = { state: "queued" as const, stage: null, generation: 1, question: null };
    const old = [run({ id: 1, generation: 0, state: "failed" })];
    expect(slotStates(stages, ticket, old)).toEqual({ build: "waiting" });
    expect(slotStates(stages, { ...ticket, state: "done" }, [...old, run({ id: 2, generation: 1, state: "ok" })])).toEqual({ build: "ok" });
  });
});
