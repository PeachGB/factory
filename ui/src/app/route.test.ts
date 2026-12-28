import { afterEach, describe, expect, it, vi } from "vitest";
import { format, parse, recoverToStart } from "./route";

afterEach(() => vi.unstubAllGlobals());

describe("render error recovery", () => {
  it("goes to the start page before reloading so the failing page is left", () => {
    vi.stubGlobal("location", { hash: "#/pipelines/default" });
    const reload = vi.fn();
    recoverToStart(reload);
    expect(location.hash).toBe("#/");
    expect(parse(location.hash)).toEqual({ at: "welcome" });
    expect(reload).toHaveBeenCalledOnce();
  });

  it("keeps the new-agent route separate from an agent id", () => {
    expect(parse("#/nuevo-agente")).toEqual({ at: "new-agent" });
    expect(format({ at: "new-agent" })).toBe("#/nuevo-agente");
    expect(parse("#/nueva-pipeline")).toEqual({ at: "new-pipeline" });
    expect(format({ at: "new-pipeline" })).toBe("#/nueva-pipeline");
    expect(parse("#/agentes/nuevo")).toEqual({ at: "agents", agent: "nuevo" });
  });
});
