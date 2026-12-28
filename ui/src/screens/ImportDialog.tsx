import { useState } from "react";
import { call, transport, useAction } from "../api/client";
import type { ConditionTest, ImportConditionChange, ImportPreview } from "../api/types.gen";
import { useToast } from "../app/shared";
import { getLang, useText, visible, type TFunction } from "../text";
import { Icon } from "../ui/Icon";
import { Button, Dialog, Tag } from "../ui/kit";
import { ErrorNote } from "../ui/kit-extra";

function conditionField(t: TFunction, test: ConditionTest): string {
  switch (test.field) {
    case "template": return t("importConditionTemplate");
    case "priority": return t("importConditionPriority");
    case "planned": return t("importConditionPlanned");
    case "round": return t("importConditionRound");
    case "changed_files": return t("importConditionChangedFiles");
    case "diff_chars": return t("importConditionDiffChars");
  }
}

function describeCondition(t: TFunction, test: string | ConditionTest | null | undefined): string {
  if (test === null || test === undefined) return "";
  if (typeof test === "string") return test;
  const field = conditionField(t, test);
  const values = Array.isArray(test.value) ? test.value.join(", ") : String(test.value);
  if (test.op === "in") return t("importConditionIn", { field, values });
  if (test.op === "any_glob") return t("importConditionGlob", { field, values });
  return t("importConditionGt", { field, values });
}

function describeFlowChange(t: TFunction, change: ImportConditionChange): string {
  const name = change.kind === "condition" ? t("importConditionName") : t("importQuestionName");
  if (change.action === "rewired") {
    const exit = change.exit === "no" ? t("outcomeNo") : t("outcomeYes");
    const from = visible(change.from_target ?? "");
    const to = visible(change.to_target ?? "");
    return t("importFlowRewired", { exit, to, from });
  }
  const quote = (value: string) => change.kind === "question" ? `«${value}»` : value;
  const from = quote(visible(describeCondition(t, change.from)));
  const to = quote(visible(describeCondition(t, change.to)));
  if (change.action === "added") return t("importFlowAdded", { name, to });
  if (change.action === "removed") return t("importFlowRemoved", { name, from });
  if (change.action === "changed") return t("importFlowChanged", { name, from, to });
  return t("importFlowSkippable", { name, from: from || to });
}

/** Shows everything an imported file would change before anything is saved. */
export function ImportDialog({ onClose }: { onClose: () => void }) {
  const { t, accessName, issueText } = useText();
  const [file, setFile] = useState<{ content: string; preview: ImportPreview } | null>(null);
  const act = useAction();
  const toast = useToast();
  const pick = () => void act.run(async () => {
    const content = await transport.pickImport(getLang());
    if (content) setFile({ content, preview: await call("import.preview", { content }) });
  });
  const p = file?.preview;
  const broken = p?.issues.some((i) => i.severity === "error");
  const elsewhere = p?.models.flatMap((m) => m.sends_code_to.map((to) => `${m.agent}: ${to}`)) ?? [];
  const kindName = (kind: "pipeline" | "agent" | "skill") => kind === "pipeline" ? t("importKindPipeline") : kind === "agent" ? t("importKindAgent") : t("importKindSkill");
  const controlName = (control: string) => {
    switch (control) {
      case "approval": return t("importControlApproval");
      case "review": return t("importControlReview");
      case "qa": return t("importControlQa");
      case "security": return t("importControlSecurity");
      default: return control;
    }
  };
  const promptAction = (action: string) => action === "added" ? t("importPromptAdded") : action === "removed" ? t("importPromptRemoved") : t("importPromptChanged");
  const optionalName = (value: boolean | null | undefined) => value ? t("importOptional") : t("importMandatory");
  return (
    <Dialog wide title={t("importTitle")} onClose={onClose} footer={<>
      <Button onClick={onClose}>{t("back")}</Button>
      {p ? <Button kind="primary" busy={act.busy} disabled={broken} onClick={() => void act.run(async () => { const { saved } = await call("import.apply", { content: file!.content, preview_hash: p.preview_hash }); toast(t("importImportedToast", { ids: saved.map((s) => s.id).join(", ") })); onClose(); })}>{t("importSubmit")}</Button>
        : <Button kind="primary" icon="folder" busy={act.busy} onClick={pick}>{t("importChooseFile")}</Button>}
    </>}>
      {!p ? <p>{t("importPick")}</p> : <>
        <p className="muted">{t("importIntro")}</p>
        {p.lost_controls.length > 0 && <section><h3>{t("importLostControls")}</h3><ul className="bullets">{p.lost_controls.map((c) => <li key={c.pipeline + c.node + c.control}>{t("importLostControlLine", { pipeline: c.pipeline, node: c.node, control: controlName(c.control) })}</li>)}</ul></section>}
        {p.route_changes.length > 0 && <section><h3>{t("importRouteChanges")}</h3><ul className="bullets">{p.route_changes.map((id) => <li key={id}>{t("importRouteChangedLine", { id })}</li>)}</ul></section>}
        {p.condition_changes.length > 0 && <section><h3>{t("importConditions")}</h3><ul className="bullets">{p.condition_changes.map((c, index) => <li key={`${c.pipeline}:${c.node}:${c.kind}:${c.action}:${index}`}><strong>{c.pipeline}</strong>: <code>{c.node}</code> <span className="wrap-anywhere">{describeFlowChange(t, c)}</span></li>)}</ul></section>}
        {p.unreadable_pipelines.map((id) => <p key={id} className="notice notice-call"><Icon name="warn" /><span className="grow wrap-anywhere">{t("importUnreadable", { id })}</span></p>)}
        <ul className="tickets">{p.items.map((i) => <li key={i.kind + i.id} className="ticket"><div className="grow"><span className="ticket-title">{visible(i.name)}</span><span className="small muted">{kindName(i.kind)}, <code>{i.id}</code></span></div><Tag tone={i.action === "replace" ? "bad" : "ok"} icon={i.action === "replace" ? "warn" : "plus"}>{i.action === "replace" ? t("importItemReplace") : t("importItemNew")}</Tag></li>)}</ul>
        {p.access.length > 0 && <section><h3>{t("importPermissions")}</h3><ul className="bullets">{p.access.map((a) => <li key={a.agent}><strong>{a.agent}</strong> {a.from ? t("importPermissionFromTo", { from: accessName(a.from), to: accessName(a.to) }) : t("importPermissionTo", { to: accessName(a.to) })}</li>)}</ul></section>}
        {p.approvals.length > 0 && <section><h3>{t("importApprovalControl")}</h3><ul className="bullets">{p.approvals.map((a) => <li key={a.pipeline + a.node}>{t("importApprovalLine", { pipeline: a.pipeline, node: a.node, action: a.action === "added" ? t("importAdded") : t("importRemoved") })}</li>)}</ul></section>}
        {p.optionals.length > 0 && <section><h3>{t("importOptionalReviews")}</h3><ul className="bullets">{p.optionals.map((o) => <li key={o.pipeline + o.node}><strong>{o.pipeline}</strong>: <code>{o.node}</code> ({o.role}) {o.action === "removed" ? t("importOptionalRemoved") : <>{t("importOptionalFromTo", { from: optionalName(o.from), to: optionalName(o.to) })}{o.new_role ? t("importOptionalRoleChange", { agent: o.new_agent ? `${o.new_agent} ` : "", role: o.new_role }) : null}</>}</li>)}</ul></section>}
        {p.prompt_changes.length > 0 && <section><h3>{t("importPromptChanges")}</h3><ul className="bullets">{p.prompt_changes.map((c) => <li key={c.agent}><strong>{c.agent}</strong>: {promptAction(c.action)}{c.from && <details><summary>{t("importOldText")}</summary><pre className="well output">{visible(c.from)}</pre></details>}{c.to && <details><summary>{t("importNewText")}</summary><pre className="well output">{visible(c.to)}</pre></details>}</li>)}</ul></section>}
        {p.skill_changes.length > 0 && <section><h3>{t("importSkillChanges")}</h3><ul className="bullets">{p.skill_changes.map((c) => <li key={c.agent}><strong>{c.agent}</strong>: {t("importSkillChange", { from: c.from.length ? visible(c.from.join(", ")) : t("importNoSkills"), to: c.to.length ? visible(c.to.join(", ")) : t("importNoSkills") })}</li>)}</ul></section>}
        {elsewhere.length > 0 && <div className="notice notice-call"><Icon name="warn" /><div className="grow"><strong>{t("importProvidersWarning")}</strong><ul className="bullets">{elsewhere.map((e) => <li key={e} className="wrap-anywhere">{visible(e)}</li>)}</ul></div></div>}
        {p.models.length > 0 && <section><h3>{t("importModels")}</h3><ul className="bullets">{p.models.map((m) => <li key={m.agent}><strong>{m.agent}</strong>: <span className="mono">{visible(m.to.join(", "))}</span></li>)}</ul></section>}
        {p.escalations.length > 0 && <section><h3>{t("importEscalations")}</h3><ul className="bullets">{p.escalations.map((e) => <li key={e.agent}><strong>{e.agent}</strong>: <span className="mono">{visible(e.from.join(", ") || t("none"))}</span> → <span className="mono">{visible(e.to.join(", ") || t("none"))}</span></li>)}</ul></section>}
        {p.providers.length > 0 && <section><h3>{t("importProviderAddresses")}</h3><ul className="bullets">{p.providers.map((pr) => <li key={pr.provider}><strong>{pr.provider}</strong> → <span className="wrap-anywhere">{visible(pr.base_url ?? t("importDefaultAddress"))}</span> ({pr.used_by.join(", ")})</li>)}</ul></section>}
        {p.affected_agents.length > 0 && <section><h3>{t("importOtherAffected")}</h3><p className="muted">{t("importOtherAffectedBody")} <span className="mono">{p.affected_agents.join(", ")}</span></p></section>}
        {p.prompts.map((text) => <details key={text.agent} open><summary>{t("importPromptsOf", { agent: text.agent })}</summary><pre className="well output">{visible(text.text)}</pre></details>)}
        {p.skills.map((skill) => <details key={skill.id} open><summary>{t("importSkillTitle", { id: skill.id })}</summary><pre className="well output">{visible(skill.text)}</pre></details>)}
        {p.issues.filter((i) => i.code !== "W3").map((i) => <div key={i.path + i.code} className={`notice ${i.severity === "error" ? "notice-bad" : ""}`}><Icon name="warn" /><span className="grow wrap-anywhere">{issueText(i)}</span></div>)}
      </>}
      <ErrorNote error={act.error} />
    </Dialog>
  );
}
