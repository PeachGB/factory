import type { ReactNode } from "react";
import { call, useAction, useQuery } from "../api/client";
import type { BranchMerge, BranchMergeSource, Project } from "../api/types.gen";
import { go } from "../app/route";
import { useText, visible } from "../text";
import { Icon, type IconName } from "../ui/Icon";
import { Button, Tag } from "../ui/kit";
import { Confirm, ErrorNote } from "../ui/kit-extra";
import { JoinButton } from "./Merge";
import { canAccept, joinsChanges, noticeChoice, preparingTitle, sourceView, staleReason, UNCOMMITTED } from "./branchOrder";

const shortSha = (sha: string) => sha.slice(0, 12);

/** Status and accept of a branch merge, on the ticket page above the pipeline. */
export function BranchMergeCard({ project, merge, ticketState, reload }: { project: Project; merge: BranchMerge; ticketState: BranchMerge["ticket_state"]; reload: () => void }) {
  const { t, mergeReason } = useText();
  const act = useAction();
  const id = project.doc.id;
  const refresh = (work: () => Promise<unknown>) => void act.run(work).then((ok) => { if (ok) reload(); });
  const discard = <Confirm kind="quiet" label={t("mergeDiscard")} ask={t("mergeDiscardAsk")} busy={act.busy} onYes={() => refresh(() => call("branch_merge.discard", { ticket_id: merge.ticket_id }))} />;

  if (merge.state === "merged") return <div className="notice notice-ok"><Icon name="check" /><span className="grow wrap-anywhere">{t("branchMerged")}</span></div>;
  if (merge.state === "discarded") return <div className="notice"><Icon name="skip" /><span className="grow wrap-anywhere">{t("branchDiscarded")}</span></div>;

  const stop = merge.blocked;
  if (merge.state === "stale") {
    const reason = staleReason(stop);
    const reasonText = reason ? mergeReason(reason) : t("branchStaleUnknown");
    return (
      <section className="call branch-card">
        <div className="grow stack">
          <p className="wrap-anywhere"><strong>{reasonText}</strong></p>
          <Sources sources={merge.sources} ticketState={ticketState} checked={merge.checked} />
          {!merge.checked && <Checking reload={reload} />}
          <div className="row">
            <Button kind="primary" small busy={act.busy} onClick={() => void act.run(async () => {
              const next = await call("branch_merge.renew", { ticket_id: merge.ticket_id });
              go({ at: "ticket", project: id, ticket: next.ticket_id });
            })}>{t("mergePrepareAgain")}</Button>
            {discard}
          </div>
          <ErrorNote error={act.error} />
        </div>
      </section>
    );
  }

  if (merge.state === "ready") {
    const shown = merge.merge_sha ?? null;
    const accept = canAccept(merge);
    const readyText = joinsChanges(merge.sources) ? t("mergeJoinReady") : project.doc.checks.length ? t("branchReady") : t("branchReadyNoChecks");
    return (
      <section className="call branch-card">
        <div className="grow stack">
          <h2>{t("mergeReadyTitle")}</h2>
          <p className="wrap-anywhere">{readyText}</p>
          <Sources sources={merge.sources} ticketState={ticketState} checked={merge.checked} />
          {!!merge.kept && <p className="wrap-anywhere">{t(merge.kept === 1 ? "mergeKeepsOne" : "mergeKeepsMany", { n: merge.kept })}</p>}
          {stop && <div className="stack">
            <p className="wrap-anywhere"><strong>{stop.reason ? mergeReason(stop.reason) : t("mergeBlockedDefault")}</strong></p>
            {!!stop.files?.length && <ul className="bullets mono">{stop.files.slice(0, 20).map((f) => <li key={f} className="wrap-anywhere">{visible(f)}</li>)}</ul>}
            {stop.command && stop.reason !== "dirty" && <details><summary>{t("mergeDoManual")}</summary><pre className="well output">{visible(stop.command)}</pre></details>}
          </div>}
          {shown && <p className="small muted wrap-anywhere">{t("branchResult")} <code className="wrap-anywhere selectable">{shown}</code></p>}
          {!merge.checked && <Checking reload={reload} />}
          {stop?.reason === "dirty" && <p className="wrap-anywhere">{t("mergeJoinExplain")}</p>}
          <div className="row">
            {stop?.reason === "dirty" && shown ? <JoinButton project={id} ticket={merge.ticket_id} sha={shown} busy={act.busy} run={refresh} />
            : <Button kind="call" icon="merge" className="btn-wrap" busy={act.busy} disabled={!accept}
              onClick={() => { if (shown && accept) refresh(() => call("branch_merge.apply", { ticket_id: merge.ticket_id, merge_sha: shown })); }}>
              {t("mergeApply", { branch: visible(merge.target_branch) })}
            </Button>}
            {discard}
          </div>
          <ErrorNote error={act.error} />
        </div>
      </section>
    );
  }

  const title = preparingTitle(merge.sources, merge.checked);
  const mergeTitle = joinsChanges(merge.sources) ? t("mergeJoinTitle", { target: visible(merge.target_branch) }) : merge.sources.length === 1
    ? t("ticketTitleMergeBranchesOne", { n: 1, target: visible(merge.target_branch) })
    : t("ticketTitleMergeBranchesMany", { n: merge.sources.length, target: visible(merge.target_branch) });
  const step = title.kind === "merge" ? mergeTitle
    : title.kind === "step"
      ? joinsChanges(merge.sources) ? mergeTitle : <>{t("branchStep", { i: title.index + 1, n: merge.sources.length })}: <code className="wrap-anywhere">{visible(title.name)}</code></>
      : t("branchFinishing");
  return (
    <section className="sheet branch-card">
      <div className="grow stack">
        <h2 className="wrap-anywhere">{step}</h2>
        <Sources sources={merge.sources} ticketState={ticketState} checked={merge.checked} />
        {!merge.checked && <Checking reload={reload} />}
        <div className="row">
          {discard}
        </div>
        <ErrorNote error={act.error} />
      </div>
    </section>
  );
}

function Checking({ reload }: { reload: () => void }) {
  const { t } = useText();
  return (
    <div className="row">
      <span className="small muted grow wrap-anywhere">{t("branchNotChecked")}</span>
      <Button kind="quiet" small onClick={reload}>{t("branchCheckAgain")}</Button>
    </div>
  );
}

function Sources({ sources, ticketState, checked }: { sources: BranchMergeSource[]; ticketState: BranchMerge["ticket_state"]; checked: boolean }) {
  const { t } = useText();
  const currentIcon: IconName = ticketState === "running" ? "spin" : ticketState === "queued" ? "clock" : "dot";
  return (
    <ul className="stack branch-sources">
      {sources.map((source) => {
        const { state, now } = sourceView(source, checked);
        let tone: "ok" | "run" | undefined;
        let icon: IconName | null = null;
        let label: string | null = null;
        if (state === "done") {
          tone = "ok";
          icon = "check";
          label = t("branchDone");
        } else if (state === "current") {
          tone = ticketState === "running" ? "run" : undefined;
          icon = currentIcon;
          label = ticketState === "needs_you" ? t("branchNeedsYouNow") : t("branchCurrent");
        } else if (state === "waiting") {
          icon = "clock";
          label = t("branchWaiting");
        }
        const included = typeof source.inside === "string" && source.inside ? source.inside : null;
        return (
          <li key={source.name} className="stack branch-source">
            <span className="row">
              {source.name === UNCOMMITTED ? <span className="grow wrap-anywhere">{t("mergeYourChanges")}</span> : <code className="grow wrap-anywhere">{visible(source.name)}</code>}
              <span className="mono small muted num">{shortSha(source.sha)}</span>
              {icon && label && <Tag tone={tone} icon={icon}>{label}</Tag>}
            </span>
            {included && <span className="small muted wrap-anywhere">{t("branchInside", { name: visible(included) })}</span>}
            {now && now !== "same" && <span className="small muted wrap-anywhere">{t(now === "moved" ? "branchMoved" : "branchGone", { sha: visible(shortSha(source.sha)) })}</span>}
          </li>
        );
      })}
    </ul>
  );
}

/** One line per active branch merge on the project page. */
export function BranchMergeNotices({ project }: { project: Project }) {
  const id = project.doc.id;
  const query = useQuery("branch_merge.list", { project_id: id }, (e) => ["merge", "done", "failed", "needs_you", "cancelled", "answered", "claimed", "released", "retried", "started", "interrupted", "stage"].includes(e.kind));
  const merges = query.data?.merges ?? [];
  const active = merges.filter((merge) => merge.state !== "merged" && merge.state !== "discarded");
  if (!active.length) return null;
  const hasChecks = project.doc.checks.length > 0;
  return <>{active.map((merge) => <BranchMergeNotice key={merge.ticket_id} merge={merge} projectId={id} hasChecks={hasChecks} reload={query.reload} />)}</>;
}

function BranchMergeNotice({ merge, projectId, hasChecks, reload }: { merge: BranchMerge; projectId: string; hasChecks: boolean; reload: () => void }) {
  const { t, mergeReason } = useText();
  const choice = noticeChoice(merge, merge.sources, hasChecks);
  const names = merge.sources.slice(0, 2).map((source) => source.name === UNCOMMITTED ? t("mergeYourChanges") : visible(source.name));
  const extra = merge.sources.length - names.length;
  const branches = names.length === 0 ? visible(merge.target_branch)
    : names.length === 1 ? names[0]!
      : extra > 0 ? `${names.join(", ")} ${t("branchNoticeMore", { n: extra })}`
        : `${names[0]}${t("branchNoticeAnd")}${names[1]}`;
  const prefix = t("branchNoticePrefix", { branches, target: visible(merge.target_branch) });
  let content: ReactNode;
  switch (choice.text) {
    case "branchReady": case "branchReadyNoChecks": content = t(joinsChanges(merge.sources) ? "mergeJoinReady" : choice.text); break;
    case "staleReason": content = mergeReason(merge.blocked?.reason ?? ""); break;
    case "branchNeedsYou": content = t("branchNeedsYou", { name: visible(choice.sourceName ?? "") }); break;
    case "branchStep": content = <>{t("branchStep", { i: choice.sourceIndex + 1, n: merge.sources.length })}: <code className="wrap-anywhere">{visible(choice.sourceName ?? "")}</code></>; break;
    default: content = t(choice.text); break;
  }
  return (
    <div className={`notice ${choice.tone}`}>
      <Icon name={choice.icon} />
      <span className="grow wrap-anywhere">
        {prefix}{choice.muted ? <span className="muted">{content}</span> : content}
        {choice.showNotChecked && <><br /><span className="small muted">{t("branchNotChecked")}</span></>}
      </span>
      {!merge.checked && <Button small onClick={reload}>{t("branchCheckAgain")}</Button>}
      <Button small onClick={() => go({ at: "ticket", project: projectId, ticket: merge.ticket_id })}>{t("viewTicket")}</Button>
    </div>
  );
}
