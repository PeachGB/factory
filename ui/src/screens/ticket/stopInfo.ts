/** What the service stored about a stop (rescue.py), read without trusting its shape. */

export type Change =
  | { kind: "prepare"; to: string; files: string[]; changed: string[]; folders: string[] }
  | { kind: "path"; tool: string; to: string }
  | { kind: "timeout"; from: number; to: number }
  | { kind: "checks"; from: string[]; to: string[] }
  | { kind: "guidance"; to: string }
  | { kind: "close" };

export type StopInfo = {
  cause: string | null; detail: string; what: string; why: string; note: string; error: string; refused: string[]; changes: Change[];
  /** The project is not the one the ticket stopped with: what it uses now. */
  now: { checks: string[]; limit: number } | null;
};

/** The stops an agent can look into. The same list as ON_REQUEST in rescue.py. */
const KINDS = new Set([
  "checks_blocked", "check_unavailable", "round_limit", "conflict_limit", "no_changes", "retry", "invalid_verdict",
  "commit_refused", "blocked", "moved_limit", "integrate_error", "merge_stuck", "workspace_error",
]);

const text = (value: unknown): string => typeof value === "string" ? value : "";
const texts = (value: unknown): string[] => Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
const record = (value: unknown): Record<string, unknown> => value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};

/** One change, or null when it is not one this window can show: then no button may apply it. */
function change(raw: unknown): Change | null {
  const c = record(raw);
  switch (c.kind) {
    case "prepare": return text(c.to) ? { kind: "prepare", to: text(c.to), files: texts(c.files), changed: texts(c.changed), folders: texts(c.folders) } : null;
    case "path": return text(c.to) ? { kind: "path", tool: text(c.tool), to: text(c.to) } : null;
    case "timeout": return typeof c.from === "number" && typeof c.to === "number" ? { kind: "timeout", from: c.from, to: c.to } : null;
    case "checks": return texts(c.to).length ? { kind: "checks", from: texts(c.from), to: texts(c.to) } : null;
    case "guidance": return text(c.to) ? { kind: "guidance", to: text(c.to) } : null;
    case "close": return { kind: "close" };
    default: return null;
  }
}

export function readStop(kind: string, context: unknown): StopInfo | null {
  if (!KINDS.has(kind)) return null;
  const c = record(context), found = record(c.diagnosis), now = record(c.now);
  const raw = Array.isArray(c.changes) ? c.changes : [];
  const changes = raw.map(change);
  return {
    cause: text(c.cause) || null, detail: text(c.detail), what: text(found.what), why: text(found.why),
    note: text(found.checks_note), error: text(found.error), refused: texts(c.refused_files),
    changes: changes.includes(null) ? [] : changes as Change[],
    now: c.outdated === true && !changes.includes(null) && typeof now.limit === "number" ? { checks: texts(now.checks), limit: now.limit } : null,
  };
}

export function duration(seconds: number): string {
  if (!Number.isFinite(seconds)) return "";
  if (seconds < 120) return `${seconds} s`;
  const minutes = seconds / 60;
  return minutes < 120 ? `${Number(minutes.toFixed(1))} min` : `${Number((minutes / 60).toFixed(1))} h`;
}
