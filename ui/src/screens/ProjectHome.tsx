import { useState } from "react";
import { call, useAction, useQuery } from "../api/client";
import type { Project, TicketRow } from "../api/types.gen";
import { useToast, usePipeline } from "../app/shared";
import { format, go } from "../app/route";
import { Stages } from "../pipeline/Stages";
import { currentRuns, slotStates } from "../pipeline/layout";
import { useText, visible } from "../text";
import { Icon } from "../ui/Icon";
import { Button, Empty, Segments, Tag } from "../ui/kit";
import { ErrorNote, Loaded, useNow } from "../ui/kit-extra";
import { BranchMergeNotices } from "./BranchMerge";
import { Chat } from "./Chat";
import { MergeBranchesDialog } from "./MergeBranches";
import { ProjectRequests } from "./Requests";

const RANK = { high: 0, normal: 1, low: 2 };
const CHANGES_ROWS = new Set(["created", "claimed", "needs_you", "answered", "released", "done", "split", "split_requested", "failed", "cancelled", "cancel_requested", "new_generation", "stage", "change", "ticket", "retried", "priority", "started", "interrupted", "warning", "turn_continued"]);

export function ProjectHome({ project, onAdd }: { project: Project; onAdd: () => void }) {
  const { t, errorText, issueText } = useText();
  const id = project.doc.id;
  const list = useQuery("ticket.list", { project_id: id, limit: 200 }, (e) => CHANGES_ROWS.has(e.kind));
  const toast = useToast();
  const [merging, setMerging] = useState(false);
  const manual = project.doc.mode === "manual";
  const act = (work: () => Promise<unknown>) => void work().catch((e) => toast(errorText(e), true));
  const setMode = (mode: "manual" | "auto") => act(() => call("project.update", { doc: { ...project.doc, mode }, base_hash: project.hash }));

  return (
    <div className="home">
      <header className="home-head">
        <h1 className="truncate">{project.doc.name}</h1>
        <Segments label={t("homeModeAria")} value={project.doc.mode} options={[["manual", t("modeManual")], ["auto", t("modeAuto")]]} onChange={setMode} />
        <span className="grow" />
        <Button icon={project.paused ? "play" : "pause"} onClick={() => act(() => call("project.pause", { id, paused: !project.paused }))}>{project.paused ? t("homeResume") : t("homePause")}</Button>
        <Button icon="gear" onClick={() => go({ at: "project-settings", project: id })}>{t("homeProjectSettings")}</Button>
        <Button icon="merge" onClick={() => setMerging(true)}>{t("branchesButton")}</Button>
        <Button kind="primary" icon="plus" title="Ctrl+N" onClick={() => go({ at: "new", project: id })}>{t("homeNewTicket")}</Button>
      </header>
      <section className="home-main" aria-label={t("homeTicketsAria")}>
        {project.paused && <div className="notice"><Icon name="pause" /><span className="grow">{project.pause_reason ? t("homePausedReason") : t("homePaused")}</span></div>}
        {project.issues.map((i) => <div key={i.path + i.code} className={`notice ${i.severity === "error" ? "notice-bad" : ""}`}><Icon name="warn" /><span className="grow wrap-anywhere">{issueText(i)}</span></div>)}
        <MergeNotice project={project} />
        <BranchMergeNotices project={project} />
        <ProjectRequests project={project} />
        <Loaded query={list} lines={6}>{({ tickets }) => <Queue project={project} tickets={tickets} manual={manual} />}</Loaded>
      </section>
      <Chat project={project} onAdd={onAdd} />
      {merging && <MergeBranchesDialog project={project} onClose={() => setMerging(false)} />}
    </div>
  );
}

function MergeNotice({ project }: { project: Project }) {
  const { t, plural } = useText();
  const { merge, doc } = project;
  const current = merge.current;
  const preparingId = current?.state === "preparing" && !current.ticket_id.startsWith("m-") ? current.ticket_id : null;
  const found = useQuery("ticket.get", preparingId ? { id: preparingId } : null, (e) => !!preparingId && e.ticket_id === preparingId);
  if (!doc.target_branch) return (
    <div className="notice notice-call">
      <Icon name="warn" />
      <span className="grow">{t("mergeErrNoTarget")}</span>
      <Button small onClick={() => go({ at: "project-settings", project: doc.id })}>{t("mergeChooseBranch")}</Button>
    </div>
  );
  const ticketState = preparingId ? found.data?.ticket.state : null;
  if (current?.state === "preparing" && ticketState === "failed") return (
    <div className="notice notice-bad">
      <Icon name="warn" /><span className="grow">{t("homeMergeFailed")}</span>
      <Button small onClick={() => go({ at: "merge", project: doc.id })}>{t("ticketSeeMerge")}</Button>
    </div>
  );
  if (current?.state === "preparing" && ticketState === "needs_you") return (
    <div className="notice notice-call">
      <Icon name="bell" /><span className="grow">{t("homeDevopsNeedsYou")}</span>
      <Button small onClick={() => go({ at: "merge", project: doc.id })}>{t("ticketSeeMerge")}</Button>
    </div>
  );
  if (current?.state === "preparing" && ticketState === "cancelled") return (
    <div className="notice notice-call">
      <Icon name="warn" /><span className="grow">{t("homeMergeCancelled")}</span>
      <Button small onClick={() => go({ at: "merge", project: doc.id })}>{t("ticketSeeMerge")}</Button>
    </div>
  );
  if (!merge.ahead && !current) return null;
  const count = merge.tickets.length;
  return (
    <div className={`notice ${current?.state === "preparing" ? "" : "notice-ok"}`}>
      <Icon name={current?.state === "preparing" ? "spin" : "merge"} />
      <span className="grow">
        {current?.state === "preparing" ? <>{t("homeMergePreparing")} <code>{doc.target_branch}</code>.</>
          : <>{count ? plural(count, "homeWorkTicketsOne", "homeWorkTicketsMany") : t("homeWorkWaiting")} {t("homeWorkFor")} <code>{doc.target_branch}</code>.</>}
      </span>
      <Button small onClick={() => go({ at: "merge", project: doc.id })}>{t("ticketSeeMerge")}</Button>
    </div>
  );
}

function Queue({ project, tickets, manual }: { project: Project; tickets: TicketRow[]; manual: boolean }) {
  const { t } = useText();
  const of = (...states: TicketRow["state"][]) => tickets.filter((ticket) => states.includes(ticket.state));
  const playing = of("running");
  const calling = of("needs_you");
  const queued = of("queued").sort((a, b) => RANK[a.priority] - RANK[b.priority] || a.created_at.localeCompare(b.created_at));
  const over = of("done", "split", "failed", "cancelled").sort((a, b) => b.updated_at.localeCompare(a.updated_at));
  if (!tickets.length) {
    return <Empty title={t("homeNoTicketsTitle")} action={<Button kind="primary" icon="plus" onClick={() => go({ at: "new", project: project.doc.id })}>{t("homeWriteTicket")}</Button>}>
      <p>{t("homeNoTicketsBody")}</p>
    </Empty>;
  }
  const rows = (list: TicketRow[]) => <ul className="tickets">{list.map((ticket) => <Row key={ticket.id} t={ticket} manual={manual} project={project} />)}</ul>;
  return (
    <>
      {calling.length > 0 && <Section title={t("homeNeedsYouSection")}>{rows(calling)}</Section>}
      {playing.map((ticket) => <Playing key={ticket.id} t={ticket} project={project} />)}
      <Section title={t("homeQueuedSection")} count={queued.length}>
        {queued.length ? rows(queued) : <p className="muted">{t("homeNothingWaiting")}</p>}
      </Section>
      {over.length > 0 && <Section title={t("homeFinishedSection")} count={over.length}>{rows(over.slice(0, 30))}</Section>}
    </>
  );
}

function Section({ title, count, children }: { title: string; count?: number; children: React.ReactNode }) {
  return <section className="stack"><h2>{title}{count ? <span className="count num">{count}</span> : null}</h2>{children}</section>;
}

/** The running ticket, with its pipeline, right on the project page. */
function Playing({ t: row, project }: { t: TicketRow; project: Project }) {
  const { t, lasted, ticketTitle } = useText();
  const { data } = useQuery("ticket.get", { id: row.id }, (e) => e.ticket_id === row.id && e.kind !== "checks");
  const pipeline = usePipeline(data ? (data.ticket.pipeline ? { hash: data.ticket.pipeline.hash } : { id: project.doc.pipeline }) : null, project.doc.mode === "manual");
  const now = useNow();
  const runs = data ? currentRuns(data.ticket, data.runs) : [];
  const run = runs.findLast((r) => r.state === "running");
  const who = run && pipeline ? pipeline.stages.flatMap((stage) => stage.slots).find((s) => s.id === run.node)?.label : null;
  return (
    <a className="playing sheet" href={format({ at: "ticket", project: project.doc.id, ticket: row.id })}>
      <span className="row">
        <strong className="grow wrap-anywhere playing-title">{visible(ticketTitle(row.title, row.kind))}</strong>
        <Tag tone="run" icon="spin">{who ? t("homeWorkingNow", { who, duration: lasted(run!.started_at, null, now) }) : t("homeWorking")}</Tag>
      </span>
      {pipeline && data ? <Stages compact stages={pipeline.stages} states={slotStates(pipeline.stages, data.ticket, runs)} label={t("homeStageOf")} /> : null}
    </a>
  );
}

function Row({ t: ticket, manual, project }: { t: TicketRow; manual: boolean; project: Project }) {
  const { t, ticketState, priorityName, templateName, backendText, ago, ticketTitle } = useText();
  const state = ticketState(ticket, manual);
  const start = useAction();
  const waits = ticket.state === "queued" && ticket.start !== "now" && (manual || ticket.start === "hold");
  return (
    <li className={`ticket ${ticket.state === "needs_you" ? "ticket-call" : ""}`}>
      <a className="grow" href={format({ at: "ticket", project: project.doc.id, ticket: ticket.id })}>
        <span className="ticket-title">{visible(ticketTitle(ticket.title, ticket.kind))}</span>
        <span className="small muted">
          {ticket.kind === "merge" ? "merge" : templateName(ticket.template)}{ticket.priority !== "normal" && t("homePriority", { priority: priorityName(ticket.priority) })}, {ago(ticket.updated_at)}
          {ticket.state === "failed" && ticket.error && <span className="wrap-anywhere">. {backendText(ticket.error).slice(0, 160)}</span>}
        </span>
        <ErrorNote error={start.error} />
      </a>
      <Tag tone={state.tone} icon={state.icon}>{state.text}</Tag>
      {waits && <Button small icon="play" busy={start.busy} onClick={() => start.run(() => call("ticket.start", { id: ticket.id }))}>{t("homeStart")}</Button>}
    </li>
  );
}
