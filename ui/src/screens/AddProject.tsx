import { useState } from "react";
import { call, transport, useAction } from "../api/client";
import type { ProjectProbeResult } from "../api/types.gen";
import { go } from "../app/route";
import { getLang, useText } from "../text";
import { Icon } from "../ui/Icon";
import { Button, Dialog, Segments, Select, TextField } from "../ui/kit";
import { ErrorNote } from "../ui/kit-extra";
import { Lines } from "../ui/Lines";

export function AddProject({ onClose }: { onClose: () => void }) {
  const { t } = useText();
  const [path, setPath] = useState("");
  const [found, setFound] = useState<ProjectProbeResult | null>(null);
  const probe = useAction();
  const add = useAction();
  const checkPath = (where: string) => { setFound(null); add.clear(); void probe.run(async () => setFound(await call("project.probe", { path: where }))); };
  const pick = () => void probe.run(async () => {
    const chosen = await transport.pickRepo(getLang());
    if (chosen) { setPath(chosen); setFound(null); setFound(await call("project.probe", { path: chosen })); }
  });
  const doc = found?.suggested;
  const set = (change: Partial<ProjectProbeResult["suggested"]>) => found && setFound({ ...found, suggested: { ...found.suggested, ...change } });
  const save = () => void add.run(async () => {
    const { id: _, ...input } = doc!;
    const project = await call("project.add", { doc: { ...input, checks: input.checks.filter((c) => c.trim()) } });
    onClose();
    go({ at: "project", project: project.doc.id });
  });
  return (
    <Dialog title={t("addProject")} onClose={onClose} footer={<>
      <Button onClick={onClose}>{t("cancel")}</Button>
      <Button kind="primary" disabled={!doc || !doc.name.trim()} busy={add.busy} onClick={save}>{t("addProject")}</Button>
    </>}>
      <form className="row" style={{ alignItems: "flex-end" }} onSubmit={(e) => { e.preventDefault(); if (path.trim()) checkPath(path.trim()); }}>
        <div className="grow"><TextField label={t("repoFolderLabel")} value={path} placeholder={t("repoFolderPlaceholder")} hint={t("repoFolderHint")} onChange={(e) => { setPath(e.target.value); setFound(null); }} /></div>
        <Button icon="folder" onClick={pick}>{t("chooseFolder")}</Button>
        <Button type="submit" busy={probe.busy} disabled={!path.trim()}>{t("reviewRepo")}</Button>
      </form>
      <ErrorNote error={probe.error} />
      {found && doc && <>
        <div className="well stack" style={{ gap: 4 }}>
          <p className="row"><Icon name="check" />{t("repoOk")}</p>
          {found.dirty && <p className="row"><Icon name="warn" />{t("repoDirty")}</p>}
        </div>
        <TextField label={t("nameLabel")} value={doc.name} onChange={(e) => set({ name: e.target.value })} />
        <div className="stack" style={{ gap: 6 }}>
          <span className="field-label">{t("modeLabel")}</span>
          <Segments label={t("modeLabel")} value={doc.mode} options={[["manual", t("modeManual")], ["auto", t("modeAuto")]]} onChange={(mode) => set({ mode })} />
          <p className="field-hint">{doc.mode === "manual" ? t("modeHelpManual") : t("modeHelpAuto")}</p>
        </div>
        <Select label={t("yourBranch")} hint={t("yourBranchHint")} value={doc.target_branch ?? ""} onChange={(e) => set({ target_branch: e.target.value || null })}>
          {!doc.target_branch && <option value="">{t("chooseBranch")}</option>}
          {found.branches.map((b) => <option key={b}>{b}</option>)}
        </Select>
        <Lines label={t("checksLabel")} hint={t("checksHintAdd")} mono placeholder={t("checksPlaceholder")} add={t("addCheck")} value={doc.checks} onChange={(checks) => set({ checks })} />
      </>}
      <ErrorNote error={add.error} />
    </Dialog>
  );
}
