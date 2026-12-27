import { useState } from "react";
import { call, useAction, useQuery } from "../api/client";
import type { Project } from "../api/types.gen";
import { useToast } from "../app/crew";
import { go } from "../app/route";
import { Lines } from "../ui/Lines";
import { Button, Check, Segments, Select, TextField } from "../ui/kit";
import { Confirm, ErrorNote } from "../ui/kit-extra";
import { MODE_HELP } from "./AddProject";

export function ProjectSettings({ project }: { project: Project }) {
  // The form keeps the version it was opened with: saving over a newer one must fail, not win.
  const [base] = useState(project);
  const [doc, setDoc] = useState(project.doc);
  const pipelines = useQuery("pipeline.list", {}, (e) => e.kind === "document").data?.pipelines ?? [];
  const settings = useQuery("settings.get", {}, (e) => e.kind === "settings");
  const probe = useQuery("project.probe", { path: base.doc.repo });
  const inheritedNetwork = (settings.data?.values as { sandbox?: { network?: boolean } } | undefined)?.sandbox?.network === true;
  const network = doc.network ?? inheritedNetwork;
  const save = useAction();
  const remove = useAction();
  const toast = useToast();
  const back = () => go({ at: "project", project: doc.id });
  const set = (change: Partial<typeof doc>) => setDoc((d) => ({ ...d, ...change }));
  const pick = (kind: "work" | "research" | "merge", label: string, value: string, key: "pipeline" | "research_pipeline" | "devops_pipeline") => (
    <Select label={label} value={value} onChange={(e) => set({ [key]: e.target.value })}>
      {!pipelines.some((p) => p.id === value) && <option value={value}>{value}</option>}
      {pipelines.filter((p) => p.kind === kind).map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
    </Select>
  );
  const branches = probe.data?.branches ?? (doc.target_branch ? [doc.target_branch] : []);
  const submit = () => void save.run(async () => {
    await call("project.update", { doc: { ...doc, checks: doc.checks.map((c) => c.trim()).filter(Boolean), extra_ro_paths: doc.extra_ro_paths.filter((p) => p.trim()), try_command: doc.try_command?.trim() || null }, base_hash: base.hash });
    toast("Ajustes guardados");
    back();
  });
  return (
    <form className="form-page" onSubmit={(e) => { e.preventDefault(); submit(); }}>
      <header><Button kind="quiet" small icon="left" onClick={back}>{base.doc.name}</Button><h1>Ajustes del proyecto</h1><p className="mono muted selectable wrap-anywhere">{doc.repo}</p></header>
      <TextField label="Nombre" value={doc.name} onChange={(e) => set({ name: e.target.value })} />
      <div className="stack" style={{ gap: 6 }}><span className="field-label">Modo</span><Segments label="Modo" value={doc.mode} options={[["manual", "Manual"], ["auto", "Automático"]]} onChange={(mode) => set({ mode })} /><p className="field-hint">{MODE_HELP[doc.mode]}</p></div>
      <h2>Ramas</h2>
      <div className="columns">
        <Select label="Tu rama" hint="Acá llega el trabajo cuando aceptás un merge." value={doc.target_branch ?? ""} onChange={(e) => set({ target_branch: e.target.value || null })}>
          {!doc.target_branch && <option value="">Elegí una rama</option>}{branches.map((b) => <option key={b}>{b}</option>)}
        </Select>
        <TextField label="Rama de integración" hint="La usa solo la factory. Cambiala cuando no haya tickets a medio hacer." className="mono" value={doc.integration_branch} onChange={(e) => set({ integration_branch: e.target.value })} />
      </div>
      <h2>Checks y prueba</h2>
      <Lines label="Checks" hint="Tienen que terminar bien antes de cada revisión. Corren aislados en la copia del ticket." mono placeholder="make test" add="Agregar check" value={doc.checks} onChange={(checks) => set({ checks })} />
      <Check checked={network} onChange={(on) => set({ network: on })}>Dar red a los checks y a los comandos de los agentes. Un agente podría mandar tu código afuera: dejalo apagado si no hace falta.</Check>
      {(doc.network === null || doc.network === undefined) && <p className="field-hint">Ahora hereda de los ajustes generales: {inheritedNetwork ? "con red" : "sin red"}.</p>}
      <TextField label="Comando para probar el resultado (opcional)" hint="Lo corrés vos desde el ticket, en la caja de arena, antes de dar el OK." className="mono" placeholder="npm run dev" value={doc.try_command ?? ""} onChange={(e) => set({ try_command: e.target.value })} />
      {doc.try_command?.trim() && <Check checked={doc.try_network} onChange={(try_network) => set({ try_network })}>Dar red a la prueba. Hace falta para abrir un servidor en localhost.</Check>}
      <Lines label="Carpetas de solo lectura" hint="Herramientas fuera del repositorio que los comandos necesitan, por ejemplo ~/.cargo/bin." mono add="Agregar carpeta" value={doc.extra_ro_paths} onChange={(extra_ro_paths) => set({ extra_ro_paths })} />
      <h2>Pipelines</h2>
      <div className="columns">{pick("work", "Para los tickets", doc.pipeline, "pipeline")}{pick("research", "Para investigar", doc.research_pipeline, "research_pipeline")}{pick("merge", "Para los merges", doc.devops_pipeline, "devops_pipeline")}</div>
      <ErrorNote error={save.error ?? remove.error} />
      <footer className="form-foot"><Button kind="primary" type="submit" busy={save.busy}>Guardar los ajustes</Button><Button kind="quiet" onClick={back}>Volver sin guardar</Button><span className="grow" />
        <Confirm label="Sacar el proyecto" ask="Tu repositorio y sus ramas quedan como están." busy={remove.busy} onYes={() => void remove.run(async () => { await call("project.remove", { id: doc.id }); go({ at: "welcome" }); })} /></footer>
    </form>
  );
}
