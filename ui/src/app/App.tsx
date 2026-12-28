import { Component, useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { call, useBridge, useQuery } from "../api/client";
import { useServiceStart } from "../api/serviceStart";
import type { Project, TicketRow } from "../api/types.gen";
import { AddProject } from "../screens/AddProject";
import { Agents, NewAgent } from "../screens/Agents";
import { Merge } from "../screens/Merge";
import { NewTicket } from "../screens/NewTicket";
import { Pipelines } from "../screens/Pipelines";
import { ProjectHome } from "../screens/ProjectHome";
import { ProjectSettings } from "../screens/ProjectSettings";
import { Settings } from "../screens/Settings";
import { Ticket } from "../screens/Ticket";
import { useLang, useText, visible } from "../text";
import { Icon } from "../ui/Icon";
import { Button, Empty } from "../ui/kit";
import { ErrorNote, Skeleton } from "../ui/kit-extra";
import { Toasts, type Toast } from "./shared";
import { format, go, recoverToStart, useRoute, type Route } from "./route";
import { toggleTheme } from "./theme";

export function App() {
  const bridge = useBridge();
  const lang = useLang();
  useEffect(() => {
    if (bridge.connected) void call("language.set", { language: lang }).catch(() => {});
  }, [lang, bridge.connected]);
  const [toasts, setToasts] = useState<Toast[]>([]);
  const next = useRef(1);
  const toast = useCallback((text: string, bad?: boolean) => {
    const id = next.current++;
    setToasts((all) => [...all.slice(-3), { id, text, ...(bad ? { bad } : {}) }]);
    setTimeout(() => setToasts((all) => all.filter((t) => t.id !== id)), bad ? 9000 : 5000);
  }, []);
  // Once connected the screens stay, so a restart of the service does not throw away what someone was writing.
  const [seen, setSeen] = useState(false);
  useEffect(() => { if (bridge.ready) setSeen(true); }, [bridge.ready]);
  return (
    <Toasts value={toast}>
      {seen ? <ErrorBoundary><Shell connected={bridge.connected} /></ErrorBoundary> : <NoService />}
      <div className="toasts" role="status" aria-live="polite">
        {toasts.map((t) => <div key={t.id} className={`toast ${t.bad ? "toast-bad" : ""}`}><Icon name={t.bad ? "warn" : "check"} /><span className="wrap-anywhere">{t.text}</span></div>)}
      </div>
    </Toasts>
  );
}

class ErrorBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <main className="gate" role="alert">
        <ErrorBoundaryFallback />
      </main>
    );
  }
}

function ErrorBoundaryFallback() {
  const { t } = useText();
  return (
    <Empty title={t("errorBoundaryTitle")} action={<Button kind="primary" onClick={() => recoverToStart(() => location.reload())}>{t("reloadWindow")}</Button>}>
      <p>{t("errorBoundaryBody")}</p>
    </Empty>
  );
}

function NoService() {
  const { t } = useText();
  const start = useServiceStart();
  const [waited, setWaited] = useState(false);
  useEffect(() => { const timer = setTimeout(() => setWaited(true), 1500); return () => clearTimeout(timer); }, []);
  if (!waited) return <main className="gate" aria-busy="true"><p className="muted" role="status">{t("appConnecting")}</p></main>;
  return (
    <main className="gate">
      <span className="gate-icon gate-icon-off"><Icon name="agents" size={44} /></span>
      <Empty title={t("serviceStoppedTitle")} action={<Button kind="primary" icon="play" busy={start.starting} disabled={start.starting} onClick={() => void start.start()}>{start.starting ? t("startServiceBusy") : t("startService")}</Button>}>
        <p>{t("serviceStoppedBody")}</p>
      </Empty>
      <ErrorNote error={start.error} />
      <p className="muted small">{t("startManuallyBefore")} <code className="selectable">systemctl --user start factory-graph</code></p>
    </main>
  );
}

function Shell({ connected }: { connected: boolean }) {
  const { t } = useText();
  const route = useRoute();
  const projects = useQuery("project.list", {}, (e) => e.kind !== "chat" && e.kind !== "checks" && e.kind !== "try");
  const waiting = useQuery("ticket.list", { states: ["needs_you"], limit: 100 }, (e) => ["needs_you", "answered", "claimed", "released", "cancelled", "failed", "done"].includes(e.kind));
  const [adding, setAdding] = useState(false);
  const list = projects.data?.projects;
  const reload = projects.reload;
  useEffect(() => { if (connected) reload(); }, [connected, reload]);
  useEffect(() => {
    if (route.at === "welcome" && list?.length) go({ at: "project", project: list.find((p) => p.counts.needs_you || p.counts.running)?.doc.id ?? list[0]!.doc.id });
  }, [route, list]);
  useEffect(() => {
    const keys = (e: KeyboardEvent) => {
      if (!e.ctrlKey || e.altKey || e.metaKey) return;
      const at = Number(e.key) - 1;
      if (list?.[at]) { e.preventDefault(); go({ at: "project", project: list[at].doc.id }); }
      if (e.key === "n" && "project" in route) { e.preventDefault(); go({ at: "new", project: route.project }); }
    };
    addEventListener("keydown", keys);
    return () => removeEventListener("keydown", keys);
  }, [list, route]);

  const loading = projects.data === undefined && !projects.error;
  return (
    <div className="shell">
      <TopBar route={route} projects={list ?? []} loading={loading} waiting={waiting.data?.tickets ?? []} onAdd={() => setAdding(true)} />
      {!connected && <div className="notice notice-bad offline" role="alert"><Icon name="warn" />{t("offline")}</div>}
      <main className="page" key={format(route)}>
        <Screen route={route} projects={list} loading={loading} onAdd={() => setAdding(true)} error={<ErrorNote error={projects.error} retry={projects.reload} />} />
      </main>
      {adding && <AddProject onClose={() => setAdding(false)} />}
    </div>
  );
}

function Screen({ route, projects, loading, onAdd, error }: { route: Route; projects: Project[] | undefined; loading: boolean; onAdd: () => void; error: ReactNode }) {
  const { t } = useText();
  switch (route.at) {
    case "pipelines": return <Pipelines id={route.pipeline} />;
    case "agents": return <Agents id={route.agent} />;
    case "new-agent": return <NewAgent />;
    case "new-pipeline": return <Pipelines creating />;
    case "settings": return <Settings />;
    case "welcome":
      if (loading) return <Skeleton lines={8} />;
      if (!projects) return error;
      return projects.length ? null : (
        <div className="gate">
          <span className="gate-icon"><Icon name="agents" size={44} /></span>
          <Empty title={t("welcomeTitle")} action={<Button kind="primary" icon="plus" onClick={onAdd}>{t("addProject")}</Button>}>
            <p>{t("welcomeBody")}</p>
          </Empty>
        </div>
      );
  }
  if (loading) return <Skeleton lines={8} />;
  const project = projects?.find((p) => p.doc.id === route.project);
  if (!projects) return error;
  if (!project) return <Empty title={t("projectGoneTitle")} action={<Button onClick={() => go({ at: "welcome" })}>{t("seeOthers")}</Button>} />;
  switch (route.at) {
    case "project": return <ProjectHome project={project} onAdd={onAdd} />;
    case "new": return <NewTicket project={project} />;
    case "ticket": return <Ticket project={project} id={route.ticket} />;
    case "merge": return <Merge project={project} />;
    case "project-settings": return <ProjectSettings project={project} />;
  }
}

function TopBar({ route, projects, loading, waiting, onAdd }: { route: Route; projects: Project[]; loading: boolean; waiting: TicketRow[]; onAdd: () => void }) {
  const { t } = useText();
  const current = "project" in route ? route.project : null;
  return (
    <header className="topbar">
      <nav className="tabs" aria-label={t("projectsAria")}>
        {loading ? <div className="skeleton" role="status" aria-label={t("loadingProjects")}><span /></div> : <>
          {projects.map((p) => (
            <a key={p.doc.id} className="tab" href={format({ at: "project", project: p.doc.id })} aria-current={p.doc.id === current ? "page" : undefined}>
              <span className="truncate">{p.doc.name}</span>
              {p.counts.needs_you + p.counts.requests > 0 ? <span className="dot dot-call" title={t("tabNeedsYou")} /> : p.counts.running > 0 ? <span className="dot dot-run" title={t("tabWorking")} /> : null}
            </a>
          ))}
          <Button kind="quiet" small icon="plus" onClick={onAdd}>{projects.length ? t("projectTabAdd") : t("projectTabAddFirst")}</Button>
        </>}
      </nav>
      <Inbox tickets={waiting} projects={projects} />
      <nav className="tools" aria-label={t("appName")}>
        <a className="tool" href="#/pipelines" aria-current={route.at === "pipelines" || route.at === "new-pipeline" ? "page" : undefined}><Icon name="pipe" />{t("navPipelines")}</a>
        <a className="tool" href="#/agentes" aria-current={route.at === "agents" || route.at === "new-agent" ? "page" : undefined}><Icon name="agents" />{t("navAgents")}</a>
        <a className="tool" href="#/ajustes" aria-current={route.at === "settings" ? "page" : undefined}><Icon name="gear" />{t("navSettings")}</a>
        <Button kind="quiet" small icon="moon" aria-label={t("toggleThemeAria")} title={t("toggleThemeTitle")} onClick={toggleTheme} />
      </nav>
    </header>
  );
}

/** Everything that waits for the user, from all projects. It is the only loud thing on the screen. */
function Inbox({ tickets, projects }: { tickets: TicketRow[]; projects: Project[] }) {
  const { t, ticketState, plural, ago, ticketTitle } = useText();
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const away = (e: Event) => { if (!box.current?.contains(e.target as Node) || (e as KeyboardEvent).key === "Escape") setOpen(false); };
    addEventListener("mousedown", away);
    addEventListener("keydown", away);
    return () => { removeEventListener("mousedown", away); removeEventListener("keydown", away); };
  }, [open]);
  const known = tickets.filter((ticket) => ticket.project_id && projects.some((p) => p.doc.id === ticket.project_id));
  if (!known.length) return null;
  const name = (id: string | null | undefined) => projects.find((p) => p.doc.id === id)?.doc.name ?? "";
  return (
    <div className="inbox" ref={box}>
      <Button kind="call" small icon="bell" aria-expanded={open} onClick={() => setOpen(!open)}>{t("inboxTitle")} <span className="num">{known.length}</span></Button>
      {open && (
        <div className="inbox-list" role="dialog" aria-label={plural(known.length, "inboxWaitOne", "inboxWaitMany")}>
          {known.map((ticket) => ticket.project_id && (
            <a key={ticket.id} href={format({ at: "ticket", project: ticket.project_id, ticket: ticket.id })} onClick={() => setOpen(false)}>
              <strong className="wrap-anywhere">{visible(ticketTitle(ticket.title, ticket.kind))}</strong>
              <span className="small muted">{t("inboxMeta", { project: name(ticket.project_id), state: ticketState(ticket, true).text, ago: ago(ticket.updated_at) })}</span>
            </a>
          ))}
        </div>
      )}
    </div>
  );
}
