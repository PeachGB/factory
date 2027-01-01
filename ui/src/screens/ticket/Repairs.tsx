import type { Ticket } from "../../api/types.gen";
import { useText, visible } from "../../text";
import { ModelText } from "../../ui/ModelText";

type Repair = Ticket["repairs"][number];

/** Each time the ticket got stuck and the factory went on by itself: what happened, why, and what was done. */
export function Repairs({ ticket }: { ticket: Ticket }) {
  const { t, kindName } = useRepairText();
  const shown = ticket.repairs.filter((r) => r.step !== "look");
  if (!shown.length) return null;
  const list = (
    <ol className="stack repairs">{shown.map((r, i) => (
      <li key={`${r.at}-${i}`} className="stack">
        <ModelText>{r.what}</ModelText>
        {r.why && <div className="small"><strong>{t("stopWhy")}</strong> <ModelText>{r.why}</ModelText></div>}
        <p className="small"><strong>{t("repairDid")}</strong> {kindName(r)}</p>
      </li>
    ))}</ol>
  );
  return (
    <details className="well" open={ticket.state === "needs_you"}>
      <summary>{t(shown.length === 1 ? "repairsOne" : "repairsMany", { n: shown.length })}</summary>
      {list}
    </details>
  );
}

function useRepairText() {
  const { t } = useText();
  const did = (change: string) => ({
    guidance: t("repairGuidance"), timeout: t("repairTimeout"), prepare: t("repairPrepare"), close: t("repairClose"), retry: t("repairRetry"),
  }[change] ?? visible(change));
  const kindName = (r: Repair) => {
    if (r.step === "failed") return t("repairFailed");
    if (r.step === "split") return t("repairSplit");
    const done = r.did.map(did).join(", ");
    return r.step === "stronger" ? t("repairStronger") : done;
  };
  return { t, kindName };
}

/** Why the factory asks instead of going on by itself. */
export function AsksWhy({ ticket }: { ticket: Ticket }) {
  const { t } = useText();
  if (!ticket.asks) return null;
  const why = {
    person: t("asksPerson"), permission: t("asksPermission"), budget: t("asksBudget"), tries: t("asksTries"), nothing: t("asksNothing"),
  }[ticket.asks];
  return <p className="small muted">{why}</p>;
}
