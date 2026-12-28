import { describe, expect, it } from "vitest";
import { ChatCoordinator, completeModel, hasGenerating, modelForProvider, splitModel } from "./chatSession";

function harness() {
  const calls: string[] = [];
  let threads = 0;
  const io = {
    createThread: async () => { calls.push("create"); threads += 1; return `c-${threads}`; },
    setModel: async (id: string, model: string | null) => { calls.push(`model:${id}:${model}`); },
    sendMessage: async (id: string, text: string) => { calls.push(`send:${id}:${text}`); },
    reloadThreads: () => { calls.push("reload"); },
  };
  return { calls, io };
}

describe("chat model selection", () => {
  it("does not carry an old model name to another provider", () => {
    expect(splitModel("opencode-go/glm-5.3")).toEqual({ provider: "opencode-go", model: "glm-5.3" });
    expect(modelForProvider("claude-code", "opencode-go/glm-5.3")).toBe("");
    expect(modelForProvider("opencode-go", "opencode-go/glm-5.3")).toBe("glm-5.3");
    expect(completeModel("claude-code", "")).toBeNull();
    expect(completeModel("claude-code", "sonnet")).toBe("claude-code/sonnet");
  });

  it("shows the generating marker whenever any thread is still answering", () => {
    expect(hasGenerating([{ pending_job_id: null }, { pending_job_id: "j-1" }])).toBe(true);
    expect(hasGenerating([{ pending_job_id: null }])).toBe(false);
    expect(hasGenerating([])).toBe(false);
  });

  it("ignores an incomplete provider-only choice", async () => {
    const { calls, io } = harness();
    const chat = new ChatCoordinator(io);
    await chat.saveModel("claude-code", "");
    expect(calls).toEqual([]);
  });

  it("creates one thread and waits for the typed model before sending", async () => {
    const { calls, io } = harness();
    const chat = new ChatCoordinator(io);
    const saving = chat.saveModel("claude-code", "sonnet");
    const sending = chat.send("hola", {
      provider: "claude-code", model: "sonnet", savedModel: null, defaultModel: "opencode-go/glm-5.3",
    });
    await Promise.all([saving, sending]);
    expect(calls.filter((call) => call === "create")).toHaveLength(1);
    expect(calls.indexOf("model:c-1:claude-code/sonnet")).toBeLessThan(calls.indexOf("send:c-1:hola"));
    expect(calls.filter((call) => call.startsWith("send:"))).toEqual(["send:c-1:hola"]);
  });

  it("keeps a model save on the thread selected at click time even if the user switches mid-save", async () => {
    const { calls, io } = harness();
    const chat = new ChatCoordinator(io, "c-a");
    const saving = chat.saveModel("claude-code", "sonnet");
    chat.setCurrent("c-b");
    await saving;
    expect(calls).toContain("model:c-a:claude-code/sonnet");
    expect(calls).not.toContain("model:c-b:claude-code/sonnet");
    const sending = chat.saveModel("claude-code", "haiku");
    chat.setCurrent("c-a");
    await sending;
    expect(calls).toContain("model:c-b:claude-code/haiku");
    expect(calls).not.toContain("model:c-a:claude-code/haiku");
  });

  it("creates a thread inside the queue for a null click, not on the conversation switched to meanwhile", async () => {
    const { calls, io } = harness();
    const chat = new ChatCoordinator(io, null);
    const saving = chat.saveModel("claude-code", "sonnet");
    chat.setCurrent("c-b");
    await saving;
    expect(calls.filter((call) => call === "create")).toHaveLength(1);
    expect(calls).toContain("model:c-1:claude-code/sonnet");
    expect(calls).not.toContain("model:c-b:claude-code/sonnet");
  });

  it("also creates one thread when typing a model and sending without a blur first", async () => {
    const { calls, io } = harness();
    const chat = new ChatCoordinator(io);
    const sending = chat.send("hola", {
      provider: "claude-code", model: "sonnet", savedModel: null, defaultModel: "opencode-go/glm-5.3",
    });
    await sending;
    expect(calls.filter((call) => call === "create")).toHaveLength(1);
    expect(calls.indexOf("model:c-1:claude-code/sonnet")).toBeLessThan(calls.indexOf("send:c-1:hola"));
  });
});
