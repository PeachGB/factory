import { describe, expect, it } from "vitest";
import { modelName, splitModel } from "./modelName";

describe("model names", () => {
  it("shows the Claude families and versions from aliases or full ids", () => {
    expect(modelName("claude-code/opus")).toBe("Opus");
    expect(modelName("claude-code/sonnet")).toBe("Sonnet");
    expect(modelName("claude-code/haiku")).toBe("Haiku");
    expect(modelName("claude-code/fable")).toBe("Fable");
    expect(modelName("opus")).toBe("Opus");
    expect(modelName("claude-opus-5-6")).toBe("Opus 5.6");
    expect(modelName("claude-code/claude-sonnet-5-6")).toBe("Sonnet 5.6");
    expect(modelName("claude-code/claude-haiku-5-5-20260101")).toBe("Haiku 5.5");
    expect(modelName("claude-fable-5")).toBe("Fable 5");
  });

  it("leaves other names unchanged after the last provider slash", () => {
    expect(modelName("z-ai/glm-5.3")).toBe("glm-5.3");
    expect(modelName("opencode-go/deepseek-v4.1-flash")).toBe("deepseek-v4.1-flash");
    expect(modelName("openrouter/z-ai/glm-5.3")).toBe("glm-5.3");
    expect(modelName("provider/claude-opus-5-6-preview")).toBe("claude-opus-5-6-preview");
    expect(modelName("deepseek-v4.1-flash")).toBe("deepseek-v4.1-flash");
    expect(modelName("")).toBe("");
  });

  it("does not treat Object prototype names as Claude families", () => {
    for (const name of ["constructor", "toString", "__proto__", "hasOwnProperty"]) {
      expect(modelName(`provider/${name}`), name).toBe(name);
      expect(modelName(name), name).toBe(name);
    }
  });

  it("splits only the first provider segment", () => {
    expect(splitModel("opencode-go/glm-5.3")).toEqual({ provider: "opencode-go", model: "glm-5.3" });
    expect(splitModel("openrouter/z-ai/glm-5.3")).toEqual({ provider: "openrouter", model: "z-ai/glm-5.3" });
    expect(splitModel("opus")).toEqual({ provider: "opus", model: "" });
  });
});
