import { describe, expect, it } from "vitest";
import type { AgentDoc } from "../api/types.gen";
import { accessCeiling, modelRowsIncomplete } from "./Agents";

describe("agent editor permissions", () => {
  it("offers build up to write, qa up to verify and every other role only read", () => {
    expect(accessCeiling("build")).toBe(3);
    expect(accessCeiling("qa")).toBe(2);
    for (const role of ["lead", "product", "architect", "design", "security", "release", "review", "chat", "intake"] as const) {
      expect(accessCeiling(role), role).toBe(1);
    }
  });
});

describe("agent editor model rows", () => {
  const doc = (models: string[], escalation: string[] = []): Pick<AgentDoc, "models" | "escalation"> => ({ models, escalation });
  const role: AgentDoc["role"] = "build";

  it("accepts complete provider/model references and rejects provider-only or empty ones", () => {
    expect(modelRowsIncomplete(doc(["claude-code/opus"]), role)).toBe(false);
    expect(modelRowsIncomplete(doc(["claude-code/"]), role)).toBe(true);
    expect(modelRowsIncomplete(doc(["claude-code"]), role)).toBe(true);
    expect(modelRowsIncomplete(doc([""]), role)).toBe(true);
    expect(modelRowsIncomplete(doc(["openrouter/z-ai/glm-5.3"]), role)).toBe(false);
  });

  it("checks escalation rows only for roles that show them", () => {
    expect(modelRowsIncomplete(doc(["claude-code/opus"], ["claude-code/"]), "build")).toBe(true);
    expect(modelRowsIncomplete(doc(["claude-code/opus"], ["claude-code/"]), "qa")).toBe(false);
  });
});
