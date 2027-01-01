import { useState, type ReactNode } from "react";
import { call, transport, useAction, useQuery } from "../../api/client";
import type { Project, Run, Ticket } from "../../api/types.gen";
import { keepTyped, typedText } from "../../app/place";
import { go } from "../../app/route";
import { rejected, type Slot } from "../../pipeline/layout";
import { useText, visible } from "../../text";
import { Button, TextArea } from "../../ui/kit";
import { Icon } from "../../ui/Icon";
import { RoleIcon } from "../../ui/RoleIcon";
import { Confirm, ErrorNote } from "../../ui/kit-extra";
import { ModelText } from "../../ui/ModelText";
import { AsksWhy } from "./Repairs";
import { PlanApproval, readPlan } from "./PlanApproval";
import { Stop } from "./Stop";
import { readStop } from "./stopInfo";

export function NeedsYou({ ticket, project, runs, slot, onDiff }: { ticket: Ticket; project: Project; runs: Run[]; slot: Slot | undefined; onDiff: () => void }) {
  if (readPlan(ticket.question!.context)) return <PlanApproval ticket={ticket} manual={project.doc.mode === "manual"} />;
  if (ticket.question!.kind === "approval") return <Approval ticket={ticket} project={project} runs={runs} onDiff={onDiff} />;
  return <Question ticket={ticket} slot={slot} />;
}

/** Text that survives leaving the ticket, such as going to edit the agent, and belongs to this question only. */
function useTyped(ticket: Ticket, field: "answer" | "reject"): [string, (text: string) => void] {
  const key = `${ticket.id}:${ticket.question!.interrupt_id ?? ""}:${field}`;
  const [, draw] = useState(0);
  return [typedText(key), (text) => { keepTyped(key, text); draw((n) => n + 1); }];
}

type MergeContext = {
  kind: string | null;
  index: number | null;
  total: number | null;
  branch: string | null;
  sha: string | null;
  files: string[];
};

function mergeContext(context: unknown): MergeContext | null {
  if (!context || typeof context !== "object" || Array.isArray(context)) return null;
  const raw = (context as Record<string, unknown>).merge;
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const value = raw as Record<string, unknown>;
  const positive = (v: unknown) => typeof v === "number" && Number.isInteger(v) && v > 0 ? v : null;
  return {
    kind: typeof value.kind === "string" ? value.kind : null,
    index: positive(value.index),
    total: positive(value.total),
    branch: typeof value.branch === "string" ? value.branch : null,
    sha: typeof value.sha === "string" ? value.sha : null,
    files: Array.isArray(value.files) ? value.files.filter((f): f is string => typeof f === "string") : [],
  };
}

function Question({ ticket, slot }: { ticket: Ticket; slot: Slot | undefined }) {
  const { t, question: questionCopy, backendText } = useText();
  const { kind, question, interrupt_id, context } = ticket.question!;
  const merge = mergeContext(context);
  const known = questionCopy(kind, merge);
  const ctx = context && typeof context === "object" && !Array.isArray(context) ? context as Record<string, unknown> : {};
  const warning = typeof ctx.warning === "string" && ctx.warning ? ctx.warning : null;
  const stepPrefix = merge ? (merge.kind === "destination" ? t("branchStepTarget") : merge.index && merge.total ? t("branchStep", { i: merge.index, n: merge.total }) : null) : null;
  const listed = merge ? merge.files.length : 0;
  const fileCount = typeof ctx.file_count === "number" && Number.isInteger(ctx.file_count) ? ctx.file_count : null;
  const moreFiles = merge && fileCount !== null && fileCount - listed > 0 ? fileCount - listed : 0;
  const [text, setText] = useTyped(ticket, "answer");
  const act = useAction();
  const stop = readStop(kind, context);
  const fixable = !!stop && (stop.changes.length > 0 || stop.now !== null);
  const answer = (value: string) => void act.run(async () => {
    await call("ticket.answer", { id: ticket.id, interrupt_id: interrupt_id ?? null, text: value });
    setText("");
  });
  return (
    <section className="call" aria-label={t("needsYouAria")}>
      <RoleIcon role={slot?.agent?.role ?? "lead"} size={56} pose="calling" />
      <div className="grow stack">
        <h2>{known?.title ?? (slot ? t("needsYouAsk", { name: slot.label }) : t("needsYouFactoryAsk"))}</h2>
        <AsksWhy ticket={ticket} />
        {warning && <div className="notice notice-bad" role="alert"><Icon name="warn" /><span className="grow wrap-anywhere selectable">{visible(backendText(warning))}</span></div>}
        {known ? <><Stop ticket={ticket} help={known.help} /><details><summary>{t("seeDetails")}</summary><pre className="well wrap-anywhere" style={{ whiteSpace: "pre-wrap", marginTop: 8 }}>{visible(typeof ctx.output === "string" && ctx.output ? `${question}\n\n${ctx.output}` : question)}</pre></details></> : <ModelText>{question}</ModelText>}
        {merge && <div className="well stack" style={{ gap: 6 }}>
          <p className="wrap-anywhere"><strong>
            {stepPrefix && <>{stepPrefix}{merge.branch || merge.sha ? ": " : ""}</>}
            {merge.branch && <code className="wrap-anywhere">{visible(merge.branch)}</code>}
            {merge.branch && merge.sha && " "}
            {merge.sha && <>(<code className="wrap-anywhere">{visible(merge.sha.slice(0, 12))}</code>)</>}
          </strong></p>
          {merge.files.length > 0 && <ul className="bullets mono">{merge.files.map((file, i) => <li key={`${i}-${file}`} className="wrap-anywhere">{visible(file)}</li>)}</ul>}
          {moreFiles > 0 && <p className="small muted wrap-anywhere">{t(moreFiles === 1 ? "branchMoreFilesOne" : "branchMoreFilesMany", { n: moreFiles })}</p>}
        </div>}
        <Other open={!fixable}>
        <form className="stack" onSubmit={(e) => { e.preventDefault(); if (text.trim()) answer(text.trim()); }}>
          <TextArea label={fixable ? t("stopOtherHint") : known ? t("needsYouHintOptional") : t("needsYouAnswer")} rows={3} value={text} maxLength={20000} onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => { if (e.key === "Enter" && e.ctrlKey && text.trim()) answer(text.trim()); }} />
          <div className="row">
            {(!known?.quick || text.trim()) && <Button kind="call" type="submit" busy={act.busy} disabled={!text.trim()}>{t("needsYouRespond")}</Button>}
            {known?.quick && !text.trim() && <Button kind={stop ? "quiet" : "call"} busy={act.busy} onClick={() => answer(known.quick!.text)}>{known.quick.label}</Button>}
            {known?.settings && <Button icon="gear" onClick={() => go({ at: "settings" })}>{t("needsYouGoSettings")}</Button>}
            <span className="grow" />
            <Confirm kind="quiet" label={t("needsYouAbandon")} ask={t("needsYouAbandonAsk")} busy={act.busy} onYes={() => answer("abandon")} />
          </div>
        </form>
        </Other>
        <ErrorNote error={act.error} />
      </div>
    </section>
  );
}

/** With a fix to accept, answering by hand is the second choice and stays folded. */
function Other({ open, children }: { open: boolean; children: ReactNode }) {
  const { t } = useText();
  return open ? <>{children}</> : <details><summary>{t("stopOther")}</summary><div style={{ marginTop: 8 }}>{children}</div></details>;
}

function Approval({ ticket, project, runs, onDiff }: { ticket: Ticket; project: Project; runs: Run[]; onDiff: () => void }) {
  const { t, plural, approvalReviews, backendText } = useText();
  const { interrupt_id, context } = ticket.question!;
  const warning = typeof context.warning === "string" && context.warning ? context.warning : null;
  const tree = String(context.tree ?? "");
  const files = Array.isArray(context.files) ? context.files.length : null;
  const [feedback, setFeedback] = useTyped(ticket, "reject");
  const [rejecting, setRejecting] = useState(!!feedback);
  const act = useAction();
  const verdicts = runs.filter((r) => r.output?.verdict && r.tree === tree);
  const minor = verdicts.reduce((n, r) => n + ((r.output!.findings as unknown[] | undefined)?.length ?? 0), 0);
  const checks = runs.findLast((r) => r.node === "checks");
  const base = { id: ticket.id, interrupt_id: interrupt_id ?? "", tree };
  const reviews = approvalReviews(verdicts.length, minor);
  return (
    <section className="call" aria-label={t("needsYouAria")}>
      <RoleIcon role="lead" size={56} pose="calling" />
      <div className="grow stack">
        <h2>{t("needsYouReadyTitle")}</h2>
        {warning && <div className="notice notice-bad" role="alert"><Icon name="warn" /><span className="grow wrap-anywhere selectable">{backendText(warning)}</span></div>}
        <p>
          {files !== null && <>{plural(files, "needsYouFilesOne", "needsYouFilesMany")}. </>}
          {ticket.checks.length ? (checks && !rejected(checks) ? t("needsYouChecksPassed") : "") : t("needsYouNoChecks")}
          {reviews}
          {t("needsYouApprovalNotIntegrated")}
        </p>
        <Try ticket={ticket} project={project} onDiff={onDiff} />
        {rejecting ? (
          <form className="stack" onSubmit={(e) => { e.preventDefault(); void act.run(async () => { await call("ticket.reject", { ...base, feedback: feedback.trim() }); setFeedback(""); }); }}>
            <TextArea label={t("needsYouWhatChange")} autoFocus rows={3} value={feedback} maxLength={20000} onChange={(e) => setFeedback(e.target.value)} />
            <div className="row"><Button kind="call" type="submit" busy={act.busy} disabled={!feedback.trim()}>{t("needsYouReturnBuild")}</Button><Button kind="quiet" onClick={() => setRejecting(false)}>{t("back")}</Button></div>
          </form>
        ) : (
          <div className="row">
            <Button kind="call" icon="check" busy={act.busy} onClick={() => void act.run(() => call("ticket.approve", base))}>{t("needsYouApprove")}</Button>
            <Button icon="cross" onClick={() => setRejecting(true)}>{t("needsYouReject")}</Button>
          </div>
        )}
        <ErrorNote error={act.error} />
      </div>
    </section>
  );
}

function Try({ ticket, project, onDiff }: { ticket: Ticket; project: Project; onDiff: () => void }) {
  const { t } = useText();
  const act = useAction();
  const [warn, setWarn] = useState(false);
  const events = useQuery("event.list", { ticket_id: ticket.id, kinds: ["try"], limit: 100 }, (e) => e.kind === "try" && e.ticket_id === ticket.id);
  const last = events.data?.events.at(-1);
  const running = last?.data.state === "running" || last?.data.state === "started";
  const output = events.data?.events.map((e) => String(e.data.output ?? "")).join("") ?? "";
  const open = () => void act.run(async () => { await call("ticket.try", { id: ticket.id, run: false }); await transport.openFolder("try", ticket.id); setWarn(true); });
  return (
    <div className="stack">
      <div className="row" style={{ flexWrap: "wrap" }}>
        <Button small icon="file" onClick={onDiff}>{t("needsYouSeeDiff")}</Button>
        <Button small icon="folder" busy={act.busy} onClick={open}>{t("needsYouOpenTry")}</Button>
        {project.doc.try_command && !running && <Button small icon="play" busy={act.busy} onClick={() => void act.run(() => call("ticket.try", { id: ticket.id, run: true }))}>{t("needsYouRunTry")} <code>{visible(project.doc.try_command)}</code></Button>}
        {running && <Button small icon="stop" onClick={() => void act.run(() => call("ticket.try_stop", { id: ticket.id }))}>{t("needsYouStopTry")}</Button>}
      </div>
      {warn && <p className="small">{t("needsYouTryWarning")}</p>}
      {last && <div><p className="small muted">{running ? t("needsYouTryRunning") : `${t("needsYouTryEnded")}${typeof last.data.exit_code === "number" ? t("needsYouTryExitCode", { code: last.data.exit_code }) : ""}.`}</p>{output && <pre className="well output">{visible(output)}</pre>}</div>}
      <ErrorNote error={act.error} />
    </div>
  );
}
