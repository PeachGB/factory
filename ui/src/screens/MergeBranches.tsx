import { useEffect, useState } from "react";
import { call, useAction, useQuery } from "../api/client";
import { toApiError } from "../api/transport";
import type { Project } from "../api/types.gen";
import { go } from "../app/route";
import { useText, visible } from "../text";
import { Icon } from "../ui/Icon";
import { Button, Check, Dialog, Select, Tag, TextField } from "../ui/kit";
import { ErrorNote, Loaded } from "../ui/kit-extra";
import { addBranch, branchChoice, dropInvalid, moveBranch, removeBranch, type BranchReason } from "./branchOrder";

function refusals(raw: unknown): Record<string, BranchReason> {
  const out: Record<string, BranchReason> = {};
  if (!Array.isArray(raw)) return out;
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const name = (item as { name?: unknown }).name;
    const reason = (item as { reason?: unknown }).reason;
    if (typeof name === "string" && typeof reason === "string") out[name] = reason as BranchReason;
  }
  return out;
}

function dateLabel(lang: "es" | "en", date: string | null | undefined): string | null {
  if (!date) return null;
  const parsed = /^\d+$/.test(date) ? new Date(Number(date) * 1000) : new Date(date);
  if (Number.isNaN(parsed.getTime())) return date;
  return new Intl.DateTimeFormat(lang === "es" ? "es-AR" : "en", { year: "numeric", month: "short", day: "numeric" }).format(parsed);
}

/** Chooses the destination and the branches to merge, in order. */
export function MergeBranchesDialog({ project, onClose }: { project: Project; onClose: () => void }) {
  const { t, plural, lang, branchReason } = useText();
  const id = project.doc.id;
  const [target, setTarget] = useState<string | null>(null);
  const [order, setOrder] = useState<string[]>([]);
  const [search, setSearch] = useState("");
  const [refused, setRefused] = useState<Record<string, BranchReason>>({});
  const [clientKey] = useState(() => crypto.randomUUID());
  const act = useAction();
  const query = useQuery("branch.list", target ? { project_id: id, target } : { project_id: id });
  const data = query.data;

  useEffect(() => {
    const list = query.data;
    if (!list) return;
    const valid = new Set(list.branches.filter((row) => row.source_reason == null && row.sha && !refused[row.name]).map((row) => row.name));
    setOrder((old) => {
      const next = dropInvalid(old, valid);
      return next.length === old.length && next.every((name, i) => name === old[i]) ? old : next;
    });
  }, [query.data, refused]);

  const currentTarget = target ?? data?.target?.name ?? "";
  const changeTarget = (value: string) => {
    setTarget(value || null);
    setRefused({});
    act.clear();
  };

  const create = () => {
    const list = query.data;
    const tip = list?.target;
    if (!list || !tip || order.length === 0 || order.length > 10) return;
    const byName = new Map(list.branches.map((row) => [row.name, row]));
    const sources = order.flatMap((name) => {
      const row = byName.get(name);
      return row?.sha ? [{ name, sha: row.sha }] : [];
    });
    if (sources.length !== order.length) return;
    void act.run(async () => {
      try {
        const created = await call("branch_merge.create", { project_id: id, target: tip, sources, client_key: clientKey });
        onClose();
        go({ at: "ticket", project: id, ticket: created.ticket_id });
      } catch (reason) {
        const error = toApiError(reason);
        if (error.kind === "MERGE" && error.data.reason === "branches") {
          setRefused(refusals(error.data.branches));
          query.reload();
        }
        throw reason;
      }
    });
  };

  const canCreate = !!data?.target && order.length > 0 && order.length <= 10;
  const refusedDestination = currentTarget ? refused[currentTarget] ?? null : null;
  const errorTarget = data?.target?.name ?? currentTarget;
  const markedRows = Object.keys(refused).some((name) => name !== errorTarget);
  const needle = search.trim().toLowerCase();
  const matches = (name: string, subject: string) => !needle || name.toLowerCase().includes(needle) || subject.toLowerCase().includes(needle);

  return (
    <Dialog wide title={t("branchesButton")} onClose={onClose} footer={<>
      <p className="small muted grow wrap-anywhere">{t("branchesExplain")}</p>
      <Button kind="primary" busy={act.busy} disabled={!canCreate} onClick={create}>{t("branchesCreate")}</Button>
    </>}>
      <Loaded query={query}>{(list) => {
        const targetName = list.target?.name ?? currentTarget;
        const destinations = list.branches.filter((row) => row.target_reason == null);
        const others = list.branches.filter((row) => row.name !== targetName);
        const shown = others.filter((row) => matches(row.name, row.subject));
        const choices = shown.map((row) => ({ row, choice: branchChoice(row, refused[row.name] ?? null) }));
        const ordered = [...choices.filter(({ choice }) => !choice.disabled), ...choices.filter(({ choice }) => choice.disabled)];
        const names = new Set(list.branches.map((row) => row.name));
        const extras = Object.entries(refused).filter(([name]) => name !== currentTarget && !names.has(name) && matches(name, ""));
        return (
          <>
            <div className="stack" style={{ gap: 4 }}>
              <Select label={t("branchesInto")} value={currentTarget} onChange={(e) => changeTarget(e.target.value)}>
                {!currentTarget && <option value="">{t("chooseBranch")}</option>}
                {destinations.map((row) => <option key={row.name} value={row.name}>{visible(row.name)}</option>)}
              </Select>
              {refusedDestination && <p className="small field-error wrap-anywhere">{branchReason(refusedDestination)}</p>}
            </div>
            <section className="stack">
              <h3>{t("branchesPick")}</h3>
              <TextField label={t("branchesSearch")} value={search} onChange={(e) => setSearch(e.target.value)} />
              {list.truncated && <p className="small muted wrap-anywhere">{t("branchesTruncated")}</p>}
              {!others.length ? <p className="muted">{t("branchesNone")}</p> : (
                (ordered.length || extras.length) && <div className="sheet branch-list" tabIndex={0} role="region" aria-label={t("branchesPick")}>
                  {ordered.map(({ row, choice }) => {
                    const { reason, note, disabled } = choice;
                    const checked = order.includes(row.name);
                    const date = dateLabel(lang, row.date);
                    return (
                      <div key={row.name} className="branch-row">
                        <Check checked={checked} disabled={disabled} onChange={(on) => {
                          act.clear();
                          if (on) {
                            setRefused((old) => {
                              if (old[row.name] !== "moved") return old;
                              const next = { ...old };
                              delete next[row.name];
                              return next;
                            });
                          }
                          setOrder((old) => on ? addBranch(old, row.name) : removeBranch(old, row.name));
                        }}>
                          <span className="branch-row-main">
                            <code className="wrap-anywhere">{visible(row.name)}</code>
                            <span className="small muted wrap-anywhere">{visible(row.subject)}</span>
                            <span className="row branch-meta">
                              {date && <span className="small muted">{visible(date)}</span>}
                              {row.ahead != null && <span className="small muted num">{plural(row.ahead, "branchCommitOne", "branchCommitMany")}</span>}
                              {row.checked_out && <Tag icon="folder">{t("branchCheckedOut", { path: visible(row.checked_out) })}</Tag>}
                              {row.dirty && <Tag tone="call" icon="warn">{t("branchesDirty")}</Tag>}
                            </span>
                            {note && <span className="small muted wrap-anywhere">{branchReason(note)}</span>}
                            {reason && <span className="small field-error wrap-anywhere">{branchReason(reason)}</span>}
                          </span>
                        </Check>
                      </div>
                    );
                  })}
                  {extras.map(([name, reason]) => (
                    <div key={`refused-${name}`} className="branch-row">
                      <Check checked={false} disabled onChange={() => {}}>
                        <span className="branch-row-main">
                          <code className="wrap-anywhere">{visible(name)}</code>
                          <span className="small field-error wrap-anywhere">{branchReason(reason)}</span>
                        </span>
                      </Check>
                    </div>
                  ))}
                </div>
              )}
            </section>
            <section className="stack">
              <h3>{t("branchesOrder")}</h3>
              {order.length > 0 && <ol className="sheet branch-order">
                {order.map((name, i) => (
                  <li key={name} className="row branch-order-row">
                    <span className="num muted">{i + 1}</span>
                    <code className="grow wrap-anywhere">{visible(name)}</code>
                    <Button kind="quiet" small icon="up" aria-label={t("branchMoveUp", { name: visible(name) })} disabled={i === 0}
                      onClick={() => setOrder((old) => moveBranch(old, i, -1))} />
                    <Button kind="quiet" small icon="down" aria-label={t("branchMoveDown", { name: visible(name) })} disabled={i === order.length - 1}
                      onClick={() => setOrder((old) => moveBranch(old, i, 1))} />
                    <Button kind="quiet" small icon="trash" aria-label={t("branchRemove", { name: visible(name) })}
                      onClick={() => setOrder((old) => removeBranch(old, name))} />
                  </li>
                ))}
              </ol>}
              {order.length > 10 && <p className="field-error" role="alert">{t("branchesMax")}</p>}
            </section>
          </>
        );
      }}</Loaded>
      {act.error?.kind === "MERGE" && act.error.data.reason === "branches" && !markedRows
        ? <div className="notice notice-bad" role="alert"><Icon name="warn" /><span className="grow wrap-anywhere">{t(refusedDestination === "moved" ? "mergeErrDestinationMoved" : "mergeErrBranchesPlain")}</span></div>
        : <ErrorNote error={act.error} />}
    </Dialog>
  );
}
