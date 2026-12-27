import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { call, useAction, useQuery } from "../api/client";
import { toApiError, type ApiError } from "../api/transport";
import type { ChatMessage, Project, Proposal } from "../api/types.gen";
import { format } from "../app/route";
import { Figure } from "../crew/Figure";
import { CAPTAIN } from "../crew/look";
import { PRIORITY, TEMPLATE, backendText, visible } from "../text/es";
import { Icon } from "../ui/Icon";
import { mergeChatMessages, rememberMessages, updateProposalInMessages, updateRememberedProposal } from "./chatHistory";
import { Button, Tag, TextField } from "../ui/kit";
import { ErrorNote, Loaded, Skeleton } from "../ui/kit-extra";
import { ModelText } from "../ui/ModelText";

export function Chat({ project }: { project: Project }) {
  const id = project.doc.id;
  const threads = useQuery("chat.threads", { project_id: id }, (e) => e.kind === "chat");
  const [thread, setThread] = useState<string | null | undefined>(undefined);
  const [fresh, setFresh] = useState<string | null>(null);
  const [text, setText] = useState("");
  const [sent, setSent] = useState(0);
  const send = useAction();
  const list = threads.data?.threads;
  const current = thread === undefined ? list?.[0]?.id ?? null : thread;
  const pick = (next: string | null) => { setThread(next); setFresh(null); setText(""); send.clear(); };
  const submit = (value?: string) => {
    const body = (value ?? text).trim();
    if (!body) return;
    void send.run(async () => {
      const target = current ?? fresh ?? (await call("chat.create", { project_id: id })).id;
      if (!current && !fresh) setFresh(target);
      await call("chat.send", { thread_id: target, text: body });
      if (value === undefined) setText("");
      if (!current) setThread(target);
      setFresh(null);
      if (current) setSent((n) => n + 1);
    });
  };
  return (
    <aside className="chat sheet" aria-label="Chat del proyecto">
      <header className="row chat-head">
        <h2 className="grow">Chat</h2>
        {list && list.length > 1 && (
          <select className="select" aria-label="Conversación" style={{ width: 150 }} value={current ?? ""} onChange={(e) => pick(e.target.value || null)}>
            {current === null && <option value="">Nueva</option>}
            {list.map((t) => <option key={t.id} value={t.id}>{t.title || "Sin título"}</option>)}
          </select>
        )}
        {current && <Button kind="quiet" small icon="plus" onClick={() => pick(null)}>Nueva</Button>}
      </header>
      <ErrorNote error={send.error} />
      <Loaded query={threads}>{() => <Thread key={current ?? "new"} project={project} thread={current} text={text} setText={setText} submit={submit} sendBusy={send.busy} sent={sent} />}</Loaded>
    </aside>
  );
}

function Thread({ project, thread, text, setText, submit, sendBusy, sent }: {
  project: Project; thread: string | null; text: string; setText: (value: string) => void;
  submit: (value?: string) => void; sendBusy: boolean; sent: number;
}) {
  const query = useQuery("chat.messages", thread ? { thread_id: thread, limit: 100 } : null, (e) => (e.kind === "chat" && e.data.thread_id === thread) || e.kind === "job");
  const { reload } = query;
  const [older, setOlder] = useState<ChatMessage[]>([]);
  const [seen, setSeen] = useState<ReadonlyMap<number, ChatMessage>>(() => new Map());
  const [decided, setDecided] = useState<ReadonlyMap<number, Proposal>>(() => new Map());
  const [noMore, setNoMore] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [olderError, setOlderError] = useState<ApiError | null>(null);
  const act = useAction();
  const box = useRef<HTMLDivElement>(null);
  const stick = useRef(true);
  const prepend = useRef<{ height: number; top: number } | null>(null);
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  useEffect(() => { if (sent > 0 && thread) reload(); }, [sent, thread, reload]);
  const page = useMemo(() => query.data?.messages ?? [], [query.data]);
  useEffect(() => {
    if (!query.data) return;
    setSeen((old) => rememberMessages(old, page));
  }, [query.data, page]);
  const merged = useMemo(() => mergeChatMessages([...seen.values()], older, page), [seen, older, page]);
  const messages = useMemo(() => merged.map((m) => {
    if (!m.proposals.some((p) => decided.has(p.id))) return m;
    return { ...m, proposals: m.proposals.map((p) => decided.get(p.id) ?? p) };
  }), [merged, decided]);
  const rememberDecided = (proposal: Proposal) => {
    setDecided((old) => new Map(old).set(proposal.id, proposal));
    setSeen((old) => updateRememberedProposal(old, proposal));
    setOlder((old) => updateProposalInMessages(old, proposal));
  };
  const job = query.data?.pending_job;
  const thinking = job?.state === "queued" || job?.state === "running";
  const lastUser = [...messages].reverse().find((m) => m.author === "user");
  const canOlder = !noMore && messages.length > 0 && (older.length > 0 || page.length >= 100);
  const loadOlder = () => {
    if (!thread || loadingOlder || !canOlder || !messages.length) return;
    const first = messages[0]!.id;
    const beforeHeight = box.current?.scrollHeight ?? 0;
    const beforeTop = box.current?.scrollTop ?? 0;
    setLoadingOlder(true);
    setOlderError(null);
    void call("chat.messages", { thread_id: thread, before: first, limit: 100 }).then(
      (data) => {
        if (!alive.current) return;
        if (data.messages.length < 100) setNoMore(true);
        if (data.messages.length) {
          prepend.current = { height: beforeHeight, top: beforeTop };
          setOlder((all) => [...data.messages, ...all]);
        }
      },
      (reason) => { if (alive.current) setOlderError(toApiError(reason)); },
    ).finally(() => { if (alive.current) setLoadingOlder(false); });
  };
  useLayoutEffect(() => {
    const el = box.current;
    if (!el) return;
    const jump = prepend.current;
    if (jump) {
      el.scrollTop = el.scrollHeight - jump.height + jump.top;
      prepend.current = null;
    } else if (stick.current) {
      el.scrollTop = el.scrollHeight;
    }
  }, [messages.length, thinking]);
  return (
    <>
      <div className="chat-lines" ref={box} tabIndex={0} aria-live="polite"
        onScroll={(e) => {
          const t = e.currentTarget;
          stick.current = t.scrollHeight - t.scrollTop - t.clientHeight < 40;
          if (t.scrollTop < 40 && canOlder && !loadingOlder) loadOlder();
        }}>
        {!messages.length && !query.loading && !older.length && (
          <div className="chat-hello">
            <Figure look={CAPTAIN} size={84} />
            <p>Contame qué querés hacer con <strong>{project.doc.name}</strong>. Te ayudo a pensarlo y armo los tickets, pero nada se crea hasta que lo confirmes.</p>
          </div>
        )}
        <ErrorNote error={query.error} retry={query.reload} />
        {query.loading && !messages.length && <Skeleton lines={3} />}
        {loadingOlder && <p className="muted small" role="status">Cargando mensajes anteriores…</p>}
        {olderError && <ErrorNote error={olderError} retry={loadOlder} />}
        {messages.map((m) => <Message key={m.id} m={m} project={project} onDecided={rememberDecided} />)}
        {thinking && <p className="row muted small" role="status"><Icon name="spin" />Pensando…<Button kind="quiet" small onClick={() => void act.run(() => call("job.cancel", { id: job!.id }))}>Frenar</Button></p>}
        {job?.state === "failed" && <div className="notice notice-bad"><Icon name="warn" /><span className="grow wrap-anywhere small">No pude contestar. {backendText(job.error ?? "")}</span>{lastUser && <Button small busy={sendBusy} onClick={() => submit(lastUser.text)}>Reintentar</Button>}</div>}
      </div>
      <form className="chat-form" onSubmit={(e) => { e.preventDefault(); if (text.trim() && !thinking && !sendBusy) submit(); }}>
        <textarea className="textarea" aria-label="Mensaje" rows={2} placeholder="Escribí un mensaje" value={text} maxLength={30000} onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); if (text.trim() && !thinking && !sendBusy) submit(); } }} />
        <Button kind="primary" icon="send" type="submit" aria-label="Mandar" busy={sendBusy} disabled={!text.trim() || thinking} />
      </form>
      <ErrorNote error={act.error} />
    </>
  );
}

function Message({ m, project, onDecided }: { m: ChatMessage; project: Project; onDecided: (proposal: Proposal) => void }) {
  return (
    <article className={`message message-${m.author}`}>
      <span className="sr-only">{m.author === "user" ? "Vos:" : "Factory:"}</span>
      {m.author === "user" ? <p className="wrap-anywhere selectable" style={{ whiteSpace: "pre-wrap" }}>{m.text}</p> : <ModelText>{m.text}</ModelText>}
      {m.proposals.map((p) => <ProposalCard key={p.id} p={p} project={project} onDecided={onDecided} />)}
    </article>
  );
}

const WHAT: Record<Proposal["kind"], [string, string]> = {
  "ticket.create": ["Crear un ticket", "Crear"], "ticket.change": ["Pedir un cambio en un ticket", "Pedir"], "ticket.start": ["Arrancar un ticket", "Arrancar"],
  "ticket.cancel": ["Cancelar un ticket", "Cancelar el ticket"], "ticket.retry": ["Jugar un ticket de nuevo", "Jugar de nuevo"], "ticket.priority": ["Cambiar la prioridad", "Cambiar"],
};
const FIELD: Record<string, string> = { description: "Descripción", acceptance: "Se da por bueno si", motivation: "Motivo", context: "Contexto", actual: "Qué pasa hoy", expected: "Qué debería pasar", steps: "Pasos", target: "Qué parte del código", question: "Pregunta", hypotheses: "Hipótesis", scope: "Alcance" };

/** What the chat wants to do, in full. Nothing happens until the user confirms it here. */
function ProposalCard({ p, project, onDecided }: { p: Proposal; project: Project; onDecided: (proposal: Proposal) => void }) {
  const act = useAction();
  const params = p.params as { title?: string; template?: keyof typeof TEMPLATE; priority?: keyof typeof PRIORITY; fields?: Record<string, unknown>; assumptions?: string[]; text?: string; id?: string; start?: boolean; now?: boolean };
  const [title, setTitle] = useState(params.title ?? "");
  const pending = p.state === "pending";
  const target = useQuery("ticket.get", params.id ? { id: params.id } : null);
  const made = p.result as { id?: string; ticket_id?: string } | null | undefined;
  const madeId = typeof made?.id === "string" ? made.id : typeof made?.ticket_id === "string" ? made.ticket_id : params.id;
  const confirm = () => void act.run(async () => {
    const answer = await call("proposal.confirm", { id: p.id, params: params.title !== undefined && title !== params.title ? { ...p.params, title } : null });
    onDecided(answer.proposal);
  });
  const dismiss = () => void act.run(async () => {
    onDecided(await call("proposal.dismiss", { id: p.id }));
  });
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
      {pending ? <div className="row"><Button small kind="primary" busy={act.busy} onClick={confirm}>{WHAT[p.kind][1]}</Button><Button small kind="quiet" disabled={act.busy} onClick={dismiss}>Descartar</Button></div>
        : p.state === "confirmed" ? <p className="row"><Tag tone="ok" icon="check">hecho</Tag>{madeId && <a href={format({ at: "ticket", project: project.doc.id, ticket: madeId })}>Ver el ticket</a>}</p>
        : <Tag icon="cross">descartado</Tag>}
      <ErrorNote error={act.error} />
    </section>
  );
}
