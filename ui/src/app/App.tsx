import { Component, useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { useBridge, useQuery } from "../api/client";
import { useServiceStart } from "../api/serviceStart";
import type { Project, TicketRow } from "../api/types.gen";
import { AddProject } from "../screens/AddProject";
import { Crew } from "../screens/Crew";
import { Merge } from "../screens/Merge";
import { NewTicket } from "../screens/NewTicket";
import { Pipelines } from "../screens/Pipelines";
import { ProjectHome } from "../screens/ProjectHome";
import { ProjectSettings } from "../screens/ProjectSettings";
import { Settings } from "../screens/Settings";
import { Ticket } from "../screens/Ticket";
import { ago, plural, ticketState } from "../text/es";
import { Icon } from "../ui/Icon";
import { Button, Empty } from "../ui/kit";
import { ErrorNote, Skeleton } from "../ui/kit-extra";
import { Figure } from "../crew/Figure";
import { CAPTAIN } from "../crew/look";
import { Toasts, type Toast } from "./crew";
import { format, go, recoverToStart, useRoute, type Route } from "./route";
import { toggleTheme } from "./theme";

export function App() {
  const bridge = useBridge();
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
        <Empty title="Algo falló al mostrar esta pantalla" action={<Button kind="primary" onClick={() => recoverToStart(() => location.reload())}>Recargar la ventana</Button>}>
          <p>Podés recargar la ventana. Tus proyectos y tickets no se tocan.</p>
        </Empty>
      </main>
    );
  }
}

function NoService() {
  const start = useServiceStart();
  const [waited, setWaited] = useState(false);
  useEffect(() => { const t = setTimeout(() => setWaited(true), 1500); return () => clearTimeout(t); }, []);
  if (!waited) return <main className="gate" aria-busy="true"><p className="muted" role="status">Conectando con la factory…</p></main>;
  return (
    <main className="gate">
      <Figure look={CAPTAIN} size={120} bust={false} rod pose="off" />
      <Empty title="El servicio de la factory está detenido" action={<Button kind="primary" icon="play" busy={start.starting} disabled={start.starting} onClick={() => void start.start()}>{start.starting ? "Arrancando el servicio…" : "Arrancar el servicio"}</Button>}>
        <p>Es el programa que trabaja los tickets, aunque cierres esta ventana. Tus proyectos y tickets están a salvo.</p>
      </Empty>
      <ErrorNote error={start.error} />
      <p className="muted small">También podés arrancarlo a mano con <code className="selectable">systemctl --user start factory-graph</code></p>
    </main>
  );
}

function Shell({ connected }: { connected: boolean }) {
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
      {!connected && <div className="notice notice-bad offline" role="alert"><Icon name="warn" />Se cortó la conexión con el servicio. Reintentando… Lo que ves puede estar viejo.</div>}
      <main className="page" key={format(route)}>
        <Screen route={route} projects={list} loading={loading} onAdd={() => setAdding(true)} error={<ErrorNote error={projects.error} retry={projects.reload} />} />
      </main>
      {adding && <AddProject onClose={() => setAdding(false)} />}
    </div>
  );
}

function Screen({ route, projects, loading, onAdd, error }: { route: Route; projects: Project[] | undefined; loading: boolean; onAdd: () => void; error: ReactNode }) {
  switch (route.at) {
    case "pipelines": return <Pipelines id={route.pipeline} />;
    case "crew": return <Crew id={route.agent} />;
    case "settings": return <Settings />;
    case "welcome":
      if (loading) return <Skeleton lines={8} />;
      if (!projects) return error;
      return projects.length ? null : (
        <div className="gate">
          <Figure look={CAPTAIN} size={130} bust={false} rod />
          <Empty title="Agregá tu primer proyecto" action={<Button kind="primary" icon="plus" onClick={onAdd}>Agregar proyecto</Button>}>
            <p>Elegí un repositorio git. La factory trabaja en una copia aparte: tu carpeta no se toca hasta que vos aceptes un merge.</p>
          </Empty>
        </div>
      );
  }
  if (loading) return <Skeleton lines={8} />;
  const project = projects?.find((p) => p.doc.id === route.project);
  if (!projects) return error;
  if (!project) return <Empty title="Este proyecto ya no está" action={<Button onClick={() => go({ at: "welcome" })}>Ver los demás</Button>} />;
  switch (route.at) {
    case "project": return <ProjectHome project={project} />;
    case "new": return <NewTicket project={project} />;
    case "ticket": return <Ticket project={project} id={route.ticket} />;
    case "merge": return <Merge project={project} />;
    case "project-settings": return <ProjectSettings project={project} />;
  }
}

function TopBar({ route, projects, loading, waiting, onAdd }: { route: Route; projects: Project[]; loading: boolean; waiting: TicketRow[]; onAdd: () => void }) {
  const current = "project" in route ? route.project : null;
  return (
    <header className="topbar">
      <nav className="tabs" aria-label="Proyectos">
        {loading ? <div className="skeleton" role="status" aria-label="Cargando proyectos"><span /></div> : <>
          {projects.map((p) => (
            <a key={p.doc.id} className="tab" href={format({ at: "project", project: p.doc.id })} aria-current={p.doc.id === current ? "page" : undefined}>
              <span className="truncate">{p.doc.name}</span>
              {p.counts.needs_you > 0 ? <span className="dot dot-call" title="Te necesita" /> : p.counts.running > 0 ? <span className="dot dot-run" title="Trabajando" /> : null}
            </a>
          ))}
          <Button kind="quiet" small icon="plus" onClick={onAdd}>{projects.length ? "Proyecto" : "Agregar proyecto"}</Button>
        </>}
      </nav>
      <Inbox tickets={waiting} projects={projects} />
      <nav className="tools" aria-label="Factory">
        <a className="tool" href="#/pipelines" aria-current={route.at === "pipelines" ? "page" : undefined}><Icon name="pipe" />Pipelines</a>
        <a className="tool" href="#/cuadrilla" aria-current={route.at === "crew" ? "page" : undefined}><Icon name="crew" />Cuadrilla</a>
        <a className="tool" href="#/ajustes" aria-current={route.at === "settings" ? "page" : undefined}><Icon name="gear" />Ajustes</a>
        <Button kind="quiet" small icon="moon" aria-label="Cambiar entre tema claro y oscuro" title="Tema claro u oscuro" onClick={toggleTheme} />
      </nav>
    </header>
  );
}

/** Everything that waits for the user, from all projects. It is the only loud thing on the screen. */
function Inbox({ tickets, projects }: { tickets: TicketRow[]; projects: Project[] }) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const away = (e: Event) => { if (!box.current?.contains(e.target as Node) || (e as KeyboardEvent).key === "Escape") setOpen(false); };
    addEventListener("mousedown", away);
    addEventListener("keydown", away);
    return () => { removeEventListener("mousedown", away); removeEventListener("keydown", away); };
  }, [open]);
  const known = tickets.filter((t) => t.project_id && projects.some((p) => p.doc.id === t.project_id));
  if (!known.length) return null;
  const name = (id: string | null | undefined) => projects.find((p) => p.doc.id === id)?.doc.name ?? "";
  return (
    <div className="inbox" ref={box}>
      <Button kind="call" small icon="bell" aria-expanded={open} onClick={() => setOpen(!open)}>Te necesita <span className="num">{known.length}</span></Button>
      {open && (
        <div className="inbox-list" role="dialog" aria-label={plural(known.length, "ticket te espera", "tickets te esperan")}>
          {known.map((t) => t.project_id && (
            <a key={t.id} href={format({ at: "ticket", project: t.project_id, ticket: t.id })} onClick={() => setOpen(false)}>
              <strong className="wrap-anywhere">{t.title}</strong>
              <span className="small muted">{name(t.project_id)}, {ticketState(t, true).text} desde {ago(t.updated_at)}</span>
            </a>
          ))}
        </div>
      )}
    </div>
  );
}
