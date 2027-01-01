import { useState } from "react";
import { call, useAction } from "../../api/client";
import type { Ticket } from "../../api/types.gen";
import { useText, visible } from "../../text";
import { Button, TextArea } from "../../ui/kit";
import { ErrorNote } from "../../ui/kit-extra";
import { ModelText } from "../../ui/ModelText";
import { RoleIcon } from "../../ui/RoleIcon";

type Part = { title: string; details: string; acceptance: string[] };
type Plan = { reason: string; checks: string[]; tickets: Part[] };

const texts = (v: unknown) => (Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : []);

/** The list that waits for the user, or null when the question is about something else. */
export function readPlan(context: unknown): Plan | null {
  const raw = (context as { plan?: unknown } | null)?.plan as { reason?: unknown; checks?: unknown; tickets?: unknown } | undefined;
  if (!raw || !Array.isArray(raw.tickets)) return null;
  return {
    reason: typeof raw.reason === "string" ? raw.reason : "",
    checks: texts(raw.checks),
    tickets: raw.tickets.flatMap((item): Part[] => {
      const t = item as { title?: unknown; details?: unknown; acceptance?: unknown } | null;
      return typeof t?.title === "string" ? [{ title: t.title, details: typeof t.details === "string" ? t.details : "", acceptance: texts(t.acceptance) }] : [];
    }),
  };
}

export function PlanApproval({ ticket, manual }: { ticket: Ticket; manual: boolean }) {
  const { t } = useText();
  const { interrupt_id, context } = ticket.question!;
  const plan = readPlan(context)!;
  const [feedback, setFeedback] = useState<string | null>(null);
  const act = useAction();
  const base = { id: ticket.id, interrupt_id: interrupt_id ?? "", tree: String(context.tree ?? "") };
  return (
    <section className="call" aria-label={t("needsYouAria")}>
      <RoleIcon role="splitter" size={56} pose="calling" />
      <div className="grow stack">
        <h2>{t("planTitle")}</h2>
        <ModelText>{plan.reason}</ModelText>
        <p>{t("planHelp")}</p>
        {manual && <p>{t("planManual")}</p>}
        <ol className="stack" aria-label={t("planTickets")}>{plan.tickets.map((part, i) => (
          <li key={i}><details>
            <summary className="wrap-anywhere">{visible(part.title)}</summary>
            <ModelText>{part.details}</ModelText>
            <ul className="bullets">{part.acceptance.map((line, n) => <li key={n} className="wrap-anywhere">{visible(line)}</li>)}</ul>
          </details></li>
        ))}</ol>
        {plan.checks.length > 0 && <div><p className="small">{t("planChecks")}</p><pre className="well wrap-anywhere">{visible(plan.checks.join("\n"))}</pre></div>}
        {feedback !== null ? (
          <form className="stack" onSubmit={(e) => { e.preventDefault(); void act.run(() => call("ticket.reject", { ...base, feedback: feedback.trim() })); }}>
            <TextArea label={t("planWhatChange")} autoFocus rows={3} value={feedback} maxLength={20000} onChange={(e) => setFeedback(e.target.value)} />
            <div className="row"><Button kind="call" type="submit" busy={act.busy} disabled={!feedback.trim()}>{t("planSendBack")}</Button><Button kind="quiet" onClick={() => setFeedback(null)}>{t("back")}</Button></div>
          </form>
        ) : (
          <div className="row" style={{ flexWrap: "wrap" }}>
            <Button kind="call" icon="check" busy={act.busy} onClick={() => void act.run(() => call("ticket.approve", base))}>{t("planAccept", { n: plan.tickets.length })}</Button>
            <Button icon="edit" onClick={() => setFeedback("")}>{t("planChange")}</Button>
          </div>
        )}
        <ErrorNote error={act.error} />
      </div>
    </section>
  );
}
