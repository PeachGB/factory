import { describe, expect, it } from "vitest";
import type { Project } from "../api/types.gen";
import { addClosed, CLOSED_TABS_KEY, neighbourAfterClose, readClosed, removeClosed, splitProjects, tabForShortcut, welcomeTarget, writeClosed } from "./tabs";

const project = (id: string, counts: Partial<Project["counts"]> = {}): Project => ({
  doc: { id, name: `Project ${id}` } as unknown as Project["doc"],
  counts: { failed: 0, needs_you: 0, queued: 0, requests: 0, running: 0, ...counts },
  hash: "h",
  issues: [],
  merge: {} as unknown as Project["merge"],
  paused: false,
});

function stubStorage(initial: Record<string, string> = {}, fail?: "get" | "set") {
  const store = new Map(Object.entries(initial));
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    value: {
      getItem: (key: string) => {
        if (fail === "get") throw new Error("no storage");
        return store.get(key) ?? null;
      },
      setItem: (key: string, value: string) => {
        if (fail === "set") throw new Error("no storage");
        store.set(key, value);
      },
    },
  });
  return store;
}

describe("project tabs", () => {
  it("splits the list keeping project.list order and ignoring unknown stored ids", () => {
    const a = project("a");
    const b = project("b");
    const c = project("c");
    const split = splitProjects([a, b, c], ["c", "ghost", "a"]);
    expect(split.open.map((p) => p.doc.id)).toEqual(["b"]);
    expect(split.closed.map((p) => p.doc.id)).toEqual(["a", "c"]);
  });

  it("adds and removes closed ids without pruning unknown ones", () => {
    expect(addClosed(["a"], "b")).toEqual(["a", "b"]);
    expect(addClosed(["a"], "a")).toEqual(["a"]);
    expect(removeClosed(["a", "b", "a"], "a")).toEqual(["b"]);
    expect(removeClosed(["a"], "b")).toEqual(["a"]);

    const store = stubStorage({ [CLOSED_TABS_KEY]: JSON.stringify(["ghost", "a"]) });
    writeClosed(addClosed(readClosed(), "b"));
    expect(JSON.parse(store.get(CLOSED_TABS_KEY)!)).toEqual(["ghost", "a", "b"]);
  });

  it("picks the right neighbour after closing, else the left one, else none", () => {
    expect(neighbourAfterClose(["a", "b", "c"], "a")).toBe("b");
    expect(neighbourAfterClose(["a", "b", "c"], "b")).toBe("c");
    expect(neighbourAfterClose(["a", "b", "c"], "c")).toBe("b");
    expect(neighbourAfterClose(["a"], "a")).toBeNull();
    expect(neighbourAfterClose(["a", "b"], "missing")).toBeNull();
  });

  it("numbers only the visible tabs for Ctrl+1..9", () => {
    const a = project("a", { needs_you: 1 });
    const b = project("b");
    const c = project("c");
    const { open } = splitProjects([a, b, c], ["a"]);
    expect(tabForShortcut(open, "1")).toBe("b");
    expect(tabForShortcut(open, "2")).toBe("c");
    expect(tabForShortcut(open, "3")).toBeNull();
    expect(tabForShortcut(open, "0")).toBeNull();
    expect(tabForShortcut(open, "n")).toBeNull();
    expect(tabForShortcut([], "1")).toBeNull();
  });

  it("chooses the welcome redirect among open tabs, preferring one that needs the user or is running", () => {
    const quiet = project("quiet");
    const running = project("running", { running: 1 });
    const calling = project("calling", { needs_you: 1 });
    expect(welcomeTarget([quiet, running, calling])).toBe("running");
    expect(welcomeTarget([quiet])).toBe("quiet");
    expect(welcomeTarget([])).toBeNull();
    const split = splitProjects([quiet, calling], ["calling"]);
    expect(welcomeTarget(split.open)).toBe("quiet");
  });

  it("treats missing, unreadable or malformed stored data as no closed tabs", () => {
    stubStorage();
    expect(readClosed()).toEqual([]);
    stubStorage({ [CLOSED_TABS_KEY]: "not json" });
    expect(readClosed()).toEqual([]);
    stubStorage({ [CLOSED_TABS_KEY]: JSON.stringify({ a: true }) });
    expect(readClosed()).toEqual([]);
    stubStorage({ [CLOSED_TABS_KEY]: JSON.stringify(["a", 2]) });
    expect(readClosed()).toEqual([]);
    stubStorage({ [CLOSED_TABS_KEY]: JSON.stringify(["a", "b"]) });
    expect(readClosed()).toEqual(["a", "b"]);
    stubStorage({}, "get");
    expect(readClosed()).toEqual([]);
    stubStorage({}, "set");
    expect(() => writeClosed(["a"])).not.toThrow();
  });
});
