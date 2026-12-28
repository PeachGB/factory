import { useState } from "react";
import { call, useAction, useBridge, useQuery } from "../api/client";
import { useServiceStart } from "../api/serviceStart";
import type { ProviderInfo, SettingsResult } from "../api/types.gen";
import { useToast } from "../app/shared";
import { setLang, useLang, useText } from "../text";
import { Icon } from "../ui/Icon";
import { Button, Check, Dialog, Select, Tag, TextField } from "../ui/kit";
import { Confirm, ErrorNote, Loaded } from "../ui/kit-extra";

export function Settings() {
  const { t } = useText();
  const lang = useLang();
  return (
    <div className="form-page">
      <h1>{t("settingsTitle")}</h1>
      <section className="stack">
        <h2>{t("languageHeading")}</h2>
        <Select label={t("languageHeading")} value={lang} onChange={(e) => setLang(e.target.value as "es" | "en")}>
          <option value="es">{t("languageEs")}</option>
          <option value="en">{t("languageEn")}</option>
        </Select>
        <p className="field-hint">{t("languageHint")}</p>
      </section>
      <Providers />
      <Limits />
      <Service />
    </div>
  );
}

function Providers() {
  const { t } = useText();
  const query = useQuery("provider.list", {}, (e) => e.kind === "settings");
  const [editing, setEditing] = useState<ProviderInfo | "new" | null>(null);
  return (
    <section className="stack">
      <h2>{t("providersHeading")}</h2>
      <p className="muted">{t("providersIntro")}</p>
      <Loaded query={query}>{({ providers }) => <ul className="tickets">{providers.map((p) => <Provider key={p.id} p={p} reload={query.reload} onEdit={() => setEditing(p)} />)}</ul>}</Loaded>
      <div><Button small icon="plus" onClick={() => setEditing("new")}>{t("addProvider")}</Button></div>
      {editing && <ProviderDialog old={editing === "new" ? null : editing} onClose={() => { setEditing(null); query.reload(); }} />}
    </section>
  );
}

function Provider({ p, reload, onEdit }: { p: ProviderInfo; reload: () => void; onEdit: () => void }) {
  const { t } = useText();
  const [typing, setTyping] = useState(false);
  const [value, setValue] = useState("");
  const act = useAction();
  const toast = useToast();
  const claude = p.claude;
  const save = () => void act.run(async () => {
    const { store } = await call("key.set", { name: p.api_key_env!, value: value.trim() });
    setValue("");
    setTyping(false);
    toast(store === "keyring" ? t("keySavedKeyring") : t("keySavedFile"));
    reload();
  });
  const description = claude ? t("providerClaudeCode") : p.base_url ?? (p.kind === "anthropic" ? t("providerAnthropicApi") : t("providerOpenaiApi"));
  return (
    <li className="ticket" style={{ flexWrap: "wrap" }}>
      <div className="grow"><span className="ticket-title">{p.id}</span><span className="small muted wrap-anywhere">{description}{p.pinned && t("providerPinned")}</span></div>
      {claude ? <Tag tone={claude.signed_in ? "ok" : "bad"} icon={claude.signed_in ? "check" : "warn"}>{claude.signed_in ? t("signedIn") : claude.binary_exists ? t("signedOut") : t("notInstalled")}</Tag>
        : p.key !== "not_needed" && <Tag tone={p.key === "present" ? "ok" : "bad"} icon="key">{p.key === "present" ? t("withKey") : t("noKey")}</Tag>}
      {!claude && p.api_key_env && !typing && <Button small onClick={() => setTyping(true)}>{p.key === "present" ? t("changeKey") : t("setKey")}</Button>}
      {!claude && !p.pinned && <Button small kind="quiet" icon="edit" aria-label={t("editProviderAria", { id: p.id })} onClick={onEdit} />}
      {claude && !claude.signed_in && <p className="small" style={{ width: "100%" }}>{t("claudeLoginHintBefore")} <code className="selectable">claude</code> {t("claudeLoginHintAfter")}</p>}
      {typing && (
        <form className="row" style={{ width: "100%", alignItems: "flex-end" }} onSubmit={(e) => { e.preventDefault(); save(); }}>
          <div className="grow"><TextField label={t("keyLabel", { id: p.id })} type="password" autoFocus autoComplete="new-password" value={value} onChange={(e) => setValue(e.target.value)} /></div>
          <Button kind="primary" type="submit" busy={act.busy} disabled={value.trim().length < 8}>{t("saveKey")}</Button>
          <Button kind="quiet" onClick={() => { setTyping(false); setValue(""); act.clear(); }}>{t("back")}</Button>
          {p.key === "present" && <Confirm label={t("delete")} ask={t("deleteKeyAsk")} busy={act.busy} onYes={() => void act.run(async () => { await call("key.clear", { name: p.api_key_env! }); setTyping(false); reload(); })} />}
        </form>
      )}
      <ErrorNote error={act.error} />
    </li>
  );
}

function ProviderDialog({ old, onClose }: { old: ProviderInfo | null; onClose: () => void }) {
  const { t } = useText();
  const [id, setId] = useState(old?.id ?? "");
  const [kind, setKind] = useState<"openai" | "anthropic">(old?.kind ?? "openai");
  const [url, setUrl] = useState(old?.base_url ?? "");
  const act = useAction();
  const env = old?.api_key_env ?? `${id.toUpperCase().replace(/[^A-Z0-9]+/g, "_")}_API_KEY`;
  const save = () => void act.run(async () => { await call("provider.save", { id: id.trim(), kind, base_url: url.trim() || null, api_key_env: env }); onClose(); });
  return (
    <Dialog title={old ? t("editProviderTitle", { id: old.id }) : t("addProviderTitle")} onClose={onClose} footer={<>
      {old && <Confirm label={t("removeProvider")} ask={t("removeProviderAsk")} busy={act.busy} onYes={() => void act.run(async () => { await call("provider.remove", { id: old.id }); onClose(); })} />}
      <span className="grow" /><Button onClick={onClose}>{t("back")}</Button><Button kind="primary" busy={act.busy} disabled={!id.trim()} onClick={save}>{t("save")}</Button></>}>
      {!old && <TextField label={t("providerIdLabel")} hint={t("providerIdHint")} className="mono" value={id} onChange={(e) => setId(e.target.value)} />}
      <Select label={t("providerApiType")} value={kind} onChange={(e) => setKind(e.target.value as typeof kind)}><option value="openai">{t("providerApiOpenai")}</option><option value="anthropic">{t("providerApiAnthropic")}</option></Select>
      <TextField label={t("providerAddressLabel")} hint={t("providerAddressHint")} className="mono" placeholder={t("providerUrlPlaceholder")} value={url} onChange={(e) => setUrl(e.target.value)} />
      {old && url !== (old.base_url ?? "") && <p className="well">{t("providerAddressClearsKey")}</p>}
      <ErrorNote error={act.error} />
    </Dialog>
  );
}

const at = (values: Record<string, unknown>, path: string) => path.split(".").reduce<unknown>((v, k) => (v as Record<string, unknown> | undefined)?.[k], values);

function Limits() {
  const { t } = useText();
  const query = useQuery("settings.get", {}, (e) => e.kind === "settings");
  return <section className="stack"><h2>{t("limitsHeading")}</h2><Loaded query={query}>{(s) => <LimitsForm key={s.hash} s={s} />}</Loaded></section>;
}
function LimitsForm({ s }: { s: SettingsResult }) {
  const { t } = useText();
  const [changes, setChanges] = useState<Record<string, unknown>>({});
  const act = useAction();
  const toast = useToast();
  const pinned = (path: string) => s.pinned.includes(path);
  const value = (path: string) => (path in changes ? changes[path] : at(s.values, path));
  const numbers: [string, string, string, number, number][] = [
    ["service.max_parallel", t("limitMaxParallel"), t("limitMaxParallelHint"), 1, 8],
    ["limits.build_rounds", t("limitBuildRounds"), t("limitBuildRoundsHint"), 1, 10],
    ["limits.conflict_rounds", t("limitConflictRounds"), "", 0, 5],
    ["service.event_days", t("limitEventDays"), t("limitEventDaysHint"), 1, 3650],
  ];
  return (
    <form className="stack" onSubmit={(e) => { e.preventDefault(); void act.run(async () => { await call("settings.set", { changes, base_hash: s.hash }); toast(t("projectSettingsSaved")); }); }}>
      <div className="columns">{numbers.filter(([p]) => at(s.values, p) !== undefined).map(([path, label, hint, min, max]) => (
        <TextField key={path} label={label} type="number" min={min} max={max} required disabled={pinned(path)} hint={pinned(path) ? t("pinnedInConfig") : hint || undefined} value={String(value(path) ?? "")} onChange={(e) => setChanges((c) => ({ ...c, [path]: e.target.value === "" ? "" : Number(e.target.value) }))} />
      ))}</div>
      <Check checked={value("service.notify") === true} disabled={pinned("service.notify")} onChange={(on) => setChanges((c) => ({ ...c, "service.notify": on }))}>{t("notifyCheck")}</Check>
      <ErrorNote error={act.error} />
      <div><Button kind="primary" type="submit" busy={act.busy} disabled={!Object.keys(changes).length}>{t("saveLimits")}</Button></div>
    </form>
  );
}

function Service() {
  const { t, ago } = useText();
  const bridge = useBridge();
  const start = useServiceStart();
  const status = useQuery("system.status", {}, (e) => ["claimed", "released", "done", "failed", "needs_you", "job"].includes(e.kind));
  const doctor = useQuery("system.doctor", {});
  const ok = (good: unknown, text: string, bad: string) => <li className="row"><Icon name={good ? "check" : "warn"} />{good ? text : bad}</li>;
  return (
    <section className="stack">
      <h2>{t("serviceHeading")}</h2>
      <Loaded query={status}>{(s) => <p>{bridge.connected ? t("serviceRunning") : t("serviceDisconnected")}{t("serviceVersion", { version: bridge.hello?.version ?? "?" })} {s.workers.length ? t(s.workers.length === 1 ? "serviceWorkersOne" : "serviceWorkersMany", { n: s.workers.length, ago: ago(s.workers[0]!.started_at) }) : t("serviceNoTickets")}</p>}</Loaded>
      <Loaded query={doctor}>{(d) => <ul className="stack" style={{ gap: 4 }}>
        {ok((d.git as { ok?: boolean }).ok !== false, t("doctorGitOk"), t("doctorGitBad"))}
        {ok((d.sandbox as { ok?: boolean; available?: boolean }).ok ?? (d.sandbox as { available?: boolean }).available, t("doctorSandboxOk"), t("doctorSandboxBad"))}
        {ok(d.keyring.available, t("doctorKeyringOk"), t("doctorKeyringBad"))}
        {ok(d.service.unit, t("doctorServiceOk"), t("doctorServiceBad"))}
      </ul>}</Loaded>
      {!bridge.connected && <div><Button busy={start.starting} disabled={start.starting} onClick={() => void start.start()}>{start.starting ? t("startServiceBusy") : t("startService")}</Button></div>}
      <ErrorNote error={start.error} />
    </section>
  );
}
