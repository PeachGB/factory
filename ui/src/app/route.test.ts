import { afterEach, describe, expect, it, vi } from "vitest";
import { parse, recoverToStart } from "./route";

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
});
