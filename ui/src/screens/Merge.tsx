import { call, transport, useAction, useQuery } from "../api/client";
import type { Merge as MergeDoc, Project } from "../api/types.gen";
import { format, go } from "../app/route";
import { MERGE, backendText, plural, visible } from "../text/es";
import { Icon } from "../ui/Icon";
import { Button, Empty } from "../ui/kit";
import { Confirm, ErrorNote, Loaded } from "../ui/kit-extra";

/** From the factory's branch to the user's. DevOps prepares it; only this click moves the user's branch. */
export function Merge({ project }: { project: Project }) {
  const id = project.doc.id;
  const query = useQuery("merge.status", { project_id: id }, (e) => e.project_id === id || e.kind === "merge" || e.kind === "done");
  const act = useAction();
  const target = project.doc.target_branch;
  const done = (work: () => Promise<unknown>) => void act.run(work).then(() => query.reload());
  return (
    <div className="form-page">
      <header><Button kind="quiet" small icon="left" onClick={() => go({ at: "project", project: id })}>{project.doc.name}</Button><h1>Llevar el trabajo a <code>{target ?? "tu rama"}</code></h1></header>
      <Loaded query={query}>{(status) => {
        const current = status.current && !["merged", "discarded"].includes(status.current.state) ? status.current : null;
        if (!target) return <section className="stack">
          <div className="notice notice-call"><Icon name="warn" /><span className="grow">{MERGE.no_target}</span><Button small onClick={() => go({ at: "project-settings", project: id })}>Elegir la rama</Button></div>
          {current && <Current merge={current} project={project} busy={act.busy} run={done} />}
        </section>;
        return <>
          {!status.ahead && !current ? (
            <Empty title="No hay nada para mergear" action={<Button icon="folder" onClick={() => act.run(() => transport.openFolder("integration", id))}>Abrir la carpeta de integración</Button>}><p>Cuando la factory termine un ticket, vas a poder pasarlo a tu rama desde acá.</p></Empty>
          ) : <>
            <section className="stack">
              <h2>{status.tickets.length ? plural(status.tickets.length, "ticket terminado", "tickets terminados") : plural(status.ahead, "commit terminado", "commits terminados")}</h2>
              <ul className="bullets">{status.tickets.map((t) => <li key={t.id}><a href={format({ at: "ticket", project: id, ticket: t.id })} className="wrap-anywhere">{t.title}</a></li>)}</ul>
              <p className="muted">Están en <code>{project.doc.integration_branch}</code>, en una carpeta aparte.{status.behind > 0 && ` Tu rama tiene ${plural(status.behind, "commit que la factory no tiene", "commits que la factory no tiene")}, así que hay que unirlas.`} <a href="#" onClick={(e) => { e.preventDefault(); void act.run(() => transport.openFolder("integration", id)); }}>Abrir la carpeta</a></p>
            </section>
            {current ? <Current merge={current} project={project} busy={act.busy} run={done} />
              : <section className="stack"><p>DevOps une las dos ramas en una copia, resuelve los conflictos, corre los checks y revisa el resultado. Tu rama no se mueve hasta que vos lo aceptes.</p>
                <div><Button kind="primary" icon="merge" busy={act.busy} onClick={() => done(() => call("merge.prepare", { project_id: id }))}>Preparar el merge</Button></div></section>}
          </>}
        </>;
      }}</Loaded>
      <ErrorNote error={act.error} />
    </div>
  );
}

function Current({ merge, project, busy, run }: { merge: MergeDoc; project: Project; busy: boolean; run: (work: () => Promise<unknown>) => void }) {
  const id = project.doc.id;
  const ticket = merge.ticket_id.startsWith("m-") ? null : merge.ticket_id;
  const found = useQuery("ticket.get", ticket ? { id: ticket } : null, (e) => !!ticket && e.ticket_id === ticket);
  const discard = <Confirm kind="quiet" label="Descartar" ask="Se descarta este merge, no el trabajo." busy={busy} onYes={() => run(() => call("merge.discard", { ticket_id: merge.ticket_id }))} />;
  if (merge.state === "preparing") {
    const state = found.data?.ticket.state;
    const reason = found.data?.ticket.error;
    const log = ticket && <Button small onClick={() => go({ at: "ticket", project: id, ticket })}>Ver el log</Button>;
    if (state === "failed") return <div className="notice notice-bad" role="alert"><Icon name="warn" /><span className="grow wrap-anywhere">El merge falló{reason ? `: ${backendText(reason)}` : "."}</span>{ticket && <Button small kind="primary" busy={busy} onClick={() => run(() => call("ticket.retry", { id: ticket }))}>Reintentar</Button>}{log}{discard}</div>;
    if (state === "needs_you") return <div className="notice notice-call"><Icon name="bell" /><span className="grow">DevOps te necesita para seguir con el merge.</span>{ticket && <Button small kind="call" onClick={() => go({ at: "ticket", project: id, ticket })}>Ver cómo va</Button>}{discard}</div>;
    if (state === "cancelled") return <div className="notice notice-call"><Icon name="warn" /><span className="grow">El merge se canceló.</span>{discard}</div>;
    return <div className="notice"><Icon name="spin" /><span className="grow">DevOps está preparando el merge.</span>{ticket && <Button small onClick={() => go({ at: "ticket", project: id, ticket })}>Ver cómo va</Button>}{discard}</div>;
  }
  if (merge.state === "stale") return <div className="notice notice-call"><Icon name="warn" /><span className="grow">{MERGE.target_moved}</span><Button kind="primary" small busy={busy} onClick={() => run(() => call("merge.prepare", { project_id: id }))}>Preparar de nuevo</Button></div>;
  const stop = merge.blocked;
  return (
    <section className="call">
      <div className="grow stack">
        <h2>Listo para tu OK</h2>
        <p>{ticket ? "Las ramas están unidas, pasaron los checks y las revisiones de DevOps." : "Tu rama no tiene nada nuevo, así que no hay conflictos: es lo mismo que ya pasó los checks y las revisiones."} Al aceptar, <code>{merge.target_branch}</code> avanza a este resultado. No se hace push.</p>
        {stop && <div className="stack">
          <p><strong>{MERGE[stop.reason] ?? "Ahora no se puede mergear."}</strong></p>
          {!!stop.files?.length && <ul className="bullets mono">{stop.files.slice(0, 20).map((f) => <li key={f}>{visible(f)}</li>)}</ul>}
          {stop.command && <details><summary>Hacerlo a mano</summary><pre className="well output">{visible(stop.command)}</pre></details>}
        </div>}
        <div className="row"><Button kind="call" icon="merge" busy={busy} disabled={!merge.merge_sha} onClick={() => run(() => call("merge.apply", { ticket_id: merge.ticket_id, merge_sha: merge.merge_sha! }))}>Mergear a {merge.target_branch}</Button>
          {ticket && <Button onClick={() => go({ at: "ticket", project: id, ticket })}>Ver qué hizo DevOps</Button>}{discard}</div>
      </div>
    </section>
  );
}
