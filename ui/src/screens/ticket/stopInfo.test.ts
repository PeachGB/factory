import { expect, test } from "vitest";
import { duration, readStop } from "./stopInfo";

test("a stop with an unknown change offers no fix at all", () => {
  const known = { kind: "timeout", from: 600, to: 1800 };
  expect(readStop("checks_blocked", { changes: [known] })?.changes).toEqual([known]);
  expect(readStop("checks_blocked", { changes: [known, { kind: "network", to: true }] })?.changes).toEqual([]);
  expect(readStop("checks_blocked", { changes: [{ kind: "prepare", to: "" }] })?.changes).toEqual([]);
});

test("only the stops an agent can look into are read, whatever their context has", () => {
  expect(readStop("approval", { changes: [{ kind: "close" }] })).toBeNull();
  expect(readStop("question", {})).toBeNull();
  const old = readStop("round_limit", { round: 4 });
  expect(old).toMatchObject({ why: "", error: "", changes: [] });
  expect(readStop("round_limit", null)?.changes).toEqual([]);
});

test("times are short and exact enough", () => {
  expect([90, 600, 1800, 7200].map(duration)).toEqual(["90 s", "10 min", "30 min", "2 h"]);
});
