import { describe, expect, it } from "vitest";
import type { AgentDoc } from "../api/types.gen";
import { ApiError } from "../api/transport";
import {
  PIPELINE_ROLES, agentIdFor, chooseRole, emptyAgent, isNameTaken, pipelineIdFor,
  starterPipeline, type AgentField,
} from "./creator";

const template = (role: AgentDoc["role"], overrides: Partial<AgentDoc> = {}): AgentDoc => ({
  schema: 1, id: role, name: role, description: `${role} description`, role, prompt: null,
  models: [`${role}-provider/${role}-model`], escalation: role === "build" ? ["claude-code/opus"] : [],
  escalate_after: 2, effort: role === "build" ? "high" : "low", access: role === "build" ? "write" : role === "qa" ? "verify" : "read",
  timeout_s: role === "build" ? 600 : 300, max_turns: role === "build" ? 50 : 30, skills: [],
  ...overrides,
});

const templates = {
  build: template("build"),
  qa: template("qa"),
  lead: template("lead"),
};

describe("new agent role templates", () => {
  it("fills a new agent from the role and keeps its identity fields", () => {
    const start = { ...emptyAgent(), name: "My builder", description: "Does the work", skills: ["guide"] };
    const filled = chooseRole(start, "build", templates, new Set());
    expect(filled.role).toBe("build");
    expect(filled.name).toBe("My builder");
    expect(filled.description).toBe("Does the work");
    expect(filled.skills).toEqual(["guide"]);
    expect(filled.models).toEqual(["build-provider/build-model"]);
    expect(filled.escalation).toEqual(["claude-code/opus"]);
    expect(filled.effort).toBe("high");
    expect(filled.access).toBe("write");
    expect(filled.timeout_s).toBe(600);
    expect(filled.max_turns).toBe(50);
    expect(filled.prompt).toBeNull();
  });

  it("keeps edited fields when changing role, lowers access and drops escalation", () => {
    const filled = chooseRole({ ...emptyAgent(), name: "Mine", description: "Desc", skills: ["guide"] }, "build", templates, new Set());
    const edited = {
      ...filled,
      models: ["mine/model"],
      effort: "medium" as const,
      prompt: "Custom instructions",
    };
    const touched = new Set<AgentField>(["models", "effort", "prompt"]);
    const changed = chooseRole(edited, "qa", templates, touched);
    expect(changed.name).toBe("Mine");
    expect(changed.description).toBe("Desc");
    expect(changed.skills).toEqual(["guide"]);
    expect(changed.models).toEqual(["mine/model"]);
    expect(changed.effort).toBe("medium");
    expect(changed.prompt).toBe("Custom instructions");
    expect(changed.access).toBe("verify");
    expect(changed.escalation).toEqual([]);
    const lower = chooseRole(changed, "lead", templates, touched);
    expect(lower.access).toBe("read");
    expect(lower.escalation).toEqual([]);
    expect(lower.models).toEqual(["mine/model"]);
  });

  it("gives a builder its permissions and limits when only the models were edited before", () => {
    const lead = { ...chooseRole(emptyAgent(), "lead", templates, new Set()), models: ["mine/model"] };
    const build = chooseRole(lead, "build", templates, new Set<AgentField>(["models"]));
    expect(build).toMatchObject({ models: ["mine/model"], access: "write", timeout_s: 600, escalation: ["claude-code/opus"] });
    const careful = chooseRole({ ...build, access: "read" }, "qa", templates, new Set<AgentField>(["access"]));
    expect(careful.access).toBe("read");
  });

  it("refills untouched role fields and never leaves access above the role ceiling", () => {
    const build = chooseRole(emptyAgent(), "build", templates, new Set());
    const qa = chooseRole(build, "qa", templates, new Set());
    expect(qa.models).toEqual(["qa-provider/qa-model"]);
    expect(qa.effort).toBe("low");
    expect(qa.access).toBe("verify");
    expect(qa.escalation).toEqual([]);
    const lead = chooseRole(chooseRole({ ...build, access: "write" }, "lead", templates, new Set()), "qa", templates, new Set());
    expect(lead.access).toBe("verify");
    expect(PIPELINE_ROLES).not.toContain("chat");
    expect(PIPELINE_ROLES).not.toContain("intake");
  });
});

describe("starter pipelines", () => {
  it("builds blank documents for each kind with the required shape", () => {
    const work = starterPipeline("work", "nuevo", "Nuevo");
    expect(work).toMatchObject({ schema: 1, id: "nuevo", name: "Nuevo", kind: "work", layout: {} });
    expect(work.fixer).toBe("build");
    expect(work.nodes.map((n) => n.type)).toEqual(["agent", "agent", "checks", "agent", "integrate"]);
    expect(work.edges).toContainEqual({ from: "checks", on: "fail", to: "build" });
    expect(work.edges).toContainEqual({ from: "integrate", on: "conflict", to: "build" });

    const research = starterPipeline("research", "research", "Research");
    expect(research.kind).toBe("research");
    expect(research.fixer).toBeNull();
    expect(research.nodes.map((n) => n.type)).toEqual(["agent", "report"]);

    const merge = starterPipeline("merge", "merge", "Merge");
    expect(merge.kind).toBe("merge");
    expect(merge.fixer).toBe("resolver");
    expect(merge.edges).toContainEqual({ from: "merge", on: "conflict", to: "resolver" });
    expect(merge.edges).toContainEqual({ from: "resolver", on: "ok", to: "checks" });
    expect(merge.edges).toContainEqual({ from: "integrate", on: "conflict", to: "resolver" });

    const subdivide = starterPipeline("subdivide", "subdivide", "Subdivide");
    expect(subdivide.kind).toBe("subdivide");
    expect(subdivide.fixer).toBeNull();
    expect(subdivide.nodes).toEqual([
      { id: "split-plan", type: "agent", agent: "splitter", optional: false },
      { id: "split", type: "split" },
    ]);
    expect(subdivide.edges).toEqual([{ from: "split-plan", on: "ok", to: "split" }]);
  });
});

describe("creator names", () => {
  it("derives ids from names and recognizes the taken-name conflict", () => {
    expect(agentIdFor("Agente de Prueba")).toBe("agente-de-prueba");
    expect(pipelineIdFor("Mi Pipeline")).toBe("mi-pipeline");
    expect(isNameTaken(new ApiError("CONFLICT", {}, "conflict"))).toBe(true);
    expect(isNameTaken(new ApiError("INVALID_DOCUMENT", {}, "invalid"))).toBe(false);
    expect(isNameTaken(null)).toBe(false);
  });
});
