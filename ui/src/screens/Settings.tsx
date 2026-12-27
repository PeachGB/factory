import { useState } from "react";
import { call, useAction, useBridge, useQuery } from "../api/client";
import { useServiceStart } from "../api/serviceStart";
import type { ProviderInfo, SettingsResult } from "../api/types.gen";
import { useToast } from "../app/crew";
import { ago, plural } from "../text/es";
import { Icon } from "../ui/Icon";
import { Button, Check, Dialog, Select, Tag, TextField } from "../ui/kit";
import { Confirm, ErrorNote, Loaded } from "../ui/kit-extra";

export function Settings() {
  return <div className="form-page"><h1>Ajustes</h1><Providers /><Limits /><Service /></div>;
}

function Providers() {
  const query = useQuery("provider.list", {}, (e) => e.kind === "settings");
  const [editing, setEditing] = useState<ProviderInfo | "new" | null>(null);
  return (
    <section className="stack">
      <h2>Modelos y keys</h2>
      <p className="muted">Las keys se guardan en el llavero del sistema, o en un archivo que solo vos podés leer. Una vez guardadas, no se vuelven a mostrar.</p>
      <Loaded query={query}>{({ providers }) => <ul className="tickets">{providers.map((p) => <Provider key={p.id} p={p} reload={query.reload} onEdit={() => setEditing(p)} />)}</ul>}</Loaded>
      <div><Button small icon="plus" onClick={() => setEditing("new")}>Agregar un proveedor</Button></div>
      {editing && <ProviderDialog old={editing === "new" ? null : editing} onClose={() => { setEditing(null); query.reload(); }} />}
    </section>
  );
}

function Provider({ p, reload, onEdit }: { p: ProviderInfo; reload: () => void; onEdit: () => void }) {
  const [typing, setTyping] = useState(false);
  const [value, setValue] = useState("");
  const act = useAction();
  const toast = useToast();
  const claude = p.claude;
  const save = () => void act.run(async () => {
    const { store } = await call("key.set", { name: p.api_key_env!, value: value.trim() });
    setValue("");
    setTyping(false);
    toast(store === "keyring" ? "Key guardada en el llavero" : "Key guardada en un archivo privado, porque no hay llavero disponible");
    reload();
  });
  return (
    <li className="ticket" style={{ flexWrap: "wrap" }}>
      <div className="grow"><span className="ticket-title">{p.id}</span><span className="small muted wrap-anywhere">{claude ? "Usa el Claude Code instalado, con tu sesión" : p.base_url ?? (p.kind === "anthropic" ? "API de Anthropic" : "API de OpenAI")}{p.pinned && ", definido en config.toml"}</span></div>
      {claude ? <Tag tone={claude.signed_in ? "ok" : "bad"} icon={claude.signed_in ? "check" : "warn"}>{claude.signed_in ? "con sesión" : claude.binary_exists ? "sin sesión" : "no está instalado"}</Tag>
        : p.key !== "not_needed" && <Tag tone={p.key === "present" ? "ok" : "bad"} icon="key">{p.key === "present" ? "con key" : "sin key"}</Tag>}
      {!claude && p.api_key_env && !typing && <Button small onClick={() => setTyping(true)}>{p.key === "present" ? "Cambiar la key" : "Cargar la key"}</Button>}
      {!claude && !p.pinned && <Button small kind="quiet" icon="edit" aria-label={`Editar ${p.id}`} onClick={onEdit} />}
      {claude && !claude.signed_in && <p className="small" style={{ width: "100%" }}>Abrí una terminal y corré <code className="selectable">claude</code> para entrar con tu cuenta.</p>}
      {typing && (
        <form className="row" style={{ width: "100%", alignItems: "flex-end" }} onSubmit={(e) => { e.preventDefault(); save(); }}>
          <div className="grow"><TextField label={`Key de ${p.id}`} type="password" autoFocus autoComplete="new-password" value={value} onChange={(e) => setValue(e.target.value)} /></div>
          <Button kind="primary" type="submit" busy={act.busy} disabled={value.trim().length < 8}>Guardar</Button>
          <Button kind="quiet" onClick={() => { setTyping(false); setValue(""); act.clear(); }}>Volver</Button>
          {p.key === "present" && <Confirm label="Borrar" ask="¿Borrar la key?" busy={act.busy} onYes={() => void act.run(async () => { await call("key.clear", { name: p.api_key_env! }); setTyping(false); reload(); })} />}
        </form>
      )}
      <ErrorNote error={act.error} />
    </li>
  );
}

function ProviderDialog({ old, onClose }: { old: ProviderInfo | null; onClose: () => void }) {
  const [id, setId] = useState(old?.id ?? "");
  const [kind, setKind] = useState<"openai" | "anthropic">(old?.kind ?? "openai");
  const [url, setUrl] = useState(old?.base_url ?? "");
  const act = useAction();
  const env = old?.api_key_env ?? `${id.toUpperCase().replace(/[^A-Z0-9]+/g, "_")}_API_KEY`;
  const save = () => void act.run(async () => { await call("provider.save", { id: id.trim(), kind, base_url: url.trim() || null, api_key_env: env }); onClose(); });
  return (
    <Dialog title={old ? `Editar ${old.id}` : "Agregar un proveedor"} onClose={onClose} footer={<>
      {old && <Confirm label="Sacar" ask="¿Sacar el proveedor?" busy={act.busy} onYes={() => void act.run(async () => { await call("provider.remove", { id: old.id }); onClose(); })} />}
      <span className="grow" /><Button onClick={onClose}>Volver</Button><Button kind="primary" busy={act.busy} disabled={!id.trim()} onClick={save}>Guardar</Button></>}>
      {!old && <TextField label="Nombre corto" hint="Con minúsculas y guiones. Va delante del modelo: mi-proveedor/modelo." className="mono" value={id} onChange={(e) => setId(e.target.value)} />}
      <Select label="Tipo de API" value={kind} onChange={(e) => setKind(e.target.value as typeof kind)}><option value="openai">Compatible con OpenAI</option><option value="anthropic">Compatible con Anthropic</option></Select>
      <TextField label="Dirección" hint="Con https. Los prompts y el código de tus proyectos van a parar ahí." className="mono" placeholder="https://api.ejemplo.com/v1" value={url} onChange={(e) => setUrl(e.target.value)} />
      {old && url !== (old.base_url ?? "") && <p className="well">Al cambiar la dirección se borra la key guardada, para no mandarla a otro lado sin que lo sepas.</p>}
      <ErrorNote error={act.error} />
    </Dialog>
  );
}

const NUMBERS: [path: string, label: string, hint: string, min: number, max: number][] = [
  ["service.max_parallel", "Proyectos a la vez", "Cada proyecto juega un ticket por vez.", 1, 8],
  ["limits.build_rounds", "Vueltas de construcción", "Cuántas veces se rehace un trabajo rechazado antes de preguntarte.", 1, 10],
  ["limits.conflict_rounds", "Intentos ante un conflicto", "", 0, 5],
  ["service.event_days", "Días que se guarda la actividad", "El detalle de cada herramienta. Los resultados y el consumo quedan siempre.", 1, 3650],
];
const at = (values: Record<string, unknown>, path: string) => path.split(".").reduce<unknown>((v, k) => (v as Record<string, unknown> | undefined)?.[k], values);

function Limits() {
  const query = useQuery("settings.get", {}, (e) => e.kind === "settings");
  return <section className="stack"><h2>Límites</h2><Loaded query={query}>{(s) => <LimitsForm key={s.hash} s={s} />}</Loaded></section>;
}
function LimitsForm({ s }: { s: SettingsResult }) {
  const [changes, setChanges] = useState<Record<string, unknown>>({});
  const act = useAction();
  const toast = useToast();
  const pinned = (path: string) => s.pinned.includes(path);
  const value = (path: string) => (path in changes ? changes[path] : at(s.values, path));
  return (
    <form className="stack" onSubmit={(e) => { e.preventDefault(); void act.run(async () => { await call("settings.set", { changes, base_hash: s.hash }); toast("Ajustes guardados"); }); }}>
      <div className="columns">{NUMBERS.filter(([p]) => at(s.values, p) !== undefined).map(([path, label, hint, min, max]) => (
        <TextField key={path} label={label} type="number" min={min} max={max} required disabled={pinned(path)} hint={pinned(path) ? "Fijado en config.toml." : hint || undefined} value={String(value(path) ?? "")} onChange={(e) => setChanges((c) => ({ ...c, [path]: e.target.value === "" ? "" : Number(e.target.value) }))} />
      ))}</div>
      <Check checked={value("service.notify") === true} disabled={pinned("service.notify")} onChange={(on) => setChanges((c) => ({ ...c, "service.notify": on }))}>Avisarme en el escritorio cuando algo termina o me necesita, aunque la ventana esté cerrada</Check>
      <ErrorNote error={act.error} />
      <div><Button kind="primary" type="submit" busy={act.busy} disabled={!Object.keys(changes).length}>Guardar los límites</Button></div>
    </form>
  );
}

function Service() {
  const bridge = useBridge();
  const start = useServiceStart();
  const status = useQuery("system.status", {}, (e) => ["claimed", "released", "done", "failed", "needs_you", "job"].includes(e.kind));
  const doctor = useQuery("system.doctor", {});
  const ok = (good: unknown, text: string, bad: string) => <li className="row"><Icon name={good ? "check" : "warn"} />{good ? text : bad}</li>;
  return (
    <section className="stack">
      <h2>Servicio</h2>
      <Loaded query={status}>{(s) => <p>{bridge.connected ? "Está corriendo" : "Sin conexión"}, versión {bridge.hello?.version ?? "?"}. {s.workers.length ? `Juega ${plural(s.workers.length, "ticket", "tickets")}, el primero desde ${ago(s.workers[0]!.started_at)}.` : "No hay tickets en juego."}</p>}</Loaded>
      <Loaded query={doctor}>{(d) => <ul className="stack" style={{ gap: 4 }}>
        {ok((d.git as { ok?: boolean }).ok !== false, "Git sirve", "Git falta o es muy viejo")}
        {ok((d.sandbox as { ok?: boolean; available?: boolean }).ok ?? (d.sandbox as { available?: boolean }).available, "Los comandos corren aislados", "La caja de arena no anda, así que no se puede trabajar")}
        {ok(d.keyring.available, "Hay llavero del sistema", "No hay llavero del sistema: las keys van a un archivo privado")}
        {ok(d.service.unit, "El servicio arranca con tu sesión", "El servicio no arranca con tu sesión: no está instalado o no está habilitado. Si está instalado, corré systemctl --user enable factory-graph.service; si está enmascarado, corré systemctl --user unmask factory-graph.service.")}
      </ul>}</Loaded>
      {!bridge.connected && <div><Button busy={start.starting} disabled={start.starting} onClick={() => void start.start()}>{start.starting ? "Arrancando el servicio…" : "Arrancar el servicio"}</Button></div>}
      <ErrorNote error={start.error} />
    </section>
  );
}
