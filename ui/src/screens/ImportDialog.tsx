import { useState } from "react";
import { call, transport, useAction } from "../api/client";
import type { ConditionTest, ImportConditionChange, ImportPreview } from "../api/types.gen";
import { useToast } from "../app/crew";
import { ACCESS, visible } from "../text/es";
import { Icon } from "../ui/Icon";
import { Button, Dialog, Tag } from "../ui/kit";
import { ErrorNote } from "../ui/kit-extra";

const KIND = { pipeline: "Pipeline", agent: "Agente", skill: "Skill" };
const PROMPT_ACTION = { added: "agrega instrucciones", removed: "quita instrucciones", changed: "cambia instrucciones" };
const CONTROL = { approval: "aprobación", review: "revisión", qa: "QA", security: "seguridad" };
const CONDITION_FIELD: Record<ConditionTest["field"], string> = {
  template: "la plantilla", priority: "la prioridad", planned: "los roles planificados",
  round: "la vuelta", changed_files: "los archivos cambiados", diff_chars: "los caracteres del diff",
};

function describeCondition(test: string | ConditionTest | null | undefined): string {
  if (test === null || test === undefined) return "";
  if (typeof test === "string") return test;
  const field = CONDITION_FIELD[test.field] ?? test.field;
  const values = Array.isArray(test.value) ? test.value.join(", ") : String(test.value);
  if (test.op === "in") return `${field} está en ${values}`;
  if (test.op === "any_glob") return `${field} coincide con ${values}`;
  return `${field} es mayor que ${values}`;
}

function describeFlowChange(change: ImportConditionChange): string {
  const name = change.kind === "condition" ? "la condición" : "la pregunta";
  if (change.action === "rewired") {
    const exit = change.exit === "no" ? "no" : "sí";
    const from = visible(change.from_target ?? "");
    const to = visible(change.to_target ?? "");
    return `la salida «${exit}» ahora va a ${to} (antes ${from})`;
  }
  const quote = (value: string) => change.kind === "question" ? `«${value}»` : value;
  const from = quote(visible(describeCondition(change.from)));
  const to = quote(visible(describeCondition(change.to)));
  if (change.action === "added") return `agrega ${name}: ${to}`;
  if (change.action === "removed") return `quita ${name}: ${from}`;
  if (change.action === "changed") return `cambia ${name}: de ${from} a ${to}`;
  return `ahora se puede saltear ${name}: ${from || to}`;
}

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
        {p.lost_controls.length > 0 && <section><h3>Controles que dejan de exigirse</h3><ul className="bullets">{p.lost_controls.map((c) => <li key={c.pipeline + c.node + c.control}><strong>{c.pipeline}</strong>: ya no obliga a pasar por <code>{c.node}</code> ({CONTROL[c.control]})</li>)}</ul></section>}
        {p.route_changes.length > 0 && <section><h3>Recorridos que cambiaron</h3><ul className="bullets">{p.route_changes.map((id) => <li key={id}><strong>{id}</strong>: cambió su recorrido. Las listas de arriba o de abajo pueden no contar todo; abrí la pipeline y revisala antes de importar, porque puede saltear aprobaciones o revisiones.</li>)}</ul></section>}
        {p.condition_changes.length > 0 && <section><h3>Condiciones y preguntas</h3><ul className="bullets">{p.condition_changes.map((c, index) => <li key={`${c.pipeline}:${c.node}:${c.kind}:${c.action}:${index}`}><strong>{c.pipeline}</strong>: <code>{c.node}</code> <span className="wrap-anywhere">{describeFlowChange(c)}</span></li>)}</ul></section>}
        {p.unreadable_pipelines.map((id) => <p key={id} className="notice notice-call"><Icon name="warn" /><span className="grow wrap-anywhere">No se pudo leer la anterior de <code>{id}</code>: se va a reemplazar.</span></p>)}
        <ul className="tickets">{p.items.map((i) => <li key={i.kind + i.id} className="ticket"><div className="grow"><span className="ticket-title">{visible(i.name)}</span><span className="small muted">{KIND[i.kind]}, <code>{i.id}</code></span></div><Tag tone={i.action === "replace" ? "bad" : "ok"} icon={i.action === "replace" ? "warn" : "plus"}>{i.action === "replace" ? "reemplaza al que tenés" : "nuevo"}</Tag></li>)}</ul>
        {p.access.length > 0 && <section><h3>Permisos</h3><ul className="bullets">{p.access.map((a) => <li key={a.agent}><strong>{a.agent}</strong> {a.from ? <>pasa de «{ACCESS[a.from as keyof typeof ACCESS] ?? a.from}» a </> : null}«{ACCESS[a.to as keyof typeof ACCESS] ?? a.to}»</li>)}</ul></section>}
        {p.approvals.length > 0 && <section><h3>Control de aprobación</h3><ul className="bullets">{p.approvals.map((a) => <li key={a.pipeline + a.node}><strong>{a.pipeline}</strong>: nodo de aprobación <code>{a.node}</code> {a.action === "added" ? "agregado" : "quitado"}</li>)}</ul></section>}
        {p.optionals.length > 0 && <section><h3>Revisiones opcionales</h3><ul className="bullets">{p.optionals.map((o) => <li key={o.pipeline + o.node}><strong>{o.pipeline}</strong>: <code>{o.node}</code> ({o.role}) {o.action === "removed" ? "se quita de la pipeline" : <>pasa de {o.from ? "opcional" : "obligatorio"} a {o.to ? "opcional" : "obligatorio"}{o.new_role ? <> y el nodo pasa a {o.new_agent ? `${o.new_agent} ` : ""}({o.new_role})</> : null}</>}</li>)}</ul></section>}
        {p.prompt_changes.length > 0 && <section><h3>Instrucciones personalizadas</h3><ul className="bullets">{p.prompt_changes.map((c) => <li key={c.agent}><strong>{c.agent}</strong>: {PROMPT_ACTION[c.action]}{c.from && <details><summary>texto anterior</summary><pre className="well output">{visible(c.from)}</pre></details>}{c.to && <details><summary>texto nuevo</summary><pre className="well output">{visible(c.to)}</pre></details>}</li>)}</ul></section>}
        {p.skill_changes.length > 0 && <section><h3>Skills de los agentes</h3><ul className="bullets">{p.skill_changes.map((c) => <li key={c.agent}><strong>{c.agent}</strong>: cambia sus skills de {c.from.length ? visible(c.from.join(", ")) : "ninguna"} a {c.to.length ? visible(c.to.join(", ")) : "ninguna"}</li>)}</ul></section>}
        {elsewhere.length > 0 && <div className="notice notice-call"><Icon name="warn" /><div className="grow"><strong>Tu código se manda a otros proveedores</strong><ul className="bullets">{elsewhere.map((e) => <li key={e} className="wrap-anywhere">{visible(e)}</li>)}</ul></div></div>}
        {p.models.length > 0 && <section><h3>Modelos</h3><ul className="bullets">{p.models.map((m) => <li key={m.agent}><strong>{m.agent}</strong>: <span className="mono">{visible(m.to.join(", "))}</span></li>)}</ul></section>}
        {p.escalations.length > 0 && <section><h3>Respaldos de modelos</h3><ul className="bullets">{p.escalations.map((e) => <li key={e.agent}><strong>{e.agent}</strong>: <span className="mono">{visible(e.from.join(", ") || "ninguno")}</span> → <span className="mono">{visible(e.to.join(", ") || "ninguno")}</span></li>)}</ul></section>}
        {p.providers.length > 0 && <section><h3>Direcciones de los proveedores</h3><ul className="bullets">{p.providers.map((pr) => <li key={pr.provider}><strong>{pr.provider}</strong> → <span className="wrap-anywhere">{visible(pr.base_url ?? "dirección predeterminada")}</span> ({pr.used_by.join(", ")})</li>)}</ul></section>}
        {p.affected_agents.length > 0 && <section><h3>Otros agentes afectados</h3><p className="muted">Ya usan una skill importada: <span className="mono">{p.affected_agents.join(", ")}</span></p></section>}
        {p.prompts.map((t) => <details key={t.agent} open><summary>Instrucciones de {t.agent}</summary><pre className="well output">{visible(t.text)}</pre></details>)}
        {p.skills.map((t) => <details key={t.id} open><summary>Skill {t.id}</summary><pre className="well output">{visible(t.text)}</pre></details>)}
        {p.issues.filter((i) => i.code !== "W3").map((i) => <div key={i.path + i.code} className={`notice ${i.severity === "error" ? "notice-bad" : ""}`}><Icon name="warn" /><span className="grow wrap-anywhere">{i.message}</span></div>)}
      </>}
      <ErrorNote error={act.error} />
    </Dialog>
  );
}
