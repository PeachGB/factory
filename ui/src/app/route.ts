import { useSyncExternalStore } from "react";

export type Route =
  | { at: "welcome" }
  | { at: "project"; project: string }
  | { at: "new"; project: string }
  | { at: "ticket"; project: string; ticket: string }
  | { at: "merge"; project: string }
  | { at: "project-settings"; project: string }
  | { at: "pipelines"; pipeline?: string }
  | { at: "agents"; agent?: string }
  | { at: "new-agent" }
  | { at: "new-pipeline" }
  | { at: "settings" };

export function parse(hash: string): Route {
  const [head, a, b, c] = hash.replace(/^#\/?/, "").split("/").map(decodeURIComponent);
  if (head === "p" && a) {
    if (b === "nuevo") return { at: "new", project: a };
    if (b === "merge") return { at: "merge", project: a };
    if (b === "ajustes") return { at: "project-settings", project: a };
    if (b === "t" && c) return { at: "ticket", project: a, ticket: c };
    return { at: "project", project: a };
  }
  if (head === "pipelines") return { at: "pipelines", pipeline: a };
  if (head === "agentes") return { at: "agents", agent: a };
  if (head === "nuevo-agente") return { at: "new-agent" };
  if (head === "nueva-pipeline") return { at: "new-pipeline" };
  if (head === "ajustes") return { at: "settings" };
  return { at: "welcome" };
}

export function format(route: Route): string {
  const join = (...parts: (string | undefined)[]) => "#/" + parts.filter((p) => p !== undefined).map((p) => encodeURIComponent(p!)).join("/");
  switch (route.at) {
    case "welcome": return "#/";
    case "project": return join("p", route.project);
    case "new": return join("p", route.project, "nuevo");
    case "ticket": return join("p", route.project, "t", route.ticket);
    case "merge": return join("p", route.project, "merge");
    case "project-settings": return join("p", route.project, "ajustes");
    case "pipelines": return join("pipelines", route.pipeline);
    case "agents": return join("agentes", route.agent);
    case "new-agent": return "#/nuevo-agente";
    case "new-pipeline": return "#/nueva-pipeline";
    case "settings": return "#/ajustes";
  }
}

export const go = (route: Route) => { location.hash = format(route); };

/** Leave a page that failed to render before reloading the window, so the same error does not repeat. */
export function recoverToStart(reload: () => void) {
  go({ at: "welcome" });
  reload();
}

const subscribe = (cb: () => void) => { addEventListener("hashchange", cb); return () => removeEventListener("hashchange", cb); };
let last = { hash: "", route: parse("") };
export const useRoute = () => useSyncExternalStore(subscribe, () => {
  if (last.hash !== location.hash) last = { hash: location.hash, route: parse(location.hash) };
  return last.route;
});
