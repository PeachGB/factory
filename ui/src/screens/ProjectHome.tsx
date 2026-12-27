import { call, useAction, useQuery } from "../api/client";
import type { Project, TicketRow } from "../api/types.gen";
import { useToast, usePipeline } from "../app/crew";
import { format, go } from "../app/route";
import { currentRuns, slotStates } from "../table/layout";
import { Table } from "../table/Table";
import { MERGE, PRIORITY, TEMPLATE, ago, backendText, errorText, lasted, plural, ticketState } from "../text/es";
import { Icon } from "../ui/Icon";
import { Button, Empty, Segments, Tag } from "../ui/kit";
import { ErrorNote, Loaded, useNow } from "../ui/kit-extra";
import { Chat } from "./Chat";

const RANK = { high: 0, normal: 1, low: 2 };
const CHANGES_ROWS = new Set(["created", "claimed", "needs_you", "answered", "released", "done", "failed", "cancelled", "cancel_requested", "new_generation", "stage", "change", "ticket", "retried", "priority", "started", "interrupted", "warning"]);

export function ProjectHome({ project }: { project: Project }) {
  const id = project.doc.id;
  const list = useQuery("ticket.list", { project_id: id, limit: 200 }, (e) => CHANGES_ROWS.has(e.kind));
  const toast = useToast();
  const manual = project.doc.mode === "manual";
  const act = (work: () => Promise<unknown>) => void work().catch((e) => toast(errorText(e), true));
  const setMode = (mode: "manual" | "auto") => act(() => call("project.update", { doc: { ...project.doc, mode }, base_hash: project.hash }));

  return (
    <div className="home">
      <header className="home-head">
        <h1 className="truncate">{project.doc.name}</h1>
        <Segments label="Modo del proyecto" value={project.doc.mode} options={[["manual", "Manual"], ["auto", "Automático"]]} onChange={setMode} />
        <span className="grow" />
        <Button icon={project.paused ? "play" : "pause"} onClick={() => act(() => call("project.pause", { id, paused: !project.paused }))}>{project.paused ? "Reanudar" : "Pausar"}</Button>
        <Button icon="gear" onClick={() => go({ at: "project-settings", project: id })}>Ajustes del proyecto</Button>
        <Button kind="primary" icon="plus" title="Ctrl+N" onClick={() => go({ at: "new", project: id })}>Nuevo ticket</Button>
      </header>
      <section className="home-main" aria-label="Tickets">
        {project.paused && <div className="notice"><Icon name="pause" /><span className="grow">{project.pause_reason ? "La factory pausó este proyecto porque un ticket no pudo arrancar varias veces seguidas. Revisá los ajustes antes de reanudar." : "El proyecto está en pausa: no arranca tickets nuevos. El que ya está en juego sigue."}</span></div>}
        {project.issues.map((i) => <div key={i.path + i.code} className={`notice ${i.severity === "error" ? "notice-bad" : ""}`}><Icon name="warn" /><span className="grow wrap-anywhere">{i.message}</span></div>)}
        <MergeNotice project={project} />
        <Loaded query={list} lines={6}>{({ tickets }) => <Queue project={project} tickets={tickets} manual={manual} />}</Loaded>
      </section>
      <Chat project={project} />
    </div>
  );
}

function MergeNotice({ project }: { project: Project }) {
  const { merge, doc } = project;
  const current = merge.current;
  const preparingId = current?.state === "preparing" && !current.ticket_id.startsWith("m-") ? current.ticket_id : null;
  const found = useQuery("ticket.get", preparingId ? { id: preparingId } : null, (e) => !!preparingId && e.ticket_id === preparingId);
  if (!doc.target_branch) return (
    <div className="notice notice-call">
      <Icon name="warn" />
      <span className="grow">{MERGE.no_target}</span>
      <Button small onClick={() => go({ at: "project-settings", project: doc.id })}>Elegir la rama</Button>
    </div>
  );
  const ticketState = preparingId ? found.data?.ticket.state : null;
  if (current?.state === "preparing" && ticketState === "failed") return (
    <div className="notice notice-bad">
      <Icon name="warn" /><span className="grow">El merge falló.</span>
      <Button small onClick={() => go({ at: "merge", project: doc.id })}>Ver el merge</Button>
    </div>
  );
  if (current?.state === "preparing" && ticketState === "needs_you") return (
    <div className="notice notice-call">
      <Icon name="bell" /><span className="grow">DevOps te necesita para seguir con el merge.</span>
      <Button small onClick={() => go({ at: "merge", project: doc.id })}>Ver el merge</Button>
    </div>
  );
  if (current?.state === "preparing" && ticketState === "cancelled") return (
    <div className="notice notice-call">
      <Icon name="warn" /><span className="grow">El merge se canceló.</span>
      <Button small onClick={() => go({ at: "merge", project: doc.id })}>Ver el merge</Button>
    </div>
  );
  if (!merge.ahead && !current) return null;
  const count = merge.tickets.length;
  return (
    <div className={`notice ${current?.state === "preparing" ? "" : "notice-ok"}`}>
      <Icon name={current?.state === "preparing" ? "spin" : "merge"} />
      <span className="grow">
        {current?.state === "preparing" ? <>DevOps está preparando el merge a <code>{doc.target_branch}</code>.</>
          : <>{count ? plural(count, "ticket terminado espera", "tickets terminados esperan") : "Hay trabajo terminado que espera"} para pasar a <code>{doc.target_branch}</code>.</>}
      </span>
      <Button small onClick={() => go({ at: "merge", project: doc.id })}>Ver el merge</Button>
    </div>
  );
}

function Queue({ project, tickets, manual }: { project: Project; tickets: TicketRow[]; manual: boolean }) {
  const of = (...states: TicketRow["state"][]) => tickets.filter((t) => states.includes(t.state));
  const playing = of("running");
  const calling = of("needs_you");
  const queued = of("queued").sort((a, b) => RANK[a.priority] - RANK[b.priority] || a.created_at.localeCompare(b.created_at));
  const over = of("done", "failed", "cancelled").sort((a, b) => b.updated_at.localeCompare(a.updated_at));
  if (!tickets.length) {
    return <Empty title="Todavía no hay tickets" action={<Button kind="primary" icon="plus" onClick={() => go({ at: "new", project: project.doc.id })}>Escribir un ticket</Button>}>
      <p>Contale qué querés en un formulario, o charlalo en el chat y que lo arme la factory.</p>
    </Empty>;
  }
  const rows = (list: TicketRow[]) => <ul className="tickets">{list.map((t) => <Row key={t.id} t={t} manual={manual} project={project} />)}</ul>;
  return (
    <>
      {calling.length > 0 && <Section title="Te necesitan">{rows(calling)}</Section>}
      {playing.map((t) => <Playing key={t.id} t={t} project={project} />)}
      <Section title="En cola" count={queued.length}>
        {queued.length ? rows(queued) : <p className="muted">No hay nada esperando.</p>}
      </Section>
      {over.length > 0 && <Section title="Terminados" count={over.length}>{rows(over.slice(0, 30))}</Section>}
    </>
  );
}

function Section({ title, count, children }: { title: string; count?: number; children: React.ReactNode }) {
  return <section className="stack"><h2>{title}{count ? <span className="count num">{count}</span> : null}</h2>{children}</section>;
}

/** The ticket on the pitch, with its pipeline, right on the project page. */
function Playing({ t, project }: { t: TicketRow; project: Project }) {
  const { data } = useQuery("ticket.get", { id: t.id }, (e) => e.ticket_id === t.id && e.kind !== "checks");
  const pipeline = usePipeline(data ? (data.ticket.pipeline ? { hash: data.ticket.pipeline.hash } : { id: project.doc.pipeline }) : null, project.doc.mode === "manual");
  const now = useNow();
  const runs = data ? currentRuns(data.ticket, data.runs) : [];
  const run = runs.findLast((r) => r.state === "running");
  const who = run && pipeline ? pipeline.bars.flatMap((b) => b.slots).find((s) => s.id === run.node)?.label : null;
  return (
    <a className="playing sheet" href={format({ at: "ticket", project: project.doc.id, ticket: t.id })}>
      <span className="row">
        <strong className="grow wrap-anywhere playing-title">{t.title}</strong>
        <Tag tone="run" icon="spin">{who ? `${who}, ${lasted(run!.started_at, null, now)}` : "trabajando"}</Tag>
      </span>
      {pipeline && data ? <Table compact bars={pipeline.bars} states={slotStates(pipeline.bars, data.ticket, runs)} label="Etapas del ticket" /> : null}
    </a>
  );
}

function Row({ t, manual, project }: { t: TicketRow; manual: boolean; project: Project }) {
  const look = ticketState(t, manual);
  const start = useAction();
  const waits = t.state === "queued" && t.start !== "now" && (manual || t.start === "hold");
  return (
    <li className={`ticket ${t.state === "needs_you" ? "ticket-call" : ""}`}>
      <a className="grow" href={format({ at: "ticket", project: project.doc.id, ticket: t.id })}>
        <span className="ticket-title">{t.title}</span>
        <span className="small muted">
          {t.kind === "merge" ? "merge" : TEMPLATE[t.template]}{t.priority !== "normal" && `, prioridad ${PRIORITY[t.priority]}`}, {ago(t.updated_at)}
          {t.state === "failed" && t.error && <span className="wrap-anywhere">. {backendText(t.error).slice(0, 160)}</span>}
        </span>
        <ErrorNote error={start.error} />
      </a>
      <Tag tone={look.tone} icon={look.icon}>{look.text}</Tag>
      {waits && <Button small icon="play" busy={start.busy} onClick={() => start.run(() => call("ticket.start", { id: t.id }))}>Arrancar</Button>}
    </li>
  );
}
