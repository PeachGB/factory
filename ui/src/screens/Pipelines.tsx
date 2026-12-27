import { useEffect, useMemo, useState } from "react";
import { call, transport, useAction, useQuery } from "../api/client";
import { toApiError, type ApiError } from "../api/transport";
import type { AgentDoc, Issue, PipelineDoc, PipelineGetResult, PipelineRow } from "../api/types.gen";
import { usePipeline, useToast } from "../app/crew";
import { format, go } from "../app/route";
import { Board, nodeName } from "../pipeline/Board";
import { connect, insertAfter, insertBeside, isBack, outcomes, remove, setAgent, target, update, writes, type NewNode, type Node, type Outcome } from "../pipeline/model";
import { Table } from "../table/Table";
import { ROLE, TEMPLATE } from "../text/es";
import { Icon } from "../ui/Icon";
import { Button, Check, Dialog, Select, Tag, TextArea, TextField } from "../ui/kit";
import { Confirm, ErrorNote, Loaded, Skeleton } from "../ui/kit-extra";
import { ImportDialog } from "./ImportDialog";

const KIND = { work: "Para los tickets", research: "Para investigar", merge: "Para los merges" } as const;
const toId = (name: string) => name.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^[^a-z]+|-+$/g, "").slice(0, 32) || "pipeline";

export function Pipelines({ id }: { id: string | undefined }) {
  const query = useQuery("pipeline.list", {}, (e) => e.kind === "document" || e.kind === "settings");
  const [importing, setImporting] = useState(false);
  if (id) return <Edit key={id} id={id} />;
  return (
    <div className="pipe-list">
      <header className="row"><h1 className="grow">Pipelines</h1><Button icon="import" onClick={() => setImporting(true)}>Importar</Button></header>
      <Loaded query={query}>{({ pipelines, defaults }) => (["work", "merge", "research"] as const).map((kind) => (
        <section className="stack" key={kind}><h2>{KIND[kind]}</h2>
          {pipelines.filter((p) => p.kind === kind).map((p) => <Card key={p.id} p={p} isDefault={defaults[kind] === p.id} />)}
        </section>
      ))}</Loaded>
      {importing && <ImportDialog onClose={() => setImporting(false)} />}
    </div>
  );
}

function Card({ p, isDefault }: { p: PipelineRow; isDefault: boolean }) {
  const pipeline = usePipeline({ id: p.id });
  const act = useAction();
  return (
    <div className="stack">
      <a className="pipe-card sheet" href={format({ at: "pipelines", pipeline: p.id })}>
        <span className="row"><strong className="playing-title">{p.name}</strong>{p.builtin && <Tag>incluida</Tag>}{isDefault && <Tag tone="ok" icon="check">por defecto</Tag>}{p.issues.some((i) => i.severity === "error") && <Tag tone="bad" icon="warn">no se puede usar</Tag>}
          <span className="grow" />{!isDefault && <Button small kind="quiet" busy={act.busy} onClick={(e) => { e.preventDefault(); void act.run(() => call("pipeline.set_default", { kind: p.kind, id: p.id })); }}>Usar por defecto en proyectos nuevos</Button>}</span>
        {pipeline && <Table compact bars={pipeline.bars} states={Object.fromEntries(pipeline.bars.flatMap((b) => b.slots).map((s) => [s.id, "ok" as const]))} plain label={`Etapas de ${p.name}`} />}
      </a>
      <ErrorNote error={act.error} />
    </div>
  );
}

function Edit({ id }: { id: string }) {
  const query = useQuery("pipeline.get", { id });
  const list = useQuery("agent.list", {}, (e) => e.kind === "document");
  const [crew, setCrew] = useState<Record<string, AgentDoc> | null>(null);
  const [failed, setFailed] = useState<ApiError | null>(null);
  const [attempt, setAttempt] = useState(0);
  const ids = list.data?.agents.map((a) => a.id).join(" ");
  useEffect(() => {
    if (!list.data) return;
    if (!ids) { setCrew({}); setFailed(null); return; }
    let live = true;
    setCrew(null);
    setFailed(null);
    void Promise.all(ids.split(" ").map((a) => call("agent.get", { id: a }))).then(
      (all) => { if (live) setCrew(Object.fromEntries(all.map((a) => [a.doc.id, a.doc]))); },
      (reason) => { if (live) setFailed(toApiError(reason)); },
    );
    return () => { live = false; };
  }, [ids, list.data, attempt]);
  return <div className="pipe-page"><Loaded query={query} lines={8}>{(got) => {
    if (crew) return <Editor got={got} crew={crew} />;
    if (failed) return <ErrorNote error={failed} retry={() => setAttempt((n) => n + 1)} />;
    if (list.error) return <ErrorNote error={list.error} retry={list.reload} />;
    return <Skeleton lines={8} />;
  }}</Loaded></div>;
}

function Editor({ got, crew }: { got: PipelineGetResult; crew: Record<string, AgentDoc> }) {
  const [base, setBase] = useState(got);
  const [past, setPast] = useState<PipelineDoc[]>([]);
  const [doc, setDocNow] = useState(got.doc);
  const [selected, setSelected] = useState<string | null>(null);
  const [issues, setIssues] = useState<Issue[]>(got.issues);
  const [naming, setNaming] = useState(false);
  const act = useAction();
  const toast = useToast();
  const agents = useMemo(() => ({ ...got.agents, ...crew }), [got.agents, crew]);
  const setDoc = (next: PipelineDoc) => { setPast((p) => [...p.slice(-49), doc]); setDocNow(next); };
  const undo = () => { const last = past.at(-1); if (last) { setPast(past.slice(0, -1)); setDocNow(last); } };
  const changed = JSON.stringify(doc) !== JSON.stringify(base.doc);
  const errors = issues.filter((i) => i.severity === "error");

  useEffect(() => {
    let live = true;
    const t = setTimeout(() => void call("pipeline.validate", { doc }).then((r) => live && setIssues(r.issues), () => {}), 250);
    return () => { live = false; clearTimeout(t); };
  }, [doc]);
  useEffect(() => {
    const keys = (e: KeyboardEvent) => {
      if ((e.target as HTMLElement).closest("input, textarea, select, dialog")) return;
      if (e.key === "z" && e.ctrlKey) { e.preventDefault(); undo(); }
      if (e.key === "Delete" && node && removable(node)) { setDoc(remove(doc, node.id, agents)); setSelected(null); }
      if (e.key === "Escape") setSelected(null);
    };
    addEventListener("keydown", keys);
    return () => removeEventListener("keydown", keys);
  });

  const node = doc.nodes.find((n) => n.id === selected);
  const removable = (n: Node) => n.type !== "integrate" && n.type !== "report" && n.type !== "merge";
  const save = (as?: { id: string; name: string }) => void act.run(async () => {
    const next = as ? { ...doc, ...as } : doc;
    const { hash } = await call("pipeline.save", { doc: next, base_hash: as ? null : base.hash });
    toast(`«${next.name}» quedó guardada. Los tickets que ya arrancaron siguen con la versión anterior.`);
    if (as) { setNaming(false); go({ at: "pipelines", pipeline: as.id }); } else { setBase({ ...base, doc: next, hash }); setPast([]); }
  });
  const pick = (r: { doc: PipelineDoc; id: string }) => { setDoc(r.doc); setSelected(r.id); };

  return (
    <>
      <header className="row">
        <Button kind="quiet" small icon="left" onClick={() => go({ at: "pipelines" })}>Pipelines</Button>
        <h1 className="truncate">{doc.name}</h1>{base.builtin && <Tag>incluida</Tag>}
        <span className="grow" />
        <Button small onClick={undo} disabled={!past.length} title="Ctrl+Z">Deshacer</Button>
        <Button small onClick={() => setDoc({ ...doc, layout: {} })} disabled={!Object.keys(doc.layout).length}>Acomodar</Button>
        <Button small icon="export" onClick={() => void act.run(() => transport.saveExport("pipeline", base.doc.id))}>Exportar</Button>
        {!base.builtin && <Confirm small label="Borrar" ask="¿Borrar esta pipeline?" busy={act.busy} onYes={() => void act.run(async () => { await call("pipeline.delete", { id: base.doc.id }); go({ at: "pipelines" }); })} />}
        <Button small onClick={() => setNaming(true)}>{base.builtin ? "Guardar una copia" : "Guardar como"}</Button>
        {!base.builtin && <Button small kind="primary" busy={act.busy} disabled={!changed || errors.length > 0} onClick={() => save()}>Guardar</Button>}
      </header>
      <ErrorNote error={act.error} />
      <div className="pipe-body">
        <div className="board">
          <Board doc={doc} agents={agents} issues={issues} selected={selected} locked={false} onSelect={setSelected}
            onMove={(id, at) => setDocNow((d) => ({ ...d, layout: { ...d.layout, [id]: at } }))} onConnect={(from, on, to) => setDoc(connect(doc, from, on, to))} />
        </div>
        <aside className="pipe-side sheet" aria-label="Detalle">
          {node ? <Inspector key={node.id} doc={doc} node={node} agents={agents} setDoc={setDoc} pick={pick} onRemove={removable(node) ? () => { setDoc(remove(doc, node.id, agents)); setSelected(null); } : undefined} onSelect={setSelected} />
            : <General doc={doc} agents={agents} setDoc={setDoc} />}
          {issues.length > 0 && <section className="issues"><h3>{errors.length ? "Para poder guardarla" : "Para tener en cuenta"}</h3>
            {issues.map((i, n) => <button key={n} type="button" className={`issue-${i.severity}`} onClick={() => i.node_id && setSelected(i.node_id)}><Icon name="warn" /><span className="wrap-anywhere">{i.message}</span></button>)}</section>}
        </aside>
      </div>
      {naming && <SaveAs name={base.builtin ? `${doc.name} propia` : `${doc.name} 2`} busy={act.busy} blocked={errors.length > 0} error={<ErrorNote error={act.error} />} onClose={() => { setNaming(false); act.clear(); }} onSave={save} />}
    </>
  );
}

function SaveAs({ name: first, busy, blocked, error, onClose, onSave }: { name: string; busy: boolean; blocked: boolean; error: React.ReactNode; onClose: () => void; onSave: (as: { id: string; name: string }) => void }) {
  const [name, setName] = useState(first);
  return <Dialog title="Guardar como pipeline propia" onClose={onClose} footer={<><Button onClick={onClose}>Volver</Button><Button kind="primary" busy={busy} disabled={!name.trim() || blocked} onClick={() => onSave({ id: toId(name), name: name.trim() })}>Guardar</Button></>}>
    <TextField label="Nombre" autoFocus maxLength={60} value={name} onChange={(e) => setName(e.target.value)} hint={<>Se guarda como <code>{toId(name)}</code>. Elegila después en los ajustes de cada proyecto.</>} />
    {blocked && <p className="field-error">Primero corregí lo que está marcado en el dibujo.</p>}{error}
  </Dialog>;
}

function General({ doc, agents, setDoc }: { doc: PipelineDoc; agents: Record<string, AgentDoc>; setDoc: (d: PipelineDoc) => void }) {
  const writers = doc.nodes.filter((n) => n.type === "agent" && writes(agents[n.agent]));
  return <>
    <p className="muted">Tocá una pieza para cambiarla o para agregar otra al lado. También podés arrastrar desde sus puntos para conectarlas.</p>
    <TextField label="Nombre" maxLength={60} value={doc.name} onChange={(e) => setDoc({ ...doc, name: e.target.value })} />
    {doc.kind !== "research" && <>
      <Select label="Quién arregla" hint="Recibe los conflictos, tus rechazos y los cambios que pedís." value={doc.fixer ?? ""} onChange={(e) => setDoc({ ...doc, fixer: e.target.value || null })}>{!doc.fixer && <option value="">Elegí</option>}{writers.map((n) => <option key={n.id} value={n.id}>{nodeName(n, agents)}</option>)}</Select>
      <TextField label="Vueltas de construcción" type="number" min={1} max={10} hint="Después de esa cantidad de intentos, te pregunta." value={doc.limits.build_rounds} onChange={(e) => setDoc({ ...doc, limits: { ...doc.limits, build_rounds: Number(e.target.value) } })} />
      <TextField label="Intentos ante un conflicto" type="number" min={0} max={5} value={doc.limits.conflict_rounds} onChange={(e) => setDoc({ ...doc, limits: { ...doc.limits, conflict_rounds: Number(e.target.value) } })} />
    </>}
  </>;
}

const ABOUT: Record<string, string> = {
  checks: "Corre los checks del proyecto. Los comandos se configuran en los ajustes de cada proyecto, no acá.",
  approval: "Frena y te espera: probás el resultado y lo aprobás o lo devolvés. Vale también en modo automático.",
  integrate: "Commitea lo aprobado y lo suma a la rama de integración. Es siempre el final.",
  merge: "Une la rama de integración con la tuya en una copia aparte.", report: "Entrega el informe. Es siempre el final.",
  group: "Estos agentes juegan a la vez. Si uno rechaza, el trabajo vuelve con todas las observaciones juntas.",
};

function Inspector({ doc, node, agents, setDoc, pick, onRemove, onSelect }: {
  doc: PipelineDoc; node: Node; agents: Record<string, AgentDoc>; setDoc: (d: PipelineDoc) => void; pick: (r: { doc: PipelineDoc; id: string }) => void; onRemove: (() => void) | undefined; onSelect: (id: string) => void;
}) {
  const agent = node.type === "agent" ? agents[node.agent] : undefined;
  const usable = Object.values(agents).filter((a) => a.role !== "chat" && a.role !== "intake").sort((a, b) => a.name.localeCompare(b.name));
  const inGroup = node.type === "agent" && !!node.group;
  const tops = doc.nodes.filter((n) => n.id !== node.id && !(n.type === "agent" && n.group));
  const verdicts = usable.filter((a) => !writes(a) && a.role !== "lead");
  const parallel = node.type === "group" || (!!agent && !writes(agent) && agent.role !== "lead");
  const add = (value: string) => {
    const [how, what] = value.split(":") as [string, string];
    if (how === "beside") pick(insertBeside(doc, node.id, what));
    else pick(insertAfter(doc, node.id, (how === "agent" ? { type: "agent", agent: what } : { type: how }) as NewNode, agents));
  };
  const hasForward = outcomes(node, agents).some((on) => !isBack(on));
  return <>
    <header className="row"><h2 className="grow">{nodeName(node, agents)}</h2>{onRemove && <Button small kind="danger" icon="trash" onClick={onRemove}>Sacar</Button>}</header>
    {ABOUT[node.type] && <p className="muted">{ABOUT[node.type]}</p>}
    {node.type === "agent" && <>
      <Select label="Agente" value={node.agent} onChange={(e) => setDoc(setAgent(doc, node.id, e.target.value, agents))}>
        {!agent && <option value={node.agent}>{node.agent} (ya no existe)</option>}
        {(inGroup ? verdicts : usable).map((a) => <option key={a.id} value={a.id}>{a.name}, {ROLE[a.role].toLowerCase()}</option>)}
      </Select>
      {agent && <p className="small muted">{agent.personality} <a href={format({ at: "crew", agent: agent.id })}>Ver al agente</a></p>}
      {!writes(agent) && agent?.role !== "lead" && <Check checked={node.optional} onChange={(optional) => setDoc(update(doc, node.id, { optional }))}>Que el líder decida si hace falta en cada ticket</Check>}
    </>}
    {node.type === "group" && <TextField label="Nombre" maxLength={40} value={node.label} onChange={(e) => setDoc(update(doc, node.id, { label: e.target.value }))} />}
    {node.type === "question" && <TextArea label="¿Qué te pregunta?" hint="Tu respuesta la leen todos los agentes que siguen." value={node.text} onChange={(e) => setDoc(update(doc, node.id, { text: e.target.value }))} />}
    {node.type === "condition" && <Condition node={node} onChange={(test) => setDoc(update(doc, node.id, { test }))} />}
    {(hasForward || inGroup || parallel) && <Select label="Agregar una pieza" value="" onChange={(e) => e.target.value && add(e.target.value)}>
      <option value="">Elegí qué agregar</option>
      {hasForward && <optgroup label="Después de esta">
        {usable.filter((a) => a.role !== "lead").map((a) => <option key={a.id} value={`agent:${a.id}`}>{a.name}, {ROLE[a.role].toLowerCase()}</option>)}
        {!doc.nodes.some((n) => n.type === "checks") && <option value="checks:">Checks</option>}
        <option value="approval:">Tu OK</option><option value="question:">Una pregunta para vos</option><option value="condition:">Una condición</option>
      </optgroup>}
      {parallel && <optgroup label="Al mismo tiempo">{verdicts.map((a) => <option key={a.id} value={`beside:${a.id}`}>{a.name}, {ROLE[a.role].toLowerCase()}</option>)}</optgroup>}
    </Select>}
    {outcomes(node, agents).map((on) => <Select key={on} label={`Si ${WHEN[on]}, sigue`} value={target(doc, node.id, on) ?? ""} onChange={(e) => setDoc(connect(doc, node.id, on, e.target.value || null))}>
      {!target(doc, node.id, on) && <option value="">Sin conectar</option>}{tops.map((n) => <option key={n.id} value={n.id}>{nodeName(n, agents)}</option>)}
    </Select>)}
    {inGroup && <Button small kind="quiet" onClick={() => onSelect((node as { group: string }).group)}>Ver el grupo</Button>}
  </>;
}
const WHEN: Record<Outcome, string> = { ok: "termina", accept: "acepta", reject: "rechaza", pass: "pasan", fail: "fallan", yes: "se cumple", no: "no se cumple", answered: "contestás", approved: "aprobás", rejected: "rechazás", clean: "no hay conflicto", conflict: "hay conflicto" };

type Test = Extract<Node, { type: "condition" }>["test"];
const FIELDS: Record<Test["field"], { label: string; op: Test["op"]; first: Test["value"] }> = {
  template: { label: "el tipo de ticket es", op: "in", first: ["bug"] }, priority: { label: "la prioridad es", op: "in", first: ["high"] },
  planned: { label: "el líder pidió a", op: "in", first: ["design"] }, round: { label: "ya van más vueltas que", op: "gt", first: 1 },
  changed_files: { label: "se tocó algún archivo como", op: "any_glob", first: ["src/*"] }, diff_chars: { label: "el cambio tiene más letras que", op: "gt", first: 20000 },
};
const CHOICES: Partial<Record<Test["field"], [string, string][]>> = {
  template: (["feature", "bug", "refactor", "research"] as const).map((t) => [t, TEMPLATE[t]]), priority: [["high", "alta"], ["normal", "normal"], ["low", "baja"]],
  planned: (["product", "architect", "design", "qa", "security", "release"] as const).map((r) => [r, ROLE[r]]),
};
function Condition({ node, onChange }: { node: Extract<Node, { type: "condition" }>; onChange: (t: Test) => void }) {
  const { test } = node;
  const list = Array.isArray(test.value) ? test.value : [];
  const choices = CHOICES[test.field];
  return <>
    <Select label="Se cumple cuando" value={test.field} onChange={(e) => { const field = e.target.value as Test["field"]; onChange({ field, op: FIELDS[field].op, value: FIELDS[field].first }); }}>{(Object.keys(FIELDS) as Test["field"][]).map((f) => <option key={f} value={f}>{FIELDS[f].label}</option>)}</Select>
    {choices ? <div className="stack" style={{ gap: 4 }}>{choices.map(([v, text]) => <Check key={v} checked={list.includes(v)} onChange={(on) => onChange({ ...test, value: on ? [...list, v] : list.filter((x) => x !== v) })}>{text}</Check>)}</div>
      : typeof test.value === "number" ? <TextField label="Cantidad" type="number" min={0} value={test.value} onChange={(e) => onChange({ ...test, value: Number(e.target.value) })} />
      : <TextField label="Archivos" className="mono" hint="Separados por comas. * vale por cualquier cosa." value={list.join(", ")} onChange={(e) => onChange({ ...test, value: e.target.value.split(",").map((x) => x.trim()).filter(Boolean) })} />}
  </>;
}
