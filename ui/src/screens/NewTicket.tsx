import { useEffect, useRef, useState } from "react";
import { call, useAction, useQuery } from "../api/client";
import type { Complexity, Preflight, Project } from "../api/types.gen";
import { go } from "../app/route";
import { useText, type TFunction } from "../text";
import { Lines } from "../ui/Lines";
import { RoleIcon } from "../ui/RoleIcon";
import { Button, Check, Segments, TextArea, TextField } from "../ui/kit";
import { ErrorNote } from "../ui/kit-extra";

type Template = "feature" | "bug" | "refactor" | "research" | "plan";
type FieldSpec = { key: string; label: string; required?: boolean; list?: boolean; placeholder?: string; add?: string; one?: boolean };

export function formsFor(t: TFunction): Record<Template, { name: string; about: string; fields: FieldSpec[] }> {
  const context: FieldSpec = { key: "context", label: t("newTicketContext"), placeholder: t("newTicketContextPlaceholder") };
  const accept: FieldSpec = { key: "acceptance", label: t("newTicketAcceptance"), list: true, placeholder: t("newTicketAcceptancePlaceholder"), add: t("newTicketAddCriterion") };
  return {
    feature: { name: t("newTicketFeatureName"), about: t("newTicketFeatureAbout"), fields: [
      { key: "description", label: t("newTicketFeatureDescription"), required: true, placeholder: t("newTicketFeaturePlaceholder") }, accept,
      { key: "motivation", label: t("newTicketMotivation") }, context] },
    bug: { name: t("newTicketBugName"), about: t("newTicketBugAbout"), fields: [
      { key: "description", label: t("newTicketBugDescription"), required: true, placeholder: t("newTicketBugPlaceholder") },
      { key: "actual", label: t("newTicketActual"), required: true }, { key: "expected", label: t("newTicketExpected"), required: true },
      { key: "steps", label: t("newTicketSteps"), placeholder: t("newTicketStepsPlaceholder") }, accept, context] },
    refactor: { name: t("newTicketRefactorName"), about: t("newTicketRefactorAbout"), fields: [
      { key: "description", label: t("newTicketRefactorDescription"), required: true }, { key: "target", label: t("newTicketTarget"), required: true, one: true, placeholder: t("targetPlaceholder") },
      { key: "motivation", label: t("newTicketWhy"), required: true }, accept, context] },
    research: { name: t("newTicketResearchName"), about: t("newTicketResearchAbout"), fields: [
      { key: "description", label: t("newTicketResearchDescription"), required: true }, { key: "question", label: t("newTicketResearchQuestion"), required: true, one: true },
      { key: "hypotheses", label: t("newTicketHypotheses"), list: true, add: t("newTicketAddHypothesis") }, { key: "scope", label: t("newTicketScope"), one: true },
      { key: "motivation", label: t("newTicketResearchMotivation") }, context] },
    plan: { name: t("newTicketPlanName"), about: t("newTicketPlanAbout"), fields: [
      { key: "description", label: t("newTicketPlanDescription"), required: true, placeholder: t("newTicketPlanPlaceholder") },
      { key: "must", label: t("newTicketPlanMust"), list: true, placeholder: t("newTicketPlanMustPlaceholder"), add: t("newTicketPlanMustAdd") },
      { key: "stack", label: t("newTicketPlanStack"), one: true, placeholder: t("newTicketPlanStackPlaceholder") },
      { key: "scope", label: t("newTicketPlanScope") }, context] },
  };
}

type Draft = { template: Template; title: string; fields: Record<string, string | string[]>; priority: "high" | "normal" | "low" };
const EMPTY: Draft = { template: "feature", title: "", fields: {}, priority: "normal" };
const draftKey = (project: string) => `draft.${project}`;
function restore(project: string): Draft {
  try { return { ...EMPTY, ...(JSON.parse(sessionStorage.getItem(draftKey(project)) ?? "{}") as Partial<Draft>) }; } catch { return EMPTY; }
}

export function NewTicket({ project }: { project: Project }) {
  const { t, priorityName } = useText();
  const id = project.doc.id;
  const [draft, setDraft] = useState(() => restore(id));
  const [tried, setTried] = useState(false);
  const [job, setJob] = useState<string | null>(null);
  const [start, setStart] = useState(project.doc.mode === "auto");
  const clientKey = useRef(crypto.randomUUID());
  const act = useAction();
  const forms = formsFor(t);
  const form = forms[draft.template];
  useEffect(() => sessionStorage.setItem(draftKey(id), JSON.stringify(draft)), [draft, id]);

  const set = (key: string, value: string | string[]) => setDraft((d) => ({ ...d, fields: { ...d.fields, [key]: value } }));
  const fields = Object.fromEntries(form.fields.flatMap((f): [string, string | string[]][] => {
    const v = draft.fields[f.key];
    if (f.list) { const lines = (Array.isArray(v) ? v : []).map((x) => x.trim()).filter(Boolean); return lines.length ? [[f.key, lines]] : []; }
    return typeof v === "string" && v.trim() ? [[f.key, v.trim()]] : [];
  }));
  const missing = new Set(form.fields.filter((f) => f.required && !(f.key in fields)).map((f) => f.key));
  if (!draft.title.trim()) missing.add("title");
  const need = (key: string) => (tried && missing.has(key) ? t("newTicketRequired") : null);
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
      <header><Button kind="quiet" small icon="left" onClick={() => go({ at: "project", project: id })}>{project.doc.name}</Button><h1>{t("newTicketTitle")}</h1></header>
      <div className="stack" style={{ gap: 6 }}>
        <Segments label={t("newTicketTypeAria")} value={draft.template} onChange={(template) => setDraft((d) => ({ ...d, template }))} options={(Object.keys(forms) as Template[]).map((key) => [key, forms[key].name] as const)} />
        <p className="field-hint">{form.about}.</p>
      </div>
      <TextField label={t("newTicketTitleLabel")} autoFocus maxLength={200} value={draft.title} error={need("title")} spellCheck hint={draft.title.length > 120 ? t("newTicketLongTitle") : undefined} onChange={(e) => setDraft((d) => ({ ...d, title: e.target.value }))} />
      {form.fields.map((f) => {
        const value = draft.fields[f.key];
        if (f.list) return <Lines key={f.key} label={f.label} placeholder={f.placeholder ?? ""} add={f.add!} value={Array.isArray(value) ? value : []} onChange={(v) => set(f.key, v)} />;
        const text = typeof value === "string" ? value : "";
        const label = f.required ? f.label : t("newTicketOptionalSuffix", { label: f.label });
        const common = { label, value: text, error: need(f.key), placeholder: f.placeholder ?? "", onChange: (e: { target: { value: string } }) => set(f.key, e.target.value) };
        return f.one ? <TextField key={f.key} {...common} spellCheck /> : <TextArea key={f.key} {...common} rows={f.key === "description" ? 5 : 3} hint={text.length > 5000 ? t("newTicketLongText") : undefined} />;
      })}
      <div className="row"><span className="field-label">{t("newTicketPriority")}</span><Segments label={t("newTicketPriority")} value={draft.priority} onChange={(priority) => setDraft((d) => ({ ...d, priority }))} options={[["high", priorityName("high")], ["normal", priorityName("normal")], ["low", priorityName("low")]]} /></div>
      <ErrorNote error={act.error} />
      <footer className="form-foot">
        <Button kind="primary" type="submit" busy={act.busy}>{t("newTicketReview")}</Button>
        <Button kind="quiet" disabled={missing.size > 0 || act.busy} title={missing.size ? t("newTicketIncompleteHint") : undefined} onClick={() => create([], [])}>{t("newTicketSendWithoutReview")}</Button>
        <span className="grow" />
        <Button kind="quiet" onClick={() => { setDraft(EMPTY); setTried(false); }}>{t("newTicketClear")}</Button>
      </footer>
    </form>
  );
}

export function ComplexitySuggestion({ complexity }: { complexity?: Complexity | null }) {
  const { t } = useText();
  if (complexity?.level !== "large") return null;
  return (
    <div className="notice notice-call" role="status">
      <div className="grow stack">
        <p>{t("newTicketComplexityLarge")}</p>
        <p className="muted wrap-anywhere">{complexity.why}</p>
      </div>
    </div>
  );
}

type Choice = { text: string; decide: boolean };

function Review({ job, title, busy, start, setStart, error, onBack, onSend }: {
  job: string; title: string; busy: boolean; start: boolean; setStart: (v: boolean) => void; error: React.ReactNode; onBack: () => void;
  onSend: (assumptions: string[], answers: { question: string; answer: string }[]) => void;
}) {
  const { t, backendText } = useText();
  const query = useQuery("job.get", { id: job }, (e) => e.kind === "job" && e.data.id === job);
  const [choices, setChoices] = useState<Record<number, Choice>>({});
  const [dropped, setDropped] = useState<Set<number>>(new Set());
  const state = query.data?.state;
  if (query.error || state === "failed" || state === "cancelled") {
    return <div className="form-page"><h1>{t("newTicketReviewTitle")}</h1><ErrorNote error={query.error} /><p className="muted wrap-anywhere">{query.data?.error ? backendText(query.data.error) : t("newTicketReviewStopped")}</p><p>{t("newTicketCanSendAnyway")}</p>{error}<div className="row"><Button onClick={onBack}>{t("newTicketBack")}</Button><Button kind="primary" busy={busy} onClick={() => onSend([], [])}>{t("newTicketSendAnyway")}</Button></div></div>;
  }
  if (state !== "done") {
    return <div className="gate" role="status"><RoleIcon role="lead" size={64} pose="working" /><p>{t("newTicketReading")}</p><Button onClick={() => { void call("job.cancel", { id: job }).catch(() => {}); onBack(); }}>{t("newTicketBack")}</Button></div>;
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
      <header><Button kind="quiet" small icon="left" onClick={onBack}>{t("newTicketBack")}</Button><h1 className="wrap-anywhere">{title}</h1></header>
      <ComplexitySuggestion complexity={found.complexity} />
      <section className="stack"><h2>{t("newTicketUnderstood")}</h2><ul className="bullets">{found.understood.map((item, i) => <li key={i}>{item}</li>)}</ul></section>
      {found.questions.length > 0 && (
        <section className="stack"><h2>{t("newTicketDecisions")}</h2>
          {found.questions.map((q, i) => {
            const c = choices[i] ?? { text: "", decide: false };
            const put = (change: Partial<Choice>) => setChoices((all) => ({ ...all, [i]: { ...c, ...change } }));
            return <div key={i} className="question">
              <TextArea label={q.question} hint={q.why} rows={2} disabled={c.decide} value={c.text} onChange={(e) => put({ text: e.target.value })} />
              <Check checked={c.decide} onChange={(decide) => put({ decide })}>{t("newTicketLetFactory", { suggestion: q.suggestion })}</Check>
            </div>;
          })}
        </section>
      )}
      {found.assumptions.length > 0 && (
        <section className="stack"><h2>{t("newTicketAssumptions")}</h2><p className="muted">{t("newTicketAssumptionsHint")}</p>
          {found.assumptions.map((a, i) => <Check key={i} checked={!dropped.has(i)} onChange={(on) => setDropped((old) => { const next = new Set(old); if (on) next.delete(i); else next.add(i); return next; })}>{a}</Check>)}
        </section>
      )}
      <Check checked={start} onChange={setStart}>{t("newTicketStartNow")}</Check>
      {error}
      <footer className="form-foot"><Button kind="primary" type="submit" busy={busy} disabled={open.length > 0}>{t("newTicketSend")}</Button>{open.length > 0 && <span className="muted">{t("newTicketAnswerOrLet")}</span>}</footer>
    </form>
  );
}
