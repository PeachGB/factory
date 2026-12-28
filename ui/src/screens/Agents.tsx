import { useEffect, useRef, useState } from "react";
import { call, transport, useAction, useQuery } from "../api/client";
import type { AgentDoc, AgentGetResult } from "../api/types.gen";
import { useToast } from "../app/shared";
import { format, go } from "../app/route";
import { clearReturnPoint, getReturnPoint } from "../app/place";
import { getLang, useText } from "../text";
import { Icon } from "../ui/Icon";
import { ModelPicker, MODEL_REF } from "../ui/ModelPicker";
import { RoleIcon } from "../ui/RoleIcon";
import { Button, Check, Dialog, Select, Tag, TextArea, TextField } from "../ui/kit";
import { Confirm, ErrorNote, Loaded } from "../ui/kit-extra";
import { ImportDialog } from "./ImportDialog";

const slug = (name: string) => name.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^[^a-z]+|-+$/g, "").slice(0, 32) || "agente";

export function accessCeiling(role: AgentDoc["role"]): 1 | 2 | 3 {
  return role === "build" ? 3 : role === "qa" ? 2 : 1;
}

export function modelRowsIncomplete(doc: Pick<AgentDoc, "models" | "escalation">, role: AgentDoc["role"]): boolean {
  const refs = accessCeiling(role) === 3 ? [...doc.models, ...doc.escalation] : doc.models;
  return refs.some((ref) => !MODEL_REF.test(ref));
}

export function Agents({ id }: { id: string | undefined }) {
  const { t } = useText();
  const query = useQuery("agent.list", {}, (e) => e.kind === "document");
  const [importing, setImporting] = useState(false);
  if (id) return <Editor key={id} id={id} />;
  return (
    <div className="agents-page">
      <header className="row"><h1 className="grow">{t("agentsTitle")}</h1><Button icon="import" onClick={() => setImporting(true)}>{t("importAction")}</Button></header>
      <p className="muted">{t("agentsIntro")}</p>
      <Loaded query={query} lines={6}>{({ agents }) => <ul className="cards">{agents.map((a) => <Card key={a.id} id={a.id} bad={a.issues.some((i) => i.severity === "error")} />)}</ul>}</Loaded>
      <Skills />
      {importing && <ImportDialog onClose={() => setImporting(false)} />}
    </div>
  );
}

function Card({ id, bad }: { id: string; bad: boolean }) {
  const { t, roleName, builtinDescription } = useText();
  const { data, error, reload } = useQuery("agent.get", { id }, (e) => e.kind === "document" && (!e.data.id || e.data.id === id));
  if (!data) return <li className="card" aria-busy={error ? undefined : true}>{error && <ErrorNote error={error} retry={reload} />}</li>;
  const { doc } = data;
  const description = builtinDescription(doc, data.builtin);
  return (
    <li><a className="card" href={format({ at: "agents", agent: id })}>
      <span className="card-head">
        <RoleIcon role={doc.role} size={44} />
        <span className="card-heading">
          <strong>{doc.name}</strong>
          <span className="small">{roleName(doc.role)}{bad && <> <Tag tone="bad" icon="warn">{t("needsReview")}</Tag></>}</span>
        </span>
      </span>
      <span className="card-text">
        <span className="small muted">{description}</span>
        <span className="mono small truncate">{doc.models[0]}</span>
      </span>
    </a></li>
  );
}

function Editor({ id }: { id: string }) {
  const query = useQuery("agent.get", { id });
  return <div className="form-page agent-page"><Loaded query={query} lines={8}>{(data) => <Form got={data} />}</Loaded></div>;
}

function Form({ got }: { got: AgentGetResult }) {
  const { t, roleName, accessName, issueText } = useText();
  const [base] = useState(got);
  const { builtinDescription } = useText();
  const [doc, setDoc] = useState<AgentDoc>(() => ({ ...got.doc, description: builtinDescription(got.doc, got.builtin) }));
  const [copying, setCopying] = useState(false);
  const act = useAction();
  const toast = useToast();
  const skills = useQuery("skill.list", {}, (e) => e.kind === "document").data?.skills ?? [];
  const set = (change: Partial<AgentDoc>) => setDoc((d) => ({ ...d, ...change }));
  const returnPoint = getReturnPoint(got.doc.id);
  const leaving = useRef(false);
  const alive = useRef(false);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      if (leaving.current) return;
      // Deferred so the development-only effect replay does not clear the point on mount.
      setTimeout(() => { if (!alive.current) clearReturnPoint(); }, 0);
    };
  }, []);
  const back = () => {
    const point = getReturnPoint(got.doc.id);
    if (point) {
      leaving.current = true;
      go(point.route);
    } else {
      go({ at: "agents" });
    }
  };
  const backLabel = returnPoint?.route.at === "pipelines" ? t("backToPipeline")
    : returnPoint?.route.at === "ticket" ? t("backToTicket") : t("agentsBack");
  const clean = { ...doc, models: doc.models.map((m) => m.trim()).filter(Boolean), escalation: doc.escalation.map((m) => m.trim()).filter(Boolean), prompt: doc.prompt?.trim() ? doc.prompt : null };
  const most = accessCeiling(base.doc.role);
  const incomplete = modelRowsIncomplete(doc, base.doc.role);
  return (
    <>
      <header><Button kind="quiet" small icon="left" onClick={back}>{backLabel}</Button></header>
      <div className="agent-top">
        <RoleIcon role={doc.role} size={76} />
        <div className="grow stack">
          <TextField label={t("nameLabel")} maxLength={40} hint={t("nameHintAgent")} value={doc.name} onChange={(e) => set({ name: e.target.value })} />
          <TextField label={t("descriptionLabel")} hint={t("descriptionHint")} maxLength={120} value={doc.description} onChange={(e) => set({ description: e.target.value })} />
          <p className="small muted">{t("roleSummary", { role: roleName(doc.role) })}</p>
        </div>
      </div>
      <h2>{t("modelsHeading")}</h2>
      <Models label={t("modelsOrderHint")} value={doc.models} max={5} onChange={(models) => set({ models })} />
      {most === 3 && <>
        <Models label={t("escalationLabel")} value={doc.escalation} max={3} onChange={(escalation) => set({ escalation })} />
        {doc.escalation.length > 0 && <TextField label={t("escalateAfterLabel")} type="number" min={1} max={5} value={doc.escalate_after} onChange={(e) => set({ escalate_after: Number(e.target.value) })} />}
      </>}
      <Select label={t("effortLabel")} value={doc.effort ?? ""} onChange={(e) => set({ effort: (e.target.value || null) as AgentDoc["effort"] })}>
        <option value="">{t("effortDefault")}</option><option value="low">{t("effortLow")}</option><option value="medium">{t("effortMedium")}</option><option value="high">{t("effortHigh")}</option><option value="xhigh">{t("effortXHigh")}</option><option value="max">{t("effortMax")}</option>
      </Select>
      <h2>{t("instructionsHeading")}</h2>
      <Check checked={doc.prompt === null || doc.prompt === undefined} onChange={(own) => set({ prompt: own ? null : "" })}>{t("useRoleInstructions")}</Check>
      {doc.prompt !== null && doc.prompt !== undefined && <TextArea label={t("ownInstructions")} hint={t("ownInstructionsHint")} rows={12} maxLength={32000} className="textarea mono" value={doc.prompt} onChange={(e) => set({ prompt: e.target.value })} />}
      {skills.length > 0 && <fieldset className="lines"><legend className="field-label">{t("skillsHeading")}</legend>{skills.map((s) => (
        <Check key={s.id} checked={doc.skills.includes(s.id)} disabled={!doc.skills.includes(s.id) && doc.skills.length >= 4} onChange={(on) => set({ skills: on ? [...doc.skills, s.id] : doc.skills.filter((x) => x !== s.id) })}><strong>{s.name}</strong> <span className="muted">{s.description}</span></Check>
      ))}</fieldset>}
      <h2>{t("permissionsHeading")}</h2>
      <Select label={t("accessLabel")} hint={t("accessHint")} value={doc.access} onChange={(e) => set({ access: e.target.value as AgentDoc["access"] })}>
        {(["read", "verify", "write"] as const).slice(0, most).map((a) => <option key={a} value={a}>{accessName(a)}</option>)}
      </Select>
      <div className="columns">
        <TextField label={t("minutesPerStage")} type="number" min={1} max={240} value={Math.round(doc.timeout_s / 60)} onChange={(e) => set({ timeout_s: Math.max(60, Number(e.target.value) * 60) })} />
        <TextField label={t("stepsPerStage")} type="number" min={1} max={500} value={doc.max_turns} onChange={(e) => set({ max_turns: Number(e.target.value) })} />
      </div>
      {got.issues.map((i) => <div key={i.path + i.code} className="notice"><Icon name="warn" /><span className="grow">{issueText(i)}</span></div>)}
      {incomplete && <p className="field-error" role="alert">{t("modelRowsIncomplete")}</p>}
      <ErrorNote error={act.error} />
      <footer className="form-foot">
        <Button kind="primary" busy={act.busy} disabled={!doc.name.trim() || !clean.models.length || incomplete} onClick={() => void act.run(async () => { await call("agent.save", { doc: clean, base_hash: base.hash }); toast(t("agentSaved", { name: doc.name })); back(); })}>{t("save")}</Button>
        <Button onClick={() => setCopying(true)}>{t("duplicate")}</Button>
        <Button kind="quiet" icon="export" onClick={() => void act.run(() => transport.saveExport("agent", base.doc.id, getLang()))}>{t("exportAction")}</Button>
        <span className="grow" />
        {!got.builtin && <Confirm label={t("delete")} ask={t("deleteBuiltinAsk")} busy={act.busy} onYes={() => void act.run(async () => { await call("agent.delete", { id: base.doc.id }); clearReturnPoint(); go({ at: "agents" }); })} />}
      </footer>
      {copying && <CopyDialog doc={clean} onClose={() => setCopying(false)} />}
    </>
  );
}

function CopyDialog({ doc, onClose }: { doc: AgentDoc; onClose: () => void }) {
  const { t } = useText();
  const [name, setName] = useState(`${doc.name} 2`);
  const act = useAction();
  const id = slug(name);
  return <Dialog title={t("duplicateTitle", { name: doc.name })} onClose={onClose} footer={<><Button onClick={onClose}>{t("back")}</Button><Button kind="primary" busy={act.busy} disabled={!name.trim()} onClick={() => void act.run(async () => { await call("agent.save", { doc: { ...doc, id, name: name.trim() }, base_hash: null }); onClose(); go({ at: "agents", agent: id }); })}>{t("create")}</Button></>}>
    <div className="row"><RoleIcon role={doc.role} size={56} /><div className="grow"><TextField label={t("nameLabel")} autoFocus value={name} onChange={(e) => setName(e.target.value)} hint={<>{t("duplicateHintPre")}<code>{id}</code>{t("duplicateHintPost")}</>} /></div></div>
    <ErrorNote error={act.error} />
  </Dialog>;
}

/** provider/model rows. The provider is a choice and the model comes from its list or a typed id. */
function Models({ label, value, max, onChange }: { label: string; value: string[]; max: number; onChange: (v: string[]) => void }) {
  const { t } = useText();
  const providers = useQuery("provider.list", {}, (e) => e.kind === "settings").data?.providers ?? [];
  const put = (i: number, text: string) => onChange(value.map((old, j) => (j === i ? text : old)));
  return (
    <fieldset className="lines"><legend className="field-label">{label}</legend>
      {value.map((m, i) => {
        const cut = m.indexOf("/");
        const provider = cut < 0 ? m : m.slice(0, cut);
        const known = providers.find((p) => p.id === provider);
        const off = known && (known.key === "missing" || known.claude?.signed_in === false);
        return <div className="row" key={i} style={{ flexWrap: "wrap" }}>
          <span className="num muted" style={{ width: 16 }}>{i + 1}</span>
          <ModelPicker value={m} providers={providers} n={i + 1} onChange={(ref) => put(i, ref)} />
          {off && <Tag tone="bad" icon="key">{known.claude ? t("signedOut") : t("noKey")}</Tag>}
          <Button kind="quiet" small icon="up" aria-label={t("moveUp")} disabled={i === 0} onClick={() => onChange(value.map((x, j) => (j === i - 1 ? value[i]! : j === i ? value[i - 1]! : x)))} />
          <Button kind="quiet" small icon="trash" aria-label={t("removeModel", { m })} onClick={() => onChange(value.filter((_, j) => j !== i))} />
        </div>;
      })}
      {value.length < max && <div><Button kind="quiet" small icon="plus" onClick={() => onChange([...value, `${providers[0]?.id ?? "claude-code"}/`])}>{t("addModel")}</Button></div>}
    </fieldset>
  );
}

function Skills() {
  const { t } = useText();
  const query = useQuery("skill.list", {}, (e) => e.kind === "document");
  const [open, setOpen] = useState<string | null>(null);
  return (
    <section className="stack">
      <h2>{t("skillsHeading")}</h2>
      <p className="muted">{t("skillsIntro")}</p>
      <Loaded query={query}>{({ skills }) => skills.length ? <ul className="tickets">{skills.map((s) => <li key={s.id} className="ticket"><div className="grow"><span className="ticket-title">{s.name}</span><span className="small muted">{s.description}</span></div><Button small onClick={() => setOpen(s.id)}>{t("readSkill")}</Button></li>)}</ul> : <p className="muted">{t("skillsEmpty")}</p>}</Loaded>
      {open && <SkillDialog id={open} onClose={() => setOpen(null)} />}
    </section>
  );
}
function SkillDialog({ id, onClose }: { id: string; onClose: () => void }) {
  const { t } = useText();
  const query = useQuery("skill.get", { id });
  const act = useAction();
  return <Dialog wide title={id} onClose={onClose} footer={<><Confirm label={t("delete")} ask={t("deleteSkillAsk")} busy={act.busy} onYes={() => void act.run(async () => { await call("skill.delete", { id }); onClose(); })} /><Button onClick={onClose}>{t("close")}</Button></>}><Loaded query={query}>{(s) => <pre className="well output" style={{ maxHeight: "60vh" }}>{s.text}</pre>}</Loaded><ErrorNote error={act.error} /></Dialog>;
}
