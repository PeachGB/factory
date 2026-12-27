import { describe, expect, it } from "vitest";
import type { Run } from "../../api/types.gen";
import { collectUsage } from "./usage";

const run = (id: number, generation: number, calls: number, input: number): Run => ({
  id, generation, node: "build", agent: "build", role: "build", round: 0, tree: null, state: "ok", resumes: 0,
  started_at: "2026-12-27T00:00:00Z", ended_at: null, model: "m", handovers: [], output: null, error: null,
  usage: [{ model: "p/m", calls, input_tokens: input, output_tokens: 10, cache_read_tokens: 0 }],
});

describe("usage across attempts", () => {
  it("counts the runs of previous generations too", () => {
    const rows = collectUsage([run(1, 0, 1, 100), run(2, 0, 1, 50), run(3, 1, 1, 25)], (node) => node);
    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({ who: "build", model: "p/m", calls: 3, input: 175, output: 30 });
  });
});
