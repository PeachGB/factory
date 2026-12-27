import { useLayoutEffect, useRef, useState } from "react";
import { call, useAction, useQuery } from "../api/client";
import type { ChatMessage, Project, Proposal } from "../api/types.gen";
import { format } from "../app/route";
import { Figure } from "../crew/Figure";
import { CAPTAIN } from "../crew/look";
import { PRIORITY, TEMPLATE, visible } from "../text/es";
import { Icon } from "../ui/Icon";
import { Button, Tag, TextField } from "../ui/kit";
import { ErrorNote, Loaded } from "../ui/kit-extra";
import { ModelText } from "../ui/ModelText";

export function Chat({ project }: { project: Project }) {
  const id = project.doc.id;
  const threads = useQuery("chat.threads", { project_id: id }, (e) => e.kind === "chat");
  const [thread, setThread] = useState<string | null | undefined>(undefined);
  const list = threads.data?.threads;
  const current = thread === undefined ? list?.[0]?.id ?? null : thread;
  return (
    <aside className="chat sheet" aria-label="Chat del proyecto">
      <header className="row chat-head">
        <h2 className="grow">Chat</h2>
        {list && list.length > 1 && (
          <select className="select" aria-label="Conversación" style={{ width: 150 }} value={current ?? ""} onChange={(e) => setThread(e.target.value || null)}>
            {current === null && <option value="">Nueva</option>}
            {list.map((t) => <option key={t.id} value={t.id}>{t.title || "Sin título"}</option>)}
          </select>
        )}
        {current && <Button kind="quiet" small icon="plus" onClick={() => setThread(null)}>Nueva</Button>}
      </header>
      <Loaded query={threads}>{() => <Thread key={current ?? "new"} project={project} thread={current} onCreated={setThread} />}</Loaded>
    </aside>
  );
}

function Thread({ project, thread, onCreated }: { project: Project; thread: string | null; onCreated: (id: string) => void }) {
  const query = useQuery("chat.messages", thread ? { thread_id: thread, limit: 100 } : null, (e) => (e.kind === "chat" && e.data.thread_id === thread) || e.kind === "job");
  const [text, setText] = useState("");
  const act = useAction();
  const box = useRef<HTMLDivElement>(null);
  const messages = query.data?.messages ?? [];
  const job = query.data?.pending_job;
  const thinking = job?.state === "queued" || job?.state === "running";
  useLayoutEffect(() => { if (box.current) box.current.scrollTop = box.current.scrollHeight; }, [messages.length, thinking]);
  const send = () => void act.run(async () => {
    const body = text.trim();
    const target = thread ?? (await call("chat.create", { project_id: project.doc.id })).id;
    await call("chat.send", { thread_id: target, text: body });
    setText("");
    if (!thread) onCreated(target); else query.reload();
  });
  return (
    <>
      <div className="chat-lines" ref={box} tabIndex={0} aria-live="polite">
        {!messages.length && !query.loading && (
          <div className="chat-hello">
            <Figure look={CAPTAIN} size={84} />
            <p>Contame qué querés hacer con <strong>{project.doc.name}</strong>. Te ayudo a pensarlo y armo los tickets, pero nada se crea hasta que lo confirmes.</p>
          </div>
        )}
        <ErrorNote error={query.error} retry={query.reload} />
        {messages.map((m) => <Message key={m.id} m={m} project={project} />)}
        {thinking && <p className="row muted small" role="status"><Icon name="spin" />Pensando…<Button kind="quiet" small onClick={() => void act.run(() => call("job.cancel", { id: job!.id }))}>Frenar</Button></p>}
        {job?.state === "failed" && <div className="notice notice-bad"><Icon name="warn" /><span className="grow wrap-anywhere small">No pude contestar. {job.error}</span></div>}
      </div>
      <form className="chat-form" onSubmit={(e) => { e.preventDefault(); if (text.trim() && !thinking) send(); }}>
        <textarea className="textarea" aria-label="Mensaje" rows={2} placeholder="Escribí un mensaje" value={text} maxLength={30000} onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); if (text.trim() && !thinking && !act.busy) send(); } }} />
        <Button kind="primary" icon="send" type="submit" aria-label="Mandar" busy={act.busy} disabled={!text.trim() || thinking} />
      </form>
      <ErrorNote error={act.error} />
    </>
  );
}

function Message({ m, project }: { m: ChatMessage; project: Project }) {
  return (
    <article className={`message message-${m.author}`}>
      <span className="sr-only">{m.author === "user" ? "Vos:" : "Factory:"}</span>
      {m.author === "user" ? <p className="wrap-anywhere selectable" style={{ whiteSpace: "pre-wrap" }}>{m.text}</p> : <ModelText>{m.text}</ModelText>}
      {m.proposals.map((p) => <ProposalCard key={p.id} p={p} project={project} />)}
    </article>
  );
}

const WHAT: Record<Proposal["kind"], [string, string]> = {
  "ticket.create": ["Crear un ticket", "Crear"], "ticket.change": ["Pedir un cambio en un ticket", "Pedir"], "ticket.start": ["Arrancar un ticket", "Arrancar"],
  "ticket.cancel": ["Cancelar un ticket", "Cancelar el ticket"], "ticket.retry": ["Jugar un ticket de nuevo", "Jugar de nuevo"], "ticket.priority": ["Cambiar la prioridad", "Cambiar"],
};
const FIELD: Record<string, string> = { description: "Descripción", acceptance: "Se da por bueno si", motivation: "Motivo", context: "Contexto", actual: "Qué pasa hoy", expected: "Qué debería pasar", steps: "Pasos", target: "Qué parte del código", question: "Pregunta", hypotheses: "Hipótesis", scope: "Alcance" };

/** What the chat wants to do, in full. Nothing happens until the user confirms it here. */
function ProposalCard({ p, project }: { p: Proposal; project: Project }) {
  const act = useAction();
  const params = p.params as { title?: string; template?: keyof typeof TEMPLATE; priority?: keyof typeof PRIORITY; fields?: Record<string, unknown>; assumptions?: string[]; text?: string; id?: string; start?: boolean; now?: boolean };
  const [title, setTitle] = useState(params.title ?? "");
  const pending = p.state === "pending";
  const target = useQuery("ticket.get", params.id ? { id: params.id } : null);
  const made = p.result as { id?: string } | null | undefined;
  const confirm = () => void act.run(() => call("proposal.confirm", { id: p.id, params: params.title !== undefined && title !== params.title ? { ...p.params, title } : null }));
  return (
    <section className="proposal" aria-label={WHAT[p.kind][0]}>
      <h3>{WHAT[p.kind][0]}</h3>
      {params.id && <p className="wrap-anywhere">«{target.data?.ticket.title ?? params.id}»</p>}
      {params.title !== undefined && (pending ? <TextField label="Título" value={title} onChange={(e) => setTitle(e.target.value)} /> : <p><strong className="wrap-anywhere">{params.title}</strong></p>)}
      <p className="small muted">{[params.template && TEMPLATE[params.template], params.priority && `prioridad ${PRIORITY[params.priority]}`, params.start && "arranca enseguida", params.now && "interrumpe la etapa actual"].filter(Boolean).join(", ")}</p>
      {params.text && <p className="well wrap-anywhere">{params.text}</p>}
      {Object.entries(params.fields ?? {}).map(([k, v]) => (Array.isArray(v) ? v.length > 0 : !!v) && (
        <div key={k}><p className="field-label">{FIELD[k] ?? k}</p>{Array.isArray(v) ? <ul className="bullets">{v.map((x, i) => <li key={i} className="wrap-anywhere">{visible(String(x))}</li>)}</ul> : <p className="wrap-anywhere" style={{ whiteSpace: "pre-wrap" }}>{visible(String(v))}</p>}</div>
      ))}
      {!!params.assumptions?.length && <div><p className="field-label">Supuestos</p><ul className="bullets">{params.assumptions.map((a, i) => <li key={i}>{a}</li>)}</ul></div>}
      {pending ? <div className="row"><Button small kind="primary" busy={act.busy} onClick={confirm}>{WHAT[p.kind][1]}</Button><Button small kind="quiet" disabled={act.busy} onClick={() => void act.run(() => call("proposal.dismiss", { id: p.id }))}>Descartar</Button></div>
        : p.state === "confirmed" ? <p className="row"><Tag tone="ok" icon="check">hecho</Tag>{(made?.id ?? params.id) && <a href={format({ at: "ticket", project: project.doc.id, ticket: made?.id ?? params.id! })}>Ver el ticket</a>}</p>
        : <Tag icon="cross">descartado</Tag>}
      <ErrorNote error={act.error} />
    </section>
  );
}
