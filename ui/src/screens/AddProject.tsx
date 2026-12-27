import { useState } from "react";
import { call, transport, useAction } from "../api/client";
import type { ProjectProbeResult } from "../api/types.gen";
import { go } from "../app/route";
import { Icon } from "../ui/Icon";
import { Button, Dialog, Segments, Select, TextField } from "../ui/kit";
import { ErrorNote } from "../ui/kit-extra";
import { Lines } from "../ui/Lines";

export const MODE_HELP = {
  manual: "Vos arrancás cada ticket, probás el resultado y das el OK antes de integrarlo.",
  auto: "Los tickets arrancan solos, uno detrás de otro, y se integran cuando pasan los checks y las revisiones.",
};

export function AddProject({ onClose }: { onClose: () => void }) {
  const [path, setPath] = useState("");
  const [found, setFound] = useState<ProjectProbeResult | null>(null);
  const probe = useAction();
  const add = useAction();
  const look = (where: string) => { setFound(null); add.clear(); void probe.run(async () => setFound(await call("project.probe", { path: where }))); };
  const pick = () => void probe.run(async () => {
    const chosen = await transport.pickRepo();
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
    <Dialog title="Agregar proyecto" onClose={onClose} footer={<>
      <Button onClick={onClose}>Cancelar</Button>
      <Button kind="primary" disabled={!doc || !doc.name.trim()} busy={add.busy} onClick={save}>Agregar proyecto</Button>
    </>}>
      <form className="row" style={{ alignItems: "flex-end" }} onSubmit={(e) => { e.preventDefault(); if (path.trim()) look(path.trim()); }}>
        <div className="grow"><TextField label="Carpeta del repositorio" value={path} placeholder="/home/vos/proyectos/mi-app" onChange={(e) => { setPath(e.target.value); setFound(null); }} /></div>
        <Button icon="folder" onClick={pick}>Elegir</Button>
        <Button type="submit" busy={probe.busy} disabled={!path.trim()}>Revisar</Button>
      </form>
      <ErrorNote error={probe.error} />
      {found && doc && <>
        <div className="well stack" style={{ gap: 4 }}>
          <p className="row"><Icon name="check" />Es un repositorio git que la factory puede trabajar.</p>
          {found.dirty && <p className="row"><Icon name="warn" />Tenés cambios sin commitear. No se tocan, pero la factory tampoco los ve: parte del último commit.</p>}
        </div>
        <TextField label="Nombre" value={doc.name} onChange={(e) => set({ name: e.target.value })} />
        <div className="stack" style={{ gap: 6 }}>
          <span className="field-label">Modo</span>
          <Segments label="Modo" value={doc.mode} options={[["manual", "Manual"], ["auto", "Automático"]]} onChange={(mode) => set({ mode })} />
          <p className="field-hint">{MODE_HELP[doc.mode]}</p>
        </div>
        <Select label="Tu rama" hint="Acá llega el trabajo cuando aceptás un merge." value={doc.target_branch ?? ""} onChange={(e) => set({ target_branch: e.target.value || null })}>
          {!doc.target_branch && <option value="">Elegí una rama</option>}
          {found.branches.map((b) => <option key={b}>{b}</option>)}
        </Select>
        <Lines label="Checks" hint="Comandos que tienen que terminar bien antes de cada revisión, por ejemplo los tests. Corren aislados." mono placeholder="make test" add="Agregar check" value={doc.checks} onChange={(checks) => set({ checks })} />
      </>}
      <ErrorNote error={add.error} />
    </Dialog>
  );
}
