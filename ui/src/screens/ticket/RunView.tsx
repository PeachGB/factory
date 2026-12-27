import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { call, transport } from "../../api/client";
import { toApiError, type ApiError } from "../../api/transport";
import type { AgentDoc, Event, Run } from "../../api/types.gen";
import { Figure } from "../../crew/Figure";
import { rejected } from "../../table/layout";
import { RUN_STATE, SEVERITY, backendText, clock, handoverText, lasted, visible } from "../../text/es";
import { Icon } from "../../ui/Icon";
import { Tag } from "../../ui/kit";
import { ErrorNote, useNow } from "../../ui/kit-extra";
import { ModelText } from "../../ui/ModelText";

export function RunView({ run, name, agent, cursor }: { run: Run; name: string; agent: AgentDoc | undefined; cursor: number }) {
  const now = useNow(run.state === "running" ? 1000 : 60_000);
  const look = rejected(run) ? { text: run.role ? "rechazó" : "no pasó", tone: "bad" as const, icon: "cross" as const } : run.output?.verdict === "accept" ? { text: "aceptó", tone: "ok" as const, icon: "check" as const } : RUN_STATE[run.state];
  return (
    <div className="run">
      <section className="stack run-result">
        <header className="row">
          {agent && <Figure look={agent.look} size={56} pose={run.state === "running" ? "working" : "idle"} />}
          <div className="grow">
            <h2>{name}</h2>
            <p className="small muted">{run.model && <><span className="mono">{run.model}</span>, </>}{lasted(run.started_at, run.ended_at, now)}{run.resumes > 0 && `, retomado ${run.resumes === 1 ? "una vez" : `${run.resumes} veces`}`}</p>
          </div>
          <Tag tone={look.tone} icon={look.icon}>{look.text}</Tag>
        </header>
        {run.handovers.map((h, i) => <p key={i} className="small muted wrap-anywhere"><Icon name="right" size={12} /> Cambió de modelo: {handoverText(h)}</p>)}
        {run.error && <pre className="notice notice-bad output">{visible(backendText(run.error))}</pre>}
        {run.output ? <Output output={run.output} /> : run.state === "running" && <p className="muted">Todavía no entregó el resultado.</p>}
      </section>
      <Log run={run} cursor={cursor} />
    </div>
  );
}

const texts = (value: unknown) => (Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : []);

function Output({ output }: { output: Record<string, unknown> }) {
  if ("passed" in output) {
    return <div className="stack">
      {texts(output.commands).map((c) => <code key={c}>{visible(c)}</code>)}
      {texts(output.commands).length === 0 && <p className="muted">Este proyecto no tiene checks configurados.</p>}
      {typeof output.output === "string" && output.output && <pre className="well output">{visible(output.output)}</pre>}
    </div>;
  }
  const findings = Array.isArray(output.findings) ? (output.findings as { severity: string; where: string; problem: string; fix: string }[]) : [];
  return (
    <div className="stack">
      {typeof output.summary === "string" && <ModelText>{output.summary}</ModelText>}
      {findings.map((f, i) => (
        <article key={i} className="finding">
          <p className="row"><Tag tone={SEVERITY[f.severity]?.tone}>{SEVERITY[f.severity]?.text ?? f.severity}</Tag><code className="wrap-anywhere">{visible(f.where)}</code></p>
          <ModelText>{f.problem}</ModelText>
          {f.fix && <div className="small"><strong>Arreglo:</strong> <ModelText>{f.fix}</ModelText></div>}
        </article>
      ))}
      <Facts title="Archivos que tocó" items={texts(output.files_changed)} mono />
      <Facts title="Lo que probó" items={texts(output.checks_run)} mono />
      <Facts title="Riesgos" items={texts(output.risks)} />
    </div>
  );
}
function Facts({ title, items, mono }: { title: string; items: string[]; mono?: boolean }) {
  if (!items.length) return null;
  return <div><h3>{title}</h3><ul className="bullets">{items.map((t, i) => <li key={i} className={`wrap-anywhere ${mono ? "mono" : ""}`}>{visible(t)}</li>)}</ul></div>;
}

const LOG_KINDS = ["tool", "text"];

/** History first, then live from the cursor of that reading, so no line is lost or repeated. */
function Log({ run }: { run: Run; cursor: number }) {
  const [events, setEvents] = useState<Event[] | null>(null);
  const [failure, setFailure] = useState<ApiError | null>(null);
  const [attempt, setAttempt] = useState(0);
  const box = useRef<HTMLDivElement>(null);
  const stick = useRef(true);
  const live = run.state === "running";
  useEffect(() => {
    let gone = false;
    let stop: (() => void) | undefined;
    setEvents(null);
    setFailure(null);
    void (async () => {
      const past = await call("event.list", { run_id: run.id, kinds: LOG_KINDS, limit: 500 });
      if (gone) return;
      setEvents(past.events);
      if (!live) return;
      const off = await transport.subscribe({ ticket_id: past.events[0]?.ticket_id ?? undefined!, kinds: LOG_KINDS, cursor: past.cursor }, (batch) => {
        const mine = batch.events.filter((e) => e.run_id === run.id);
        if (mine.length && !gone) setEvents((old) => [...(old ?? []), ...mine].slice(-1000));
      });
      if (gone) off(); else stop = off;
    })().catch((reason) => { if (!gone) setFailure(toApiError(reason)); });
    return () => { gone = true; stop?.(); };
  }, [run.id, live, attempt]);
  useLayoutEffect(() => { if (stick.current && box.current) box.current.scrollTop = box.current.scrollHeight; }, [events]);
  return (
    <section className="log" aria-label="Lo que fue haciendo">
      {failure && <ErrorNote error={failure} retry={() => setAttempt((n) => n + 1)} />}
      <div className="log-lines" ref={box} tabIndex={0} onScroll={(e) => { const t = e.currentTarget; stick.current = t.scrollHeight - t.scrollTop - t.clientHeight < 40; }}>
        {events === null ? (failure ? null : <p className="muted">Cargando…</p>) : events.length === 0 ? <p className="muted">{live ? "Está pensando. Cuando use una herramienta, aparece acá." : "No hay registro de esta etapa."}</p>
          : events.map((e) => (e.kind === "tool" ? <ToolLine key={e.seq} e={e} /> : <div key={e.seq} className="log-text"><ModelText>{String(e.data.text ?? "")}</ModelText></div>))}
      </div>
    </section>
  );
}

const TOOL: Record<string, string> = { read_file: "leyó", list_dir: "listó", list_files: "listó", glob: "buscó archivos", grep: "buscó", search: "buscó", write_file: "escribió", edit_file: "editó", delete_file: "borró", run_command: "corrió", git_diff: "miró los cambios" };

function ToolLine({ e }: { e: Event }) {
  const [open, setOpen] = useState(false);
  const d = e.data as { name?: string; args?: Record<string, unknown>; ok?: boolean; result?: string; ms?: number };
  const target = String(d.args?.command ?? d.args?.path ?? d.args?.pattern ?? d.args?.query ?? "");
  return (
    <div className={`log-tool ${d.ok === false ? "log-bad" : ""}`}>
      <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
        <time className="num">{clock(e.at)}</time>
        <span className="log-verb">{TOOL[d.name ?? ""] ?? d.name}</span>
        <code className="truncate grow">{visible(target)}</code>
        {d.ok === false && <Tag tone="bad" icon="cross">error</Tag>}
        {typeof d.ms === "number" && d.ms >= 1000 && <span className="small muted num">{(d.ms / 1000).toFixed(1)} s</span>}
      </button>
      {open && <pre className="output">{visible(target.includes("\n") ? `${target}\n\n${d.result ?? ""}` : d.result || "(sin salida)")}</pre>}
    </div>
  );
}
