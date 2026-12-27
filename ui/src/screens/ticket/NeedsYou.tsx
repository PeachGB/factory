import { useState } from "react";
import { call, transport, useAction, useQuery } from "../../api/client";
import type { Project, Run, Ticket } from "../../api/types.gen";
import { Figure } from "../../crew/Figure";
import { go } from "../../app/route";
import { CAPTAIN } from "../../crew/look";
import { rejected, type Slot } from "../../table/layout";
import { QUESTION, backendText, plural, visible } from "../../text/es";
import { Button, TextArea } from "../../ui/kit";
import { Icon } from "../../ui/Icon";
import { Confirm, ErrorNote } from "../../ui/kit-extra";
import { ModelText } from "../../ui/ModelText";

export function NeedsYou({ ticket, project, runs, slot, onDiff }: { ticket: Ticket; project: Project; runs: Run[]; slot: Slot | undefined; onDiff: () => void }) {
  if (ticket.question!.kind === "approval") return <Approval ticket={ticket} project={project} runs={runs} onDiff={onDiff} />;
  return <Question ticket={ticket} slot={slot} />;
}

function Question({ ticket, slot }: { ticket: Ticket; slot: Slot | undefined }) {
  const { kind, question, interrupt_id, context } = ticket.question!;
  const known = QUESTION[kind];
  const warning = typeof context.warning === "string" && context.warning ? context.warning : null;
  const [text, setText] = useState("");
  const act = useAction();
  const answer = (value: string) => void act.run(() => call("ticket.answer", { id: ticket.id, interrupt_id: interrupt_id ?? null, text: value }));
  return (
    <section className="call" aria-label="Te necesita">
      <Figure look={slot?.agent?.look ?? CAPTAIN} size={72} pose="calling" />
      <div className="grow stack">
        <h2>{known?.title ?? (slot ? `${slot.label} te pregunta` : "La factory te pregunta")}</h2>
        {warning && <div className="notice notice-bad" role="alert"><Icon name="warn" /><span className="grow wrap-anywhere selectable">{backendText(warning)}</span></div>}
        {known ? <><p>{known.help}</p><details><summary>Ver el detalle</summary><pre className="well wrap-anywhere" style={{ whiteSpace: "pre-wrap", marginTop: 8 }}>{visible(question)}</pre></details></> : <ModelText>{question}</ModelText>}
        <form className="stack" onSubmit={(e) => { e.preventDefault(); if (text.trim()) answer(text.trim()); }}>
          <TextArea label={known ? "Tu indicación (opcional)" : "Tu respuesta"} rows={3} value={text} maxLength={20000} onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => { if (e.key === "Enter" && e.ctrlKey && text.trim()) answer(text.trim()); }} />
          <div className="row">
            {(!known?.quick || text.trim()) && <Button kind="call" type="submit" busy={act.busy} disabled={!text.trim()}>Responder</Button>}
            {known?.quick && !text.trim() && <Button kind="call" busy={act.busy} onClick={() => answer(known.quick!.text)}>{known.quick.label}</Button>}
            {known?.settings && <Button icon="gear" onClick={() => go({ at: "settings" })}>Ir a Ajustes</Button>}
            <span className="grow" />
            <Confirm kind="quiet" label="Abandonar" ask="El ticket queda como fallido." busy={act.busy} onYes={() => answer("abandon")} />
          </div>
        </form>
        <ErrorNote error={act.error} />
      </div>
    </section>
  );
}

function Approval({ ticket, project, runs, onDiff }: { ticket: Ticket; project: Project; runs: Run[]; onDiff: () => void }) {
  const { interrupt_id, context } = ticket.question!;
  const warning = typeof context.warning === "string" && context.warning ? context.warning : null;
  const tree = String(context.tree ?? "");
  const files = Array.isArray(context.files) ? context.files.length : null;
  const [rejecting, setRejecting] = useState(false);
  const [feedback, setFeedback] = useState("");
  const act = useAction();
  const verdicts = runs.filter((r) => r.output?.verdict && r.tree === tree);
  const minor = verdicts.reduce((n, r) => n + ((r.output!.findings as unknown[] | undefined)?.length ?? 0), 0);
  const checks = runs.findLast((r) => r.node === "checks");
  const base = { id: ticket.id, interrupt_id: interrupt_id ?? "", tree };
  return (
    <section className="call" aria-label="Esperando tu OK">
      <Figure look={CAPTAIN} size={72} pose="calling" />
      <div className="grow stack">
        <h2>Listo para probar</h2>
        {warning && <div className="notice notice-bad" role="alert"><Icon name="warn" /><span className="grow wrap-anywhere selectable">{backendText(warning)}</span></div>}
        <p>
          {files !== null && <>{plural(files, "archivo cambiado", "archivos cambiados")}. </>}
          {ticket.checks.length ? (checks && !rejected(checks) ? "Pasaron los checks. " : "") : "Este proyecto no tiene checks. "}
          {verdicts.length > 0 && `${plural(verdicts.length, "revisión aceptó", "revisiones aceptaron")} este resultado${minor ? `, con ${plural(minor, "observación menor", "observaciones menores")}` : ""}. `}
          Todavía no se integró nada.
        </p>
        <Try ticket={ticket} project={project} onDiff={onDiff} />
        {rejecting ? (
          <form className="stack" onSubmit={(e) => { e.preventDefault(); void act.run(() => call("ticket.reject", { ...base, feedback: feedback.trim() })); }}>
            <TextArea label="¿Qué tiene que cambiar?" autoFocus rows={3} value={feedback} maxLength={20000} onChange={(e) => setFeedback(e.target.value)} />
            <div className="row"><Button kind="call" type="submit" busy={act.busy} disabled={!feedback.trim()}>Devolver a construcción</Button><Button kind="quiet" onClick={() => setRejecting(false)}>Volver</Button></div>
          </form>
        ) : (
          <div className="row">
            <Button kind="call" icon="check" busy={act.busy} onClick={() => void act.run(() => call("ticket.approve", base))}>Dar el OK e integrar</Button>
            <Button icon="cross" onClick={() => setRejecting(true)}>Rechazar y decir por qué</Button>
          </div>
        )}
        <ErrorNote error={act.error} />
      </div>
    </section>
  );
}

function Try({ ticket, project, onDiff }: { ticket: Ticket; project: Project; onDiff: () => void }) {
  const act = useAction();
  const [warn, setWarn] = useState(false);
  const events = useQuery("event.list", { ticket_id: ticket.id, kinds: ["try"], limit: 100 }, (e) => e.kind === "try" && e.ticket_id === ticket.id);
  const last = events.data?.events.at(-1);
  const running = last?.data.state === "running" || last?.data.state === "started";
  const output = events.data?.events.map((e) => String(e.data.output ?? "")).join("") ?? "";
  const open = () => void act.run(async () => { await call("ticket.try", { id: ticket.id, run: false }); await transport.openFolder("try", ticket.id); setWarn(true); });
  return (
    <div className="stack">
      <div className="row" style={{ flexWrap: "wrap" }}>
        <Button small icon="file" onClick={onDiff}>Ver los cambios</Button>
        <Button small icon="folder" busy={act.busy} onClick={open}>Abrir una copia para probar</Button>
        {project.doc.try_command && !running && <Button small icon="play" busy={act.busy} onClick={() => void act.run(() => call("ticket.try", { id: ticket.id, run: true }))}>Correr <code>{visible(project.doc.try_command)}</code></Button>}
        {running && <Button small icon="stop" onClick={() => void act.run(() => call("ticket.try_stop", { id: ticket.id }))}>Frenar la prueba</Button>}
      </div>
      {warn && <p className="small">La copia es código que escribieron los agentes. Si la corrés a mano, corre con tus permisos, sin la caja de arena.</p>}
      {last && <div><p className="small muted">{running ? "Probando en la caja de arena…" : `La prueba terminó${typeof last.data.exit_code === "number" ? ` con código ${last.data.exit_code}` : ""}.`}</p>{output && <pre className="well output">{visible(output)}</pre>}</div>}
      <ErrorNote error={act.error} />
    </div>
  );
}
