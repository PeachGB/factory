import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { call, transport } from "../../api/client";
import { toApiError, type ApiError } from "../../api/transport";
import type { AgentDoc, Event, Run } from "../../api/types.gen";
import { rejected, slotModel } from "../../pipeline/layout";
import { useText, visible } from "../../text";
import { Icon } from "../../ui/Icon";
import { RoleIcon } from "../../ui/RoleIcon";
import { Tag } from "../../ui/kit";
import { ErrorNote, useNow } from "../../ui/kit-extra";
import { ModelText } from "../../ui/ModelText";

export function RunView({ run, name, agent, cursor }: { run: Run; name: string; agent: AgentDoc | undefined; cursor: number }) {
  const { t, runState, handoverText, lasted, backendText } = useText();
  const now = useNow(run.state === "running" ? 1000 : 60_000);
  const state = rejected(run) ? { text: run.role ? t("runRejected") : t("runDidNotPass"), tone: "bad" as const, icon: "cross" as const } : run.output?.verdict === "accept" ? { text: t("runAccepted"), tone: "ok" as const, icon: "check" as const } : runState(run.state);
  const model = slotModel({ id: run.node, type: "agent", agent }, [run]);
  return (
    <div className="run">
      <section className="stack run-result">
        <header className="row">
          {agent && <RoleIcon role={agent.role} size={48} pose={run.state === "running" ? "working" : "idle"} />}
          <div className="grow">
            <h2>{name}</h2>
            <p className="small muted">{model?.short && <><span title={visible(model.full)}>{visible(model.short)}</span>, </>}{lasted(run.started_at, run.ended_at, now)}{run.resumes > 0 && `, ${t("runResumed", { n: run.resumes })}`}</p>
          </div>
          <Tag tone={state.tone} icon={state.icon}>{state.text}</Tag>
        </header>
        {run.handovers.map((h, i) => <p key={i} className="small muted wrap-anywhere"><Icon name="right" size={12} /> {t("runModelChanged", { text: handoverText(h) })}</p>)}
        {run.error && <pre className="notice notice-bad output">{visible(backendText(run.error))}</pre>}
        {run.output ? <Output output={run.output} /> : run.state === "running" && <p className="muted">{t("runNotDelivered")}</p>}
      </section>
      <Log run={run} cursor={cursor} />
    </div>
  );
}

const texts = (value: unknown) => (Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : []);

function Output({ output }: { output: Record<string, unknown> }) {
  const { t, severityView } = useText();
  if ("passed" in output) {
    return <div className="stack">
      {texts(output.commands).map((c) => <code key={c}>{visible(c)}</code>)}
      {texts(output.commands).length === 0 && <p className="muted">{t("runNoChecks")}</p>}
      {typeof output.output === "string" && output.output && <pre className="well output">{visible(output.output)}</pre>}
    </div>;
  }
  const findings = Array.isArray(output.findings) ? (output.findings as { severity: string; where: string; problem: string; fix: string }[]) : [];
  return (
    <div className="stack">
      {typeof output.summary === "string" && <ModelText>{output.summary}</ModelText>}
      {findings.map((f, i) => {
        const sev = severityView(f.severity);
        return (
          <article key={i} className="finding">
            <p className="row"><Tag tone={sev.tone}>{sev.text}</Tag><code className="wrap-anywhere">{visible(f.where)}</code></p>
            <ModelText>{f.problem}</ModelText>
            {f.fix && <div className="small"><strong>{t("runFix")}</strong> <ModelText>{f.fix}</ModelText></div>}
          </article>
        );
      })}
      <Facts title={t("runFilesChanged")} items={texts(output.files_changed)} mono />
      <Facts title={t("runChecksRun")} items={texts(output.checks_run)} mono />
      <Facts title={t("runRisks")} items={texts(output.risks)} />
    </div>
  );
}
function Facts({ title, items, mono }: { title: string; items: string[]; mono?: boolean }) {
  if (!items.length) return null;
  return <div><h3>{title}</h3><ul className="bullets">{items.map((item, i) => <li key={i} className={`wrap-anywhere ${mono ? "mono" : ""}`}>{visible(item)}</li>)}</ul></div>;
}

const LOG_KINDS = ["tool", "text"];

/** History first, then live from the cursor of that reading, so no line is lost or repeated. */
function Log({ run, cursor: _cursor }: { run: Run; cursor: number }) {
  const { t } = useText();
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
    <section className="log" aria-label={t("runLogAria")}>
      {failure && <ErrorNote error={failure} retry={() => setAttempt((n) => n + 1)} />}
      <div className="log-lines" ref={box} tabIndex={0} onScroll={(e) => { const target = e.currentTarget; stick.current = target.scrollHeight - target.scrollTop - target.clientHeight < 40; }}>
        {events === null ? (failure ? null : <p className="muted">{t("runLogLoading")}</p>) : events.length === 0 ? <p className="muted">{live ? t("runThinking") : t("runNoLog")}</p>
          : events.map((event) => (event.kind === "tool" ? <ToolLine key={event.seq} e={event} /> : <div key={event.seq} className="log-text"><ModelText>{String(event.data.text ?? "")}</ModelText></div>))}
      </div>
    </section>
  );
}

function ToolLine({ e }: { e: Event }) {
  const { t, clock } = useText();
  const [open, setOpen] = useState(false);
  const d = e.data as { name?: string; args?: Record<string, unknown>; ok?: boolean; result?: string; ms?: number };
  const target = String(d.args?.command ?? d.args?.path ?? d.args?.pattern ?? d.args?.query ?? "");
  const toolLabel = (name: string | undefined) => {
    switch (name) {
      case "read_file": return t("runToolRead");
      case "list_dir": case "list_files": return t("runToolList");
      case "glob": return t("runToolGlob");
      case "grep": case "search": return t("runToolSearch");
      case "write_file": return t("runToolWrite");
      case "edit_file": return t("runToolEdit");
      case "delete_file": return t("runToolDelete");
      case "run_command": return t("runToolRun");
      case "git_diff": return t("runToolDiff");
      default: return name ?? "";
    }
  };
  return (
    <div className={`log-tool ${d.ok === false ? "log-bad" : ""}`}>
      <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
        <time className="num">{clock(e.at)}</time>
        <span className="log-verb">{toolLabel(d.name)}</span>
        <code className="truncate grow">{visible(target)}</code>
        {d.ok === false && <Tag tone="bad" icon="cross">{t("errorShort")}</Tag>}
        {typeof d.ms === "number" && d.ms >= 1000 && <span className="small muted num">{(d.ms / 1000).toFixed(1)} s</span>}
      </button>
      {open && <pre className="output">{visible(target.includes("\n") ? `${target}\n\n${d.result ?? ""}` : d.result || t("runNoOutput"))}</pre>}
    </div>
  );
}
