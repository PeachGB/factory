import { Fragment } from "react";
import { useText } from "../text";
import { RoleIcon, type IconPose } from "../ui/RoleIcon";
import { Icon, type IconName } from "../ui/Icon";
import type { Stage, SlotState } from "./layout";
import "./stages.css";

const PIECE_ICON: Record<string, IconName> = {
  checks: "terminal", integrate: "merge", merge: "merge", approval: "bell", question: "chat", condition: "pipe", report: "file",
};
const MARK: Partial<Record<SlotState, IconName>> = { ok: "check", rejected: "cross", failed: "warn", calling: "bell", skipped: "skip" };

/** Plain node graph of the pipeline stages: active stage, verdicts and clicking a stage to inspect it. */
export function Stages({ stages, states, selected, onSelect, compact = false, plain = false, label }: {
  stages: Stage[]; states: Record<string, SlotState>; selected?: string | null; onSelect?: (id: string) => void; compact?: boolean; plain?: boolean; label: string;
}) {
  const { stageState } = useText();
  return (
    <div className={`stages ${compact ? "stages-compact" : ""}`} role="group" aria-label={label}>
      {stages.map((stage, index) => (
        <Fragment key={stage.id}>
          {index > 0 && <span className="stage-link" aria-hidden><Icon name="right" size={compact ? 12 : 16} /></span>}
          <div className={`stage ${stage.group ? "stage-group" : ""}`}>
            {stage.slots.map((slot) => {
              const state = states[slot.id] ?? "waiting";
              const pose: IconPose = state === "working" ? "working" : state === "calling" ? "calling" : state === "skipped" ? "off" : "idle";
              const body = (
                <>
                  {slot.agent
                    ? <RoleIcon role={slot.agent.role} size={compact ? 30 : 44} pose={pose} />
                    : <span className={`stage-plate stage-plate-${pose}`}><Icon name={PIECE_ICON[slot.type] ?? "dot"} size={compact ? 15 : 20} /></span>}
                  {MARK[state] && !plain && <span className={`stage-mark stage-mark-${state}`}><Icon name={MARK[state]} size={compact ? 10 : 12} /></span>}
                  {!compact && <span className="stage-name">{slot.label}</span>}
                </>
              );
              const say = plain ? slot.label : `${slot.label}: ${stageState(state)}`;
              return onSelect
                ? <button key={slot.id} type="button" className={`stage-piece stage-${state}`} aria-pressed={selected === slot.id} aria-label={say} title={say} onClick={() => onSelect(slot.id)}>{body}</button>
                : <span key={slot.id} className={`stage-piece stage-${state}`} title={say}>{body}</span>;
            })}
          </div>
        </Fragment>
      ))}
    </div>
  );
}
