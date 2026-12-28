import { describe, expect, it } from "vitest";
import { addBranch, allSourceStatesUnknown, branchChoice, canAccept, currentSourceIndex, dropInvalid, moveBranch, noticeChoice, noticeNeedsYouName, preparingTitle, removeBranch, sourceView, staleReason } from "./branchOrder";

describe("branch order", () => {
  it("adds branches in the order they are chosen, without repeats", () => {
    expect(addBranch([], "main")).toEqual(["main"]);
    expect(addBranch(["main"], "feature")).toEqual(["main", "feature"]);
    expect(addBranch(["main", "feature"], "main")).toEqual(["main", "feature"]);
  });

  it("removes a branch and keeps the rest in order", () => {
    expect(removeBranch(["a", "b", "c"], "b")).toEqual(["a", "c"]);
    expect(removeBranch(["a", "b"], "missing")).toEqual(["a", "b"]);
  });

  it("moves a branch up or down within the list", () => {
    expect(moveBranch(["a", "b", "c"], 2, -1)).toEqual(["a", "c", "b"]);
    expect(moveBranch(["a", "b", "c"], 0, 1)).toEqual(["b", "a", "c"]);
    expect(moveBranch(["a", "b", "c"], 0, -1)).toEqual(["a", "b", "c"]);
    expect(moveBranch(["a", "b", "c"], 2, 1)).toEqual(["a", "b", "c"]);
    expect(moveBranch(["a", "b"], 5, -1)).toEqual(["a", "b"]);
  });

  it("drops branches that are no longer valid", () => {
    expect(dropInvalid(["a", "b", "c"], ["c", "a"])).toEqual(["a", "c"]);
    expect(dropInvalid(["a", "b", "c"], new Set(["b"]))).toEqual(["b"]);
    expect(dropInvalid(["a", "b"], [])).toEqual([]);
  });

  it("offers a moved branch again with a note, and keeps other refusals disabled", () => {
    expect(branchChoice({ sha: "new", source_reason: null }, "moved")).toEqual({ reason: null, note: "moved", disabled: false });
    expect(branchChoice({ sha: null, source_reason: null }, "moved")).toEqual({ reason: "moved", note: null, disabled: true });
    expect(branchChoice({ sha: "new", source_reason: null }, "missing")).toEqual({ reason: "missing", note: null, disabled: true });
    expect(branchChoice({ sha: "new", source_reason: "contained" }, "moved")).toEqual({ reason: "contained", note: null, disabled: true });
    expect(branchChoice({ sha: "new", source_reason: null }, null)).toEqual({ reason: null, note: null, disabled: false });
  });

  it("never shows unknown branch state or movement as a fact", () => {
    expect(sourceView({ state: "done", now: null }, true)).toEqual({ state: "done", now: null });
    expect(sourceView({ state: null, now: "same" }, true)).toEqual({ state: null, now: "same" });
    expect(sourceView({ state: null, now: null }, true)).toEqual({ state: null, now: null });
    expect(sourceView({ state: "done", now: "moved" }, false)).toEqual({ state: null, now: null });
    expect(allSourceStatesUnknown([{ state: null }, { state: null }], true)).toBe(true);
    expect(allSourceStatesUnknown([{ state: "done" }], true)).toBe(false);
    expect(preparingTitle([{ name: "a", state: "done" }, { name: "b", state: "done" }], true)).toEqual({ kind: "finishing" });
    expect(preparingTitle([{ name: "a", state: "done" }, { name: "b", state: "current" }], true)).toEqual({ kind: "step", index: 1, name: "b" });
    expect(preparingTitle([{ name: "a", state: null }], true)).toEqual({ kind: "merge" });
    expect(staleReason(null)).toBeNull();
    expect(staleReason({ reason: "target_moved" })).toBe("target_moved");
    expect(canAccept({ state: "ready", merge_sha: "abc", checked: false })).toBe(true);
    expect(canAccept({ state: "stale", merge_sha: "abc" })).toBe(false);
    expect(canAccept({ state: "ready", merge_sha: null })).toBe(false);
    expect(currentSourceIndex([{ state: "done" }, { state: "current" }], false)).toBe(-1);
    expect(noticeNeedsYouName([{ name: "a", state: "waiting" }, { name: "b", state: null }], true)).toBeNull();
    expect(noticeNeedsYouName([{ name: "a", state: "done" }, { name: "b", state: "current" }], true)).toBe("b");
  });

  it("chooses the project notice for every merge and ticket state, checked or not", () => {
    const sources = [{ name: "uno", state: "done" as const }, { name: "dos", state: "current" as const }, { name: "tres", state: "waiting" as const }];
    const doneOnly = [{ name: "uno", state: "done" as const }];
    const notice = (state: "preparing" | "ready" | "merged" | "stale" | "discarded", ticket_state: "queued" | "running" | "needs_you" | "failed" | "done" | "cancelled", checked: boolean, blocked: { reason: string } | null = null, all = sources) =>
      noticeChoice({ state, ticket_state, checked, blocked }, all, true);

    expect(notice("ready", "done", true)).toMatchObject({ icon: "merge", tone: "notice-ok", text: "branchReady", showNotChecked: false });
    expect(notice("ready", "done", false)).toMatchObject({ icon: "merge", tone: "notice-ok", text: "branchReady", showNotChecked: true });
    expect(noticeChoice({ state: "ready", ticket_state: "done", checked: true, blocked: null }, sources, false))
      .toMatchObject({ icon: "merge", tone: "notice-ok", text: "branchReadyNoChecks", showNotChecked: false });
    expect(notice("stale", "done", true, null)).toMatchObject({ icon: "warn", tone: "notice-call", text: "branchStaleUnknown", showNotChecked: false });
    expect(notice("stale", "done", true, { reason: "target_moved" })).toMatchObject({ icon: "warn", tone: "notice-call", text: "staleReason", showNotChecked: false });
    expect(notice("stale", "done", false, null)).toMatchObject({ icon: "warn", tone: "notice-call", text: "branchStaleUnknown", showNotChecked: true });
    expect(notice("merged", "done", true)).toMatchObject({ icon: "check", tone: "notice-ok", text: "branchMerged", showNotChecked: false });
    expect(notice("merged", "done", false)).toMatchObject({ icon: "check", tone: "notice-ok", text: "branchMerged", showNotChecked: false });
    expect(notice("discarded", "cancelled", true)).toMatchObject({ icon: "skip", tone: "", text: "branchDiscarded", showNotChecked: false });
    expect(notice("discarded", "cancelled", false)).toMatchObject({ icon: "skip", tone: "", text: "branchDiscarded", showNotChecked: false });

    expect(notice("preparing", "running", true)).toMatchObject({ icon: "spin", tone: "", text: "branchStep", sourceName: "dos", sourceIndex: 1, showNotChecked: false });
    expect(notice("preparing", "queued", true)).toMatchObject({ icon: "clock", tone: "", text: "branchStep", sourceName: "dos", sourceIndex: 1 });
    expect(notice("preparing", "running", false)).toMatchObject({ icon: "clock", tone: "", text: "branchNotChecked", sourceName: null, muted: true, showNotChecked: false });
    expect(notice("preparing", "queued", false)).toMatchObject({ icon: "clock", tone: "", text: "branchNotChecked", muted: true, showNotChecked: false });
    expect(notice("preparing", "done", false)).toMatchObject({ text: "branchNotChecked", muted: true, showNotChecked: false });
    expect(notice("preparing", "cancelled", false)).toMatchObject({ text: "branchNotChecked", muted: true, showNotChecked: false });
    expect(notice("preparing", "running", true, null, doneOnly)).toMatchObject({ icon: "merge", tone: "", text: "branchFinishing", sourceName: null });

    expect(notice("preparing", "needs_you", true)).toMatchObject({ icon: "bell", tone: "notice-call", text: "branchNeedsYou", sourceName: "dos", showNotChecked: false });
    expect(notice("preparing", "needs_you", false)).toMatchObject({ icon: "bell", tone: "notice-call", text: "branchNeedsYouGeneric", sourceName: null, showNotChecked: true });
    expect(notice("preparing", "needs_you", true, null, doneOnly)).toMatchObject({ icon: "bell", tone: "notice-call", text: "branchNeedsYouGeneric", sourceName: null, showNotChecked: false });
    expect(notice("preparing", "failed", true)).toMatchObject({ icon: "warn", tone: "notice-bad", text: "mergeFailed", showNotChecked: false });
    expect(notice("preparing", "failed", false)).toMatchObject({ icon: "warn", tone: "notice-bad", text: "mergeFailed", showNotChecked: true });
  });
});
