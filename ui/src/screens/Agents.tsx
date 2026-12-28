import { useEffect, useRef, useState } from "react";
import { call, transport, useAction, useQuery } from "../api/client";
import { toApiError, type ApiError } from "../api/transport";
import type { AgentDoc, AgentGetResult } from "../api/types.gen";
import { useToast } from "../app/shared";
import { format, go } from "../app/route";
import { clearReturnPoint, getReturnPoint } from "../app/place";
import { getLang, useText } from "../text";
import { Icon } from "../ui/Icon";
import { ModelPicker, MODEL_REF } from "../ui/ModelPicker";
import { RoleIcon } from "../ui/RoleIcon";
import { Button, Check, Dialog, Select, Tag, TextArea, TextField } from "../ui/kit";
import { Confirm, ErrorNote, Loaded, Skeleton } from "../ui/kit-extra";
import { ImportDialog } from "./ImportDialog";
import {
  PIPELINE_ROLES, accessCeiling, agentIdFor, ceilingAccess, chooseRole, emptyAgent, isNameTaken,
  type AgentDraft, type AgentField, type PipelineRole,
} from "./creator";

export { accessCeiling };

export function modelRowsIncomplete(doc: Pick<AgentDoc, "models" | "escalation">, role: AgentDoc["role"]): boolean {
  const refs = accessCeiling(role) === 3 ? [...doc.models, ...doc.escalation] : doc.models;
  return refs.some((ref) => !MODEL_REF.test(ref));
}

export type RoleTemplates = Partial<Record<PipelineRole, AgentDoc>>;

export function Agents({ id }: { id: string | undefined }) {
  const { t } = useText();
  const query = useQuery("agent.list", {}, (e) => e.kind === "document");
  const [importing, setImporting] = useState(false);
  if (id) return <Editor key={id} id={id} />;
  return (
    <div className="agents-page">
      <header className="row">
        <h1 className="grow">{t("agentsTitle")}</h1>
        <Button icon="import" onClick={() => setImporting(true)}>{t("importAction")}</Button>
        <Button kind="primary" icon="plus" onClick={() => go({ at: "new-agent" })}>{t("newAgent")}</Button>
      </header>
      <p className="muted">{t("agentsIntro")}</p>
      <Loaded query={query} lines={6}>{({ agents }) => <ul className="cards">{agents.map((a) => <Card key={a.id} id={a.id} bad={a.issues.some((i) => i.severity === "error")} />)}</ul>}</Loaded>
      <Skills />
      {importing && <ImportDialog onClose={() => setImporting(false)} />}
    </div>
  );
}

export function NewAgent() {
  const [templates, setTemplates] = useState<RoleTemplates | null>(null);
  const [failed, setFailed] = useState<ApiError | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let live = true;
    setFailed(null);
    void Promise.all(PIPELINE_ROLES.map(async (role) => {
      const got = await call("agent.get", { id: role });
      return [role, got.doc] as const;
    })).then(
      (entries) => { if (live) setTemplates(Object.fromEntries(entries) as RoleTemplates); },
      (reason) => { if (live) setFailed(toApiError(reason)); },
    );
    return () => { live = false; };
  }, [attempt]);
  if (failed) return <div className="form-page agent-page"><ErrorNote error={failed} retry={() => setAttempt((n) => n + 1)} /></div>;
  if (!templates) return <div className="form-page agent-page"><Skeleton lines={8} /></div>;
  return <div className="form-page agent-page"><Form templates={templates} /></div>;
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

function Form({ got, templates }: { got?: AgentGetResult; templates?: RoleTemplates }) {
  const { t, roleName, accessName, roleDescription, issueText, builtinDescription } = useText();
  const creating = got === undefined;
  const [base] = useState(got);
  const roleTemplates = templates ?? {};
  const [doc, setDoc] = useState<AgentDraft>(() => base
    ? { ...base.doc, description: builtinDescription(base.doc, base.builtin) }
    : emptyAgent());
  const touched = useRef(new Set<AgentField>()).current;
  const [copying, setCopying] = useState(false);
  const act = useAction();
  const toast = useToast();
  const skills = useQuery("skill.list", {}, (e) => e.kind === "document").data?.skills ?? [];
  const set = (change: Partial<AgentDraft>, field?: AgentField) => {
    if (field) touched.add(field);
    setDoc((d) => ({ ...d, ...change }));
    if (creating && field === "name" && isNameTaken(act.error)) act.clear();
  };
  const setRole = (role: PipelineRole | "") => {
    if (!role) return;
    setDoc((current) => chooseRole(current, role, roleTemplates, touched));
  };
  const returnPoint = base ? getReturnPoint(base.doc.id) : null;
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
    const point = base ? getReturnPoint(base.doc.id) : null;
    if (point) {
      leaving.current = true;
      go(point.route);
    } else {
      go({ at: "agents" });
    }
  };
  const backLabel = returnPoint?.route.at === "pipelines" ? t("backToPipeline")
    : returnPoint?.route.at === "ticket" ? t("backToTicket") : t("agentsBack");
  const clean: AgentDoc = {
    ...doc,
    id: creating ? agentIdFor(doc.name) : doc.id,
    role: doc.role as AgentDoc["role"],
    models: doc.models.map((m) => m.trim()).filter(Boolean),
    escalation: doc.escalation.map((m) => m.trim()).filter(Boolean),
    prompt: doc.prompt?.trim() ? doc.prompt : null,
  };
  const most = doc.role ? accessCeiling(doc.role) : 1;
  const incomplete = modelRowsIncomplete(doc, doc.role || "lead");
  const taken = creating && isNameTaken(act.error);
  const save = () => void act.run(async () => {
    if (creating) {
      await call("agent.save", { doc: clean, base_hash: null });
      toast(t("agentSaved", { name: clean.name }));
      go({ at: "agents", agent: clean.id });
    } else {
      await call("agent.save", { doc: clean, base_hash: base!.hash });
      toast(t("agentSaved", { name: clean.name }));
      back();
    }
  });
  return (
    <>
      <header><Button kind="quiet" small icon="left" onClick={back}>{backLabel}</Button></header>
      {creating && <h1>{t("newAgent")}</h1>}
      <div className="agent-top">
        {doc.role ? <RoleIcon role={doc.role} size={76} /> : null}
        <div className="grow stack">
          <TextField
            label={t("nameLabel")} maxLength={40} value={doc.name}
            hint={creating && doc.name.trim() ? <>{t("duplicateHintPre")}<code>{agentIdFor(doc.name)}</code>{t("duplicateHintPost")}</> : t("nameHintAgent")}
            error={taken ? t("agentNameTaken") : undefined}
            onChange={(e) => set({ name: e.target.value }, "name")}
          />
          <TextField label={t("descriptionLabel")} hint={t("descriptionHint")} maxLength={120} value={doc.description} onChange={(e) => set({ description: e.target.value }, "description")} />
          {creating ? <>
            <Select label={t("roleLabel")} value={doc.role} onChange={(e) => setRole(e.target.value as PipelineRole | "")}>
              <option value="">{t("roleChoose")}</option>
              {PIPELINE_ROLES.map((role) => <option key={role} value={role}>{roleName(role)}: {roleDescription(role)}</option>)}
            </Select>
            {doc.role && <>
              <p className="small muted">{t("roleCeiling", { access: accessName(ceilingAccess(doc.role)) })}</p>
              <p className="small">{t("roleThisAgent", { access: accessName(doc.access) })}</p>
            </>}
          </> : <p className="small muted">{t("roleSummary", { role: roleName(doc.role) })}</p>}
        </div>
      </div>
      <h2>{t("modelsHeading")}</h2>
      <Models label={t("modelsOrderHint")} value={doc.models} max={5} onChange={(models) => set({ models }, "models")} />
      {most === 3 && <>
        <Models label={t("escalationLabel")} value={doc.escalation} max={3} onChange={(escalation) => set({ escalation }, "escalation")} />
        {doc.escalation.length > 0 && <TextField label={t("escalateAfterLabel")} type="number" min={1} max={5} value={doc.escalate_after} onChange={(e) => set({ escalate_after: Number(e.target.value) }, "escalate_after")} />}
      </>}
      <Select label={t("effortLabel")} value={doc.effort ?? ""} onChange={(e) => set({ effort: (e.target.value || null) as AgentDoc["effort"] }, "effort")}>
        <option value="">{t("effortDefault")}</option><option value="low">{t("effortLow")}</option><option value="medium">{t("effortMedium")}</option><option value="high">{t("effortHigh")}</option><option value="xhigh">{t("effortXHigh")}</option><option value="max">{t("effortMax")}</option>
      </Select>
      <h2>{t("instructionsHeading")}</h2>
      <Check checked={doc.prompt === null || doc.prompt === undefined} onChange={(own) => set({ prompt: own ? null : "" }, "prompt")}>{t("useRoleInstructions")}</Check>
      {doc.prompt !== null && doc.prompt !== undefined && <TextArea label={t("ownInstructions")} hint={t("ownInstructionsHint")} rows={12} maxLength={32000} className="textarea mono" value={doc.prompt} onChange={(e) => set({ prompt: e.target.value }, "prompt")} />}
      {skills.length > 0 && <fieldset className="lines"><legend className="field-label">{t("skillsHeading")}</legend>{skills.map((s) => (
        <Check key={s.id} checked={doc.skills.includes(s.id)} disabled={!doc.skills.includes(s.id) && doc.skills.length >= 4} onChange={(on) => set({ skills: on ? [...doc.skills, s.id] : doc.skills.filter((x) => x !== s.id) }, "skills")}><strong>{s.name}</strong> <span className="muted">{s.description}</span></Check>
      ))}</fieldset>}
      <h2>{t("permissionsHeading")}</h2>
      <Select label={t("accessLabel")} hint={t("accessHint")} value={doc.access} onChange={(e) => set({ access: e.target.value as AgentDoc["access"] }, "access")}>
        {(["read", "verify", "write"] as const).slice(0, most).map((a) => <option key={a} value={a}>{accessName(a)}</option>)}
      </Select>
      <div className="columns">
        <TextField label={t("minutesPerStage")} type="number" min={1} max={240} value={Math.round(doc.timeout_s / 60)} onChange={(e) => set({ timeout_s: Math.max(60, Number(e.target.value) * 60) }, "timeout_s")} />
        <TextField label={t("stepsPerStage")} type="number" min={1} max={500} value={doc.max_turns} onChange={(e) => set({ max_turns: Number(e.target.value) }, "max_turns")} />
      </div>
      {(base?.issues ?? []).map((i) => <div key={i.path + i.code} className="notice"><Icon name="warn" /><span className="grow">{issueText(i)}</span></div>)}
      {incomplete && <p className="field-error" role="alert">{t("modelRowsIncomplete")}</p>}
      {!taken && <ErrorNote error={act.error} />}
      <footer className="form-foot">
        <Button kind="primary" busy={act.busy} disabled={!doc.name.trim() || (creating && !doc.role) || !clean.models.length || incomplete} onClick={save}>{t(creating ? "create" : "save")}</Button>
        {!creating && <>
          <Button onClick={() => setCopying(true)}>{t("duplicate")}</Button>
          <Button kind="quiet" icon="export" onClick={() => void act.run(() => transport.saveExport("agent", base!.doc.id, getLang()))}>{t("exportAction")}</Button>
          <span className="grow" />
          {!base!.builtin && <Confirm label={t("delete")} ask={t("deleteBuiltinAsk")} busy={act.busy} onYes={() => void act.run(async () => { await call("agent.delete", { id: base!.doc.id }); clearReturnPoint(); go({ at: "agents" }); })} />}
        </>}
      </footer>
      {copying && <CopyDialog doc={clean} onClose={() => setCopying(false)} />}
    </>
  );
}

function CopyDialog({ doc, onClose }: { doc: AgentDoc; onClose: () => void }) {
  const { t } = useText();
  const [name, setName] = useState(`${doc.name} 2`);
  const act = useAction();
  const id = agentIdFor(name);
  const taken = isNameTaken(act.error);
  return <Dialog title={t("duplicateTitle", { name: doc.name })} onClose={onClose} footer={<><Button onClick={onClose}>{t("back")}</Button><Button kind="primary" busy={act.busy} disabled={!name.trim()} onClick={() => void act.run(async () => { await call("agent.save", { doc: { ...doc, id, name: name.trim() }, base_hash: null }); onClose(); go({ at: "agents", agent: id }); })}>{t("create")}</Button></>}>
    <div className="row"><RoleIcon role={doc.role} size={56} /><div className="grow"><TextField label={t("nameLabel")} autoFocus value={name} onChange={(e) => { setName(e.target.value); if (taken) act.clear(); }} error={taken ? t("agentNameTaken") : undefined} hint={<>{t("duplicateHintPre")}<code>{id}</code>{t("duplicateHintPost")}</>} /></div></div>
    {!taken && <ErrorNote error={act.error} />}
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
