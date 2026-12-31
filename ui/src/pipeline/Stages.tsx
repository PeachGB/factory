import { Fragment } from "react";
import type { Run } from "../api/types.gen";
import { useText, visible } from "../text";
import { RoleIcon, type IconPose } from "../ui/RoleIcon";
import { Icon, type IconName } from "../ui/Icon";
import { slotModel, type Stage, type SlotState } from "./layout";
import "./stages.css";

const PIECE_ICON: Record<string, IconName> = {
  checks: "terminal", integrate: "merge", merge: "merge", approval: "bell", question: "chat", condition: "pipe", report: "file", split: "pipe",
};
const MARK: Partial<Record<SlotState, IconName>> = { ok: "check", rejected: "cross", failed: "warn", calling: "bell", skipped: "skip" };

/** Plain node graph of the pipeline stages: active stage, verdicts and clicking a stage to inspect it. */
export function Stages({ stages, states, selected, onSelect, compact = false, plain = false, label, runs = [], expanded, panelId }: {
  stages: Stage[]; states: Record<string, SlotState>; selected?: string | null; onSelect?: (id: string) => void; compact?: boolean; plain?: boolean; label: string;
  runs?: Run[]; expanded?: boolean; panelId?: string;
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
              const model = !compact && !plain ? slotModel(slot, runs) : null;
              const body = (
                <>
                  <span className="stage-icon">
                    {slot.agent
                      ? <RoleIcon role={slot.agent.role} size={compact ? 30 : 44} pose={pose} />
                      : <span className={`stage-plate stage-plate-${pose}`}><Icon name={PIECE_ICON[slot.type] ?? "dot"} size={compact ? 15 : 20} /></span>}
                    {MARK[state] && !plain && <span className={`stage-mark stage-mark-${state}`}><Icon name={MARK[state]} size={compact ? 10 : 12} /></span>}
                  </span>
                  {!compact && <span className="stage-name">{slot.label}</span>}
                  {model && <span className="stage-sub" title={model.full ? visible(model.full) : undefined}>{visible(model.short)}</span>}
                </>
              );
              const say = plain ? slot.label : `${slot.label}: ${stageState(state)}${model?.short ? `, ${visible(model.short)}` : ""}`;
              const title = plain ? slot.label : model?.full ? `${say} · ${visible(model.full)}` : say;
              const panel = panelId && onSelect ? { "aria-expanded": !!expanded && selected === slot.id, "aria-controls": panelId } : {};
              return onSelect
                ? <button key={slot.id} type="button" className={`stage-piece ${slot.type === "agent" ? "stage-agent" : ""} stage-${state}`} aria-pressed={selected === slot.id} aria-label={say} title={title} data-stage-id={slot.id} onClick={() => onSelect(slot.id)} {...panel}>{body}</button>
                : <span key={slot.id} className={`stage-piece ${slot.type === "agent" ? "stage-agent" : ""} stage-${state}`} title={title}>{body}</span>;
            })}
          </div>
        </Fragment>
      ))}
    </div>
  );
}
