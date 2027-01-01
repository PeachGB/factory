import { useEffect, useState } from "react";
import { call, useAction, useQuery } from "../api/client";
import type { Project, Request, Ticket } from "../api/types.gen";
import { useText, visible, type MessageKey } from "../text";
import { Icon } from "../ui/Icon";
import { Button } from "../ui/kit";
import { ErrorNote } from "../ui/kit-extra";

const REQUEST_EVENTS = new Set([
  "created", "claimed", "needs_you", "answered", "released", "done", "split", "split_requested", "failed",
  "cancelled", "cancel_requested", "new_generation", "stage", "change", "ticket", "retried", "priority",
  "started", "interrupted", "warning", "turn_continued",
]);

export function outcomeKey(
  request: Pick<Request, "kind" | "outcome">,
  mode: Project["doc"]["mode"],
  targetStart?: Ticket["start"] | null,
): MessageKey | null {
  if (request.kind === "ticket") return mode === "manual" ? "requestManual" : "requestAuto";
  switch (request.outcome) {
    case "applied": return "requestOutcomeApplied";
    case "on_retry": return "requestOutcomeRetry";
    case "after_answer": return "requestOutcomeAnswer";
    case "after_approval": return "requestOutcomeApproval";
    case "new_ticket": return mode === "auto" || targetStart === "now" ? "requestOutcomeNewAuto" : "requestOutcomeNew";
    case "cancelled": return "requestOutcomeCancelled";
    default: return null;
  }
}

export type TargetLookup =
  | { state: "none"; start?: Ticket["start"] | null }
  | { state: "loading" }
  | { state: "failed" }
  | { state: "loaded"; start: Ticket["start"] };

export function outcomeForCard(
  request: Pick<Request, "kind" | "outcome">,
  mode: Project["doc"]["mode"],
  target: TargetLookup,
): { key: MessageKey | null; confirmDisabled: boolean } {
  if (target.state === "loading") return { key: null, confirmDisabled: true };
  if (target.state === "failed") return { key: outcomeKey(request, mode, "now"), confirmDisabled: false };
  return { key: outcomeKey(request, mode, target.state === "none" ? target.start ?? null : target.start), confirmDisabled: false };
}

/** A checks request cannot be confirmed over checks that moved since it was filed, unless they already are its own. */
export function checksCard(
  request: Pick<Request, "checks" | "checks_changed">,
  currentChecks: string[],
): { stale: boolean; empty: boolean } {
  const proposed = request.checks ?? [];
  const applied = proposed.length === currentChecks.length
    && proposed.every((command, index) => command === currentChecks[index]);
  return { stale: Boolean(request.checks_changed) && !applied, empty: proposed.length === 0 };
}

type Action = ReturnType<typeof useAction>;

/** False for a second after the cards change: a click meant for one card must not land on another that took its place. */
function useSettled(requests: Request[]): boolean {
  const key = requests.map((request) => request.id).join();
  const [settled, setSettled] = useState<string | null>(null);
  useEffect(() => {
    const timer = setTimeout(() => setSettled(key), 1000);
    return () => clearTimeout(timer);
  }, [key]);
  return settled === key;
}

export function ProjectRequests({ project }: { project: Project }) {
  const { t } = useText();
  const act = useAction();
  const query = useQuery("request.list", { project_id: project.doc.id, states: ["pending"] }, (e) => e.kind === "project" || REQUEST_EVENTS.has(e.kind));
  const pending = (query.data?.requests ?? []).filter((request) => request.state === "pending");
  const settled = useSettled(pending);
  if (!pending.length) {
    if (act.error) return <ErrorNote error={act.error} />;
    if (query.error) return <ErrorNote error={query.error} retry={query.reload} />;
    return null;
  }
  return (
    <section className="stack" style={{ flex: "none" }} aria-label={t("requestsTitle")}>
      <div className="stack">
        <h2>{t("requestsTitle")}</h2>
        <p className="muted wrap-anywhere">{t("requestsHelp")}</p>
      </div>
      {pending.map((request) => <RequestCard key={request.id} request={request} project={project} act={act} settled={settled} reload={query.reload} />)}
      {query.error && <ErrorNote error={query.error} retry={query.reload} />}
      <ErrorNote error={act.error} />
    </section>
  );
}

export function TicketRequests({ project, ticket }: { project: Project; ticket: Ticket }) {
  const { t, ago } = useText();
  const act = useAction();
  const query = useQuery("request.list", {
    project_id: project.doc.id, ticket_id: ticket.id, states: ["pending", "confirmed"],
  }, (e) => e.kind === "project" || e.ticket_id === ticket.id);
  const requests = query.data?.requests ?? [];
  const pending = requests.filter((request) => request.state === "pending");
  const settled = useSettled(pending);
  const provenances = requests.filter((request) => request.state === "confirmed" && request.kind === "ticket");
  if (!pending.length && !provenances.length) {
    if (act.error) return <ErrorNote error={act.error} />;
    if (query.error) return <ErrorNote error={query.error} retry={query.reload} />;
    return null;
  }
  return (
    <div className="stack" style={{ flex: "none" }}>
      {pending.length > 0 && <section className="stack" aria-label={t("requestsTitle")}>
        <div className="stack">
          <h2>{t("requestsTitle")}</h2>
          <p className="muted wrap-anywhere">{t("requestsHelp")}</p>
        </div>
        {pending.map((request) => <RequestCard key={request.id} request={request} project={project} act={act} settled={settled} reload={query.reload} targetStart={ticket.start} />)}
      </section>}
      {provenances.map((request) => (
        <p key={request.id} className="small muted wrap-anywhere">
          {t("requestProvenance", { client: visible(request.client), ago: ago(request.decided_at ?? request.created_at) })}
        </p>
      ))}
      {query.error && <ErrorNote error={query.error} retry={query.reload} />}
      <ErrorNote error={act.error} />
    </div>
  );
}

function RequestCard({ request, project, act, settled, reload, targetStart }: {
  request: Request;
  project: Project;
  act: Action;
  settled: boolean;
  reload: () => void;
  targetStart?: Ticket["start"];
}) {
  const { t, ago, templateName } = useText();
  const needTarget = targetStart === undefined && project.doc.mode === "manual" && request.kind === "change"
    && request.outcome === "new_ticket";
  const targetId = needTarget ? request.ticket_id ?? null : null;
  const target = useQuery("ticket.get", targetId ? { id: targetId } : null, (e) => e.ticket_id === targetId);
  const lookup: TargetLookup = !needTarget ? { state: "none", start: targetStart ?? null }
    : !targetId ? { state: "failed" }
      : target.data ? { state: "loaded", start: target.data.ticket.start }
        : target.error ? { state: "failed" }
          : { state: "loading" };
  const { key: outcome, confirmDisabled } = outcomeForCard(request, project.doc.mode, lookup);
  const checks = request.kind === "checks" ? checksCard(request, project.doc.checks) : { stale: false, empty: false };
  const heading = request.kind === "ticket"
    ? t("requestTicket")
    : request.kind === "checks"
      ? t("requestChecks")
      : t("requestChange", { title: visible(request.title) });
  const perform = (work: () => Promise<unknown>) => void act.run(work).then(() => reload());
  const two = project.doc.mode === "manual" && request.kind === "ticket";
  const cancelled = request.outcome === "cancelled";
  return (
    <article className="call" aria-label={heading}>
      <div className="grow stack">
        <h3 className="wrap-anywhere">{heading}</h3>
        <p className="small muted wrap-anywhere">{t("requestFrom", { ago: ago(request.created_at), client: visible(request.client) })}</p>
        {request.kind === "ticket" && <strong className="wrap-anywhere">{visible(request.title)}</strong>}
        {request.template && <span className="small muted wrap-anywhere">{templateName(request.template)}</span>}
        {request.kind === "checks" ? (
          <>
            <p className="small wrap-anywhere">{t("requestChecksHelp")}</p>
            {checks.empty
              ? <p className="small wrap-anywhere">{t("requestChecksEmpty")}</p>
              : <pre className="well wrap-anywhere" style={{ whiteSpace: "pre-wrap" }}>{visible((request.checks ?? []).join("\n"))}</pre>}
            <div className="stack">
              <span className="small muted">{t("requestChecksCurrent")}</span>
              {project.doc.checks.length
                ? <pre className="well wrap-anywhere" style={{ whiteSpace: "pre-wrap" }}>{visible(project.doc.checks.join("\n"))}</pre>
                : <p className="small muted wrap-anywhere">{t("requestChecksNone")}</p>}
            </div>
            {checks.stale && <div className="notice notice-call" role="alert"><Icon name="warn" /><span className="grow wrap-anywhere">{t("requestChecksChanged")}</span></div>}
          </>
        ) : (
          <pre className="well wrap-anywhere" style={{ whiteSpace: "pre-wrap" }}>{visible(request.text)}</pre>
        )}
        {outcome && <p className="small wrap-anywhere">{t(outcome)}</p>}
        <div className="row" style={{ flexWrap: "wrap" }}>
          {!cancelled && <Button kind={two ? "plain" : "primary"} busy={act.busy} disabled={confirmDisabled || checks.stale || !settled}
            onClick={() => perform(() => call("request.confirm", { id: request.id, start: false }))}>{t("requestConfirm")}</Button>}
          {!cancelled && two && <Button kind="primary" icon="play" busy={act.busy} disabled={confirmDisabled || !settled}
            onClick={() => perform(() => call("request.confirm", { id: request.id, start: true }))}>{t("requestConfirmStart")}</Button>}
          <Button kind="quiet" busy={act.busy} disabled={!settled}
            onClick={() => perform(() => call("request.discard", { id: request.id }))}>{t("requestDiscard")}</Button>
        </div>
      </div>
    </article>
  );
}
