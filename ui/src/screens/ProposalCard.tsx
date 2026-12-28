import { useMemo, useState, type ReactNode } from "react";
import { call, useAction, useQuery } from "../api/client";
import { toApiError, type ApiError } from "../api/transport";
import type { BranchMerge, Project, Proposal, Ticket } from "../api/types.gen";
import { format, go, type Route } from "../app/route";
import { useText, visible, type MessageKey, type TFunction } from "../text";
import { Icon } from "../ui/Icon";
import { Button, Tag, TextArea, TextField } from "../ui/kit";
import { ErrorNote } from "../ui/kit-extra";
import { late } from "./Ticket";

export const PROJECT_FIELDS = [
  "name", "mode", "target_branch", "integration_branch", "checks", "network",
  "try_command", "try_network", "extra_ro_paths", "pipeline", "research_pipeline", "devops_pipeline",
] as const;
export type ProjectField = (typeof PROJECT_FIELDS)[number];
export type ProjectChange = { field: ProjectField; from: unknown; to: unknown };

export const OPEN_SCREENS = [
  "ticket", "merge", "project-settings", "agents", "pipelines", "settings", "add-project",
  "new-agent", "new-pipeline",
] as const;
export type OpenScreen = (typeof OPEN_SCREENS)[number];

export type ParsedProposal =
  | { kind: "ticket.create"; title: string; template: string; priority: string; start: boolean; fields: Record<string, unknown>; assumptions: string[] }
  | { kind: "ticket.change"; id: string; text: string; now: boolean }
  | { kind: "ticket.start" | "ticket.cancel" | "ticket.retry" | "ticket.interrupt"; id: string }
  | { kind: "ticket.priority"; id: string; priority: string }
  | { kind: "ticket.answer"; id: string; text: string; question: string; questionKind: string }
  | { kind: "ticket.reject"; id: string; feedback: string; files: number }
  | { kind: "branch_merge.create"; target: { name: string; sha: string }; sources: { name: string; sha: string; ahead: number | null; uncommitted: boolean }[] }
  | { kind: "branch_merge.renew" | "branch_merge.discard"; ticketId: string }
  | { kind: "merge.prepare" }
  | { kind: "merge.discard"; ticketId: string }
  | { kind: "project.update"; changes: ProjectChange[]; lost: string[] }
  | { kind: "project.pause"; paused: boolean }
  | { kind: "project.remove" }
  | { kind: "chat.set_model"; model: string | null; from: string | null }
  | { kind: "open"; screen: OpenScreen; id?: string };

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const isString = (value: unknown): value is string => typeof value === "string";
const isStringArray = (value: unknown): value is string[] =>
  Array.isArray(value) && value.every(isString);
const isNullableString = (value: unknown): value is string | null => value === null || isString(value);
const isProjectField = (value: unknown): value is ProjectField =>
  typeof value === "string" && (PROJECT_FIELDS as readonly string[]).includes(value);
const isOpenScreen = (value: unknown): value is OpenScreen =>
  typeof value === "string" && (OPEN_SCREENS as readonly string[]).includes(value);
const LIST_FIELDS = new Set<ProjectField>(["checks", "extra_ro_paths"]);

/** Reads stored params defensively. Null means the line cannot be shown or confirmed; old rows of the six old kinds stay readable. */
export function parseProposal(kind: unknown, params: unknown): ParsedProposal | null {
  if (typeof kind !== "string" || !isRecord(params)) return null;
  switch (kind) {
    case "ticket.create": {
      if (!isString(params.title)) return null;
      const template = params.template === undefined ? "free" : params.template;
      const priority = params.priority === undefined ? "normal" : params.priority;
      const start = params.start === undefined ? false : params.start;
      const fields = params.fields === undefined ? {} : params.fields;
      const assumptions = params.assumptions === undefined ? [] : params.assumptions;
      if (!isString(template) || !isString(priority) || typeof start !== "boolean") return null;
      if (!isRecord(fields) || !isStringArray(assumptions)) return null;
      return { kind, title: params.title, template, priority, start, fields, assumptions };
    }
    case "ticket.change": {
      const now = params.now === undefined ? false : params.now;
      if (!isString(params.id) || !isString(params.text) || typeof now !== "boolean") return null;
      return { kind, id: params.id, text: params.text, now };
    }
    case "ticket.start":
    case "ticket.cancel":
    case "ticket.retry":
    case "ticket.interrupt":
      if (!isString(params.id)) return null;
      return { kind, id: params.id };
    case "ticket.priority":
      if (!isString(params.id) || !isString(params.priority)) return null;
      return { kind, id: params.id, priority: params.priority };
    case "ticket.answer": {
      if (!isString(params.id) || !isString(params.text)) return null;
      if (!isRecord(params.seen) || !isRecord(params.seen.question) || !isString(params.seen.question.question)) return null;
      const questionKind = isString(params.seen.question.kind) ? params.seen.question.kind : "question";
      return { kind, id: params.id, text: params.text, question: params.seen.question.question, questionKind };
    }
    case "ticket.reject": {
      if (!isString(params.id) || !isString(params.feedback)) return null;
      if (!isRecord(params.seen) || typeof params.seen.files !== "number" || !Number.isInteger(params.seen.files) || params.seen.files < 0) return null;
      return { kind, id: params.id, feedback: params.feedback, files: params.seen.files };
    }
    case "branch_merge.create": {
      if (!isRecord(params.target) || !isString(params.target.name) || !isString(params.target.sha)) return null;
      if (!Array.isArray(params.sources) || !params.sources.length) return null;
      if (!isRecord(params.seen) || !Array.isArray(params.seen.sources)) return null;
      const seen = new Map<string, { ahead: number | null; uncommitted: boolean }>();
      for (const item of params.seen.sources) {
        if (!isRecord(item) || !isString(item.name) || typeof item.uncommitted !== "boolean") return null;
        if (item.ahead !== null && item.ahead !== undefined && typeof item.ahead !== "number") return null;
        seen.set(item.name, { ahead: typeof item.ahead === "number" ? item.ahead : null, uncommitted: item.uncommitted });
      }
      const sources: { name: string; sha: string; ahead: number | null; uncommitted: boolean }[] = [];
      for (const item of params.sources) {
        if (!isRecord(item) || !isString(item.name) || !isString(item.sha)) return null;
        const facts = seen.get(item.name);
        if (!facts) return null;
        sources.push({ name: item.name, sha: item.sha, ...facts });
      }
      return { kind, target: { name: params.target.name, sha: params.target.sha }, sources };
    }
    case "branch_merge.renew":
    case "branch_merge.discard":
      if (!isString(params.ticket_id)) return null;
      return { kind, ticketId: params.ticket_id };
    case "merge.prepare":
      return { kind };
    case "merge.discard":
      if (!isString(params.ticket_id)) return null;
      return { kind, ticketId: params.ticket_id };
    case "project.update": {
      if (!Array.isArray(params.changes) || !params.changes.length) return null;
      const changes: ProjectChange[] = [];
      for (const item of params.changes) {
        if (!isRecord(item) || !isProjectField(item.field) || !("from" in item) || !("to" in item)) return null;
        if (LIST_FIELDS.has(item.field) && (!isStringArray(item.from) || !isStringArray(item.to))) return null;
        changes.push({ field: item.field, from: item.from, to: item.to });
      }
      if (!isRecord(params.seen) || !isStringArray(params.seen.lost)) return null;
      return { kind, changes, lost: params.seen.lost };
    }
    case "project.pause":
      if (typeof params.paused !== "boolean") return null;
      return { kind, paused: params.paused };
    case "project.remove":
      return { kind };
    case "chat.set_model":
      if (!("model" in params) || !("from" in params) || !isNullableString(params.model) || !isNullableString(params.from)) return null;
      return { kind, model: params.model, from: params.from };
    case "open": {
      if (!isOpenScreen(params.screen)) return null;
      const rawId = params.id;
      let id: string | undefined;
      if (rawId !== undefined && rawId !== null) {
        if (!isString(rawId)) return null;
        id = rawId;
      }
      if (params.screen === "ticket" && !id) return null;
      if (params.screen !== "ticket" && params.screen !== "agents" && params.screen !== "pipelines" && id !== undefined) return null;
      return { kind, screen: params.screen, ...(id === undefined ? {} : { id }) };
    }
    default:
      return null;
  }
}

export function ticketIdFor(parsed: ParsedProposal): string | null {
  switch (parsed.kind) {
    case "ticket.change":
    case "ticket.start":
    case "ticket.cancel":
    case "ticket.retry":
    case "ticket.interrupt":
    case "ticket.priority":
    case "ticket.answer":
    case "ticket.reject":
      return parsed.id;
    case "open":
      return parsed.screen === "ticket" ? parsed.id ?? null : null;
    default:
      return null;
  }
}

export function branchTicketIdFor(parsed: ParsedProposal): string | null {
  return parsed.kind === "branch_merge.renew" || parsed.kind === "branch_merge.discard" ? parsed.ticketId : null;
}

export function startMode(start: boolean, projectMode: Project["doc"]["mode"]): "now" | "auto" | "manual" {
  return start ? "now" : projectMode === "auto" ? "auto" : "manual";
}

/** What "now" does to the ticket of a change: a running one is interrupted, a waiting or paused one starts. */
export function changeNow(now: boolean, state: Ticket["state"]): "proposalInterruptNow" | "proposalStartNow" | null {
  if (!now) return null;
  return state === "running" ? "proposalInterruptNow" : state === "queued" ? "proposalStartNow" : null;
}

export function sameValue(left: unknown, right: unknown): boolean {
  if (Object.is(left, right)) return true;
  if (Array.isArray(left) && Array.isArray(right)) {
    return left.length === right.length && left.every((item, i) => sameValue(item, right[i]));
  }
  if (isRecord(left) && isRecord(right)) {
    const leftKeys = Object.keys(left);
    const rightKeys = Object.keys(right);
    return leftKeys.length === rightKeys.length && leftKeys.every((key) => key in right && sameValue(left[key], right[key]));
  }
  return false;
}

export type ProjectWarnings = {
  modeAuto: boolean;
  checks: boolean;
  tryCommand: boolean;
  extraPaths: boolean;
  network: boolean;
  tryNetwork: boolean;
  lost: boolean;
};

/** `generalNetwork` is what a project without its own network setting gets; undefined while it is not known. */
export function projectChangeWarnings(changes: readonly ProjectChange[], lost: readonly string[], generalNetwork?: boolean): ProjectWarnings {
  const field = (name: ProjectField) => changes.find((change) => change.field === name);
  const changed = (name: ProjectField) => {
    const change = field(name);
    return !!change && !sameValue(change.from, change.to);
  };
  const mode = field("mode");
  const network = field("network");
  const tryNetwork = field("try_network");
  return {
    modeAuto: !!mode && mode.from !== "auto" && mode.to === "auto",
    checks: changed("checks"),
    tryCommand: changed("try_command"),
    extraPaths: changed("extra_ro_paths"),
    network: !!network
      && !(network.from === true || (network.from === null && generalNetwork === true))
      && (network.to === true || (network.to === null && generalNetwork !== false)),
    tryNetwork: !!tryNetwork && tryNetwork.from !== true && tryNetwork.to === true,
    lost: lost.length > 0,
  };
}

export function listDiff(from: readonly string[], to: readonly string[]): { removed: string[]; added: string[] } {
  const right = new Map<string, number>();
  for (const item of to) right.set(item, (right.get(item) ?? 0) + 1);
  const removed: string[] = [];
  for (const item of from) {
    const left = right.get(item) ?? 0;
    if (left > 0) right.set(item, left - 1);
    else removed.push(item);
  }
  const left = new Map<string, number>();
  for (const item of from) left.set(item, (left.get(item) ?? 0) + 1);
  const added: string[] = [];
  for (const item of to) {
    const count = left.get(item) ?? 0;
    if (count > 0) left.set(item, count - 1);
    else added.push(item);
  }
  if (!removed.length && !added.length && from.some((item, i) => item !== to[i])) {
    return { removed: [...from], added: [...to] };
  }
  return { removed, added };
}

function providerOf(model: string | null, defaultModel: string): string {
  const ref = model ?? defaultModel;
  const slash = ref.indexOf("/");
  return slash > 0 ? ref.slice(0, slash) : "";
}

/** The provider to warn about. An unknown current provider counts as another one. */
export function modelProviderChange(from: string | null, to: string | null, defaultModel: string): string | null {
  const before = providerOf(from, defaultModel);
  const after = providerOf(to, defaultModel);
  return after && before !== after ? after : null;
}

export type OpenTarget =
  | { kind: "route"; route: Route }
  | { kind: "add-project" };

export function openTarget(screen: OpenScreen, id: string | undefined, projectId: string): OpenTarget | null {
  switch (screen) {
    case "ticket": return id ? { kind: "route", route: { at: "ticket", project: projectId, ticket: id } } : null;
    case "merge": return { kind: "route", route: { at: "merge", project: projectId } };
    case "project-settings": return { kind: "route", route: { at: "project-settings", project: projectId } };
    case "agents": return { kind: "route", route: id ? { at: "agents", agent: id } : { at: "agents" } };
    case "pipelines": return { kind: "route", route: id ? { at: "pipelines", pipeline: id } : { at: "pipelines" } };
    case "settings": return { kind: "route", route: { at: "settings" } };
    case "add-project": return { kind: "add-project" };
    case "new-agent": return { kind: "route", route: { at: "new-agent" } };
    case "new-pipeline": return { kind: "route", route: { at: "new-pipeline" } };
  }
}

/** The screen a decided proposal links to, when it has one. */
export function decidedLink(
  state: Proposal["state"],
  result: unknown,
  parsed: ParsedProposal | null,
  projectId: string,
): { href: string; label: "viewTicket" | "ticketSeeMerge" } | null {
  if (state !== "confirmed" || !parsed) return null;
  const row = isRecord(result) ? result : {};
  const ticketId = isString(row.ticket_id) ? row.ticket_id : isString(row.id) ? row.id : null;
  const ticket = (id: string | null) => id
    ? { href: format({ at: "ticket", project: projectId, ticket: id }), label: "viewTicket" as const }
    : null;
  switch (parsed.kind) {
    case "ticket.create":
      return ticket(ticketId);
    case "ticket.change":
      return ticket(ticketId ?? parsed.id);
    case "ticket.start":
    case "ticket.cancel":
    case "ticket.retry":
    case "ticket.interrupt":
    case "ticket.priority":
    case "ticket.answer":
    case "ticket.reject":
      return ticket(ticketId ?? parsed.id);
    case "branch_merge.create":
      return ticket(ticketId);
    case "branch_merge.renew":
    case "branch_merge.discard":
      return ticket(ticketId ?? parsed.ticketId);
    case "merge.prepare":
    case "merge.discard":
      return { href: format({ at: "merge", project: projectId }), label: "ticketSeeMerge" };
    default:
      return null;
  }
}

const MERGE_STATE_KEYS: Record<BranchMerge["state"], MessageKey> = {
  preparing: "proposalMergeStatePreparing",
  ready: "proposalMergeStateReady",
  merged: "proposalMergeStateMerged",
  stale: "proposalMergeStateStale",
  discarded: "proposalMergeStateDiscarded",
};

function mergeStateName(state: string, t: TFunction): string {
  const key = MERGE_STATE_KEYS[state as BranchMerge["state"]];
  return key ? t(key) : visible(state);
}

function hiddenHint(text: string): ReactNode {
  return visible(text) !== text ? <span className="mono wrap-anywhere">{visible(text)}</span> : undefined;
}

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return <div className="proposal-fact"><p className="field-label">{label}</p>{children}</div>;
}

function Text({ value }: { value: string }) {
  return <p className="wrap-anywhere proposal-text" style={{ whiteSpace: "pre-wrap" }}>{visible(value)}</p>;
}

function Commit({ sha }: { sha: string }) {
  return <code className="wrap-anywhere selectable proposal-sha">{visible(sha)}</code>;
}

function Warning({ lines, danger }: { lines: string[]; danger?: boolean }) {
  if (!lines.length) return null;
  return (
    <div className={`proposal-warn ${danger ? "proposal-warn-danger" : ""}`} role="note">
      <Icon name="warn" />
      <div className="stack" style={{ gap: 4 }}>
        {lines.map((line, i) => <p key={i} className="wrap-anywhere">{line}</p>)}
      </div>
    </div>
  );
}

function DiffLines({ from, to }: { from: string[]; to: string[] }) {
  const { t } = useText();
  const { removed, added } = listDiff(from, to);
  if (!removed.length && !added.length) {
    if (!from.length) return <p className="muted">{t("proposalNone")}</p>;
    return <ul className="proposal-diff">{from.map((line, i) => <li key={i} className="wrap-anywhere"><code className="wrap-anywhere">{visible(line)}</code></li>)}</ul>;
  }
  return (
    <ul className="proposal-diff">
      {removed.map((line, i) => <li key={`d-${i}`} className="proposal-del wrap-anywhere"><span aria-hidden>− </span><code className="wrap-anywhere">{visible(line)}</code></li>)}
      {added.map((line, i) => <li key={`a-${i}`} className="proposal-add wrap-anywhere"><span aria-hidden>+ </span><code className="wrap-anywhere">{visible(line)}</code></li>)}
    </ul>
  );
}

function LiveTicket({ id, ticket, manual, stage = false }: { id: string; ticket: Ticket | undefined; manual: boolean; stage?: boolean }) {
  const { t, ticketState, ticketTitle, pieceName } = useText();
  const state = ticket ? ticketState(ticket, manual) : null;
  return (
    <div className="stack" style={{ gap: 6 }}>
      <p className="wrap-anywhere"><strong>«{ticket ? visible(ticketTitle(ticket.title, ticket.kind)) : visible(id)}»</strong></p>
      {ticket && state && (
        <div className="row" style={{ flexWrap: "wrap" }}>
          <Tag tone={state.tone} icon={state.icon}>{state.text}</Tag>
          {stage && <span className="small muted wrap-anywhere">{t("proposalStage")}: {visible(ticket.stage ? pieceName(ticket.stage) : t("proposalStageNone"))}</span>}
        </div>
      )}
    </div>
  );
}

function LiveBranchMerge({ merge }: { merge: BranchMerge }) {
  const { t, mergeReason } = useText();
  return (
    <>
      <Fact label={t("branchesInto")}>
        <p className="row" style={{ flexWrap: "wrap" }}><strong className="wrap-anywhere">{visible(merge.target_branch)}</strong><Commit sha={merge.target_sha} /></p>
      </Fact>
      <Fact label={t("proposalState")}><p><Tag>{mergeStateName(merge.state, t)}</Tag></p></Fact>
      <Fact label={t("proposalBranches")}>
        <ol className="proposal-branches">
          {merge.sources.map((source, i) => (
            <li key={`${i}-${source.name}`} className="stack" style={{ gap: 4 }}>
              <span className="row" style={{ flexWrap: "wrap" }}>
                <span className="num muted">{i + 1}.</span>
                <strong className="wrap-anywhere">{visible(source.name)}</strong>
                <Commit sha={source.sha} />
              </span>
              {merge.checked && source.now && (
                <span className="small muted wrap-anywhere">
                  {source.now === "same" ? t("proposalBranchSame") : t(source.now === "moved" ? "proposalBranchMovedNow" : "proposalBranchGoneNow")}
                </span>
              )}
            </li>
          ))}
        </ol>
      </Fact>
      {!merge.checked && <p className="small muted wrap-anywhere">{t("branchNotChecked")}</p>}
      {merge.checked && merge.blocked?.reason && <p className="small muted wrap-anywhere">{mergeReason(merge.blocked.reason)}</p>}
    </>
  );
}

/** Something on the card changed since it was prepared. Any other refusal has its own reason, and asking again would not help. */
export function outOfDate(error: Pick<ApiError, "kind" | "data">): boolean {
  return error.kind === "CONFLICT" || (error.kind === "MERGE" && error.data.reason === "branches");
}

/** What the user wrote in a card, by proposal. It stays while the window is open, until the card is decided: leaving the chat must not bring the model's text back. */
const editedTexts = new Map<number, string>();

export function ProposalCard({ p, project, still, onDecided, onAdd, defaultModel }: {
  p: Proposal; project: Project; still: boolean; onDecided: (proposal: Proposal) => void;
  onAdd: () => void; defaultModel: string;
}) {
  const {
    t, priorityName, templateName, ticketTitle, plural, pipelineName,
  } = useText();
  const parsed = useMemo(() => parseProposal(p.kind, p.params), [p.kind, p.params]);
  const act = useAction();
  const [edited, keepEdited] = useState<string | null>(() => editedTexts.get(p.id) ?? null);
  const setEdited = (text: string) => { editedTexts.set(p.id, text); keepEdited(text); };
  const [refused, setRefused] = useState(false);
  const pending = p.state === "pending";

  const ticketQueryId = parsed ? ticketIdFor(parsed) : null;
  const branchQueryId = parsed ? branchTicketIdFor(parsed) : null;
  const wantsMergeStatus = parsed?.kind === "merge.prepare" || parsed?.kind === "merge.discard";
  const openAgentId = parsed?.kind === "open" && parsed.screen === "agents" ? parsed.id ?? null : null;
  const openPipelineId = parsed?.kind === "open" && parsed.screen === "pipelines" ? parsed.id ?? null : null;

  const ticketQuery = useQuery("ticket.get", ticketQueryId ? { id: ticketQueryId } : null, (e) => e.ticket_id === ticketQueryId);
  const branchQuery = useQuery("branch_merge.get", branchQueryId ? { ticket_id: branchQueryId } : null, (e) => e.ticket_id === branchQueryId || e.kind === "merge");
  const mergeQuery = useQuery("merge.status", wantsMergeStatus ? { project_id: project.doc.id } : null, (e) => e.project_id === project.doc.id || e.kind === "merge" || e.kind === "done");
  const agentQuery = useQuery("agent.get", openAgentId ? { id: openAgentId } : null, (e) => e.kind === "document" && (!e.data.id || e.data.id === openAgentId));
  const pipelineQuery = useQuery("pipeline.get", openPipelineId ? { id: openPipelineId } : null, (e) => e.kind === "document" && !!openPipelineId);

  const settings = useQuery("settings.get", parsed?.kind === "project.update" ? {} : null, (e) => e.kind === "settings");
  const generalNetwork = settings.data
    ? (settings.data.values as { sandbox?: { network?: boolean } }).sandbox?.network === true
    : undefined;

  if (!parsed) {
    return (
      <section className="proposal proposal-plain" aria-label={t("proposalUnreadable")}>
        <p className="wrap-anywhere">{t("proposalUnreadable")}</p>
      </section>
    );
  }

  if (parsed.kind === "open") {
    const target = openTarget(parsed.screen, parsed.id, project.doc.id);
    if (!target) {
      return (
        <section className="proposal proposal-plain" aria-label={t("proposalUnreadable")}>
          <p className="wrap-anywhere">{t("proposalUnreadable")}</p>
        </section>
      );
    }
    const ticket = ticketQuery.data?.ticket;
    const agentName = agentQuery.data?.doc.name ?? parsed.id ?? "";
    const pipelineDoc = pipelineQuery.data;
    const pipelineLabel = pipelineDoc
      ? pipelineName({ id: pipelineDoc.doc.id, name: pipelineDoc.doc.name, builtin: pipelineDoc.builtin })
      : parsed.id ?? "";
    let label: string;
    switch (parsed.screen) {
      case "ticket":
        label = ticket
          ? t("proposalOpenTicketName", { name: visible(ticketTitle(ticket.title, ticket.kind)) })
          : t("proposalOpenTicket");
        break;
      case "merge": label = t("proposalOpenMerge"); break;
      case "project-settings": label = t("proposalOpenProjectSettings"); break;
      case "agents":
        label = parsed.id ? t("proposalOpenAgent", { name: visible(agentName) }) : t("proposalOpenAgents");
        break;
      case "pipelines":
        label = parsed.id ? t("proposalOpenPipeline", { name: visible(pipelineLabel) }) : t("proposalOpenPipelines");
        break;
      case "settings": label = t("proposalOpenSettings"); break;
      case "add-project": label = t("proposalOpenAddProject"); break;
      case "new-agent": label = t("proposalOpenNewAgent"); break;
      case "new-pipeline": label = t("proposalOpenNewPipeline"); break;
    }
    const open = () => {
      if (target.kind === "route") go(target.route);
      else onAdd();
    };
    return (
      <section className="proposal proposal-open" aria-label={t("proposalOpen")}>
        <h3 className="wrap-anywhere">{t("proposalOpen")}</h3>
        <div className="row">
          <Button kind="plain" className="btn-wrap" onClick={open}>{label}</Button>
        </div>
      </section>
    );
  }

  const manual = project.doc.mode === "manual";
  const ticket = ticketQuery.data?.ticket;
  const branchMerge = branchQuery.data?.merge ?? null;
  const mergeStatus = mergeQuery.data;

  const editable = parsed.kind === "ticket.create"
    ? { field: "title" as const, original: parsed.title, value: edited ?? parsed.title }
    : parsed.kind === "ticket.answer"
      ? { field: "text" as const, original: parsed.text, value: edited ?? parsed.text }
      : parsed.kind === "ticket.reject"
        ? { field: "feedback" as const, original: parsed.feedback, value: edited ?? parsed.feedback }
        : null;
  const editParams = editable && edited !== null && edited !== editable.original ? { [editable.field]: editable.value } : null;
  const editReady = !editable || editable.value.trim().length > 0;

  let liveReady = true;
  if (ticketQueryId) liveReady = !ticketQuery.error && ticket !== undefined;
  if (branchQueryId) liveReady = !branchQuery.error && branchMerge !== null;
  // Without the chat agent's model, the card cannot say where "the default" sends the conversation.
  if (parsed.kind === "chat.set_model") liveReady = parsed.model !== null || defaultModel !== "";
  if (wantsMergeStatus) liveReady = !mergeQuery.error && mergeStatus !== undefined;

  const confirm = () => void act.run(async () => {
    try {
      const answer = await call("proposal.confirm", { id: p.id, params: editParams });
      editedTexts.delete(p.id);
      onDecided(answer.proposal);
      if (parsed.kind === "project.remove") go({ at: "welcome" });
    } catch (reason) {
      const error = toApiError(reason);
      if (outOfDate(error)) setRefused(true);
      ticketQuery.reload();
      branchQuery.reload();
      mergeQuery.reload();
      throw reason;
    }
  });
  const dismiss = () => void act.run(async () => {
    const dismissed = await call("proposal.dismiss", { id: p.id });
    editedTexts.delete(p.id);
    onDecided(dismissed);
  });

  let title = "";
  let action = "";
  let dangerous = false;
  let body: ReactNode = null;
  let chatBody: ReactNode = null;
  let warningLines: string[] = [];

  const fieldLabel = (field: ProjectField): string => {
    switch (field) {
      case "name": return t("nameLabel");
      case "mode": return t("modeLabel");
      case "target_branch": return t("yourBranch");
      case "integration_branch": return t("integrationBranch");
      case "checks": return t("checksLabel");
      case "network": return t("proposalFieldNetwork");
      case "try_command": return t("proposalFieldTryCommand");
      case "try_network": return t("proposalFieldTryNetwork");
      case "extra_ro_paths": return t("extraRoLabel");
      case "pipeline": return t("proposalFieldPipeline");
      case "research_pipeline": return t("proposalFieldResearchPipeline");
      case "devops_pipeline": return t("proposalFieldDevopsPipeline");
    }
  };
  const controlName = (control: string): string => {
    switch (control) {
      case "approval": return t("importControlApproval");
      case "review": return t("importControlReview");
      case "qa": return t("importControlQa");
      case "security": return t("importControlSecurity");
      default: return visible(control);
    }
  };
  const scalar = (field: ProjectField, value: unknown): ReactNode => {
    if (field === "network" && value === null) {
      const general = generalNetwork === undefined ? "" : `: ${t(generalNetwork ? "proposalYes" : "proposalNo")}`;
      return <span>{t("proposalInheritedValue")}{general}</span>;
    }
    if (value === null || value === undefined) return <span className="muted">{t("proposalNone")}</span>;
    if (field === "mode") {
      const text = value === "auto" ? t("modeAuto") : value === "manual" ? t("modeManual") : String(value);
      return <span className="wrap-anywhere">{visible(text)}</span>;
    }
    if (field === "network" || field === "try_network") {
      if (value === true) return <span>{t("proposalYes")}</span>;
      if (value === false) return <span>{t("proposalNo")}</span>;
    }
    const text = typeof value === "string" ? value : JSON.stringify(value);
    if (!text) return <span className="muted">{t("proposalNone")}</span>;
    return <span className="wrap-anywhere" style={{ whiteSpace: "pre-wrap" }}>{visible(text)}</span>;
  };
  const modelText = (ref: string | null): string => ref === null
    ? (defaultModel ? t("proposalModelDefaultWith", { model: visible(defaultModel) }) : t("proposalModelDefault"))
    : visible(ref);
  const ticketFacts = (targetId: string, withStage = false): ReactNode => (
    <>
      <LiveTicket id={targetId} ticket={ticket} manual={manual} stage={withStage} />
      {ticketQuery.error && <ErrorNote error={ticketQuery.error} retry={ticketQuery.reload} />}
    </>
  );

  switch (parsed.kind) {
    case "ticket.create": {
      title = t("proposalCreate");
      action = t("proposalCreateAction");
      const startKey = startMode(parsed.start, project.doc.mode) === "now" ? "proposalStartNow"
        : startMode(parsed.start, project.doc.mode) === "auto" ? "proposalStartAuto" : "proposalStartManual";
      const meta = [templateName(parsed.template), t("proposalPrioritySummary", { priority: priorityName(parsed.priority) }), t(startKey)].join(", ");
      body = <p className="small muted wrap-anywhere">{visible(meta)}</p>;
      const titleValue = editable?.value ?? parsed.title;
      chatBody = (
        <>
          {pending && !refused
            ? <TextField label={t("proposalTitleLabel")} value={titleValue} onChange={(e) => setEdited(e.target.value)} hint={hiddenHint(titleValue)} />
            : <p><strong className="wrap-anywhere">{visible(titleValue)}</strong></p>}
          {Object.entries(parsed.fields).map(([key, value]) => {
            if (Array.isArray(value) && !value.length) return null;
            if (Array.isArray(value)) {
              return (
                <Fact key={key} label={fieldLabelFor(key, t)}>
                  <ul className="bullets">{value.map((item, i) => <li key={i} className="wrap-anywhere">{visible(String(item))}</li>)}</ul>
                </Fact>
              );
            }
            if (value === null || value === undefined || value === "" || value === false) return null;
            const text = typeof value === "string" ? value : typeof value === "object" ? JSON.stringify(value) : String(value);
            return <Fact key={key} label={fieldLabelFor(key, t)}><Text value={text} /></Fact>;
          })}
          {parsed.assumptions.length > 0 && (
            <Fact label={t("proposalAssumptions")}>
              <ul className="bullets">{parsed.assumptions.map((item, i) => <li key={i} className="wrap-anywhere">{visible(item)}</li>)}</ul>
            </Fact>
          )}
        </>
      );
      break;
    }
    case "ticket.change": {
      title = t("proposalChange");
      action = t("proposalChangeAction");
      const nowText = pending && !refused && ticket ? changeNow(parsed.now, ticket.state) : null;
      body = (
        <>
          {ticketFacts(parsed.id)}
          {nowText && <p className="small muted wrap-anywhere">{t(nowText)}</p>}
          {ticket && late(ticket) && <p className="small muted wrap-anywhere">{t("proposalChangeNewTicket")}</p>}
        </>
      );
      chatBody = <Text value={parsed.text} />;
      break;
    }
    case "ticket.start":
      title = t("proposalStart");
      action = t("proposalStartAction");
      body = ticketFacts(parsed.id);
      break;
    case "ticket.retry":
      title = t("proposalRetry");
      action = t("proposalRetryAction");
      body = ticketFacts(parsed.id);
      break;
    case "ticket.priority":
      title = t("proposalPriority");
      action = t("proposalPriorityAction");
      body = (
        <>
          {ticketFacts(parsed.id)}
          <p className="small muted wrap-anywhere">
            {pending && !refused && ticket && ticket.priority !== parsed.priority ? `${visible(priorityName(ticket.priority))} → ` : ""}{visible(priorityName(parsed.priority))}
          </p>
        </>
      );
      break;
    case "ticket.interrupt":
      title = t("proposalInterrupt");
      action = t("proposalInterruptAction");
      body = ticketFacts(parsed.id, true);
      break;
    case "ticket.cancel":
      title = t("proposalCancel");
      action = t("proposalCancelAction");
      dangerous = true;
      body = ticketFacts(parsed.id, true);
      warningLines = [t("proposalCancelWarn")];
      break;
    case "ticket.answer": {
      title = t("proposalAnswer");
      action = t("needsYouRespond");
      const answer = editable?.value ?? parsed.text;
      body = (
        <>
          {ticketFacts(parsed.id)}
          <Fact label={t("proposalAnswerQuestion")}>
            <p className="well wrap-anywhere proposal-text" style={{ whiteSpace: "pre-wrap" }}>{visible(parsed.question)}</p>
          </Fact>
        </>
      );
      chatBody = (
        <>
          {pending && !refused
            ? <TextArea label={t("proposalAnswerLabel")} rows={3} maxLength={20000} value={answer} onChange={(e) => setEdited(e.target.value)} hint={hiddenHint(answer)} />
            : <Text value={answer} />}
          <p className="small muted wrap-anywhere">{t("proposalAnswerNote")}</p>
        </>
      );
      break;
    }
    case "ticket.reject": {
      title = t("proposalReject");
      action = t("needsYouReject");
      const feedback = editable?.value ?? parsed.feedback;
      body = (
        <>
          {ticketFacts(parsed.id)}
          <Fact label={t("proposalRejectFilesLabel")}>
            <p className="wrap-anywhere">{plural(parsed.files, "proposalResultFilesOne", "proposalResultFilesMany")}</p>
          </Fact>
        </>
      );
      chatBody = pending && !refused
        ? <TextArea label={t("needsYouWhatChange")} rows={3} maxLength={20000} value={feedback} onChange={(e) => setEdited(e.target.value)} hint={hiddenHint(feedback)} />
        : <Text value={feedback} />;
      break;
    }
    case "branch_merge.create": {
      title = t("proposalBranchCreate");
      action = t("branchesCreate");
      body = (
        <>
          <Fact label={t("branchesInto")}>
            <p className="row" style={{ flexWrap: "wrap" }}>
              <strong className="wrap-anywhere">{visible(parsed.target.name)}</strong>
              <span className="small muted">{t("proposalBranchCommit")}:</span>
              <Commit sha={parsed.target.sha} />
            </p>
          </Fact>
          <Fact label={t("proposalBranches")}>
            <ol className="proposal-branches">
              {parsed.sources.map((source, i) => (
                <li key={`${i}-${source.name}`} className="stack" style={{ gap: 4 }}>
                  <span className="row" style={{ flexWrap: "wrap" }}>
                    <span className="num muted">{i + 1}.</span>
                    <strong className="wrap-anywhere">{visible(source.name)}</strong>
                    <span className="small muted">{t("proposalBranchCommit")}:</span>
                    <Commit sha={source.sha} />
                  </span>
                  <span className="small muted wrap-anywhere">
                    {source.ahead === null ? t("proposalBranchAheadUnknown") : t(source.ahead === 1 ? "proposalBranchAheadOne" : "proposalBranchAheadMany", { n: source.ahead })}
                    {source.uncommitted && <> · {t("branchesDirty")}</>}
                  </span>
                </li>
              ))}
            </ol>
          </Fact>
          <p className="small muted wrap-anywhere">{t("proposalBranchNote")}</p>
        </>
      );
      break;
    }
    case "branch_merge.renew": {
      title = t("proposalBranchRenew");
      action = t("mergePrepareAgain");
      body = (
        <>
          {branchMerge && <LiveBranchMerge merge={branchMerge} />}
          {branchQuery.data && branchMerge === null && <p className="wrap-anywhere">{t("proposalBranchMissing")}</p>}
          {branchQuery.error && <ErrorNote error={branchQuery.error} retry={branchQuery.reload} />}
          {!branchQuery.data && !branchQuery.error && <p className="small muted">{t("loading")}</p>}
        </>
      );
      break;
    }
    case "branch_merge.discard": {
      title = t("proposalBranchDiscard");
      action = t("proposalMergeDiscardAction");
      dangerous = true;
      warningLines = [t("proposalBranchDiscardWarn")];
      body = (
        <>
          {branchMerge && <LiveBranchMerge merge={branchMerge} />}
          {branchQuery.data && branchMerge === null && <p className="wrap-anywhere">{t("proposalBranchMissing")}</p>}
          {branchQuery.error && <ErrorNote error={branchQuery.error} retry={branchQuery.reload} />}
          {!branchQuery.data && !branchQuery.error && <p className="small muted">{t("loading")}</p>}
        </>
      );
      break;
    }
    case "merge.prepare": {
      title = t("proposalMergePrepare");
      action = t("mergePrepare");
      body = (
        <>
          <Fact label={t("proposalMergeFrom")}><p className="wrap-anywhere"><code className="wrap-anywhere">{visible(project.doc.integration_branch)}</code></p></Fact>
          <Fact label={t("proposalMergeTo")}><p className="wrap-anywhere"><code className="wrap-anywhere">{project.doc.target_branch ? visible(project.doc.target_branch) : t("proposalNone")}</code></p></Fact>
          {mergeStatus && mergeStatus.current && <p className="well small wrap-anywhere">{t("proposalMergeReplaces")}</p>}
          <Fact label={t("proposalMergeTickets")}>
            {mergeStatus && mergeStatus.tickets.length > 0
              ? <ul className="bullets">{mergeStatus.tickets.map((item) => <li key={item.id} className="wrap-anywhere">{visible(ticketTitle(item.title, "work"))}</li>)}</ul>
              : <p className="wrap-anywhere">{mergeStatus && mergeStatus.ahead > 0
                ? t(mergeStatus.ahead === 1 ? "proposalMergeAheadOne" : "proposalMergeAheadMany", { n: mergeStatus.ahead })
                : t("proposalMergeNoTickets")}</p>}
          </Fact>
          {mergeQuery.error && <ErrorNote error={mergeQuery.error} retry={mergeQuery.reload} />}
          {!mergeQuery.data && !mergeQuery.error && <p className="small muted">{t("loading")}</p>}
        </>
      );
      break;
    }
    case "merge.discard": {
      title = t("proposalMergeDiscard");
      action = t("proposalMergeDiscardAction");
      dangerous = true;
      warningLines = [t("mergeDiscardAsk")];
      const current = mergeStatus?.current;
      const state = current && current.ticket_id === parsed.ticketId ? mergeStateName(current.state, t) : null;
      body = (
        <>
          <Fact label={t("proposalState")}>
            <p className="wrap-anywhere"><Tag>{state ?? t("proposalMergeNotActive")}</Tag></p>
          </Fact>
          {mergeQuery.error && <ErrorNote error={mergeQuery.error} retry={mergeQuery.reload} />}
          {!mergeQuery.data && !mergeQuery.error && <p className="small muted">{t("loading")}</p>}
        </>
      );
      break;
    }
    case "project.update": {
      title = t("proposalProjectUpdate");
      action = t("proposalProjectUpdateAction");
      const warnings = projectChangeWarnings(parsed.changes, parsed.lost, generalNetwork);
      warningLines = [
        warnings.modeAuto ? t("proposalWarnModeAuto") : "",
        warnings.checks ? t("proposalWarnChecks") : "",
        warnings.tryCommand ? t("proposalWarnTryCommand") : "",
        warnings.extraPaths ? t("proposalWarnExtraPaths") : "",
        warnings.network ? t("proposalWarnNetwork") : "",
        warnings.tryNetwork ? t("proposalWarnTryNetwork") : "",
        warnings.lost ? t("proposalWarnLost", { controls: parsed.lost.map(controlName).join(", ") }) : "",
      ].filter(Boolean);
      body = (
        <>
          {parsed.changes.map((change) => (
            <Fact key={change.field} label={fieldLabel(change.field)}>
              {LIST_FIELDS.has(change.field) && Array.isArray(change.from) && Array.isArray(change.to)
                ? <DiffLines from={change.from as string[]} to={change.to as string[]} />
                : (
                  <div className="proposal-fromto">
                    <span className="proposal-from">{scalar(change.field, change.from)}</span>
                    <span className="proposal-arrow" aria-hidden> → </span>
                    <span className="proposal-to">{scalar(change.field, change.to)}</span>
                  </div>
                )}
            </Fact>
          ))}
          {parsed.lost.length > 0 && (
            <Fact label={t("proposalLost")}>
              <ul className="bullets">{parsed.lost.map((control) => <li key={control} className="wrap-anywhere">{controlName(control)}</li>)}</ul>
            </Fact>
          )}
        </>
      );
      break;
    }
    case "project.pause": {
      title = parsed.paused ? t("proposalPause") : t("proposalResume");
      action = parsed.paused ? t("homePause") : t("homeResume");
      body = (
        <>
          <Fact label={t("proposalState")}><p><Tag>{project.paused ? t("proposalPausedNow") : t("proposalActiveNow")}</Tag></p></Fact>
          <Fact label={t("proposalWhatHappens")}>
            <p className="wrap-anywhere">{parsed.paused ? t("homePaused") : t("proposalResumeEffect")}</p>
          </Fact>
          {project.paused && project.pause_reason && (
            <Fact label={t("proposalReason")}><p className="wrap-anywhere">{t("homePausedReason")}</p></Fact>
          )}
        </>
      );
      break;
    }
    case "project.remove": {
      title = t("removeProject");
      action = t("removeProject");
      dangerous = true;
      warningLines = [t("proposalRemoveWarn")];
      body = (
        <>
          <Fact label={t("nameLabel")}><p className="wrap-anywhere"><strong>{visible(project.doc.name)}</strong></p></Fact>
          <Fact label={t("proposalFolder")}><p className="mono wrap-anywhere selectable">{visible(project.doc.repo)}</p></Fact>
        </>
      );
      break;
    }
    case "chat.set_model": {
      title = t("chatModelLabel");
      action = t("proposalChatModelAction");
      const provider = modelProviderChange(parsed.from, parsed.model, defaultModel);
      if (provider) warningLines = [t("proposalModelProviderWarn", { provider: visible(provider) })];
      body = (
        <div className="proposal-fromto">
          <span className="proposal-from wrap-anywhere">{modelText(parsed.from)}</span>
          <span className="proposal-arrow" aria-hidden> → </span>
          <span className="proposal-to wrap-anywhere">{modelText(parsed.model)}</span>
        </div>
      );
      break;
    }
  }

  const link = decidedLink(p.state, p.result, parsed, project.doc.id);
  const disabled = !still || act.busy || !liveReady || !editReady;
  const stale = pending && refused;

  return (
    <section className={`proposal ${dangerous ? "proposal-danger" : ""}`} aria-label={title}>
      <h3 className="wrap-anywhere">{title}</h3>
      {body}
      {chatBody && (
        <div className="proposal-chat">
          <p className="field-label">{t("proposalChatText")}</p>
          {chatBody}
        </div>
      )}
      <Warning lines={warningLines} danger={dangerous} />
      {stale ? (
        <div className="stack proposal-stale" role="alert">
          <p className="wrap-anywhere">{t("proposalStale")}</p>
          <div className="row"><Button small kind="quiet" busy={act.busy} disabled={!still} onClick={dismiss}>{t("proposalDismiss")}</Button></div>
        </div>
      ) : pending ? (
        <div className="row" style={{ flexWrap: "wrap" }}>
          <Button small kind={dangerous ? "danger" : "primary"} busy={act.busy} disabled={disabled} onClick={confirm}>{action}</Button>
          <Button small kind="quiet" busy={act.busy} disabled={!still} onClick={dismiss}>{t("proposalDismiss")}</Button>
        </div>
      ) : p.state === "confirmed" ? (
        <p className="row proposal-decided"><Tag tone="ok" icon="check">{t("proposalDone")}</Tag>{link && <a href={link.href}>{t(link.label)}</a>}</p>
      ) : (
        <p className="row proposal-decided"><Tag icon="cross">{t("proposalDiscarded")}</Tag></p>
      )}
      {!stale && <ErrorNote error={act.error} />}
    </section>
  );
}

function fieldLabelFor(key: string, t: TFunction): string {
  switch (key) {
    case "description": return t("fieldDescription");
    case "acceptance": return t("fieldAcceptance");
    case "motivation": return t("fieldMotivation");
    case "context": return t("fieldContext");
    case "actual": return t("fieldActual");
    case "expected": return t("fieldExpected");
    case "steps": return t("fieldSteps");
    case "target": return t("fieldTarget");
    case "question": return t("fieldQuestion");
    case "hypotheses": return t("fieldHypotheses");
    case "scope": return t("fieldScope");
    default: return visible(key);
  }
}
