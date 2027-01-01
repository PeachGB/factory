import { useState } from "react";
import { call, transport, useAction } from "../api/client";
import type { ProjectDoc, ProjectProbeResult } from "../api/types.gen";
import { go } from "../app/route";
import { getLang, useText } from "../text";
import { Icon } from "../ui/Icon";
import { Button, Dialog, Segments, Select, TextArea, TextField } from "../ui/kit";
import { ErrorNote } from "../ui/kit-extra";
import { Lines } from "../ui/Lines";
import { folderName } from "./folderName";

type Mode = ProjectDoc["mode"];

export function AddProject({ onClose }: { onClose: () => void }) {
  const { t } = useText();
  const [kind, setKind] = useState<"existing" | "new">("existing");
  const [path, setPath] = useState("");
  const [found, setFound] = useState<ProjectProbeResult | null>(null);
  const [fresh, setFresh] = useState({ name: "", location: "", folder: null as string | null, mode: null as Mode | null, branch: "main", checks: [] as string[], idea: "" });
  const [made, setMade] = useState<string | null>(null);   // created, and its plan could not start yet
  const probe = useAction();
  const add = useAction();
  const picking = useAction();
  const create = useAction();
  const checkPath = (where: string) => { setFound(null); add.clear(); void probe.run(async () => setFound(await call("project.probe", { path: where }))); };
  const pick = () => void probe.run(async () => {
    const chosen = await transport.pickRepo(getLang());
    if (chosen) { setPath(chosen); setFound(null); setFound(await call("project.probe", { path: chosen })); }
  });
  const doc = found?.suggested;
  const set = (change: Partial<ProjectProbeResult["suggested"]>) => found && setFound({ ...found, suggested: { ...found.suggested, ...change } });
  const opened = (project: string) => { onClose(); go({ at: "project", project }); };
  const save = () => void add.run(async () => {
    const { id: _, ...input } = doc!;
    const project = await call("project.add", { doc: { ...input, checks: input.checks.filter((c) => c.trim()) } });
    opened(project.doc.id);
  });

  const change = (values: Partial<typeof fresh>) => { setFresh((f) => ({ ...f, ...values })); create.clear(); };
  const folder = fresh.folder ?? folderName(fresh.name);
  const mode = fresh.mode ?? (fresh.idea.trim() ? "auto" : "manual");   // a plan is accepted once, not ticket by ticket
  const location = fresh.location.trim();
  const ready = !!fresh.name.trim() && !!location && !!folder && !!fresh.branch.trim();
  const pickLocation = () => void picking.run(async () => {
    const chosen = await transport.pickRepo(getLang(), true);
    if (chosen) change({ location: chosen });
  });
  const make = () => void create.run(async () => {
    const project = made ?? (await call("project.create", {
      location, folder, name: fresh.name, mode, target_branch: fresh.branch.trim(), checks: fresh.checks.filter((c) => c.trim()),
    })).doc.id;
    const idea = fresh.idea.trim();
    if (!idea) return opened(project);
    setMade(project);
    const plan = await call("ticket.create", {
      project_id: project, template: "plan", title: t("newPlanTitle", { name: fresh.name.trim() }), fields: { description: idea },
      priority: "normal", assumptions: [], answers: [], start: true, client_key: `plan-${project}`,
    });
    onClose();
    go({ at: "ticket", project, ticket: plan.id });
  });

  return (
    <Dialog title={t("addProject")} onClose={onClose} footer={<>
      <Button onClick={onClose}>{t("cancel")}</Button>
      {kind === "existing"
        ? <Button kind="primary" disabled={!doc || !doc.name.trim()} busy={add.busy} onClick={save}>{t("addProject")}</Button>
        : <Button kind="primary" disabled={!ready} busy={create.busy} onClick={make}>{t(fresh.idea.trim() ? "createAndPlan" : "createProject")}</Button>}
    </>}>
      <Segments label={t("addKindLabel")} value={kind} options={[["existing", t("addExisting")], ["new", t("addNew")]]} onChange={setKind} />
      {kind === "existing" ? <>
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
          <ModeField value={doc.mode} onChange={(mode) => set({ mode })} />
          <Select label={t("yourBranch")} hint={t("yourBranchHint")} value={doc.target_branch ?? ""} onChange={(e) => set({ target_branch: e.target.value || null })}>
            {!doc.target_branch && <option value="">{t("chooseBranch")}</option>}
            {found.branches.map((b) => <option key={b}>{b}</option>)}
          </Select>
          <ChecksField value={doc.checks} onChange={(checks) => set({ checks })} />
        </>}
        <ErrorNote error={add.error} />
      </> : <>
        <TextField label={t("nameLabel")} value={fresh.name} onChange={(e) => change({ name: e.target.value })} />
        <TextArea label={t("newIdeaLabel")} hint={t("newIdeaHint")} rows={4} maxLength={20000} value={fresh.idea} onChange={(e) => change({ idea: e.target.value })} />
        <div className="row" style={{ alignItems: "flex-end" }}>
          <div className="grow"><TextField label={t("newLocationLabel")} value={fresh.location} placeholder={t("newLocationPlaceholder")} hint={t("newLocationHint")} onChange={(e) => change({ location: e.target.value })} /></div>
          <Button icon="folder" busy={picking.busy} onClick={pickLocation}>{t("chooseFolder")}</Button>
        </div>
        <ErrorNote error={picking.error} />
        <TextField label={t("newFolderLabel")} value={folder} hint={t("newFolderHint")} onChange={(e) => change({ folder: e.target.value })} />
        {location && folder && <p className="field-hint wrap-anywhere">{t("newPathPreview", { path: `${location.replace(/\/+$/, "")}/${folder}` })}</p>}
        <ModeField value={mode} onChange={(mode) => change({ mode })} />
        <TextField label={t("yourBranch")} hint={t("newBranchHint")} value={fresh.branch} onChange={(e) => change({ branch: e.target.value })} />
        <ChecksField value={fresh.checks} onChange={(checks) => change({ checks })} />
        <ErrorNote error={create.error} />
      </>}
    </Dialog>
  );
}

function ModeField({ value, onChange }: { value: Mode; onChange: (mode: Mode) => void }) {
  const { t } = useText();
  return (
    <div className="stack" style={{ gap: 6 }}>
      <span className="field-label">{t("modeLabel")}</span>
      <Segments label={t("modeLabel")} value={value} options={[["manual", t("modeManual")], ["auto", t("modeAuto")]]} onChange={onChange} />
      <p className="field-hint">{value === "manual" ? t("modeHelpManual") : t("modeHelpAuto")}</p>
    </div>
  );
}

function ChecksField({ value, onChange }: { value: string[]; onChange: (checks: string[]) => void }) {
  const { t } = useText();
  return <Lines label={t("checksLabel")} hint={t("checksHintAdd")} mono placeholder={t("checksPlaceholder")} add={t("addCheck")} value={value} onChange={onChange} />;
}
