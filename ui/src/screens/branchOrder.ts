/** The branches of a merge, in the order the user chose them. */
import type { BranchMerge, BranchMergeSource, BranchRow, MergeBlocked } from "../api/types.gen";
import type { IconName } from "../ui/Icon";

export type BranchReason = NonNullable<BranchRow["source_reason"]>;
export type BranchChoice = { reason: BranchReason | null; note: BranchReason | null; disabled: boolean };

/** A moved branch is selectable again after the list reloads, with a note until chosen. */
export function branchChoice(row: Pick<BranchRow, "sha" | "source_reason">, refused?: BranchReason | null): BranchChoice {
  if (row.source_reason) return { reason: row.source_reason, note: null, disabled: true };
  if (refused === "moved" && row.sha) return { reason: null, note: "moved", disabled: false };
  if (refused) return { reason: refused, note: null, disabled: true };
  return { reason: null, note: null, disabled: !row.sha };
}

/** What the service could not check is never shown as a fact. */
export function sourceView(source: Pick<BranchMergeSource, "state" | "now">, checked: boolean): { state: BranchMergeSource["state"]; now: BranchMergeSource["now"] } {
  if (!checked) return { state: null, now: null };
  return { state: source.state ?? null, now: source.now ?? null };
}

export function allSourceStatesUnknown(sources: readonly Pick<BranchMergeSource, "state">[], checked: boolean): boolean {
  return !checked || sources.every((source) => (source.state ?? null) === null);
}

/** The source of a ticket that joins the user's uncommitted changes. No branch can have this name. */
export const UNCOMMITTED = "uncommitted changes";

export function joinsChanges(sources: readonly Pick<BranchMergeSource, "name">[]): boolean {
  return sources.length === 1 && sources[0]!.name === UNCOMMITTED;
}

export function currentSourceIndex(sources: readonly Pick<BranchMergeSource, "state">[], checked: boolean): number {
  if (!checked) return -1;
  return sources.findIndex((source) => (source.state ?? null) === "current");
}

export function noticeNeedsYouName(sources: readonly Pick<BranchMergeSource, "name" | "state">[], checked: boolean): string | null {
  const index = currentSourceIndex(sources, checked);
  return index >= 0 ? sources[index]!.name : null;
}

export type PreparingTitle = { kind: "merge" } | { kind: "step"; index: number; name: string } | { kind: "finishing" };

export function preparingTitle(sources: readonly Pick<BranchMergeSource, "name" | "state">[], checked: boolean): PreparingTitle {
  if (allSourceStatesUnknown(sources, checked)) return { kind: "merge" };
  const index = currentSourceIndex(sources, checked);
  if (index >= 0) return { kind: "step", index, name: sources[index]!.name };
  return { kind: "finishing" };
}

export function staleReason(blocked: Pick<MergeBlocked, "reason"> | null | undefined): string | null {
  return blocked?.reason ?? null;
}

export function canAccept(merge: Pick<BranchMerge, "state" | "merge_sha"> & { checked?: boolean }): boolean {
  return merge.state === "ready" && typeof merge.merge_sha === "string" && merge.merge_sha.length > 0;
}

export type NoticeTone = "" | "notice-ok" | "notice-call" | "notice-bad";
export type NoticeText =
  | "branchReady" | "branchReadyNoChecks" | "branchStaleUnknown" | "branchMerged" | "branchDiscarded"
  | "mergeFailed" | "branchNeedsYou" | "branchNeedsYouGeneric" | "branchStep" | "branchFinishing"
  | "branchNotChecked" | "staleReason";
export type NoticeChoice = {
  icon: IconName;
  tone: NoticeTone;
  text: NoticeText;
  sourceName: string | null;
  sourceIndex: number;
  showNotChecked: boolean;
  muted: boolean;
};

/** A project-page notice keeps the stored states it knows, and never invents an unknown branch. */
export function noticeChoice(
  merge: Pick<BranchMerge, "state" | "ticket_state" | "checked" | "blocked">,
  sources: readonly Pick<BranchMergeSource, "name" | "state">[],
  hasChecks: boolean,
): NoticeChoice {
  const checked = merge.checked;
  const index = currentSourceIndex(sources, checked);
  const current = index >= 0 ? sources[index]! : null;
  const base = { sourceName: current?.name ?? null, sourceIndex: index, showNotChecked: !checked, muted: false };
  if (merge.state === "merged") return { ...base, icon: "check", tone: "notice-ok", text: "branchMerged", showNotChecked: false };
  if (merge.state === "discarded") return { ...base, icon: "skip", tone: "", text: "branchDiscarded", showNotChecked: false };
  if (merge.state === "ready") {
    return { ...base, icon: "merge", tone: "notice-ok", text: hasChecks ? "branchReady" : "branchReadyNoChecks" };
  }
  if (merge.state === "stale") {
    return { ...base, icon: "warn", tone: "notice-call", text: merge.blocked?.reason ? "staleReason" : "branchStaleUnknown" };
  }
  if (merge.ticket_state === "needs_you") {
    return { ...base, icon: "bell", tone: "notice-call", text: checked && current ? "branchNeedsYou" : "branchNeedsYouGeneric" };
  }
  if (merge.ticket_state === "failed") {
    return { ...base, icon: "warn", tone: "notice-bad", text: "mergeFailed" };
  }
  if (!checked) {
    return { sourceName: null, sourceIndex: -1, showNotChecked: false, muted: true, icon: "clock", tone: "", text: "branchNotChecked" };
  }
  if (current) {
    const icon: IconName = merge.ticket_state === "running" ? "spin" : merge.ticket_state === "queued" ? "clock" : "dot";
    return { ...base, icon, tone: "", text: "branchStep" };
  }
  return { ...base, icon: "merge", tone: "", text: "branchFinishing" };
}

export function addBranch(order: readonly string[], name: string): string[] {
  return order.includes(name) ? [...order] : [...order, name];
}

export function removeBranch(order: readonly string[], name: string): string[] {
  return order.filter((branch) => branch !== name);
}

export function moveBranch(order: readonly string[], index: number, by: -1 | 1): string[] {
  const next = [...order];
  const to = index + by;
  if (index < 0 || index >= next.length || to < 0 || to >= next.length) return next;
  const [branch] = next.splice(index, 1);
  next.splice(to, 0, branch!);
  return next;
}

export function dropInvalid(order: readonly string[], valid: Iterable<string>): string[] {
  const allowed = valid instanceof Set ? valid : new Set(valid);
  return order.filter((branch) => allowed.has(branch));
}
