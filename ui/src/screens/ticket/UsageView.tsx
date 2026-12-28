import type { Run } from "../../api/types.gen";
import { useText } from "../../text";
import { Empty } from "../../ui/kit";
import { AccountUsage } from "./AccountUsage";
import { collectUsage, collectUsageProviders } from "./usage";

export function UsageView({ runs, name }: { runs: Run[]; name: (node: string) => string }) {
  const { t, tokens } = useText();
  const all = collectUsage(runs, name);
  const providers = collectUsageProviders(runs);
  const sum = (k: "calls" | "input" | "cached" | "output") => all.reduce((n, r) => n + r[k], 0);
  return (
    <div className="stack">
      {all.length ? (
        <table className="usage num">
          <caption className="sr-only">{t("usageCaption")}</caption>
          <thead><tr><th scope="col">{t("usageAgent")}</th><th scope="col">{t("usageModel")}</th><th scope="col">{t("usageCalls")}</th><th scope="col">{t("usageInput")}</th><th scope="col">{t("usageCached")}</th><th scope="col">{t("usageOutput")}</th></tr></thead>
          <tbody>{all.map((r) => <tr key={r.who + r.model}><th scope="row">{r.who}</th><td className="mono">{r.model}</td><td>{r.calls}</td><td>{tokens(r.input)}</td><td>{tokens(r.cached)}</td><td>{tokens(r.output)}</td></tr>)}</tbody>
          <tfoot><tr><th scope="row" colSpan={2}>{t("usageTotal")}</th><td>{sum("calls")}</td><td>{tokens(sum("input"))}</td><td>{tokens(sum("cached"))}</td><td>{tokens(sum("output"))}</td></tr></tfoot>
        </table>
      ) : <Empty title={t("usageEmpty")} />}
      <AccountUsage providers={providers} />
    </div>
  );
}
