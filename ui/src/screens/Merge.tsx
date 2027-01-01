import { call, transport, useAction, useQuery } from "../api/client";
import type { Merge as MergeDoc, Project } from "../api/types.gen";
import { format, go } from "../app/route";
import { useText, visible } from "../text";
import { Icon } from "../ui/Icon";
import { Button, Empty } from "../ui/kit";
import { Confirm, ErrorNote, Loaded } from "../ui/kit-extra";

/** From the factory's branch to the user's. DevOps prepares it; only this click moves the user's branch. */
export function Merge({ project }: { project: Project }) {
  const { t, plural } = useText();
  const id = project.doc.id;
  const query = useQuery("merge.status", { project_id: id }, (e) => e.project_id === id || e.kind === "merge" || e.kind === "done");
  const act = useAction();
  const target = project.doc.target_branch;
  const done = (work: () => Promise<unknown>) => void act.run(work).then(() => query.reload());
  return (
    <div className="form-page">
      <header><Button kind="quiet" small icon="left" onClick={() => go({ at: "project", project: id })}>{project.doc.name}</Button><h1>{t("mergeHeadingBefore")} <code>{target ?? t("mergeTargetDefault")}</code></h1></header>
      <Loaded query={query}>{(status) => {
        const current = status.current && !["merged", "discarded"].includes(status.current.state) ? status.current : null;
        if (!target) return <section className="stack">
          <div className="notice notice-call"><Icon name="warn" /><span className="grow">{t("mergeErrNoTarget")}</span><Button small onClick={() => go({ at: "project-settings", project: id })}>{t("mergeChooseBranch")}</Button></div>
          {current && <Current merge={current} project={project} busy={act.busy} run={done} />}
        </section>;
        return <>
          {!status.ahead && !current ? (
            <Empty title={t("mergeNothingTitle")} action={<Button icon="folder" onClick={() => act.run(() => transport.openFolder("integration", id))}>{t("mergeOpenIntegration")}</Button>}><p>{t("mergeNothingBody")}</p></Empty>
          ) : <>
            <section className="stack">
              <h2>{status.tickets.length ? plural(status.tickets.length, "mergeFinishedTicketOne", "mergeFinishedTicketMany") : plural(status.ahead, "mergeFinishedCommitOne", "mergeFinishedCommitMany")}</h2>
              <ul className="bullets">{status.tickets.map((ticket) => <li key={ticket.id}><a href={format({ at: "ticket", project: id, ticket: ticket.id })} className="wrap-anywhere">{ticket.title}</a></li>)}</ul>
              <p className="muted">{t("mergeInBranchPre")} <code>{project.doc.integration_branch}</code>{t("mergeInBranchPost")}{status.behind > 0 && (status.behind === 1 ? t("mergeBehindOne", { n: status.behind }) : t("mergeBehindMany", { n: status.behind }))} <a href="#" onClick={(e) => { e.preventDefault(); void act.run(() => transport.openFolder("integration", id)); }}>{t("mergeOpenFolder")}</a></p>
            </section>
            {current ? <Current merge={current} project={project} busy={act.busy} run={done} />
              : <section className="stack"><p>{t("mergePrepareExplain")}</p>
                <div><Button kind="primary" icon="merge" busy={act.busy} onClick={() => done(() => call("merge.prepare", { project_id: id }))}>{t("mergePrepare")}</Button></div></section>}
          </>}
        </>;
      }}</Loaded>
      <ErrorNote error={act.error} />
    </div>
  );
}

function Current({ merge, project, busy, run }: { merge: MergeDoc; project: Project; busy: boolean; run: (work: () => Promise<unknown>) => void }) {
  const { t, backendText, mergeReason } = useText();
  const id = project.doc.id;
  const ticket = merge.ticket_id.startsWith("m-") ? null : merge.ticket_id;
  const found = useQuery("ticket.get", ticket ? { id: ticket } : null, (e) => !!ticket && e.ticket_id === ticket);
  const discard = <Confirm kind="quiet" label={t("mergeDiscard")} ask={t("mergeDiscardAsk")} busy={busy} onYes={() => run(() => call("merge.discard", { ticket_id: merge.ticket_id }))} />;
  if (merge.state === "preparing") {
    const state = found.data?.ticket.state;
    const reason = found.data?.ticket.error;
    const log = ticket && <Button small onClick={() => go({ at: "ticket", project: id, ticket })}>{t("mergeSeeLog")}</Button>;
    if (state === "failed") return <div className="notice notice-bad" role="alert"><Icon name="warn" /><span className="grow wrap-anywhere">{t("mergeFailed")}{reason ? `: ${backendText(reason)}` : "."}</span>{ticket && <Button small kind="primary" busy={busy} onClick={() => run(() => call("ticket.retry", { id: ticket }))}>{t("mergeRetry")}</Button>}{log}{discard}</div>;
    if (state === "needs_you") return <div className="notice notice-call"><Icon name="bell" /><span className="grow">{t("mergeNeedsYou")}</span>{ticket && <Button small kind="call" onClick={() => go({ at: "ticket", project: id, ticket })}>{t("mergeSeeProgress")}</Button>}{discard}</div>;
    if (state === "cancelled") return <div className="notice notice-call"><Icon name="warn" /><span className="grow">{t("mergeCancelled")}</span>{discard}</div>;
    return <div className="notice"><Icon name="spin" /><span className="grow">{t("mergePreparing")}</span>{ticket && <Button small onClick={() => go({ at: "ticket", project: id, ticket })}>{t("mergeSeeProgress")}</Button>}{discard}</div>;
  }
  if (merge.state === "stale") return <div className="notice notice-call"><Icon name="warn" /><span className="grow">{t("mergeErrTargetMoved")}</span><Button kind="primary" small busy={busy} onClick={() => run(() => call("merge.prepare", { project_id: id }))}>{t("mergePrepareAgain")}</Button></div>;
  const stop = merge.blocked;
  return (
    <section className="call">
      <div className="grow stack">
        <h2>{t("mergeReadyTitle")}</h2>
        <p>{ticket ? t("mergeReadyJoined") : t("mergeReadySame")}{t("mergeReadyAcceptPre")}<code>{merge.target_branch}</code>{t("mergeReadyAcceptPost")}</p>
        {!!merge.kept && <p>{t(merge.kept === 1 ? "mergeKeepsOne" : "mergeKeepsMany", { n: merge.kept })}</p>}
        {stop && <div className="stack">
          <p><strong>{stop.reason ? mergeReason(stop.reason) : t("mergeBlockedDefault")}</strong></p>
          {!!stop.files?.length && <ul className="bullets mono">{stop.files.slice(0, 20).map((f) => <li key={f}>{visible(f)}</li>)}</ul>}
          {stop.command && stop.reason !== "dirty" && <details><summary>{t("mergeDoManual")}</summary><pre className="well output">{visible(stop.command)}</pre></details>}
        </div>}
        {stop?.reason === "dirty" && <p>{t("mergeJoinExplain")}</p>}
        <div className="row">{stop?.reason === "dirty" && merge.merge_sha
          ? <JoinButton project={id} ticket={merge.ticket_id} sha={merge.merge_sha} busy={busy} run={run} />
          : <Button kind="call" icon="merge" busy={busy} disabled={!merge.merge_sha} onClick={() => run(() => call("merge.apply", { ticket_id: merge.ticket_id, merge_sha: merge.merge_sha! }))}>{t("mergeApply", { branch: merge.target_branch })}</Button>}
          {ticket && <Button onClick={() => go({ at: "ticket", project: id, ticket })}>{t("mergeSeeWhatDevopsDid")}</Button>}{discard}</div>
      </div>
    </section>
  );
}

/** The uncommitted changes and the merge touch the same lines: a ticket where DevOps joins them. */
export function JoinButton({ project, ticket, sha, busy, run }: { project: string; ticket: string; sha: string; busy: boolean; run: (work: () => Promise<unknown>) => void }) {
  const { t } = useText();
  return <Button kind="call" icon="merge" className="btn-wrap" busy={busy} onClick={() => run(async () => {
    const made = await call("merge.join", { ticket_id: ticket, merge_sha: sha });
    go({ at: "ticket", project, ticket: made.ticket_id });
  })}>{t("mergeJoin")}</Button>;
}
