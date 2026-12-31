import { useEffect, useMemo, useRef, useState } from "react";
import { call, useAction, useQuery } from "../api/client";
import type { Project, Run, Ticket as TicketDoc } from "../api/types.gen";
import { getReturnPoint, setReturnPoint, takeReturnPoint } from "../app/place";
import { usePipelineState } from "../app/shared";
import { format, go } from "../app/route";
import { AgentPanel, PiecePanel } from "../pipeline/AgentPanel";
import { Stages } from "../pipeline/Stages";
import { currentRuns, slotStates, type Slot } from "../pipeline/layout";
import { useText, visible } from "../text";
import { Icon } from "../ui/Icon";
import { Button, Dialog, Empty, Segments, Tag, TextArea } from "../ui/kit";
import { Confirm, ErrorNote, Loaded, useNow } from "../ui/kit-extra";
import { ModelText } from "../ui/ModelText";
import { BranchMergeCard } from "./BranchMerge";
import { TicketRequests } from "./Requests";
import { DiffView } from "./ticket/Diff";
import { NeedsYou } from "./ticket/NeedsYou";
import { Repairs } from "./ticket/Repairs";
import { RunView } from "./ticket/RunView";
import { UsageView } from "./ticket/UsageView";

type Tab = "activity" | "diff" | "request" | "usage";
type TicketView = { picked: string | null; open: boolean; tab: Tab; scroll: number };
const ticketViews = new Map<string, TicketView>();
const PANEL_ID = "ticket-agent-panel";

export function Ticket({ project, id }: { project: Project; id: string }) {
  const query = useQuery("ticket.get", { id }, (e) => e.ticket_id === id || e.kind === "project");
  return <div className="ticket-page"><Loaded query={query} lines={8}>{({ ticket, runs, cursor }) => <Live project={project} ticket={ticket} runs={runs} cursor={cursor} reload={query.reload} />}</Loaded></div>;
}

function Live({ project, ticket, runs, cursor, reload }: { project: Project; ticket: TicketDoc; runs: Run[]; cursor: number; reload: () => void }) {
  const { t, ticketState, backendText, ago, priorityName, templateName, pieceName, ticketTitle } = useText();
  const manual = project.doc.mode === "manual";
  const { pipeline, error: pipelineError, reload: reloadPipeline } = usePipelineState(
    ticket.pipeline ? { hash: ticket.pipeline.hash } : {
      id: ticket.phase === "subdivide"
        ? project.doc.subdivide_pipeline ?? "subdivide"
        : ticket.kind === "merge" ? project.doc.devops_pipeline : ticket.kind === "research" ? project.doc.research_pipeline : ticket.kind === "plan" ? "plan" : project.doc.pipeline,
    },
    manual || ticket.question?.kind === "approval",
  );
  const current = useMemo(() => currentRuns(ticket, runs), [runs, ticket.generation]);
  const [boot] = useState<TicketView>(() => {
    let view = ticketViews.get(ticket.id) ?? { picked: null, open: false, tab: "activity" as Tab, scroll: 0 };
    const point = getReturnPoint<TicketView>();
    if (point && point.route.at === "ticket" && point.route.project === project.doc.id && point.route.ticket === ticket.id && point.view) view = point.view;
    return view;
  });
  const [picked, setPicked] = useState<string | null>(boot.picked);
  const [open, setOpen] = useState(boot.open);
  const [tab, setTab] = useState<Tab>(boot.tab);
  const scroll = useRef(boot.scroll);
  const scrollRestored = useRef(false);
  const viewRef = useRef<TicketView>(boot);
  const [changing, setChanging] = useState(false);
  const following = current.findLast((r) => r.state === "running")?.node ?? current.at(-1)?.node ?? null;
  const node = picked ?? following;
  const slots = pipeline?.stages.flatMap((s) => s.slots) ?? [];
  const slot = slots.find((s) => s.id === node);
  const panelOpen = open && !!slot;
  const states = pipeline ? slotStates(pipeline.stages, ticket, current) : {};
  const state = ticketState(ticket, manual);
  const subdivideReason = splitReason(ticket.result);
  const branchQuery = useQuery("branch_merge.get", ticket.kind === "merge" ? { ticket_id: ticket.id } : null, (e) => e.ticket_id === ticket.id || e.kind === "merge");
  const branchMerge = branchQuery.data?.merge ?? null;
  const branchKnown = ticket.kind !== "merge" || branchQuery.data !== undefined || branchQuery.error !== null;
  const refresh = () => { branchQuery.reload(); reload(); };
  const focusStage = (id: string | null) => {
    if (!id) return;
    requestAnimationFrame(() => {
      const button = Array.from(document.querySelectorAll<HTMLElement>("[data-stage-id]")).find((el) => el.dataset.stageId === id);
      button?.focus();
    });
  };
  const closePanel = (returnFocus: boolean) => {
    const currentStage = node;
    if (picked === null && currentStage) setPicked(currentStage);
    setOpen(false);
    if (returnFocus && currentStage) focusStage(currentStage);
  };
  const pickNode = (next: string) => {
    if (open && node === next) { closePanel(false); return; }
    setPicked(next);
    setOpen(true);
  };
  const editAgent = (agentId: string) => {
    const page = document.querySelector<HTMLElement>(".page");
    const view: TicketView = { picked: picked ?? node, open, tab, scroll: page?.scrollTop ?? scroll.current };
    viewRef.current = view;
    ticketViews.set(ticket.id, view);
    setReturnPoint({ agent: agentId, route: { at: "ticket", project: project.doc.id, ticket: ticket.id }, view });
    go({ at: "agents", agent: agentId });
  };

  useEffect(() => {
    const point = getReturnPoint();
    if (point && point.route.at === "ticket" && point.route.project === project.doc.id && point.route.ticket === ticket.id) takeReturnPoint();
  }, [project.doc.id, ticket.id]);
  useEffect(() => {
    viewRef.current = { picked, open, tab, scroll: scroll.current };
    ticketViews.set(ticket.id, viewRef.current);
  }, [ticket.id, picked, open, tab]);
  useEffect(() => {
    if (scrollRestored.current) return;
    if (boot.scroll && !pipeline) return;
    const page = document.querySelector<HTMLElement>(".page");
    if (page && boot.scroll) page.scrollTop = boot.scroll;
    scrollRestored.current = true;
  }, [pipeline, boot.scroll]);
  useEffect(() => {
    const page = document.querySelector<HTMLElement>(".page");
    if (!page) return;
    const onScroll = () => {
      scroll.current = page.scrollTop;
      viewRef.current = { ...viewRef.current, scroll: page.scrollTop };
      ticketViews.set(ticket.id, viewRef.current);
    };
    page.addEventListener("scroll", onScroll, { passive: true });
    return () => {
      scroll.current = page.scrollTop;
      page.removeEventListener("scroll", onScroll);
      ticketViews.set(ticket.id, { ...viewRef.current, scroll: page.scrollTop });
    };
  }, [ticket.id]);
  useEffect(() => {
    const keys = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement;
      if (e.key === "Escape") {
        if (target.closest("dialog")) return;
        if (target.closest(".ticket-panel") && target.closest("input, textarea, select, [contenteditable]")) {
          e.preventDefault();
          target.blur();
          return;
        }
        if (open) {
          e.preventDefault();
          closePanel(true);
          return;
        }
        if (target.closest("input, textarea, select, [contenteditable]")) return;
        go({ at: "project", project: project.doc.id });
        return;
      }
      if (e.ctrlKey || e.altKey || e.metaKey || target.closest("input, textarea, select, dialog, [contenteditable]")) return;
      if (e.key === "d") setTab("diff");
      if (e.key === "l") setTab("activity");
      const at = slots[Number(e.key) - 1];
      if (at) { e.preventDefault(); pickNode(at.id); }
    };
    addEventListener("keydown", keys);
    return () => removeEventListener("keydown", keys);
  });

  return (
    <>
      <header className="ticket-head">
        <Button kind="quiet" small icon="left" onClick={() => go({ at: "project", project: project.doc.id })}>{project.doc.name}</Button>
        <div className="row" style={{ alignItems: "flex-start" }}>
          <h1 className="grow wrap-anywhere">{visible(ticketTitle(ticket.title, ticket.kind))}</h1>
          <Actions ticket={ticket} onChange={() => setChanging(true)} reload={reload} hideRetry={ticket.state === "cancelled" && (branchMerge !== null || (ticket.kind === "merge" && !branchKnown))} />
        </div>
        <p className="row muted small" style={{ flexWrap: "wrap" }}>
          <Tag tone={state.tone} icon={state.icon}>{state.text}</Tag>
          <span>{ticket.kind === "merge" ? "merge" : templateName(ticket.template)}{t("homePriority", { priority: priorityName(ticket.priority) })}, {t("ticketCreatedAt", { ago: ago(ticket.created_at) })}</span>
          <span className="mono selectable">{ticket.id}</span>
        </p>
        {ticket.parent_id && (
          <p className="small muted">
            <a href={format({ at: "ticket", project: project.doc.id, ticket: ticket.parent_id })}>
              {t("ticketOrigin", { id: ticket.parent_id })}
            </a>
          </p>
        )}
      </header>
      {ticket.state === "failed"
        ? <div className="notice notice-bad"><Icon name="cross" /><span className="grow wrap-anywhere selectable">{backendText(ticket.error || t("ticketFallbackError"))}</span></div>
        : ticket.error && <div className="notice notice-bad"><Icon name="warn" /><span className="grow wrap-anywhere selectable">{backendText(ticket.error)}</span></div>}
      {ticket.state === "queued" && ticket.not_before && new Date(ticket.not_before) > new Date() && <div className="notice"><Icon name="clock" /><span className="grow">{t("ticketNoModelNotice", { when: ago(ticket.not_before) })}</span></div>}
      {ticket.state === "queued" && ticket.waits_for && <div className="notice"><Icon name="clock" /><span className="grow wrap-anywhere">{t("ticketWaitsFor")} <a href={format({ at: "ticket", project: project.doc.id, ticket: ticket.waits_for.id })}>{visible(ticket.waits_for.title)}</a></span></div>}
      {(ticket.state === "queued" || ticket.state === "running") && ticket.phase === "subdivide" && (
        <div className="notice" role="status">
          <Icon name="pipe" />
          <span className="grow wrap-anywhere">{subdivideReason ? t("ticketSubdivideNotice", { reason: visible(subdivideReason) }) : t("ticketSubdivideNoticeNoReason")}</span>
        </div>
      )}
      {(ticket.state === "done" || ticket.state === "split") && branchKnown && !branchMerge && <Done ticket={ticket} project={project} />}
      {ticket.changes.filter((c) => c.state === "pending").map((c) => <div className="notice" key={c.id}><Icon name="edit" /><span className="grow wrap-anywhere">{t("ticketPendingChange", { text: c.text })}</span></div>)}
      <TicketRequests project={project} ticket={ticket} />
      {ticket.state === "needs_you" && ticket.question && <NeedsYou ticket={ticket} project={project} runs={current} slot={slots.find((s) => s.id === ticket.question!.context.node)} onDiff={() => setTab("diff")} />}
      <Repairs ticket={ticket} />
      {branchMerge && <BranchMergeCard project={project} merge={branchMerge} ticketState={ticket.state} reload={refresh} />}
      {ticket.state === "running" && (ticket.stage === "precheck" || ticket.stage === "diagnose") && <div className="notice" role="status"><Icon name="clock" /><span className="grow">{ticket.stage === "precheck" ? t("runningPrecheck") : t("runningDiagnose")}</span></div>}
      {pipelineError && <ErrorNote error={pipelineError} retry={reloadPipeline} />}
      {pipeline && <Stages stages={pipeline.stages} states={states} selected={node} onSelect={pickNode} label={t("homeStageOf")} runs={current} expanded={open} panelId={PANEL_ID} />}
      <span className="sr-only" role="status" aria-live="polite">{panelOpen && slot ? t("panelAria", { name: slot.label }) : ""}</span>
      <div className="row">
        <Segments label={t("ticketTabsAria")} value={tab} onChange={setTab} options={[["activity", t("tabActivity")], ["diff", t("tabDiff")], ["request", t("tabRequest")], ["usage", t("tabUsage")]]} />
        {panelOpen && picked !== null && <Button kind="quiet" small onClick={() => setPicked(null)}>{t("ticketFollowActive")}</Button>}
      </div>
      <div className={`ticket-body ${panelOpen ? "has-panel" : ""}`}>
        {panelOpen && slot && (
          <aside className="ticket-panel sheet" id={PANEL_ID} aria-label={t("panelAria", { name: slot.label })}>
            {slot.agent ? (
              <AgentPanel key={slot.id} agent={slot.agent} mode="ticket" pipelineHash={ticket.pipeline?.hash ?? null}
                run={current.filter((run) => run.node === slot.id).at(-1)} state={states[slot.id]} mixed={ticket.attempts > 0}
                onEdit={() => editAgent(slot.agent!.id)} onSeeActivity={() => setTab("activity")} />
            ) : (
              <PiecePanel key={slot.id} type={slot.type} label={slot.label} state={states[slot.id]} onSeeActivity={() => setTab("activity")} />
            )}
          </aside>
        )}
        <div className="ticket-tab stack">
          {tab === "activity" && <Activity node={node} slot={slot} runs={current} ticket={ticket} cursor={cursor} />}
          {tab === "diff" && <DiffView ticket={ticket} />}
          {tab === "request" && <Request ticket={ticket} runs={current} />}
          {tab === "usage" && <UsageView runs={runs} name={(id) => slots.find((s) => s.id === id)?.label ?? pieceName(id)} />}
        </div>
      </div>
      {changing && <ChangeDialog ticket={ticket} onClose={() => setChanging(false)} />}
    </>
  );
}

function Activity({ node, slot, runs, ticket, cursor }: { node: string | null; slot: Slot | undefined; runs: Run[]; ticket: TicketDoc; cursor: number }) {
  const { t, pieceName, builtinDescription } = useText();
  const mine = runs.filter((r) => r.node === node);
  const [chosen, setChosen] = useState<number | null>(null);
  useEffect(() => setChosen(null), [node]);
  const run = mine.find((r) => r.id === chosen) ?? mine.at(-1);
  if (!node) return <Empty title={ticket.state === "queued" ? t("ticketQueuedTitle") : t("ticketNoActivityTitle")}><p>{ticket.state === "queued" ? t("ticketQueuedBody") : t("ticketNoStagesBody")}</p></Empty>;
  const name = slot?.label ?? pieceName(node);
  if (!run) return <Empty title={t("ticketNotRunYet", { name })}>{slot?.agent && <p>{builtinDescription(slot.agent, true)}</p>}</Empty>;
  return (
    <div className="stack">
      {mine.length > 1 && <Segments label={t("ticketRoundsOf", { name })} value={String(run.id)} onChange={(v) => setChosen(Number(v))} options={mine.map((r, i) => [String(r.id), t("ticketRoundN", { n: i + 1 })] as const)} />}
      <RunView key={run.id} run={run} name={name} agent={slot?.agent} cursor={cursor} />
    </div>
  );
}

function Request({ ticket, runs }: { ticket: TicketDoc; runs: Run[] }) {
  const { t, ago } = useText();
  const plan = runs.findLast((r) => r.role === "lead" && r.output)?.output as { summary?: string; acceptance_criteria?: string[]; build_task?: string } | undefined;
  const assumptions = [...ticket.assumptions, ...ticket.plan_assumptions];
  const changeText = (c: TicketDoc["changes"][number]) => c.state === "pending" ? t("ticketChangePending") : c.effect === "new_ticket" ? t("ticketChangeNewTicket") : c.effect === "reopened" ? t("ticketChangeReopened") : t("ticketChangeInPlan");
  return (
    <div className="columns">
      <section className="stack"><h2>{t("ticketWhatYouAsked")}</h2><ModelText>{ticket.details || t("ticketNoDescription")}</ModelText>
        {ticket.changes.length > 0 && <><h3>{t("ticketChangesYouAdded")}</h3><ul className="stack">{ticket.changes.map((c) => <li key={c.id} className="well wrap-anywhere">{c.text}<br /><span className="small muted">{changeText(c)}, {ago(c.created_at)}</span></li>)}</ul></>}
      </section>
      <section className="stack">
        {assumptions.length > 0 && <><h2>{t("ticketAssumptions")}</h2><ul className="bullets">{assumptions.map((a, i) => <li key={i}>{a}</li>)}</ul></>}
        <h2>{t("ticketPlan")}</h2>
        {plan ? <><ModelText>{plan.summary ?? ""}</ModelText><h3>{t("ticketPlanAcceptedIf")}</h3><ul className="bullets">{plan.acceptance_criteria?.map((a, i) => <li key={i}>{a}</li>)}</ul></> : <p className="muted">{t("ticketNoPlan")}</p>}
      </section>
    </div>
  );
}

export type SplitChild = { id: string; title: string };

export function splitChildren(result: Record<string, unknown> | null | undefined): SplitChild[] {
  if (!result || !Array.isArray(result.children)) return [];
  return result.children.flatMap((child) => {
    if (!child || typeof child !== "object") return [];
    const raw = child as Record<string, unknown>;
    if (typeof raw.id !== "string" || !raw.id) return [];
    return [{ id: raw.id, title: typeof raw.title === "string" ? raw.title : raw.id }];
  });
}

export function splitReason(result: Record<string, unknown> | null | undefined): string | null {
  if (!result || typeof result.reason !== "string" || !result.reason) return null;
  return result.reason;
}

export function Done({ ticket, project }: { ticket: TicketDoc; project: Project }) {
  const { t } = useText();
  const sha = typeof ticket.result?.sha === "string" ? ticket.result.sha : null;
  if (ticket.state === "split") {
    const reason = splitReason(ticket.result);
    const children = splitChildren(ticket.result);
    return (
      <div className="notice notice-ok">
        <Icon name="pipe" />
        <div className="grow stack" style={{ gap: 4 }}>
          <span className="grow wrap-anywhere">{t(ticket.kind === "plan" ? "ticketPlanDone" : "ticketSplitDone", { n: children.length })}</span>
          {reason && <span className="small wrap-anywhere">{t("ticketSplitReason", { reason: visible(reason) })}</span>}
          {children.length > 0 && (
            <ul className="bullets" aria-label={t("ticketSplitChildren")}>
              {children.map((child) => (
                <li key={child.id}>
                  <a
                    href={format({ at: "ticket", project: project.doc.id, ticket: child.id })}
                    onClick={(e) => { e.preventDefault(); go({ at: "ticket", project: project.doc.id, ticket: child.id }); }}
                  >{visible(child.title)}</a>{" "}
                  <code className="small muted selectable">{child.id}</code>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    );
  }
  if (ticket.kind === "research") return <div className="notice notice-ok"><Icon name="check" /><span className="grow">{t("ticketResearchDone")}</span></div>;
  if (ticket.kind === "merge") return <div className="notice notice-ok"><Icon name="check" /><span className="grow">{t("ticketMergeDonePrefix")}{sha && <> (<code className="selectable">{sha.slice(0, 10)}</code>)</>}{t("ticketMergeDoneSuffix")}</span><Button small onClick={() => go({ at: "merge", project: project.doc.id })}>{t("ticketSeeMerge")}</Button></div>;
  if (!sha) return <div className="notice notice-ok"><Icon name="check" /><span className="grow">{t("ticketAlreadyDone")}</span></div>;
  return <div className="notice notice-ok"><Icon name="check" /><span className="grow">{t("ticketDonePrefix")} <code>{project.doc.integration_branch}</code>{sha && <> (<code className="selectable">{sha.slice(0, 10)}</code>)</>}.</span><Button small onClick={() => go({ at: "merge", project: project.doc.id })}>{t("ticketSeeMerge")}</Button></div>;
}

function Actions({ ticket, onChange, reload, hideRetry }: { ticket: TicketDoc; onChange: () => void; reload: () => void; hideRetry?: boolean }) {
  const { t } = useText();
  const act = useAction();
  const now = useNow(30_000);
  const send = (method: "ticket.start" | "ticket.interrupt" | "ticket.cancel" | "ticket.retry") => void act.run(async () => { await call(method, { id: ticket.id }); reload(); });
  const waiting = ticket.not_before && new Date(ticket.not_before).getTime() > now;
  const open = ["queued", "running", "needs_you"].includes(ticket.state);
  return (
    <div className="stack" style={{ alignItems: "flex-end" }}>
      <div className="row">
        {ticket.state === "queued" && (ticket.start !== "now" || waiting) && <Button kind="primary" icon="play" busy={act.busy} onClick={() => send("ticket.start")}>{t("ticketStart")}</Button>}
        {ticket.state === "running" && <Button icon="pause" busy={act.busy} onClick={() => send("ticket.interrupt")}>{t("ticketPause")}</Button>}
        {(ticket.state === "failed" || (ticket.state === "cancelled" && !hideRetry)) && <Button kind="primary" icon="play" busy={act.busy} onClick={() => send("ticket.retry")}>{t("ticketRetry")}</Button>}
        {ticket.kind !== "merge" && ticket.state !== "cancelled" && <Button icon="edit" onClick={onChange}>{t("ticketRequestChange")}</Button>}
        {ticket.state === "queued" && <Priority ticket={ticket} reload={reload} />}
        {open && <Confirm label={t("ticketCancel")} ask={t("ticketCancelAsk")} busy={act.busy} onYes={() => send("ticket.cancel")} />}
      </div>
      <ErrorNote error={act.error} />
    </div>
  );
}

function Priority({ ticket, reload }: { ticket: TicketDoc; reload: () => void }) {
  const { t, priorityName } = useText();
  const act = useAction();
  return <select className="select" style={{ width: "auto" }} aria-label={t("ticketPriorityLabel")} disabled={act.busy} value={ticket.priority} onChange={(e) => void act.run(async () => { await call("ticket.priority", { id: ticket.id, priority: e.target.value as TicketDoc["priority"] }); reload(); })}>
    {(["high", "normal", "low"] as const).map((p) => <option key={p} value={p}>{t("ticketPriorityOption", { priority: priorityName(p) })}</option>)}
  </select>;
}

/** A change requested now becomes a new ticket when the target already finished or is integrating. */
export function late(ticket: Pick<TicketDoc, "state" | "stage">): boolean {
  return ticket.state === "done" || ticket.state === "split" || ["commit", "sync", "integrate"].includes(ticket.stage ?? "");
}

function ChangeDialog({ ticket, onClose }: { ticket: TicketDoc; onClose: () => void }) {
  const { t } = useText();
  const [text, setText] = useState("");
  const [when, setWhen] = useState<"later" | "now">("later");
  const [moved, setMoved] = useState<string | null>(null);
  const act = useAction();
  const running = ticket.state === "running";
  const isLate = late(ticket);
  const send = () => void act.run(async () => {
    const result = await call("ticket.change", { id: ticket.id, text: text.trim(), now: running && when === "now" });
    if (result.predicted === "new_ticket" && result.ticket_id !== ticket.id) setMoved(result.ticket_id); else onClose();
  });
  if (moved) return <Dialog title={t("ticketNewCreatedTitle")} onClose={onClose} footer={<Button kind="primary" onClick={() => { onClose(); go({ at: "ticket", project: ticket.project_id!, ticket: moved }); }}>{t("ticketSeeNewTicket")}</Button>}><p>{t("ticketNewCreatedBody")}</p></Dialog>;
  return (
    <Dialog title={t("ticketRequestChangeTitle")} onClose={onClose} footer={<><Button onClick={onClose}>{t("back")}</Button><Button kind="primary" disabled={!text.trim()} busy={act.busy} onClick={send}>{t("ticketRequestSubmit")}</Button></>}>
      <TextArea label={t("ticketRequestChangeLabel")} autoFocus value={text} maxLength={20000} onChange={(e) => setText(e.target.value)} />
      {isLate ? <p className="well">{ticket.state === "done" || ticket.state === "split" ? t("ticketRequestDoneLate") : t("ticketRequestIntegratingLate")}</p>
        : ticket.state === "needs_you" ? <p className="well">{t("ticketRequestWaiting")}</p>
        : running && <div className="stack" style={{ gap: 6 }}>
          <span className="field-label">{t("ticketRequestWhenLabel")}</span>
          <Segments label={t("ticketRequestWhenAria")} value={when} onChange={setWhen} options={[["later", t("ticketRequestWhenLater")], ["now", t("ticketRequestWhenNow")]]} />
          <p className="field-hint">{when === "later" ? t("ticketRequestLaterHint") : t("ticketRequestNowHint")}</p>
        </div>}
      {!isLate && <p className="muted small">{t("ticketRequestRebuildHint")}</p>}
      <ErrorNote error={act.error} />
    </Dialog>
  );
}
