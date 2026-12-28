import type { Run } from "../../api/types.gen";
import { splitModel } from "../../ui/modelName";

export type UsageRow = { who: string; model: string; calls: number; input: number; cached: number; output: number };

export function collectUsage(runs: readonly Run[], name: (node: string) => string): UsageRow[] {
  const rows = new Map<string, UsageRow>();
  for (const run of runs) for (const usage of run.usage) {
    const key = `${run.node} ${usage.model}`;
    const row = rows.get(key) ?? { who: name(run.node), model: usage.model, calls: 0, input: 0, cached: 0, output: 0 };
    row.calls += usage.calls;
    row.input += usage.input_tokens;
    row.cached += usage.cache_read_tokens;
    row.output += usage.output_tokens;
    rows.set(key, row);
  }
  return [...rows.values()];
}

export function collectUsageProviders(runs: readonly Run[]): string[] {
  const providers = new Set<string>();
  const add = (ref: string | null | undefined) => {
    if (!ref || !ref.includes("/")) return;
    const { provider } = splitModel(ref);
    if (provider) providers.add(provider);
  };
  for (const run of runs) {
    add(run.model);
    for (const usage of run.usage) add(usage.model);
  }
  return [...providers].sort();
}
