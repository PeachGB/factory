import { useEffect, useRef, useState } from "react";
import { call, useAction, useQuery } from "../api/client";
import type { Preflight, Project } from "../api/types.gen";
import { backendText } from "../text/es";
import { go } from "../app/route";
import { Figure } from "../crew/Figure";
import { CAPTAIN } from "../crew/look";
import { Lines } from "../ui/Lines";
import { Button, Check, Segments, TextArea, TextField } from "../ui/kit";
import { ErrorNote } from "../ui/kit-extra";

type Template = "feature" | "bug" | "refactor" | "research";
type FieldSpec = { key: string; label: string; required?: boolean; list?: boolean; placeholder?: string; add?: string; one?: boolean };

const CONTEXT: FieldSpec = { key: "context", label: "Contexto", placeholder: "Links, decisiones previas, cosas que no hay que tocar." };
const ACCEPT: FieldSpec = { key: "acceptance", label: "Se da por bueno si…", list: true, placeholder: "GET /health devuelve 200", add: "Agregar criterio" };
export const FORMS: Record<Template, { name: string; about: string; fields: FieldSpec[] }> = {
  feature: { name: "Feature", about: "Algo nuevo", fields: [
    { key: "description", label: "¿Qué tiene que hacer?", required: true, placeholder: "Contá qué tiene que pasar, para quién y cuándo." }, ACCEPT,
    { key: "motivation", label: "¿Para qué lo querés?" }, CONTEXT] },
  bug: { name: "Bug", about: "Algo anda mal", fields: [
    { key: "description", label: "¿Qué está fallando?", required: true, placeholder: "En una o dos frases." },
    { key: "actual", label: "¿Qué pasa hoy?", required: true }, { key: "expected", label: "¿Qué debería pasar?", required: true },
    { key: "steps", label: "Pasos para verlo", placeholder: "1. Abrí…" }, ACCEPT, CONTEXT] },
  refactor: { name: "Refactor", about: "Mismo resultado, mejor código", fields: [
    { key: "description", label: "¿Qué querés cambiar?", required: true }, { key: "target", label: "¿Qué parte del código?", required: true, one: true, placeholder: "src/auth" },
    { key: "motivation", label: "¿Por qué?", required: true }, ACCEPT, CONTEXT] },
  research: { name: "Investigación", about: "Una respuesta, sin tocar archivos", fields: [
    { key: "description", label: "¿De qué se trata?", required: true }, { key: "question", label: "¿Qué pregunta hay que contestar?", required: true, one: true },
    { key: "hypotheses", label: "Hipótesis a revisar", list: true, add: "Agregar hipótesis" }, { key: "scope", label: "¿Hasta dónde buscar?", one: true },
    { key: "motivation", label: "¿Para qué lo querés saber?" }, CONTEXT] },
};

type Draft = { template: Template; title: string; fields: Record<string, string | string[]>; priority: "high" | "normal" | "low" };
const EMPTY: Draft = { template: "feature", title: "", fields: {}, priority: "normal" };
const draftKey = (project: string) => `draft.${project}`;
function restore(project: string): Draft {
  try { return { ...EMPTY, ...(JSON.parse(sessionStorage.getItem(draftKey(project)) ?? "{}") as Partial<Draft>) }; } catch { return EMPTY; }
}

export function NewTicket({ project }: { project: Project }) {
  const id = project.doc.id;
  const [draft, setDraft] = useState(() => restore(id));
  const [tried, setTried] = useState(false);
  const [job, setJob] = useState<string | null>(null);
  const [start, setStart] = useState(project.doc.mode === "auto");
  const clientKey = useRef(crypto.randomUUID());
  const act = useAction();
  const form = FORMS[draft.template];
  useEffect(() => sessionStorage.setItem(draftKey(id), JSON.stringify(draft)), [draft, id]);

  const set = (key: string, value: string | string[]) => setDraft((d) => ({ ...d, fields: { ...d.fields, [key]: value } }));
  const fields = Object.fromEntries(form.fields.flatMap((f): [string, string | string[]][] => {
    const v = draft.fields[f.key];
    if (f.list) { const lines = (Array.isArray(v) ? v : []).map((x) => x.trim()).filter(Boolean); return lines.length ? [[f.key, lines]] : []; }
    return typeof v === "string" && v.trim() ? [[f.key, v.trim()]] : [];
  }));
  const missing = new Set(form.fields.filter((f) => f.required && !(f.key in fields)).map((f) => f.key));
  if (!draft.title.trim()) missing.add("title");
  const need = (key: string) => (tried && missing.has(key) ? "Falta completar esto." : null);
  const base = { project_id: id, template: draft.template, title: draft.title.trim(), fields };

  const create = (assumptions: string[], answers: { question: string; answer: string }[]) => void act.run(async () => {
    const ticket = await call("ticket.create", { ...base, priority: draft.priority, assumptions, answers, start, client_key: clientKey.current });
    sessionStorage.removeItem(draftKey(id));
    go({ at: "ticket", project: id, ticket: ticket.id });
  });
  const check = () => {
    setTried(true);
    if (missing.size) { requestAnimationFrame(() => document.querySelector<HTMLElement>("[aria-invalid=true]")?.focus()); return; }
    void act.run(async () => setJob((await call("ticket.preflight", base)).job_id));
  };

  if (job) return <Review job={job} title={draft.title} busy={act.busy} start={start} setStart={setStart} error={<ErrorNote error={act.error} />} onBack={() => { setJob(null); act.clear(); }} onSend={create} />;
  return (
    <form className="form-page" onSubmit={(e) => { e.preventDefault(); check(); }} onKeyDown={(e) => { if (e.key === "Enter" && e.ctrlKey) { e.preventDefault(); check(); } }}>
      <header><Button kind="quiet" small icon="left" onClick={() => go({ at: "project", project: id })}>{project.doc.name}</Button><h1>Nuevo ticket</h1></header>
      <div className="stack" style={{ gap: 6 }}>
        <Segments label="Tipo de ticket" value={draft.template} onChange={(template) => setDraft((d) => ({ ...d, template }))} options={(Object.keys(FORMS) as Template[]).map((t) => [t, FORMS[t].name] as const)} />
        <p className="field-hint">{form.about}.</p>
      </div>
      <TextField label="Título" autoFocus maxLength={200} value={draft.title} error={need("title")} spellCheck hint={draft.title.length > 120 ? "Es largo. Si podés, resumilo en una línea." : undefined} onChange={(e) => setDraft((d) => ({ ...d, title: e.target.value }))} />
      {form.fields.map((f) => {
        const value = draft.fields[f.key];
        if (f.list) return <Lines key={f.key} label={f.label} placeholder={f.placeholder ?? ""} add={f.add!} value={Array.isArray(value) ? value : []} onChange={(v) => set(f.key, v)} />;
        const text = typeof value === "string" ? value : "";
        const label = f.required ? f.label : `${f.label} (opcional)`;
        const common = { label, value: text, error: need(f.key), placeholder: f.placeholder ?? "", onChange: (e: { target: { value: string } }) => set(f.key, e.target.value) };
        return f.one ? <TextField key={f.key} {...common} spellCheck /> : <TextArea key={f.key} {...common} rows={f.key === "description" ? 5 : 3} hint={text.length > 5000 ? "Es mucho texto. Los tickets cortos salen mejor." : undefined} />;
      })}
      <div className="row"><span className="field-label">Prioridad</span><Segments label="Prioridad" value={draft.priority} onChange={(priority) => setDraft((d) => ({ ...d, priority }))} options={[["high", "Alta"], ["normal", "Normal"], ["low", "Baja"]]} /></div>
      <ErrorNote error={act.error} />
      <footer className="form-foot">
        <Button kind="primary" type="submit" busy={act.busy}>Revisar antes de mandar</Button>
        <Button kind="quiet" disabled={missing.size > 0 || act.busy} title={missing.size ? "Completá lo obligatorio primero" : undefined} onClick={() => create([], [])}>Mandar sin revisar</Button>
        <span className="grow" />
        <Button kind="quiet" onClick={() => { setDraft(EMPTY); setTried(false); }}>Vaciar</Button>
      </footer>
    </form>
  );
}

type Choice = { text: string; decide: boolean };

function Review({ job, title, busy, start, setStart, error, onBack, onSend }: {
  job: string; title: string; busy: boolean; start: boolean; setStart: (v: boolean) => void; error: React.ReactNode; onBack: () => void;
  onSend: (assumptions: string[], answers: { question: string; answer: string }[]) => void;
}) {
  const query = useQuery("job.get", { id: job }, (e) => e.kind === "job" && e.data.id === job);
  const [choices, setChoices] = useState<Record<number, Choice>>({});
  const [dropped, setDropped] = useState<Set<number>>(new Set());
  const state = query.data?.state;
  if (query.error || state === "failed" || state === "cancelled") {
    return <div className="form-page"><h1>No se pudo revisar el ticket</h1><ErrorNote error={query.error} /><p className="muted wrap-anywhere">{query.data?.error ? backendText(query.data.error) : "La revisión previa se cortó."}</p><p>Podés mandarlo igual: si falta algo importante, el líder te lo pregunta al planificar.</p>{error}<div className="row"><Button onClick={onBack}>Volver al ticket</Button><Button kind="primary" busy={busy} onClick={() => onSend([], [])}>Mandar igual</Button></div></div>;
  }
  if (state !== "done") {
    return <div className="gate" role="status"><Figure look={CAPTAIN} size={110} bust={false} rod pose="working" /><p>Leyendo tu ticket y mirando el repositorio…</p><Button onClick={() => { void call("job.cancel", { id: job }).catch(() => {}); onBack(); }}>Volver al ticket</Button></div>;
  }
  const found = query.data!.result as unknown as Preflight;
  const open = found.questions.filter((_, i) => !choices[i]?.decide && !choices[i]?.text.trim());
  const send = () => {
    const kept = found.assumptions.filter((_, i) => !dropped.has(i));
    const answers: { question: string; answer: string }[] = [];
    found.questions.forEach((q, i) => {
      const c = choices[i];
      if (c?.decide) kept.push(`${q.question} ${q.suggestion}`); else if (c) answers.push({ question: q.question, answer: c.text.trim() });
    });
    onSend(kept, answers);
  };
  return (
    <form className="form-page" onSubmit={(e) => { e.preventDefault(); if (!open.length) send(); }}>
      <header><Button kind="quiet" small icon="left" onClick={onBack}>Volver al ticket</Button><h1 className="wrap-anywhere">{title}</h1></header>
      <section className="stack"><h2>Esto se entiende</h2><ul className="bullets">{found.understood.map((t, i) => <li key={i}>{t}</li>)}</ul></section>
      {found.questions.length > 0 && (
        <section className="stack"><h2>Falta que decidas</h2>
          {found.questions.map((q, i) => {
            const c = choices[i] ?? { text: "", decide: false };
            const put = (change: Partial<Choice>) => setChoices((all) => ({ ...all, [i]: { ...c, ...change } }));
            return <div key={i} className="question">
              <TextArea label={q.question} hint={q.why} rows={2} disabled={c.decide} value={c.text} onChange={(e) => put({ text: e.target.value })} />
              <Check checked={c.decide} onChange={(decide) => put({ decide })}>Que lo decida la factory: {q.suggestion}</Check>
            </div>;
          })}
        </section>
      )}
      {found.assumptions.length > 0 && (
        <section className="stack"><h2>Esto lo da por supuesto</h2><p className="muted">Destildá lo que no sea así. Si algo está mal, volvé y aclaralo en el ticket.</p>
          {found.assumptions.map((a, i) => <Check key={i} checked={!dropped.has(i)} onChange={(on) => setDropped((old) => { const next = new Set(old); if (on) next.delete(i); else next.add(i); return next; })}>{a}</Check>)}
        </section>
      )}
      <Check checked={start} onChange={setStart}>Arrancar ni bien lo mande</Check>
      {error}
      <footer className="form-foot"><Button kind="primary" type="submit" busy={busy} disabled={open.length > 0}>Mandar el ticket</Button>{open.length > 0 && <span className="muted">Contestá lo que falta o dejá que lo decida la factory.</span>}</footer>
    </form>
  );
}
