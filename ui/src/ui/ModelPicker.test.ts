import { describe, expect, it } from "vitest";
import type { ProviderModelsResult } from "../api/types.gen";
import { MODEL_REF, pickerOptions } from "./ModelPicker";

const result = (models: { id: string; detail?: string | null }[], extra: Partial<ProviderModelsResult> = {}): ProviderModelsResult => ({
  models: models.map((model) => ({ id: model.id, detail: model.detail ?? null })),
  source: "live",
  truncated: false,
  fetched_at: "2026-12-28T12:00:00Z",
  problem: null,
  ...extra,
});

describe("model picker options", () => {
  it("filters by every word across id, short name and detail, ignoring case", () => {
    const data = result([
      { id: "claude-opus-5-6", detail: "Claude Opus" },
      { id: "gpt-5.1" },
      { id: "text-embedding-3-large", detail: "Embedding" },
    ]);
    const found = pickerOptions({ provider: "p", kind: "openai", valueModel: "", query: "OPUS claude", result: data }).options;
    expect(found.map((option) => (option.kind === "model" ? option.id : option.kind))).toEqual(["claude-opus-5-6"]);
    const byName = pickerOptions({ provider: "p", kind: "openai", valueModel: "", query: "5.6", result: data }).options;
    expect(byName.some((option) => option.kind === "model" && option.id === "claude-opus-5-6")).toBe(true);
    const byDetail = pickerOptions({ provider: "p", kind: "openai", valueModel: "", query: "embedding", result: data }).options;
    expect(byDetail.some((option) => option.kind === "model" && option.id === "text-embedding-3-large")).toBe(true);
    const none = pickerOptions({ provider: "p", kind: "openai", valueModel: "", query: "zz-unknown", result: data }).options;
    expect(none.some((option) => option.kind === "model")).toBe(false);
    expect(none.at(-1)).toEqual({ kind: "use", text: "zz-unknown" });
  });

  it("sorts openai alphabetical and keeps other providers in service order", () => {
    const data = result([{ id: "z-model" }, { id: "a-model" }]);
    const openai = pickerOptions({ provider: "p", kind: "openai", valueModel: "", query: "", result: data }).options;
    expect(openai.map((option) => (option.kind === "model" ? option.id : ""))).toEqual(["a-model", "z-model"]);
    const received = pickerOptions({ provider: "p", kind: "anthropic", valueModel: "", query: "", result: data }).options;
    expect(received.map((option) => (option.kind === "model" ? option.id : ""))).toEqual(["z-model", "a-model"]);
  });

  it("caps the list at 200 rows and reports the rest", () => {
    const data = result(Array.from({ length: 230 }, (_, index) => ({ id: `model-${String(index).padStart(3, "0")}` })));
    const { options, more } = pickerOptions({ provider: "p", kind: "anthropic", valueModel: "", query: "", result: data });
    expect(options).toHaveLength(200);
    expect(more).toBe(30);
  });

  it("puts an unlisted saved value first, selected, without changing it", () => {
    const data = result([{ id: "gpt-5.1" }]);
    const { options } = pickerOptions({ provider: "p", kind: "openai", valueModel: "my-model", query: "", result: data });
    expect(options[0]).toEqual({ kind: "unlisted", id: "my-model" });
    expect(pickerOptions({ provider: "p", kind: "openai", valueModel: "gpt-5.1", query: "", result: data }).options[0])
      .toEqual({ kind: "model", id: "gpt-5.1", detail: null });
  });

  it("offers Use only for a valid ref that is not an exact model id", () => {
    expect(MODEL_REF.test("p/model")).toBe(true);
    expect(MODEL_REF.test("p/two words")).toBe(false);
    const data = result([{ id: "gpt-5.1" }]);
    const use = (query: string) => pickerOptions({ provider: "p", kind: "openai", valueModel: "", query, result: data }).options;
    expect(use("typed-model").at(-1)).toEqual({ kind: "use", text: "typed-model" });
    expect(use("gpt-5.1").some((option) => option.kind === "use")).toBe(false);
    expect(use("two words").some((option) => option.kind === "use")).toBe(false);
    expect(pickerOptions({ provider: "p", kind: "openai", valueModel: "", query: "typed-model", result: null }).options)
      .toEqual([{ kind: "use", text: "typed-model" }]);
  });

  it("leaves the raw use row last so Enter first picks a matching model", () => {
    const data = result([{ id: "gpt-5.1" }, { id: "gpt-5.2" }]);
    const { options } = pickerOptions({ provider: "p", kind: "openai", valueModel: "", query: "gpt", result: data });
    expect(options.map((option) => (option.kind === "model" ? option.id : option.kind))).toEqual(["gpt-5.1", "gpt-5.2", "use"]);
    expect(options.at(-1)).toEqual({ kind: "use", text: "gpt" });
  });
});
