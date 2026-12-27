import type { ApiError } from "../api/transport";
import type { IconName } from "../ui/Icon";
import type { Run, TicketRow } from "../api/types.gen";

type Tone = "run" | "ok" | "bad" | "call" | undefined;
export type StateLook = { text: string; tone: Tone; icon: IconName };

export function ticketState(t: Pick<TicketRow, "state" | "start" | "question_kind" | "not_before">, manual: boolean): StateLook {
  switch (t.state) {
    case "running": return { text: "trabajando", tone: "run", icon: "spin" };
    case "needs_you": return { text: t.question_kind === "approval" ? "esperando tu OK" : "te necesita", tone: "call", icon: "bell" };
    case "done": return { text: "terminado", tone: "ok", icon: "check" };
    case "failed": return { text: "falló", tone: "bad", icon: "cross" };
    case "cancelled": return { text: "cancelado", tone: undefined, icon: "skip" };
    case "queued":
      if (t.not_before && new Date(t.not_before) > new Date()) return { text: "esperando modelos", tone: undefined, icon: "clock" };
      if (t.start === "now") return { text: "por arrancar", tone: undefined, icon: "clock" };
      if (t.start === "hold") return { text: "en pausa", tone: undefined, icon: "pause" };
      return manual ? { text: "sin arrancar", tone: undefined, icon: "dot" } : { text: "en cola", tone: undefined, icon: "clock" };
  }
}

export const RUN_STATE: Record<Run["state"], StateLook> = {
  running: { text: "trabajando", tone: "run", icon: "spin" },
  ok: { text: "listo", tone: "ok", icon: "check" },
  failed: { text: "falló", tone: "bad", icon: "cross" },
  limit: { text: "sin modelos", tone: "bad", icon: "clock" },
  timeout: { text: "se quedó sin tiempo", tone: "bad", icon: "clock" },
  interrupted: { text: "interrumpido", tone: undefined, icon: "pause" },
};

export const PRIORITY = { high: "alta", normal: "normal", low: "baja" } as const;
export const TEMPLATE = { free: "libre", feature: "feature", bug: "bug", refactor: "refactor", research: "investigación" } as const;
export const SEVERITY: Record<string, { text: string; tone: Tone }> = {
  blocker: { text: "bloqueante", tone: "bad" }, critical: { text: "crítico", tone: "bad" }, major: { text: "importante", tone: "bad" },
  minor: { text: "menor", tone: undefined }, info: { text: "nota", tone: undefined },
};

/** Names of what is not an agent. Agents carry their own name. */
export const PIECE: Record<string, string> = {
  prepare: "Preparar", checks: "Checks", integrate: "Integrar", commit: "Integrar", sync: "Integrar", merge: "Unir ramas",
  report: "Informe", approval: "Tu OK", question: "Pregunta", condition: "Condición", ask: "Pregunta", finish: "Cierre",
};

export const ROLE = {
  lead: "Líder", product: "Producto", architect: "Arquitectura", design: "Diseño", build: "Construcción", qa: "QA", security: "Seguridad",
  release: "Release", review: "Revisión", chat: "Chat", intake: "Recepción",
} as const;
export const ACCESS = { read: "lee", verify: "lee y corre comandos", write: "lee, escribe y corre comandos" } as const;

const REPO = {
  not_git: "Esa carpeta no es un repositorio git. Elegí una que lo sea.",
  no_commits: "El repositorio no tiene ningún commit. Hacé al menos uno y volvé a probar.",
  lfs: "El repositorio usa Git LFS u otros filtros (`filter=`), y la factory no los admite.",
  bare: "Es un repositorio bare, sin archivos. Elegí un clon normal.",
  duplicate: "Ese repositorio ya está agregado como proyecto.",
  branch: "La rama elegida no sirve: revisá que exista y que la de integración sea distinta de la tuya.",
} as Record<string, string>;
export const MERGE = {
  nothing: "No hay trabajo nuevo para mergear.",
  no_target: "El proyecto no tiene una rama de destino. Elegila en los ajustes del proyecto.",
  target_moved: "Tu rama avanzó desde que se preparó este merge. Preparalo de nuevo.",
  dirty: "Tenés cambios sin commitear en tu rama. Commitealos o guardalos y volvé a intentar.",
  untracked: "El merge pisaría archivos tuyos que git no conoce. Movelos y volvé a intentar.",
  in_progress: "Tu repositorio tiene un merge, rebase o parecido a medio hacer. Terminalo y volvé a intentar.",
  failed: "Git no pudo hacer el merge.",
} as Record<string, string>;

export function errorText(error: ApiError): string {
  const reason = String(error.data.reason ?? "");
  switch (error.kind) {
    case "DISCONNECTED": return "No hay conexión con el servicio de la factory.";
    case "NOT_FOUND": return "Ya no existe. Puede que se haya borrado desde otro lado.";
    case "BAD_STATE": return "Eso ya no se puede hacer: el estado cambió mientras mirabas. Revisalo y probá de nuevo.";
    case "CONFLICT": return "Cambió mientras lo editabas. Volvé a abrirlo para ver la versión actual.";
    case "INVALID_PARAMS":
    case "INVALID_DOCUMENT": return "Hay datos que corregir: " + issues(error).join("; ");
    case "IN_USE": return "Está en uso por " + (error.data.by as string[] ?? []).join(", ") + ".";
    case "REPO": return REPO[reason] ?? "El repositorio no se puede usar.";
    case "MERGE": return MERGE[reason] ?? "No se pudo hacer el merge.";
    case "KEYS": return reason === "bad_value" ? "Esa key no parece válida: tiene que tener entre 8 y 4096 caracteres, sin espacios." : "No se pudo guardar la key en el llavero ni en el archivo.";
    case "READ": return "No se pudo leer el archivo.";
    case "WRITE": return "No se pudo escribir el archivo.";
    case "OPEN": return "No se pudo abrir con el programa del sistema.";
    case "BAD_LINK": return "Ese link no es seguro: solo se abren links http y https.";
    case "PINNED": return "Ese valor está fijado en config.toml. Cambialo ahí.";
    case "LIMIT": return "Hay demasiadas tareas de ese tipo en curso. Esperá a que termine alguna.";
    case "TOO_LARGE": return "Es demasiado grande: el máximo es 1 MiB.";
    case "NO_SERVICE": return "No encontré el programa factory-graph. Revisá que esté instalado y en el PATH.";
    case "SERVICE_START": return error.message || "El servicio no pudo arrancar. Para ver por qué, corré journalctl --user -u factory-graph.service. Antes de intentar de nuevo, corré systemctl --user reset-failed factory-graph.service.";
    case "INTERNAL": return `Algo falló en el servicio${error.data.log_id ? ` (registro ${error.data.log_id})` : ""}.`;
    default: return error.message || "Algo falló.";
  }
}
const issues = (e: ApiError) => ((e.data.issues as { path: string; message: string }[] | undefined) ?? []).slice(0, 4).map((i) => (i.path ? `${i.path}: ` : "") + i.message);

const relative = new Intl.RelativeTimeFormat("es", { numeric: "auto" });
export function ago(iso: string, now = Date.now()): string {
  const s = (new Date(iso).getTime() - now) / 1000;
  const abs = Math.abs(s);
  if (abs < 45) return s <= 0 ? "recién" : "en segundos";
  if (abs < 3600) return relative.format(Math.round(s / 60), "minute");
  if (abs < 86400) return relative.format(Math.round(s / 3600), "hour");
  return relative.format(Math.round(s / 86400), "day");
}
export function lasted(from: string, to: string | null | undefined, now = Date.now()): string {
  const s = Math.max(0, Math.round(((to ? new Date(to).getTime() : now) - new Date(from).getTime()) / 1000));
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min ${String(s % 60).padStart(2, "0")} s`;
  return `${Math.floor(s / 3600)} h ${String(Math.floor((s % 3600) / 60)).padStart(2, "0")} min`;
}
export function tokens(n: number): string {
  if (n < 1000) return String(n);
  if (n < 1e6) return `${(n / 1000).toLocaleString("es", { maximumFractionDigits: n < 1e4 ? 1 : 0 })} mil`;
  return `${(n / 1e6).toLocaleString("es", { maximumFractionDigits: 1 })} M`;
}
export const clock = (iso: string) => new Date(iso).toLocaleTimeString("es", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
export const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** Characters that can make text look like something else are shown, not obeyed. For paths, commands and diffs. */
export const visible = (text: string) =>
  text.replace(/[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]/g, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`);

/** The questions that the engine itself asks. A question of an agent (kind "question") is shown as it was written. */
export const QUESTION: Record<string, { title: string; help: string; quick?: { label: string; text: string }; settings?: boolean }> = {
  round_limit: { title: "Se acabaron las vueltas de construcción", help: "El trabajo sigue sin pasar los checks o las revisiones. Dejale una indicación y juega otra tanda.", quick: { label: "Dar otra tanda", text: "retry" } },
  conflict_limit: { title: "El conflicto con la rama de integración no se resolvió", help: "Podés darle otra tanda de intentos, con o sin una indicación.", quick: { label: "Intentar de nuevo", text: "retry" } },
  moved_limit: { title: "La rama de integración no deja de moverse", help: "Otro proceso la está cambiando. Cuando se quede quieta, reintentá.", quick: { label: "Reintentar", text: "retry" } },
  diff_too_large: { title: "El cambio es más grande de lo normal", help: "Revisarlo entero gasta más. Si te parece bien, dale el OK y sigue.", quick: { label: "Revisar igual", text: "ok" } },
  no_changes: { title: "No quedó ningún cambio en los archivos", help: "Contale qué falta, o abandonalo si ya no hace falta." },
  tree_changed: { title: "Los archivos cambiaron durante una revisión", help: "Algo tocó la copia de trabajo mientras se revisaba. Al reintentar, los checks y las revisiones corren de nuevo.", quick: { label: "Reintentar", text: "retry" } },
  commit_refused: { title: "El trabajo cambió después de la revisión", help: "No se integró nada. Al reintentar, los checks y las revisiones corren de nuevo.", quick: { label: "Reintentar", text: "retry" } },
  retry: { title: "Un agente falló", help: "Al reintentar arranca con una sesión nueva.", quick: { label: "Reintentar", text: "retry" } },
  invalid_verdict: { title: "Una revisión no dio un veredicto válido", help: "Al reintentar arranca con una sesión nueva.", quick: { label: "Reintentar", text: "retry" } },
  check_unavailable: { title: "No se pudieron correr los checks", help: "Falta algo para correrlos en la caja de arena. Corregilo y reintentá.", quick: { label: "Reintentar", text: "retry" } },
  workspace_error: { title: "Hubo un problema con la copia de trabajo", help: "Mirá el detalle, corregilo y reintentá.", quick: { label: "Reintentar", text: "retry" } },
  providers_unavailable: { title: "No hay modelos disponibles", help: "No se pudo usar ningún modelo de esta etapa. Revisá en Ajustes que la key esté cargada o que hayas iniciado sesión en Claude Code. Cuando esté listo, reintentá.", quick: { label: "Reintentar", text: "retry" }, settings: true },
  integrate_error: { title: "No se pudo integrar el trabajo", help: "La integración no devolvió un commit. Reintentá; si vuelve a pasar, mirá el detalle.", quick: { label: "Reintentar", text: "retry" } },
  blocked: { title: "La integración quedó bloqueada", help: "No se pudo sumar el trabajo a la rama de integración. Revisá el detalle, corregilo y reintentá.", quick: { label: "Reintentar", text: "retry" } },
};

const BACKEND_EXACT: Record<string, string> = {
  "worker crash limit exceeded": "El ticket se cayó demasiadas veces seguidas.",
  "worker error": "Hubo un error inesperado al trabajar el ticket.",
  "interrupted": "Se interrumpió el trabajo.",
  "the job stopped unexpectedly": "El trabajo se cortó de forma inesperada.",
  "graph finished without an outcome": "El motor terminó sin un resultado.",
  "research without a report or with a changed worktree": "La investigación terminó sin informe o modificó archivos.",
  "no models configured": "No hay modelos configurados.",
  "the factory is still answering in this thread": "La factory todavía está contestando en esta conversación.",
  "the agent ended with failed": "El agente terminó con un error.",
  "the agent ended with limit": "No hay modelos disponibles para este agente.",
  "the agent ended with timeout": "El agente se quedó sin tiempo.",
  "the agent ended with interrupted": "Se interrumpió el agente.",
  "the merge is not preparing any more": "El merge ya no se está preparando.",
  "the merge is not ready any more": "El merge ya no está listo.",
};

const HANDOVER_REASONS: [RegExp, string][] = [
  [/^cooling down$/i, "sin disponibilidad por un rato"],
  [/^unavailable earlier$/i, "no estaba disponible antes"],
  [/^all models are cooling down$/i, "todos los modelos están sin disponibilidad por un rato"],
  [/^model unavailable$/i, "modelo no disponible"],
  [/^no models configured$/i, "no hay modelos configurados"],
  [/^no API key configured$/i, "falta la key"],
  [/^API key (.+) is not set$/i, "falta la key $1"],
  [/^not signed in with a Claude subscription$/i, "sin sesión de Claude"],
  [/^claude binary is not available$/i, "no está instalado Claude Code"],
];

function handoverReason(reason: string): string {
  for (const [pattern, text] of HANDOVER_REASONS) if (pattern.test(reason)) return reason.replace(pattern, text);
  return reason;
}

/** A model change from the harness ("from -> to: why"), in Spanish. */
export function handoverText(entry: string): string {
  const match = /^(.+?) -> (.+?): (.+)$/.exec(entry);
  if (!match) return handoverReason(entry);
  return `${match[1]} → ${match[2]}: ${handoverReason(match[3]!)}`;
}

/** Errors of the worker and jobs are technical sentences from the backend; say the common ones in Spanish. */
export function backendText(text: string): string {
  if (!text) return text;
  let out = text;
  for (const [english, spanish] of Object.entries(BACKEND_EXACT)) {
    if (out === english) return spanish;
    if (out.startsWith(english + " ")) out = spanish + out.slice(english.length);
  }
  out = out
    .replace(/^integration not confirmed for ([0-9a-f]+)$/, "No se confirmó la integración del commit $1.")
    .replace(/^the pipeline cannot run: (.*)$/, "La pipeline no se puede usar: $1")
    .replace(/^the agent ended with (.+)$/, (_m, status: string) => `El agente terminó: ${({ limit: "sin modelos", timeout: "sin tiempo", interrupted: "interrumpido" } as Record<string, string>)[status] ?? status}.`)
    .replace(/^unexpected (.+)$/, "Algo falló de forma inesperada ($1).")
    .replace(/^all models are unavailable:/, "Ningún modelo está disponible:")
    .replace(/: cooling down/g, ": sin disponibilidad por un rato")
    .replace(/^Providers are unavailable:/, "No hay modelos disponibles:")
    .replace(/not signed in with a Claude subscription/g, "sin sesión de Claude")
    .replace(/no API key configured/g, "falta la key")
    .replace(/API key ([A-Z0-9_]+) is not set/g, "falta la key $1")
    .replace(/claude binary is not available/g, "no está instalado Claude Code")
    .replace(/The worktree may not be safe for git:/, "La copia de trabajo puede no ser segura para git:")
    .replace(/Do not run git there\./g, "No corras git ahí.");
  return out;
}
