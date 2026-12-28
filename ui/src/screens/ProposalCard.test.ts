import { describe, expect, it } from "vitest";
import {
  branchTicketIdFor, changeNow, decidedLink, listDiff, modelProviderChange, openTarget, outOfDate, parseProposal,
  projectChangeWarnings, sameValue, startMode, ticketIdFor, type ProjectChange,
} from "./ProposalCard";
import { late } from "./Ticket";

const sha = "a".repeat(40);
const sha2 = "b".repeat(40);

describe("proposal card params", () => {
  it("keeps the six old kinds readable, including older minimal rows", () => {
    expect(parseProposal("ticket.create", {
      title: "Viejo", fields: { description: "texto" }, priority: "high", template: "feature",
      assumptions: ["uno"], start: true,
    })).toMatchObject({ kind: "ticket.create", title: "Viejo", priority: "high", start: true });
    expect(parseProposal("ticket.create", { title: "Minimo" })).toMatchObject({
      template: "free", priority: "normal", start: false, fields: {}, assumptions: [],
    });
    expect(parseProposal("ticket.change", { id: "t-1", text: "cambio" })).toEqual({
      kind: "ticket.change", id: "t-1", text: "cambio", now: false,
    });
    expect(parseProposal("ticket.start", { id: "t-1" })).toEqual({ kind: "ticket.start", id: "t-1" });
    expect(parseProposal("ticket.priority", { id: "t-1", priority: "low" })).toEqual({
      kind: "ticket.priority", id: "t-1", priority: "low",
    });
  });

  it("reads the new stored facts and says no to unknown or unreadable ones", () => {
    expect(parseProposal("ticket.answer", {
      id: "t-1", text: "sí", interrupt_id: "i-1",
      seen: { question: { kind: "question", question: "¿Cuál?" } },
    })).toMatchObject({ kind: "ticket.answer", question: "¿Cuál?", text: "sí" });
    expect(parseProposal("ticket.reject", {
      id: "t-1", feedback: "falta", seen: { files: 2 },
    })).toMatchObject({ kind: "ticket.reject", files: 2 });
    expect(parseProposal("branch_merge.create", {
      target: { name: "main", sha },
      sources: [{ name: "topic", sha: sha2 }],
      seen: { sources: [{ name: "topic", ahead: 2, uncommitted: true }] },
    })).toMatchObject({
      kind: "branch_merge.create",
      target: { name: "main", sha },
      sources: [{ name: "topic", sha: sha2, ahead: 2, uncommitted: true }],
    });
    expect(parseProposal("branch_merge.create", {
      target: { name: "main", sha }, sources: [{ name: "topic", sha: sha2 }], seen: { sources: [] },
    })).toBeNull();
    expect(parseProposal("branch_merge.create", {
      target: { name: "main", sha },
      sources: [{ name: "topic", sha: sha2 }],
      seen: { sources: [{ name: "topic", ahead: null, uncommitted: false }] },
    })).toMatchObject({ sources: [{ ahead: null, uncommitted: false }] });
    expect(parseProposal("project.update", {
      changes: [{ field: "checks", from: ["a"], to: ["b"] }], seen: { lost: ["qa"] },
    })).toMatchObject({ changes: [{ field: "checks" }], lost: ["qa"] });
    expect(parseProposal("project.update", {
      changes: [{ field: "checks", from: ["a"], to: "no" }], seen: { lost: [] },
    })).toBeNull();
    expect(parseProposal("chat.set_model", { model: null, from: "p/m" })).toEqual({
      kind: "chat.set_model", model: null, from: "p/m",
    });
    expect(parseProposal("open", { screen: "new-agent" })).toEqual({ kind: "open", screen: "new-agent" });
    expect(parseProposal("open", { screen: "new-pipeline" })).toEqual({ kind: "open", screen: "new-pipeline" });
    expect(parseProposal("open", { screen: "merge", id: "m-1" })).toBeNull();
    expect(parseProposal("open", { screen: "ticket" })).toBeNull();
    expect(parseProposal("ticket.approve", { id: "t-1" })).toBeNull();
    expect(parseProposal("ticket.create", "not an object")).toBeNull();
    expect(parseProposal(null, {})).toBeNull();
  });

  it("finds the ticket to read live for ticket cards and open ticket", () => {
    expect(ticketIdFor(parseProposal("ticket.cancel", { id: "t-1" })!)).toBe("t-1");
    expect(ticketIdFor(parseProposal("open", { screen: "ticket", id: "t-1" })!)).toBe("t-1");
    expect(ticketIdFor(parseProposal("open", { screen: "agents" })!)).toBeNull();
    expect(branchTicketIdFor(parseProposal("branch_merge.discard", { ticket_id: "t-2" })!)).toBe("t-2");
  });
});

describe("proposal card facts", () => {
  it("lists added and removed commands and shows a reorder as a replacement", () => {
    expect(listDiff(["pytest"], ["pytest", "make"])).toEqual({ removed: [], added: ["make"] });
    expect(listDiff(["pytest", "make"], ["make"])).toEqual({ removed: ["pytest"], added: [] });
    expect(listDiff(["a", "b"], ["b", "a"])).toEqual({ removed: ["a", "b"], added: ["b", "a"] });
    expect(listDiff(["a", "a"], ["a"])).toEqual({ removed: ["a"], added: [] });
  });

  it("warns on every weakening project change and nothing else", () => {
    const warnings = (changes: ProjectChange[], lost: string[] = []) => projectChangeWarnings(changes, lost);
    expect(warnings([{ field: "name", from: "Web", to: "Nueva" }])).toMatchObject({
      modeAuto: false, checks: false, tryCommand: false, extraPaths: false, network: false, tryNetwork: false, lost: false,
    });
    expect(warnings([{ field: "mode", from: "manual", to: "auto" }]).modeAuto).toBe(true);
    expect(warnings([{ field: "mode", from: "auto", to: "manual" }]).modeAuto).toBe(false);
    expect(warnings([{ field: "checks", from: ["pytest"], to: ["true"] }]).checks).toBe(true);
    expect(warnings([{ field: "try_command", from: null, to: "npm run dev" }]).tryCommand).toBe(true);
    expect(warnings([{ field: "extra_ro_paths", from: [], to: ["/etc"] }]).extraPaths).toBe(true);
    expect(warnings([{ field: "network", from: false, to: true }]).network).toBe(true);
    expect(warnings([{ field: "network", from: true, to: false }]).network).toBe(false);
    expect(warnings([{ field: "try_network", from: false, to: true }]).tryNetwork).toBe(true);
    expect(warnings([{ field: "name", from: "Web", to: "Nueva" }], ["qa"]).lost).toBe(true);
    expect(warnings([{ field: "checks", from: ["a"], to: ["a"] }]).checks).toBe(false);
  });

  it("warns only when the chat provider changes, including from/to the agent default", () => {
    expect(modelProviderChange("p1/m1", "p2/m2", "p1/default")).toBe("p2");
    expect(modelProviderChange("p1/m1", "p1/m2", "p1/default")).toBeNull();
    expect(modelProviderChange(null, "p2/m2", "p1/default")).toBe("p2");
    expect(modelProviderChange("p1/m1", null, "p1/default")).toBeNull();
    expect(modelProviderChange(null, null, "p1/default")).toBeNull();
    expect(modelProviderChange(null, "p2/m2", "")).toBe("p2");
  });

  it("calls a card out of date only when something on it changed", () => {
    expect(outOfDate({ kind: "CONFLICT", data: {} })).toBe(true);
    expect(outOfDate({ kind: "MERGE", data: { reason: "branches" } })).toBe(true);
    for (const reason of ["too_many", "nothing", "in_progress"]) expect(outOfDate({ kind: "MERGE", data: { reason } })).toBe(false);
    expect(outOfDate({ kind: "BAD_STATE", data: {} })).toBe(false);
  });

  it("says what 'now' does to the ticket: interrupts a running one, starts a waiting or paused one", () => {
    expect(changeNow(true, "running")).toBe("proposalInterruptNow");
    expect(changeNow(true, "queued")).toBe("proposalStartNow");
    expect(changeNow(true, "needs_you")).toBeNull();
    expect(changeNow(false, "running")).toBeNull();
  });

  it("explains the three ways a new ticket starts and the late change rule", () => {
    expect(startMode(true, "manual")).toBe("now");
    expect(startMode(false, "auto")).toBe("auto");
    expect(startMode(false, "manual")).toBe("manual");
    expect(late({ state: "done", stage: null })).toBe(true);
    expect(late({ state: "running", stage: "integrate" })).toBe(true);
    expect(late({ state: "running", stage: "build" })).toBe(false);
    expect(sameValue(["a"], ["a"])).toBe(true);
    expect(sameValue(["a"], ["b"])).toBe(false);
  });
});

describe("proposal card navigation", () => {
  it("warns when a project goes back to general settings that allow the network", () => {
    const network = (from: unknown, to: unknown, general?: boolean) => projectChangeWarnings([{ field: "network", from, to }], [], general).network;
    expect(network(false, null, true)).toBe(true);
    expect(network(false, null, undefined)).toBe(true);
    expect(network(false, null, false)).toBe(false);
    expect(network(null, true, false)).toBe(true);
    expect(network(null, true, true)).toBe(false);
    expect(network(true, null, true)).toBe(false);
  });

  it("maps every open screen to its route or the add-project dialog", () => {
    expect(openTarget("ticket", "t-1", "p1")).toEqual({ kind: "route", route: { at: "ticket", project: "p1", ticket: "t-1" } });
    expect(openTarget("merge", undefined, "p1")).toEqual({ kind: "route", route: { at: "merge", project: "p1" } });
    expect(openTarget("agents", undefined, "p1")).toEqual({ kind: "route", route: { at: "agents" } });
    expect(openTarget("agents", "build", "p1")).toEqual({ kind: "route", route: { at: "agents", agent: "build" } });
    expect(openTarget("pipelines", "default", "p1")).toEqual({ kind: "route", route: { at: "pipelines", pipeline: "default" } });
    expect(openTarget("project-settings", undefined, "p1")).toEqual({ kind: "route", route: { at: "project-settings", project: "p1" } });
    expect(openTarget("settings", undefined, "p1")).toEqual({ kind: "route", route: { at: "settings" } });
    expect(openTarget("new-agent", undefined, "p1")).toEqual({ kind: "route", route: { at: "new-agent" } });
    expect(openTarget("add-project", undefined, "p1")).toEqual({ kind: "add-project" });
    expect(openTarget("new-pipeline", undefined, "p1")).toEqual({ kind: "route", route: { at: "new-pipeline" } });
  });

  it("links decided cards to the ticket or the merge screen", () => {
    const ticket = parseProposal("ticket.create", { title: "X" })!;
    expect(decidedLink("confirmed", { id: "t-1" }, ticket, "p1")).toEqual({
      href: "#/p/p1/t/t-1", label: "viewTicket",
    });
    const merge = parseProposal("merge.prepare", {})!;
    expect(decidedLink("confirmed", { ticket_id: "m-1" }, merge, "p1")).toEqual({
      href: "#/p/p1/merge", label: "ticketSeeMerge",
    });
    const discard = parseProposal("branch_merge.discard", { ticket_id: "t-2" })!;
    expect(decidedLink("confirmed", {}, discard, "p1")).toEqual({
      href: "#/p/p1/t/t-2", label: "viewTicket",
    });
    expect(decidedLink("dismissed", { id: "t-1" }, ticket, "p1")).toBeNull();
  });
});
