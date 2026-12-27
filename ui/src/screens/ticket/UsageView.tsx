import type { Run } from "../../api/types.gen";
import { tokens } from "../../text/es";
import { Empty } from "../../ui/kit";

type Row = { who: string; model: string; calls: number; input: number; cached: number; output: number };

export function UsageView({ runs, name }: { runs: Run[]; name: (node: string) => string }) {
  const rows = new Map<string, Row>();
  for (const run of runs) for (const u of run.usage) {
    const key = `${run.node} ${u.model}`;
    const row = rows.get(key) ?? { who: name(run.node), model: u.model, calls: 0, input: 0, cached: 0, output: 0 };
    row.calls += u.calls; row.input += u.input_tokens; row.cached += u.cache_read_tokens; row.output += u.output_tokens;
    rows.set(key, row);
  }
  if (!rows.size) return <Empty title="Sin consumo todavía" />;
  const all = [...rows.values()];
  const sum = (k: "calls" | "input" | "cached" | "output") => all.reduce((n, r) => n + r[k], 0);
  return (
    <table className="usage num">
      <caption className="sr-only">Tokens por agente y modelo</caption>
      <thead><tr><th scope="col">Agente</th><th scope="col">Modelo</th><th scope="col">Llamadas</th><th scope="col">Entrada</th><th scope="col">De caché</th><th scope="col">Salida</th></tr></thead>
      <tbody>{all.map((r) => <tr key={r.who + r.model}><th scope="row">{r.who}</th><td className="mono">{r.model}</td><td>{r.calls}</td><td>{tokens(r.input)}</td><td>{tokens(r.cached)}</td><td>{tokens(r.output)}</td></tr>)}</tbody>
      <tfoot><tr><th scope="row" colSpan={2}>Total en tokens</th><td>{sum("calls")}</td><td>{tokens(sum("input"))}</td><td>{tokens(sum("cached"))}</td><td>{tokens(sum("output"))}</td></tr></tfoot>
    </table>
  );
}
