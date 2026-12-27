import { useState } from "react";
import { call, transport, useAction } from "../api/client";
import type { ImportPreview } from "../api/types.gen";
import { useToast } from "../app/crew";
import { ACCESS, visible } from "../text/es";
import { Icon } from "../ui/Icon";
import { Button, Dialog, Tag } from "../ui/kit";
import { ErrorNote } from "../ui/kit-extra";

const KIND = { pipeline: "Pipeline", agent: "Agente", skill: "Skill" };

/** Shows everything an imported file would change before anything is saved. */
export function ImportDialog({ onClose }: { onClose: () => void }) {
  const [file, setFile] = useState<{ content: string; preview: ImportPreview } | null>(null);
  const act = useAction();
  const toast = useToast();
  const pick = () => void act.run(async () => {
    const content = await transport.pickImport();
    if (content) setFile({ content, preview: await call("import.preview", { content }) });
  });
  const p = file?.preview;
  const broken = p?.issues.some((i) => i.severity === "error");
  const elsewhere = p?.models.flatMap((m) => m.sends_code_to.map((to) => `${m.agent}: ${to}`)) ?? [];
  return (
    <Dialog wide title="Importar" onClose={onClose} footer={<>
      <Button onClick={onClose}>Volver</Button>
      {p ? <Button kind="primary" busy={act.busy} disabled={broken} onClick={() => void act.run(async () => { const { saved } = await call("import.apply", { content: file!.content, preview_hash: p.preview_hash }); toast(`Se importó: ${saved.map((s) => s.id).join(", ")}`); onClose(); })}>Importar esto</Button>
        : <Button kind="primary" icon="folder" busy={act.busy} onClick={pick}>Elegir archivo</Button>}
    </>}>
      {!p ? <p>Elegí una pipeline o un agente exportado (<code>.json</code>), o una skill (<code>SKILL.md</code>). Antes de guardar nada vas a ver todo lo que cambia.</p> : <>
        <p className="muted">Un archivo importado no puede traer comandos, abrir la red ni agregar proveedores. Lo que sí trae es esto: leelo si no confiás en quien te lo pasó.</p>
        <ul className="tickets">{p.items.map((i) => <li key={i.kind + i.id} className="ticket"><div className="grow"><span className="ticket-title">{visible(i.name)}</span><span className="small muted">{KIND[i.kind]}, <code>{i.id}</code></span></div><Tag tone={i.action === "replace" ? "bad" : "ok"} icon={i.action === "replace" ? "warn" : "plus"}>{i.action === "replace" ? "reemplaza al que tenés" : "nuevo"}</Tag></li>)}</ul>
        {p.access.length > 0 && <section><h3>Permisos</h3><ul className="bullets">{p.access.map((a) => <li key={a.agent}><strong>{a.agent}</strong> {a.from ? <>pasa de «{ACCESS[a.from as keyof typeof ACCESS] ?? a.from}» a </> : null}«{ACCESS[a.to as keyof typeof ACCESS] ?? a.to}»</li>)}</ul></section>}
        {elsewhere.length > 0 && <div className="notice notice-call"><Icon name="warn" /><div className="grow"><strong>Tu código se manda a otros proveedores</strong><ul className="bullets">{elsewhere.map((e) => <li key={e} className="wrap-anywhere">{visible(e)}</li>)}</ul></div></div>}
        {p.models.length > 0 && <section><h3>Modelos</h3><ul className="bullets">{p.models.map((m) => <li key={m.agent}><strong>{m.agent}</strong>: <span className="mono">{visible(m.to.join(", "))}</span></li>)}</ul></section>}
        {p.prompts.map((t) => <details key={t.agent} open><summary>Instrucciones de {t.agent}</summary><pre className="well output">{visible(t.text)}</pre></details>)}
        {p.skills.map((t) => <details key={t.id} open><summary>Skill {t.id}</summary><pre className="well output">{visible(t.text)}</pre></details>)}
        {p.issues.map((i) => <div key={i.path + i.code} className={`notice ${i.severity === "error" ? "notice-bad" : ""}`}><Icon name="warn" /><span className="grow wrap-anywhere">{i.message}</span></div>)}
      </>}
      <ErrorNote error={act.error} />
    </Dialog>
  );
}
