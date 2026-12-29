import { call, useAction } from "../../api/client";
import type { Ticket } from "../../api/types.gen";
import { useText, visible } from "../../text";
import { Button } from "../../ui/kit";
import { Icon } from "../../ui/Icon";
import { ErrorNote } from "../../ui/kit-extra";
import { ModelText } from "../../ui/ModelText";
import { duration, readStop, type Change } from "./stopInfo";

/** Why the ticket stopped, what would fix it, and the one button that does it. */
export function Stop({ ticket, help }: { ticket: Ticket; help: string }) {
  const { t } = useText();
  const { kind, context, interrupt_id } = ticket.question!;
  const act = useAction();
  const stop = readStop(kind, context);
  if (!stop) return <p>{help}</p>;
  const send = (method: "ticket.fix" | "ticket.diagnose") => void act.run(async () => { await call(method, { id: ticket.id, interrupt_id: interrupt_id ?? "" }); });
  const cause = {
    dependencies: t("stopDependencies"), tool: t("stopTool", { detail: visible(stop.detail) }),
    timeout: t("stopTimeout", { time: duration(Number(stop.detail)) }), nested: t("stopNested"),
    prepare: t("stopPrepare"), same: t("stopSame"), proposed: t("stopProposed"),
  }[stop.cause ?? ""];
  const close = stop.changes.some((c) => c.kind === "close");
  const kept = stop.changes.some((c) => c.kind === "timeout" || c.kind === "path" || (c.kind === "checks" && !ticket.checks.length));
  return (
    <div className="stack stop">
      {stop.what ? <ModelText>{stop.what}</ModelText> : <p>{cause ?? help}</p>}
      {stop.why && <><h3>{t("stopWhy")}</h3>{cause && <p>{cause}</p>}<ModelText>{stop.why}</ModelText></>}
      {stop.error && <div className="notice"><Icon name="warn" /><span className="grow wrap-anywhere selectable">{t("stopAgentFailed", { error: visible(stop.error) })}</span></div>}
      {stop.refused.length > 0 && <p className="wrap-anywhere">{t("stopRefused", { files: visible(stop.refused.join(", ")) })}</p>}
      {stop.now && <div className="notice"><Icon name="warn" /><div className="grow stack"><p>{t("stopOutdated")}</p>
        {stop.now.checks.length > 0 && <Commands lines={stop.now.checks} />}<p>{t("stopNowLimit", { time: duration(stop.now.limit) })}</p></div></div>}
      {stop.changes.length > 0 && (
        <section className="well stack stop-changes" aria-label={t("stopWillChange")}>
          <h3>{t("stopWillChange")}</h3>
          <ul className="stack">{stop.changes.map((change) => <li key={change.kind}><ChangeText change={change} note={stop.note} /></li>)}</ul>
          {kept && <p className="small muted">{t("stopAppliesProject")}</p>}
        </section>
      )}
      <div className="row">
        {(stop.changes.length > 0 || stop.now) && <Button kind="call" busy={act.busy} onClick={() => send("ticket.fix")}>{close ? t("stopFixClose") : stop.changes.length ? t("stopFix") : t("stopGoOn")}</Button>}
        {!stop.why && <Button kind={stop.changes.length || stop.now ? "quiet" : "call"} busy={act.busy} onClick={() => send("ticket.diagnose")}>{stop.error ? t("stopLookAgain") : t("stopLook")}</Button>}
      </div>
      <ErrorNote error={act.error} />
    </div>
  );
}

function Commands({ lines }: { lines: string[] }) {
  return <pre className="mono selectable wrap-anywhere stop-command">{visible(lines.join("\n"))}</pre>;
}

function ChangeText({ change, note }: { change: Change; note: string }) {
  const { t } = useText();
  switch (change.kind) {
    case "prepare": return <><p>{t("fixPrepare")}</p><Commands lines={[change.to]} /><p className="small muted">{t("fixPrepareNote", { folders: change.folders.length ? t("fixPrepareFolders", { folders: visible(change.folders.join(", ")) }) : "" })}</p>
      {change.files.length > 0 && <p className="small muted wrap-anywhere">{t("fixPrepareFiles", { files: visible(change.files.join(", ")) })}</p>}
      {change.changed.length > 0 && <p className="small wrap-anywhere">{t("fixPrepareChanged", { files: visible(change.changed.join(", ")) })}</p>}</>;
    case "path": return <><p>{t("fixPath", { tool: visible(change.tool) })}</p><Commands lines={[change.to]} /></>;
    case "timeout": return <p>{t("fixTimeout", { from: duration(change.from), to: duration(change.to) })}</p>;
    case "checks": return <><p>{t("fixChecksFrom")}</p><Commands lines={change.from} /><p>{t("fixChecksTo")}</p><Commands lines={change.to} />
      <p className="notice"><Icon name="warn" /><span className="grow wrap-anywhere">{note ? t("fixChecksNote", { note: visible(note) }) : t("fixChecksNoNote")}</span></p></>;
    case "guidance": return <><p>{t("fixGuidance")}</p><Commands lines={[change.to]} /></>;
    case "close": return <p>{t("fixClose")}</p>;
  }
}
