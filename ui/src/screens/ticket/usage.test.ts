import { describe, expect, it } from "vitest";
import type { Run } from "../../api/types.gen";
import { collectUsage, collectUsageProviders } from "./usage";

const run = (id: number, generation: number, calls: number, input: number, model = "p/m"): Run => ({
  id, generation, node: "build", agent: "build", role: "build", round: 0, tree: null, state: "ok", resumes: 0,
  started_at: "2026-12-27T00:00:00Z", ended_at: null, model: "m", handovers: [], output: null, error: null,
  usage: [{ model, calls, input_tokens: input, output_tokens: 10, cache_read_tokens: 0 }],
});

describe("usage across attempts", () => {
  it("counts the runs of previous generations too", () => {
    const rows = collectUsage([run(1, 0, 1, 100), run(2, 0, 1, 50), run(3, 1, 1, 25)], (node) => node);
    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({ who: "build", model: "p/m", calls: 3, input: 175, output: 30 });
  });

  it("lists the providers of every run used, once and sorted", () => {
    const first = { ...run(1, 0, 1, 10, "claude-code/opus"), model: "claude-code/opus" };
    const second = { ...run(2, 0, 1, 10, "native-other/model"), model: "native-other/model" };
    const third = { ...run(3, 0, 1, 10, "claude-code/sonnet"), model: null };
    const noProvider = { ...run(4, 0, 1, 10, "unknown"), model: "unknown" };
    expect(collectUsageProviders([first, second, third, noProvider])).toEqual(["claude-code", "native-other"]);
  });
});
