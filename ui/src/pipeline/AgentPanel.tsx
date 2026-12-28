import { useState, type ReactNode } from "react";
import { useQuery } from "../api/client";
import type { AgentDoc, Run } from "../api/types.gen";
import { format } from "../app/route";
import { useText, visible, type MessageKey } from "../text";
import { Button, Tag } from "../ui/kit";
import { Loaded, useNow } from "../ui/kit-extra";
import { ModelText } from "../ui/ModelText";
import { RoleIcon } from "../ui/RoleIcon";
import { rejected, slotModel, type SlotState } from "./layout";

const EFFORT: Record<string, MessageKey> = {
  low: "effortLow",
  medium: "effortMedium",
  high: "effortHigh",
  xhigh: "effortXHigh",
  max: "effortMax",
};

const ABOUT: Record<string, MessageKey> = {
  checks: "aboutChecks",
  integrate: "aboutIntegrate",
  merge: "aboutMerge",
  report: "aboutReport",
  group: "aboutGroup",
  approval: "aboutApproval",
};

const STAGE_TONE: Partial<Record<SlotState, "run" | "ok" | "bad" | "call">> = {
  working: "run",
  ok: "ok",
  rejected: "bad",
  failed: "bad",
  calling: "call",
};

export function PiecePanel({ type, label, state, onSeeActivity, action, children }: {
  type: string; label: string; state?: SlotState | undefined; onSeeActivity?: (() => void) | undefined; action?: ReactNode; children?: ReactNode;
}) {
  const { t, stageState } = useText();
  const about = ABOUT[type];
  const tone = state ? STAGE_TONE[state] : undefined;
  return (
    <div className="agent-panel">
      <header className="agent-panel-head">
        <h2 className="grow">{label}</h2>
        {action}
      </header>
      {about && <p className="muted">{t(about)}</p>}
      <div className="row">
        {state && <Tag tone={tone}>{stageState(state)}</Tag>}
        <span className="grow" />
        {onSeeActivity && <Button small onClick={onSeeActivity}>{t("panelSeeActivity")}</Button>}
      </div>
      {children}
    </div>
  );
}

export function AgentPanel({
  agent, mode, pipelineHash, run, state, mixed, onEdit, onSeeActivity, action, children,
}: {
  agent: AgentDoc;
  mode: "editor" | "ticket";
  pipelineHash?: string | null | undefined;
  run?: Run | undefined;
  state?: SlotState | undefined;
  mixed?: boolean | undefined;
  onEdit: () => void;
  onSeeActivity?: (() => void) | undefined;
  action?: ReactNode;
  children?: ReactNode;
}) {
  const { t, roleName, builtinDescription, accessName, runState, stageState, lasted, backendText, plural } = useText();
  const [instructions, setInstructions] = useState(false);
  const skills = useQuery("skill.list", {}, (e) => e.kind === "document");
  const asked = instructions ? (pipelineHash ? { id: agent.id, pipeline_hash: pipelineHash } : { id: agent.id }) : null;
  const text = useQuery("agent.instructions", asked, (e) => e.kind === "document");
  const now = useNow(run?.state === "running" ? 1000 : 60_000);
  const model = run ? slotModel({ id: run.node, type: "agent", agent }, [run]) : null;
  const view = run
    ? rejected(run)
      ? { text: run.role ? t("runRejected") : t("runDidNotPass"), tone: "bad" as const, icon: "cross" as const }
      : run.output?.verdict === "accept"
        ? { text: t("runAccepted"), tone: "ok" as const, icon: "check" as const }
        : runState(run.state)
    : state
      ? { text: stageState(state), tone: STAGE_TONE[state], icon: undefined }
      : null;
  const output = run?.output;
  const summary = output && typeof output.summary === "string" ? output.summary : null;
  const findings = output && Array.isArray(output.findings) ? output.findings.length : null;
  const effort = agent.effort ? t(EFFORT[agent.effort] ?? "effortDefault") : t("effortDefault");
  const skillRows = skills.data?.skills;
  const shownSkills = agent.skills.map((id) => {
    const found = skillRows?.find((skill) => skill.id === id);
    return { id, name: found?.name, missing: skillRows !== undefined && !found };
  });
  return (
    <div className="agent-panel">
      <header className="agent-panel-head">
        <RoleIcon role={agent.role} size={44} />
        <div className="grow">
          <h2>{agent.name}</h2>
          <p className="small muted">{roleName(agent.role)}</p>
        </div>
        {action}
      </header>
      {agent.description && <p className="small">{builtinDescription(agent, true)}</p>}
      {mixed && <p className="small muted wrap-anywhere">{t("panelMixed")}</p>}
      <section className="agent-panel-section">
        <h3>{t("modelsHeading")}</h3>
        {agent.models.length > 0 ? (
          <ul className="agent-models">
            {agent.models.map((ref, index) => (
              <li key={`${ref}-${index}`}>
                <span className="mono small wrap-anywhere">{visible(ref)}</span>
                {index > 0 && <span className="small muted"> {t("panelFallback")}</span>}
              </li>
            ))}
          </ul>
        ) : <p className="muted small">{t("none")}</p>}
        {agent.access === "write" && agent.escalation.length > 0 && (
          <>
            <h3>{t("panelEscalation", { n: agent.escalate_after })}</h3>
            <ul className="agent-models">
              {agent.escalation.map((ref, index) => (
                <li key={`${ref}-${index}`}><span className="mono small wrap-anywhere">{visible(ref)}</span></li>
              ))}
            </ul>
          </>
        )}
      </section>
      <section className="agent-panel-section">
        <h3>{t("effortLabel")}</h3>
        <p className="small">{effort}</p>
        <h3>{t("permissionsHeading")}</h3>
        <p className="small">{accessName(agent.access)}</p>
        <p className="small muted">{t("panelAccessHint")}</p>
      </section>
      <section className="agent-panel-section">
        <h3>{t("skillsHeading")}</h3>
        {shownSkills.length > 0 ? (
          <ul className="agent-models">
            {shownSkills.map((skill) => (
              <li key={skill.id}>{skill.name ? <span>{skill.name}</span> : skill.missing ? <span className="muted">{t("panelSkillGone", { id: visible(skill.id) })}</span> : <span className="mono small">{visible(skill.id)}</span>}</li>
            ))}
          </ul>
        ) : <p className="muted small">{t("panelNoSkills")}</p>}
      </section>
      <section className="agent-panel-section">
        <Button kind="quiet" small aria-expanded={instructions} onClick={() => setInstructions((open) => !open)}>{t("panelInstructions")}</Button>
        {instructions && <Loaded query={text} lines={3}>{(result) => <pre className="well output">{visible(result.text)}</pre>}</Loaded>}
      </section>
      <p className="small">
        <a href={format({ at: "agents", agent: agent.id })} onClick={(event) => { event.preventDefault(); onEdit(); }}>{t("panelEdit")}</a>
      </p>
      {mode === "ticket" && (
        <section className="agent-panel-section agent-panel-run">
          <div className="row">
            {view && <Tag tone={view.tone} icon={view.icon}>{view.text}</Tag>}
            {model?.short && <span className="small" title={visible(model.full)}>{visible(model.short)}</span>}
            {run && <span className="small muted">{lasted(run.started_at, run.ended_at, now)}</span>}
            <span className="grow" />
            {onSeeActivity && <Button small onClick={onSeeActivity}>{t("panelSeeActivity")}</Button>}
          </div>
          {run?.error && <pre className="well output">{visible(backendText(run.error))}</pre>}
          <h3>{t("panelLastOutput")}</h3>
          {output ? (
            <>
              {summary && <ModelText>{summary}</ModelText>}
              {findings !== null && <p className="small muted">{plural(findings, "panelFindingsOne", "panelFindingsMany")}</p>}
            </>
          ) : <p className="muted small">{t("panelNoOutput")}</p>}
        </section>
      )}
      {children}
    </div>
  );
}
