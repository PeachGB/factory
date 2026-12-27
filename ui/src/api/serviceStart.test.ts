import { describe, expect, it } from "vitest";
import { START_IDLE, startTransition } from "./serviceStart";
import { ApiError } from "./transport";

describe("service start button state", () => {
  it("ignores further clicks while starting", () => {
    const starting = startTransition(START_IDLE, "click");
    expect(starting).toEqual({ starting: true, error: null });
    expect(startTransition(starting, "click")).toBe(starting);
  });

  it("stays starting after the start command resolves until the service connects", () => {
    const starting = startTransition(START_IDLE, "click");
    expect(startTransition(starting, "resolved")).toBe(starting);
    expect(startTransition(starting, "connected")).toEqual(START_IDLE);
  });

  it("stops starting and keeps the error when start fails, and resets on retry", () => {
    const starting = startTransition(START_IDLE, "click");
    const failure = new ApiError("SERVICE_START", {}, "El servicio no pudo arrancar.");
    const failed = startTransition(starting, "rejected", failure);
    expect(failed).toEqual({ starting: false, error: failure });
    expect(startTransition(failed, "click")).toEqual({ starting: true, error: null });
  });
});
