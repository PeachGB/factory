import { useState } from "react";
import { call, transport, useAction, useQuery } from "../api/client";
import type { AgentDoc, AgentGetResult } from "../api/types.gen";
import { useToast } from "../app/crew";
import { format, go } from "../app/route";
import { Figure } from "../crew/Figure";
import { FACES, GEAR, HAIR, HAIR_PAINT, HEADS, PAINT, SHIRTS, SKIN, lookFor, type Look } from "../crew/look";
import { ACCESS, ROLE } from "../text/es";
import { Icon } from "../ui/Icon";
import { Button, Check, Dialog, Select, Tag, TextArea, TextField } from "../ui/kit";
import { Confirm, ErrorNote, Loaded } from "../ui/kit-extra";
import { ImportDialog } from "./ImportDialog";

const slug = (name: string) => name.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^[^a-z]+|-+$/g, "").slice(0, 32) || "agente";

export function Crew({ id }: { id: string | undefined }) {
  const query = useQuery("agent.list", {}, (e) => e.kind === "document");
  const [importing, setImporting] = useState(false);
  if (id) return <Editor key={id} id={id} />;
  return (
    <div className="crew-page">
      <header className="row"><h1 className="grow">La cuadrilla</h1><Button icon="import" onClick={() => setImporting(true)}>Importar</Button></header>
      <p className="muted">Cada agente tiene su rol, sus modelos y sus instrucciones. Los usan las pipelines de todos los proyectos.</p>
      <Loaded query={query} lines={6}>{({ agents }) => <ul className="cards">{agents.map((a) => <Card key={a.id} id={a.id} bad={a.issues.some((i) => i.severity === "error")} />)}</ul>}</Loaded>
      <Skills />
      {importing && <ImportDialog onClose={() => setImporting(false)} />}
    </div>
  );
}

function Card({ id, bad }: { id: string; bad: boolean }) {
  const { data, error, reload } = useQuery("agent.get", { id }, (e) => e.kind === "document" && (!e.data.id || e.data.id === id));
  if (!data) return <li className="card" aria-busy={error ? undefined : true}>{error && <ErrorNote error={error} retry={reload} />}</li>;
  const { doc } = data;
  return (
    <li><a className="card" href={format({ at: "crew", agent: id })}>
      <span className="card-figure"><Figure look={doc.look} size={104} bust={false} rod /></span>
      <span className="card-text">
        <strong>{doc.name}</strong>
        <span className="small">{ROLE[doc.role]}{bad && <> <Tag tone="bad" icon="warn">hay que revisarlo</Tag></>}</span>
        <span className="small muted">{doc.personality}</span>
        <span className="mono small truncate">{doc.models[0]}</span>
      </span>
    </a></li>
  );
}

function Editor({ id }: { id: string }) {
  const query = useQuery("agent.get", { id });
  return <div className="form-page agent-page"><Loaded query={query} lines={8}>{(data) => <Form got={data} />}</Loaded></div>;
}

function Form({ got }: { got: AgentGetResult }) {
  const [base] = useState(got);
  const [doc, setDoc] = useState<AgentDoc>(got.doc);
  const [copying, setCopying] = useState(false);
  const act = useAction();
  const toast = useToast();
  const skills = useQuery("skill.list", {}, (e) => e.kind === "document").data?.skills ?? [];
  const set = (change: Partial<AgentDoc>) => setDoc((d) => ({ ...d, ...change }));
  const back = () => go({ at: "crew" });
  const clean = { ...doc, models: doc.models.map((m) => m.trim()).filter(Boolean), escalation: doc.escalation.map((m) => m.trim()).filter(Boolean), prompt: doc.prompt?.trim() ? doc.prompt : null };
  const most = base.doc.role === "build" || base.doc.role === "release" ? 3 : ["qa", "security", "review"].includes(base.doc.role) ? 2 : 1;
  return (
    <>
      <header><Button kind="quiet" small icon="left" onClick={back}>La cuadrilla</Button></header>
      <div className="agent-top">
        <Figure look={doc.look} size={150} bust={false} rod />
        <div className="grow stack">
          <TextField label="Nombre" maxLength={40} value={doc.name} onChange={(e) => set({ name: e.target.value })} />
          <TextField label="Personalidad" hint="Solo se muestra acá y en la mesa: no cambia cómo trabaja." maxLength={120} value={doc.personality} onChange={(e) => set({ personality: e.target.value })} />
          <p className="small muted">Rol: <strong>{ROLE[doc.role]}</strong>. Define qué entrega y hasta dónde puede llegar.</p>
        </div>
      </div>
      <LookEditor look={doc.look} seed={doc.name} onChange={(look) => set({ look })} />
      <h2>Modelos</h2>
      <Models label="En orden: si uno no está disponible, juega el siguiente" value={doc.models} max={5} onChange={(models) => set({ models })} />
      {most === 3 && <>
        <Models label="Refuerzo, para cuando le rechazan el trabajo" value={doc.escalation} max={3} onChange={(escalation) => set({ escalation })} />
        {doc.escalation.length > 0 && <TextField label="Entra después de cuántos rechazos seguidos" type="number" min={1} max={5} value={doc.escalate_after} onChange={(e) => set({ escalate_after: Number(e.target.value) })} />}
      </>}
      <Select label="Esfuerzo" value={doc.effort ?? ""} onChange={(e) => set({ effort: (e.target.value || null) as AgentDoc["effort"] })}>
        <option value="">El que trae el modelo</option><option value="low">Bajo</option><option value="medium">Medio</option><option value="high">Alto</option><option value="xhigh">Muy alto</option><option value="max">Máximo</option>
      </Select>
      <h2>Instrucciones</h2>
      <Check checked={doc.prompt === null || doc.prompt === undefined} onChange={(own) => set({ prompt: own ? null : "" })}>Usar las instrucciones incluidas para este rol</Check>
      {doc.prompt !== null && doc.prompt !== undefined && <TextArea label="Instrucciones propias" hint="En Markdown. Reemplazan a las del rol; las reglas de seguridad y el formato de entrega se agregan siempre." rows={12} maxLength={32000} className="textarea mono" value={doc.prompt} onChange={(e) => set({ prompt: e.target.value })} />}
      {skills.length > 0 && <fieldset className="lines"><legend className="field-label">Skills</legend>{skills.map((s) => (
        <Check key={s.id} checked={doc.skills.includes(s.id)} disabled={!doc.skills.includes(s.id) && doc.skills.length >= 4} onChange={(on) => set({ skills: on ? [...doc.skills, s.id] : doc.skills.filter((x) => x !== s.id) })}><strong>{s.name}</strong> <span className="muted">{s.description}</span></Check>
      ))}</fieldset>}
      <h2>Permisos y límites</h2>
      <Select label="Qué puede hacer" hint="Solo se puede bajar. El tope lo pone el rol, sea cual sea el modelo." value={doc.access} onChange={(e) => set({ access: e.target.value as AgentDoc["access"] })}>
        {(["read", "verify", "write"] as const).slice(0, most).map((a) => <option key={a} value={a}>{ACCESS[a]}</option>)}
      </Select>
      <div className="columns">
        <TextField label="Minutos por etapa" type="number" min={1} max={240} value={Math.round(doc.timeout_s / 60)} onChange={(e) => set({ timeout_s: Math.max(60, Number(e.target.value) * 60) })} />
        <TextField label="Pasos por etapa" type="number" min={1} max={500} value={doc.max_turns} onChange={(e) => set({ max_turns: Number(e.target.value) })} />
      </div>
      {got.issues.map((i) => <div key={i.path + i.code} className="notice"><Icon name="warn" /><span className="grow">{i.message}</span></div>)}
      <ErrorNote error={act.error} />
      <footer className="form-foot">
        <Button kind="primary" busy={act.busy} disabled={!doc.name.trim() || !clean.models.length} onClick={() => void act.run(async () => { await call("agent.save", { doc: clean, base_hash: base.hash }); toast(`${doc.name} quedó guardado`); back(); })}>Guardar</Button>
        <Button onClick={() => setCopying(true)}>Duplicar</Button>
        <Button kind="quiet" icon="export" onClick={() => void act.run(() => transport.saveExport("agent", base.doc.id))}>Exportar</Button>
        <span className="grow" />
        {!got.builtin && <Confirm label="Borrar" ask="Si viene incluido, vuelve al original." busy={act.busy} onYes={() => void act.run(async () => { await call("agent.delete", { id: base.doc.id }); back(); })} />}
      </footer>
      {copying && <CopyDialog doc={clean} onClose={() => setCopying(false)} />}
    </>
  );
}

function CopyDialog({ doc, onClose }: { doc: AgentDoc; onClose: () => void }) {
  const [name, setName] = useState(`${doc.name} 2`);
  const act = useAction();
  const id = slug(name);
  return <Dialog title={`Duplicar a ${doc.name}`} onClose={onClose} footer={<><Button onClick={onClose}>Volver</Button><Button kind="primary" busy={act.busy} disabled={!name.trim()} onClick={() => void act.run(async () => { await call("agent.save", { doc: { ...doc, id, name: name.trim(), look: lookFor(name) }, base_hash: null }); onClose(); go({ at: "crew", agent: id }); })}>Crear</Button></>}>
    <div className="row"><Figure look={lookFor(name)} size={84} /><div className="grow"><TextField label="Nombre" autoFocus value={name} onChange={(e) => setName(e.target.value)} hint={<>Se guarda como <code>{id}</code>. Después lo sumás a una pipeline.</>} /></div></div>
    <ErrorNote error={act.error} />
  </Dialog>;
}

const LOOKS = {
  head: ["Cabeza", { round: "redonda", square: "cuadrada", long: "alargada" }],
  hair: ["Pelo", { none: "sin pelo", short: "corto", parted: "con raya", curly: "enrulado", long: "largo", bun: "rodete", mohawk: "cresta" }],
  gear: ["Accesorio", { none: "ninguno", helmet: "casco", visor: "visor", loupe: "lupa", beret: "boina", headset: "auriculares", cap: "gorra", goggles: "antiparras", pencil: "lápiz", glasses: "anteojos" }],
  shirt: ["Camiseta", { plain: "lisa", stripes: "a bastones", band: "con franja", sash: "con banda", halves: "a mitades", hoops: "a rayas" }],
  face: ["Cara", { calm: "tranquila", smile: "sonriente", stern: "seria", moustache: "con bigote", beard: "con barba" }],
} as const;
const OPTIONS = { head: HEADS, hair: HAIR, gear: GEAR, shirt: SHIRTS, face: FACES } as const;

function LookEditor({ look, seed, onChange }: { look: Look; seed: string; onChange: (look: Look) => void }) {
  return (
    <details>
      <summary>Cambiar el aspecto</summary>
      <div className="stack" style={{ paddingTop: 12 }}>
        <div className="columns look-columns">
          {(Object.keys(LOOKS) as (keyof typeof LOOKS)[]).map((k) => (
            <Select key={k} label={LOOKS[k][0]} value={look[k]} onChange={(e) => onChange({ ...look, [k]: e.target.value } as Look)}>
              {OPTIONS[k].map((v) => <option key={v} value={v}>{(LOOKS[k][1] as Record<string, string>)[v]}</option>)}
            </Select>
          ))}
        </div>
        <Swatches label="Color principal" colors={PAINT} value={look.colorA} onChange={(colorA) => onChange({ ...look, colorA })} />
        <Swatches label="Color secundario" colors={PAINT} value={look.colorB} onChange={(colorB) => onChange({ ...look, colorB })} />
        <Swatches label="Piel" colors={SKIN} value={look.skin} onChange={(skin) => onChange({ ...look, skin })} />
        <Swatches label="Color de pelo" colors={HAIR_PAINT} value={look.hairColor} onChange={(hairColor) => onChange({ ...look, hairColor })} />
        <div><Button small onClick={() => onChange(lookFor(seed + String(look.colorA) + look.hair + look.face + look.gear))}>Sortear otro</Button></div>
      </div>
    </details>
  );
}
function Swatches({ label, colors, value, onChange }: { label: string; colors: readonly string[]; value: number; onChange: (i: number) => void }) {
  return <div className="row" role="group" aria-label={label}><span className="field-label" style={{ width: 130 }}>{label}</span>{colors.map((c, i) => <button key={c} type="button" className="swatch" style={{ background: c }} aria-pressed={i === value} aria-label={`${label} ${i + 1}`} onClick={() => onChange(i)} />)}</div>;
}

/** provider/model rows. The provider is a choice; the model is free text, because every provider has its own list. */
function Models({ label, value, max, onChange }: { label: string; value: string[]; max: number; onChange: (v: string[]) => void }) {
  const providers = useQuery("provider.list", {}, (e) => e.kind === "settings").data?.providers ?? [];
  const put = (i: number, text: string) => onChange(value.map((old, j) => (j === i ? text : old)));
  return (
    <fieldset className="lines"><legend className="field-label">{label}</legend>
      {value.map((m, i) => {
        const cut = m.indexOf("/");
        const provider = cut < 0 ? m : m.slice(0, cut);
        const model = cut < 0 ? "" : m.slice(cut + 1);
        const known = providers.find((p) => p.id === provider);
        const off = known && (known.key === "missing" || known.claude?.signed_in === false);
        return <div className="row" key={i}>
          <span className="num muted" style={{ width: 16 }}>{i + 1}</span>
          <select className="select" style={{ width: 170 }} aria-label={`Proveedor ${i + 1}`} value={provider} onChange={(e) => put(i, `${e.target.value}/${model}`)}>
            {!known && <option value={provider}>{provider || "Elegí"}</option>}{providers.map((p) => <option key={p.id}>{p.id}</option>)}
          </select>
          <input className="input mono" aria-label={`Modelo ${i + 1}`} spellCheck={false} placeholder={provider === "claude-code" ? "opus, sonnet, haiku" : "nombre-del-modelo"} value={model} onChange={(e) => put(i, `${provider}/${e.target.value}`)} />
          {off && <Tag tone="bad" icon="key">{known.claude ? "sin sesión" : "sin key"}</Tag>}
          <Button kind="quiet" small icon="up" aria-label="Subir" disabled={i === 0} onClick={() => onChange(value.map((x, j) => (j === i - 1 ? value[i]! : j === i ? value[i - 1]! : x)))} />
          <Button kind="quiet" small icon="trash" aria-label={`Quitar ${m}`} onClick={() => onChange(value.filter((_, j) => j !== i))} />
        </div>;
      })}
      {value.length < max && <div><Button kind="quiet" small icon="plus" onClick={() => onChange([...value, `${providers[0]?.id ?? "claude-code"}/`])}>Agregar modelo</Button></div>}
    </fieldset>
  );
}

function Skills() {
  const query = useQuery("skill.list", {}, (e) => e.kind === "document");
  const [open, setOpen] = useState<string | null>(null);
  return (
    <section className="stack">
      <h2>Skills</h2>
      <p className="muted">Guías en un archivo <code>SKILL.md</code> que podés darle a un agente. Son texto: no le cambian los permisos ni corren nada.</p>
      <Loaded query={query}>{({ skills }) => skills.length ? <ul className="tickets">{skills.map((s) => <li key={s.id} className="ticket"><div className="grow"><span className="ticket-title">{s.name}</span><span className="small muted">{s.description}</span></div><Button small onClick={() => setOpen(s.id)}>Leer</Button></li>)}</ul> : <p className="muted">Todavía no importaste ninguna.</p>}</Loaded>
      {open && <SkillDialog id={open} onClose={() => setOpen(null)} />}
    </section>
  );
}
function SkillDialog({ id, onClose }: { id: string; onClose: () => void }) {
  const query = useQuery("skill.get", { id });
  const act = useAction();
  return <Dialog wide title={id} onClose={onClose} footer={<><Confirm label="Borrar" ask="¿Borrar la skill?" busy={act.busy} onYes={() => void act.run(async () => { await call("skill.delete", { id }); onClose(); })} /><Button onClick={onClose}>Cerrar</Button></>}><Loaded query={query}>{(s) => <pre className="well output" style={{ maxHeight: "60vh" }}>{s.text}</pre>}</Loaded><ErrorNote error={act.error} /></Dialog>;
}
