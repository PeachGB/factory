import { describe, expect, it } from "vitest";
import { modelPick } from "./Chat";

const defaultModel = "opencode-go/glm-5.3";

describe("chat model choices", () => {
  it("fills and saves the chat agent's own model when its provider is chosen", () => {
    expect(modelPick("opencode-go/", "claude-code", defaultModel)).toEqual({
      provider: "opencode-go", model: "glm-5.3", save: true,
    });
    expect(modelPick("claude-code/", "opencode-go", "claude-code/opus")).toEqual({
      provider: "claude-code", model: "opus", save: true,
    });
  });

  it("empties the model without saving when another provider is chosen", () => {
    expect(modelPick("claude-code/", "opencode-go", defaultModel)).toEqual({
      provider: "claude-code", model: "", save: false,
    });
    expect(modelPick("fake-openai/", "claude-code", defaultModel)).toEqual({
      provider: "fake-openai", model: "", save: false,
    });
    expect(modelPick("", "claude-code", defaultModel)).toEqual({ provider: "", model: "", save: false });
  });

  it("saves once when a model is picked for the current provider", () => {
    expect(modelPick("claude-code/sonnet", "claude-code", defaultModel)).toEqual({
      provider: "claude-code", model: "sonnet", save: true,
    });
    expect(modelPick("openrouter/z-ai/glm-5.3", "openrouter", defaultModel)).toEqual({
      provider: "openrouter", model: "z-ai/glm-5.3", save: true,
    });
  });
});
