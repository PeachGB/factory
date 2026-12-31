import { useState } from "react";
import { call, useAction, useQuery } from "../api/client";
import type { Project } from "../api/types.gen";
import { useToast } from "../app/shared";
import { go } from "../app/route";
import { useText } from "../text";
import { Lines } from "../ui/Lines";
import { Button, Check, Segments, Select, TextField } from "../ui/kit";
import { Confirm, ErrorNote } from "../ui/kit-extra";

export function ProjectSettings({ project }: { project: Project }) {
  const { t, pipelineName } = useText();
  // The form keeps the version it was opened with: saving over a newer one must fail, not win.
  const [base] = useState(project);
  const [doc, setDoc] = useState(project.doc);
  const pipelines = useQuery("pipeline.list", {}, (e) => e.kind === "document").data?.pipelines ?? [];
  const settings = useQuery("settings.get", {}, (e) => e.kind === "settings");
  const probe = useQuery("project.probe", { path: base.doc.repo });
  const generalTimeout = (settings.data?.values as { sandbox?: { command_timeout_s?: number } } | undefined)?.sandbox?.command_timeout_s;
  const inheritedNetwork = (settings.data?.values as { sandbox?: { network?: boolean } } | undefined)?.sandbox?.network === true;
  const network = doc.network ?? inheritedNetwork;
  const save = useAction();
  const remove = useAction();
  const toast = useToast();
  const back = () => go({ at: "project", project: doc.id });
  const set = (change: Partial<typeof doc>) => setDoc((d) => ({ ...d, ...change }));
  const pick = (kind: "work" | "research" | "merge" | "subdivide", label: string, value: string, key: "pipeline" | "research_pipeline" | "devops_pipeline" | "subdivide_pipeline") => (
    <Select label={label} value={value} onChange={(e) => set({ [key]: e.target.value })}>
      {!pipelines.some((p) => p.id === value) && <option value={value}>{value}</option>}
      {pipelines.filter((p) => p.kind === kind).map((p) => <option key={p.id} value={p.id}>{pipelineName(p)}</option>)}
    </Select>
  );
  const branches = probe.data?.branches ?? (doc.target_branch ? [doc.target_branch] : []);
  const submit = () => void save.run(async () => {
    await call("project.update", { doc: { ...doc, checks: doc.checks.map((c) => c.trim()).filter(Boolean), extra_ro_paths: doc.extra_ro_paths.filter((p) => p.trim()), try_command: doc.try_command?.trim() || null }, base_hash: base.hash });
    toast(t("projectSettingsSaved"));
    back();
  });
  return (
    <form className="form-page" onSubmit={(e) => { e.preventDefault(); submit(); }}>
      <header><Button kind="quiet" small icon="left" onClick={back}>{base.doc.name}</Button><h1>{t("projectSettingsTitle")}</h1><p className="mono muted selectable wrap-anywhere">{doc.repo}</p></header>
      <TextField label={t("nameLabel")} value={doc.name} onChange={(e) => set({ name: e.target.value })} />
      <div className="stack" style={{ gap: 6 }}><span className="field-label">{t("modeLabel")}</span><Segments label={t("modeLabel")} value={doc.mode} options={[["manual", t("modeManual")], ["auto", t("modeAuto")]]} onChange={(mode) => set({ mode })} /><p className="field-hint">{doc.mode === "manual" ? t("modeHelpManual") : t("modeHelpAuto")}</p></div>
      <div className="stack" style={{ gap: 6 }}><span className="field-label">{t("onStopLabel")}</span><Segments label={t("onStopLabel")} value={doc.on_stop ?? "ask"} options={[["ask", t("onStopAsk")], ["fix", t("onStopFix")]]} onChange={(on_stop) => set({ on_stop })} /><p className="field-hint">{(doc.on_stop ?? "ask") === "ask" ? t("onStopHelpAsk") : t("onStopHelpFix")}</p></div>
      <h2>{t("branchesHeading")}</h2>
      <div className="columns">
        <Select label={t("yourBranch")} hint={t("yourBranchHint")} value={doc.target_branch ?? ""} onChange={(e) => set({ target_branch: e.target.value || null })}>
          {!doc.target_branch && <option value="">{t("chooseBranch")}</option>}{branches.map((b) => <option key={b}>{b}</option>)}
        </Select>
        <TextField label={t("integrationBranch")} hint={t("integrationBranchHint")} className="mono" value={doc.integration_branch} onChange={(e) => set({ integration_branch: e.target.value })} />
      </div>
      <h2>{t("checksAndTryHeading")}</h2>
      <Lines label={t("checksLabel")} hint={t("checksHintProject")} mono placeholder={t("checksPlaceholder")} add={t("addCheck")} value={doc.checks} onChange={(checks) => set({ checks })} />
      <TextField label={t("checkTimeoutLabel")} hint={t("checkTimeoutHint", { value: generalTimeout ?? "?" })} type="number" min={10} max={7200} value={doc.check_timeout_s ?? ""} onChange={(e) => set({ check_timeout_s: e.target.value ? Math.round(Number(e.target.value)) : null })} />
      <Check checked={network} onChange={(on) => set({ network: on })}>{t("networkCheck")}</Check>
      {(doc.network === null || doc.network === undefined) && <p className="field-hint">{t("networkInherited", { value: inheritedNetwork ? t("networkOn") : t("networkOff") })}</p>}
      <TextField label={t("tryCommandLabel")} hint={t("tryCommandHint")} className="mono" placeholder={t("tryCommandPlaceholder")} value={doc.try_command ?? ""} onChange={(e) => set({ try_command: e.target.value })} />
      {doc.try_command?.trim() && <Check checked={doc.try_network} onChange={(try_network) => set({ try_network })}>{t("tryNetwork")}</Check>}
      <Lines label={t("extraRoLabel")} hint={t("extraRoHint")} mono add={t("addFolder")} value={doc.extra_ro_paths} onChange={(extra_ro_paths) => set({ extra_ro_paths })} />
      <h2>{t("pipelinesHeading")}</h2>
      <div className="columns">{pick("work", t("pipelinesForWork"), doc.pipeline, "pipeline")}{pick("research", t("pipelinesForResearch"), doc.research_pipeline, "research_pipeline")}{pick("merge", t("pipelinesForMerge"), doc.devops_pipeline, "devops_pipeline")}{pick("subdivide", t("pipelinesForSubdivide"), doc.subdivide_pipeline ?? "subdivide", "subdivide_pipeline")}</div>
      <ErrorNote error={save.error ?? remove.error} />
      <footer className="form-foot"><Button kind="primary" type="submit" busy={save.busy}>{t("saveProjectSettings")}</Button><Button kind="quiet" onClick={back}>{t("backWithoutSaving")}</Button><span className="grow" />
        <Confirm label={t("removeProject")} ask={t("removeProjectAsk")} busy={remove.busy} onYes={() => void remove.run(async () => { await call("project.remove", { id: doc.id }); go({ at: "welcome" }); })} /></footer>
    </form>
  );
}
