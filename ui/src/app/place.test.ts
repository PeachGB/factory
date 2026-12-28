import { describe, expect, it } from "vitest";
import type { PipelineDoc, PipelineGetResult } from "../api/types.gen";
import { clearDraft, clearReturnPoint, draft, getReturnPoint, keepTyped, saveDraft, setReturnPoint, takeReturnPoint, typedText } from "./place";

const doc = (name: string) => ({ id: "p", name }) as unknown as PipelineDoc;
const base = (name: string) => ({ doc: doc(name), agents: {}, issues: [], hash: "h1", builtin: false }) as PipelineGetResult;

describe("pipeline drafts", () => {
  it("keeps a draft while edited and removes it when discarded or back to the base", () => {
    const b = base("Original");
    const edited = doc("Editado");
    const value = { base: b, doc: edited, past: [b.doc] };
    saveDraft("p", value);
    expect(draft("p")).toBe(value);
    expect(draft("other")).toBeUndefined();
    saveDraft("p", { ...value, doc: doc("Original") });
    expect(draft("p")).toBeUndefined();
    saveDraft("p", value);
    clearDraft("p");
    expect(draft("p")).toBeUndefined();
  });
});

describe("typed text", () => {
  it("belongs to one question and goes away when emptied", () => {
    keepTyped("t-1:q1:answer", "usar la segunda opción");
    expect(typedText("t-1:q1:answer")).toBe("usar la segunda opción");
    expect(typedText("t-1:q2:answer")).toBe("");
    keepTyped("t-1:q1:answer", "");
    expect(typedText("t-1:q1:answer")).toBe("");
  });
});

describe("return points", () => {
  it("remembers only the matching agent and consumes the view once", () => {
    clearReturnPoint();
    const point = { agent: "build", route: { at: "pipelines", pipeline: "default" } as const, view: { viewport: { x: 1, y: 2, zoom: 1 } } };
    setReturnPoint(point);
    expect(getReturnPoint("build")).toEqual(point);
    expect(getReturnPoint("review")).toBeNull();
    expect(takeReturnPoint("review")).toBeNull();
    expect(getReturnPoint("build")).toEqual(point);
    expect(takeReturnPoint("build")).toEqual(point);
    expect(getReturnPoint("build")).toBeNull();
  });

  it("clears any return point", () => {
    setReturnPoint({ agent: "build", route: { at: "agents" }, view: null });
    clearReturnPoint();
    expect(getReturnPoint()).toBeNull();
  });
});
