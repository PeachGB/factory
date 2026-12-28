import { describe, expect, it } from "vitest";
import type { Run } from "../api/types.gen";
import { currentRuns, slotModel, slotStates, type Stage } from "./layout";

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

const usage = (model: string) => ({ model, calls: 1, input_tokens: 0, output_tokens: 0, cache_read_tokens: 0 });
const slot = (models = ["claude-code/opus", "z-ai/glm-5.3"]) => ({ id: "build", type: "agent", agent: { models } });

describe("slot model", () => {
  it("has no line for pieces that are not agents", () => {
    expect(slotModel({ id: "checks", type: "checks" }, [])).toBeNull();
  });

  it("shows the first configured model before the stage runs", () => {
    expect(slotModel(slot(), [])).toEqual({ short: "Opus", full: "claude-code/opus" });
  });

  it("takes the model of the last run and resolves its full reference", () => {
    const runs = [run({ id: 1, node: "build", model: "opus", usage: [usage("claude-code/opus")] })];
    expect(slotModel(slot(), runs)).toEqual({ short: "Opus", full: "claude-code/opus" });
    const configured = [run({ id: 1, node: "build", model: "glm-5.3", usage: [] })];
    expect(slotModel(slot(), configured)).toEqual({ short: "glm-5.3", full: "z-ai/glm-5.3" });
  });

  it("uses the last usage row when the run ended without a model", () => {
    const runs = [run({ id: 1, node: "build", model: null, usage: [usage("z-ai/glm-5.3"), usage("z-ai/second")] })];
    expect(slotModel(slot(), runs)).toEqual({ short: "second", full: "z-ai/second" });
  });

  it("leaves an empty line when the last run has no model and no usage", () => {
    const runs = [run({ id: 1, node: "build", model: null, usage: [] })];
    expect(slotModel(slot(), runs)).toEqual({ short: "", full: "" });
  });

  it("uses the last of two runs of the same node", () => {
    const runs = [
      run({ id: 1, node: "build", model: "glm-5.3", usage: [] }),
      run({ id: 2, node: "build", model: "opus", usage: [] }),
    ];
    expect(slotModel(slot(), runs)).toEqual({ short: "Opus", full: "claude-code/opus" });
  });

  it("ignores runs from an earlier attempt", () => {
    const old = run({ id: 1, node: "build", generation: 0, model: "glm-5.3", usage: [] });
    const current = run({ id: 2, node: "build", generation: 1, state: "running", model: null, usage: [] });
    expect(slotModel(slot(), currentRuns({ generation: 1 }, [old, current]))).toEqual({ short: "", full: "" });
    expect(slotModel(slot(), currentRuns({ generation: 1 }, [old]))).toEqual({ short: "Opus", full: "claude-code/opus" });
  });
});
