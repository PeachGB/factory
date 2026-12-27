import { Figure } from "../crew/Figure";
import { Icon, type IconName } from "../ui/Icon";
import type { Bar, SlotState } from "./layout";
import "./table.css";

const PIECE_ICON: Record<string, IconName> = {
  checks: "terminal", integrate: "merge", merge: "merge", approval: "bell", question: "chat", condition: "pipe", report: "file",
};
const SAY: Record<SlotState, string> = {
  waiting: "todavía no jugó", working: "trabajando ahora", ok: "terminó bien", rejected: "rechazó el trabajo", failed: "falló",
  calling: "te está esperando", skipped: "no hizo falta",
};
const MARK: Partial<Record<SlotState, IconName>> = { ok: "check", rejected: "cross", failed: "warn", calling: "bell", skipped: "skip" };

/**
 * The pipeline as a table-football pitch seen from above: every stage is a steel bar, the agents are the players on it,
 * and the ball lies where the work is now.
 */
export function Table({ bars, states, selected, onSelect, compact = false, plain = false, label }: {
  bars: Bar[]; states: Record<string, SlotState>; selected?: string | null; onSelect?: (id: string) => void; compact?: boolean; plain?: boolean; label: string;
}) {
  const most = Math.max(1, ...bars.map((b) => b.slots.length));
  const height = compact ? Math.max(104, most * 54 + 8) : Math.max(190, most * 94 + 8);
  return (
    <div style={{ minHeight: height }} className={`table ${compact ? "table-compact" : ""}`} role="group" aria-label={label}>
      {bars.map((bar) => (
        <div className="table-bar" key={bar.id}>
          {bar.slots.map((slot) => {
            const state = states[slot.id] ?? "waiting";
            const pose = state === "working" ? "working" : state === "calling" ? "calling" : state === "skipped" ? "off" : "idle";
            const body = (
              <>
                <span className="piece-body">
                  {slot.agent
                    ? <Figure look={slot.agent.look} size={compact ? 38 : 60} pose={pose} />
                    : <span className={`plate ${pose === "working" ? "plate-working" : ""}`}><Icon name={PIECE_ICON[slot.type] ?? "dot"} size={compact ? 16 : 22} /></span>}
                  {MARK[state] && !plain && <span className={`mark mark-${state}`}><Icon name={MARK[state]} size={compact ? 10 : 12} /></span>}
                  {(state === "working" || state === "calling") && <span className={`ball ${state === "calling" ? "ball-call" : ""}`} />}
                </span>
                {!compact && <span className="piece-name">{slot.label}</span>}
              </>
            );
            const say = plain ? slot.label : `${slot.label}: ${SAY[state]}`;
            return onSelect
              ? <button key={slot.id} type="button" className={`piece piece-${state}`} aria-pressed={selected === slot.id} aria-label={say} title={say} onClick={() => onSelect(slot.id)}>{body}</button>
              : <span key={slot.id} className={`piece piece-${state}`} title={say}>{body}</span>;
          })}
        </div>
      ))}
    </div>
  );
}
