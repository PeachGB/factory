import { useEffect, useMemo, useState } from "react";
import { call, useAction, useQuery } from "../api/client";
import type { Project, Run, Ticket as TicketDoc } from "../api/types.gen";
import { usePipelineState } from "../app/crew";
import { go } from "../app/route";
import { currentRuns, slotStates, type Slot } from "../table/layout";
import { Table } from "../table/Table";
import { PIECE, PRIORITY, TEMPLATE, ago, backendText, ticketState } from "../text/es";
import { Icon } from "../ui/Icon";
import { Button, Dialog, Empty, Segments, Tag, TextArea } from "../ui/kit";
import { Confirm, ErrorNote, Loaded, useNow } from "../ui/kit-extra";
import { ModelText } from "../ui/ModelText";
import { DiffView } from "./ticket/Diff";
import { NeedsYou } from "./ticket/NeedsYou";
import { RunView } from "./ticket/RunView";
import { UsageView } from "./ticket/UsageView";

type Tab = "activity" | "diff" | "request" | "usage";

export function Ticket({ project, id }: { project: Project; id: string }) {
  const query = useQuery("ticket.get", { id }, (e) => e.ticket_id === id);
  return <div className="ticket-page"><Loaded query={query} lines={8}>{({ ticket, runs, cursor }) => <Live project={project} ticket={ticket} runs={runs} cursor={cursor} reload={query.reload} />}</Loaded></div>;
}

function Live({ project, ticket, runs, cursor, reload }: { project: Project; ticket: TicketDoc; runs: Run[]; cursor: number; reload: () => void }) {
  const manual = project.doc.mode === "manual";
  const { pipeline, error: pipelineError, reload: reloadPipeline } = usePipelineState(ticket.pipeline ? { hash: ticket.pipeline.hash } : { id: ticket.kind === "merge" ? project.doc.devops_pipeline : ticket.kind === "research" ? project.doc.research_pipeline : project.doc.pipeline }, manual || ticket.question?.kind === "approval");
  const current = useMemo(() => currentRuns(ticket, runs), [runs, ticket.generation]);
  const [picked, setPicked] = useState<string | null>(null);
  const [tab, setTab] = useState<Tab>("activity");
  const [changing, setChanging] = useState(false);
  const following = current.findLast((r) => r.state === "running")?.node ?? current.at(-1)?.node ?? null;
  const node = picked ?? following;
  const slots = pipeline?.bars.flatMap((b) => b.slots) ?? [];
  const slot = slots.find((s) => s.id === node);
  const states = pipeline ? slotStates(pipeline.bars, ticket, current) : {};
  const look = ticketState(ticket, manual);
  const pickNode = (next: string) => { setPicked(next === picked ? null : next); setTab("activity"); };

  useEffect(() => {
    const keys = (e: KeyboardEvent) => {
      if (e.ctrlKey || e.altKey || e.metaKey || (e.target as HTMLElement).closest("input, textarea, select, dialog")) return;
      if (e.key === "Escape") go({ at: "project", project: project.doc.id });
      if (e.key === "d") setTab("diff");
      if (e.key === "l") setTab("activity");
      const at = slots[Number(e.key) - 1];
      if (at) pickNode(at.id);
    };
    addEventListener("keydown", keys);
    return () => removeEventListener("keydown", keys);
  });

  return (
    <>
      <header className="ticket-head">
        <Button kind="quiet" small icon="left" onClick={() => go({ at: "project", project: project.doc.id })}>{project.doc.name}</Button>
        <div className="row" style={{ alignItems: "flex-start" }}>
          <h1 className="grow wrap-anywhere">{ticket.title}</h1>
          <Actions project={project} ticket={ticket} onChange={() => setChanging(true)} reload={reload} />
        </div>
        <p className="row muted small" style={{ flexWrap: "wrap" }}>
          <Tag tone={look.tone} icon={look.icon}>{look.text}</Tag>
          <span>{ticket.kind === "merge" ? "merge" : TEMPLATE[ticket.template]}, prioridad {PRIORITY[ticket.priority]}, creado {ago(ticket.created_at)}</span>
          <span className="mono selectable">{ticket.id}</span>
        </p>
      </header>
      {ticket.state === "failed"
        ? <div className="notice notice-bad"><Icon name="cross" /><span className="grow wrap-anywhere selectable">{backendText(ticket.error || "El ticket falló sin dejar un motivo.")}</span></div>
        : ticket.error && <div className="notice notice-bad"><Icon name="warn" /><span className="grow wrap-anywhere selectable">{backendText(ticket.error)}</span></div>}
      {ticket.state === "queued" && ticket.not_before && new Date(ticket.not_before) > new Date() && <div className="notice"><Icon name="clock" /><span className="grow">Ningún modelo de esta etapa está disponible. Reintenta solo {ago(ticket.not_before)}.</span></div>}
      {ticket.state === "done" && <Done ticket={ticket} project={project} />}
      {ticket.changes.filter((c) => c.state === "pending").map((c) => <div className="notice" key={c.id}><Icon name="edit" /><span className="grow wrap-anywhere">Cambio pedido, entra en la próxima etapa: {c.text}</span></div>)}
      {ticket.state === "needs_you" && ticket.question && <NeedsYou ticket={ticket} project={project} runs={current} slot={slots.find((s) => s.id === ticket.question!.context.node)} onDiff={() => setTab("diff")} />}
      {pipelineError && <ErrorNote error={pipelineError} retry={reloadPipeline} />}
      {pipeline && <Table bars={pipeline.bars} states={states} selected={node} onSelect={pickNode} label="Etapas del ticket" />}
      <div className="row">
        <Segments label="Qué ver" value={tab} onChange={setTab} options={[["activity", "Actividad"], ["diff", "Cambios"], ["request", "Pedido y plan"], ["usage", "Consumo"]]} />
        {picked && tab === "activity" && ticket.state === "running" && <Button kind="quiet" small onClick={() => setPicked(null)}>Volver a seguir el juego</Button>}
      </div>
      {tab === "activity" && <Activity node={node} slot={slot} runs={current} ticket={ticket} cursor={cursor} />}
      {tab === "diff" && <DiffView ticket={ticket} />}
      {tab === "request" && <Request ticket={ticket} runs={current} />}
      {tab === "usage" && <UsageView runs={current} name={(id) => slots.find((s) => s.id === id)?.label ?? PIECE[id] ?? id} />}
      {changing && <ChangeDialog ticket={ticket} onClose={() => setChanging(false)} />}
    </>
  );
}

function Activity({ node, slot, runs, ticket, cursor }: { node: string | null; slot: Slot | undefined; runs: Run[]; ticket: TicketDoc; cursor: number }) {
  const mine = runs.filter((r) => r.node === node);
  const [chosen, setChosen] = useState<number | null>(null);
  useEffect(() => setChosen(null), [node]);
  const run = mine.find((r) => r.id === chosen) ?? mine.at(-1);
  if (!node) return <Empty title={ticket.state === "queued" ? "Todavía no arrancó" : "Sin actividad"}><p>{ticket.state === "queued" ? "Cuando arranque vas a ver acá qué hace cada agente." : "Este ticket no llegó a jugar ninguna etapa."}</p></Empty>;
  const name = slot?.label ?? PIECE[node] ?? node;
  if (!run) return <Empty title={`${name} todavía no jugó`}>{slot?.agent && <p>{slot.agent.personality}</p>}</Empty>;
  return (
    <div className="stack">
      {mine.length > 1 && <Segments label={`Vueltas de ${name}`} value={String(run.id)} onChange={(v) => setChosen(Number(v))} options={mine.map((r, i) => [String(r.id), `Vuelta ${i + 1}`] as const)} />}
      <RunView key={run.id} run={run} name={name} agent={slot?.agent} cursor={cursor} />
    </div>
  );
}

function Request({ ticket, runs }: { ticket: TicketDoc; runs: Run[] }) {
  const plan = runs.findLast((r) => r.role === "lead" && r.output)?.output as { summary?: string; acceptance_criteria?: string[]; build_task?: string } | undefined;
  const assumptions = [...ticket.assumptions, ...ticket.plan_assumptions];
  return (
    <div className="columns">
      <section className="stack"><h2>Lo que pediste</h2><ModelText>{ticket.details || "_Sin descripción._"}</ModelText>
        {ticket.changes.length > 0 && <><h3>Cambios que agregaste</h3><ul className="stack">{ticket.changes.map((c) => <li key={c.id} className="well wrap-anywhere">{c.text}<br /><span className="small muted">{c.state === "pending" ? "entra en la próxima etapa" : c.effect === "new_ticket" ? "pasó a un ticket nuevo" : c.effect === "reopened" ? "reabrió la construcción" : "entró en el plan"}, {ago(c.created_at)}</span></li>)}</ul></>}
      </section>
      <section className="stack">
        {assumptions.length > 0 && <><h2>Supuestos</h2><ul className="bullets">{assumptions.map((a, i) => <li key={i}>{a}</li>)}</ul></>}
        <h2>El plan</h2>
        {plan ? <><ModelText>{plan.summary ?? ""}</ModelText><h3>Se da por bueno si</h3><ul className="bullets">{plan.acceptance_criteria?.map((a, i) => <li key={i}>{a}</li>)}</ul></> : <p className="muted">Todavía no hay plan.</p>}
      </section>
    </div>
  );
}

function Done({ ticket, project }: { ticket: TicketDoc; project: Project }) {
  const sha = typeof ticket.result?.sha === "string" ? ticket.result.sha : null;
  if (ticket.kind === "research") return <div className="notice notice-ok"><Icon name="check" /><span className="grow">La investigación terminó. El informe está en la actividad de su última etapa.</span></div>;
  if (ticket.kind === "merge") return <div className="notice notice-ok"><Icon name="check" /><span className="grow">El merge terminó{sha && <> (<code className="selectable">{sha.slice(0, 10)}</code>)</>}. El resultado espera tu OK en la pantalla de merge.</span><Button small onClick={() => go({ at: "merge", project: project.doc.id })}>Ver el merge</Button></div>;
  return <div className="notice notice-ok"><Icon name="check" /><span className="grow">Quedó en <code>{project.doc.integration_branch}</code>{sha && <> (<code className="selectable">{sha.slice(0, 10)}</code>)</>}.</span><Button small onClick={() => go({ at: "merge", project: project.doc.id })}>Ver el merge</Button></div>;
}

function Actions({ project, ticket, onChange, reload }: { project: Project; ticket: TicketDoc; onChange: () => void; reload: () => void }) {
  const act = useAction();
  const now = useNow(30_000);
  const send = (method: "ticket.start" | "ticket.interrupt" | "ticket.cancel" | "ticket.retry") => void act.run(async () => { await call(method, { id: ticket.id }); reload(); });
  const waiting = ticket.not_before && new Date(ticket.not_before).getTime() > now;
  const open = ["queued", "running", "needs_you"].includes(ticket.state);
  return (
    <div className="stack" style={{ alignItems: "flex-end" }}>
      <div className="row">
        {ticket.state === "queued" && (ticket.start !== "now" || waiting) && <Button kind="primary" icon="play" busy={act.busy} onClick={() => send("ticket.start")}>Arrancar</Button>}
        {ticket.state === "running" && <Button icon="pause" busy={act.busy} onClick={() => send("ticket.interrupt")}>Pausar</Button>}
        {(ticket.state === "failed" || ticket.state === "cancelled") && <Button kind="primary" icon="play" busy={act.busy} onClick={() => send("ticket.retry")}>Jugar de nuevo</Button>}
        {ticket.kind !== "merge" && ticket.state !== "cancelled" && <Button icon="edit" onClick={onChange}>Pedir un cambio</Button>}
        {ticket.state === "queued" && <Priority project={project} ticket={ticket} reload={reload} />}
        {open && <Confirm label="Cancelar" ask="¿Cancelar el ticket?" busy={act.busy} onYes={() => send("ticket.cancel")} />}
      </div>
      <ErrorNote error={act.error} />
    </div>
  );
}

function Priority({ ticket, reload }: { project: Project; ticket: TicketDoc; reload: () => void }) {
  const act = useAction();
  return <select className="select" style={{ width: "auto" }} aria-label="Prioridad" disabled={act.busy} value={ticket.priority} onChange={(e) => void act.run(async () => { await call("ticket.priority", { id: ticket.id, priority: e.target.value as TicketDoc["priority"] }); reload(); })}>
    {(["high", "normal", "low"] as const).map((p) => <option key={p} value={p}>Prioridad {PRIORITY[p]}</option>)}
  </select>;
}

function ChangeDialog({ ticket, onClose }: { ticket: TicketDoc; onClose: () => void }) {
  const [text, setText] = useState("");
  const [when, setWhen] = useState<"later" | "now">("later");
  const [moved, setMoved] = useState<string | null>(null);
  const act = useAction();
  const running = ticket.state === "running";
  const late = ticket.state === "done" || ["commit", "sync", "integrate"].includes(ticket.stage ?? "");
  const send = () => void act.run(async () => {
    const result = await call("ticket.change", { id: ticket.id, text: text.trim(), now: running && when === "now" });
    if (result.predicted === "new_ticket" && result.ticket_id !== ticket.id) setMoved(result.ticket_id); else onClose();
  });
  if (moved) return <Dialog title="Se creó un ticket nuevo" onClose={onClose} footer={<Button kind="primary" onClick={() => { onClose(); go({ at: "ticket", project: ticket.project_id!, ticket: moved }); }}>Ver el ticket nuevo</Button>}><p>Este ticket ya estaba terminado, así que tu cambio va en otro.</p></Dialog>;
  return (
    <Dialog title="Pedir un cambio" onClose={onClose} footer={<><Button onClick={onClose}>Volver</Button><Button kind="primary" disabled={!text.trim()} busy={act.busy} onClick={send}>Pedir el cambio</Button></>}>
      <TextArea label="¿Qué querés cambiar o sumar?" autoFocus value={text} maxLength={20000} onChange={(e) => setText(e.target.value)} />
      {late ? <p className="well">Este ticket ya {ticket.state === "done" ? "terminó" : "se está integrando"}: el cambio va a un ticket nuevo.</p>
        : ticket.state === "needs_you" ? <p className="well">El ticket te está esperando. El cambio entra cuando contestes.</p>
        : running && <div className="stack" style={{ gap: 6 }}>
          <span className="field-label">¿Cuándo entra?</span>
          <Segments label="Cuándo entra" value={when} onChange={setWhen} options={[["later", "Al terminar la etapa"], ["now", "Ya mismo"]]} />
          <p className="field-hint">{when === "later" ? "La etapa que está en juego termina tranquila y después entra tu cambio." : "Corta la etapa que está en juego. Los archivos que ya escribió quedan, pero se pierde lo que estaba pensando."}</p>
        </div>}
      {!late && <p className="muted small">Si ya hay algo construido, se vuelve a construir y a revisar con tu cambio incluido.</p>}
      <ErrorNote error={act.error} />
    </Dialog>
  );
}
