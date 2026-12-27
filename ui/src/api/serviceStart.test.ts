import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "./transport";
import { SERVICE_START_MESSAGE, ServiceStarter, START_IDLE, START_TIMEOUT_MS } from "./serviceStart";

function deferred() {
  let resolve!: () => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<void>((ok, fail) => { resolve = ok; reject = fail; });
  return { promise, resolve, reject };
}

const flush = async () => { await Promise.resolve(); };

describe("service start button state", () => {
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => { vi.useRealTimers(); });

  it("stays starting after success, ignores more clicks, and clears when connected", async () => {
    const pending = deferred();
    const startService = vi.fn(() => pending.promise);
    const starter = new ServiceStarter(startService);
    void starter.start();
    void starter.start();
    expect(startService).toHaveBeenCalledTimes(1);
    expect(starter.getState()).toEqual({ starting: true, error: null });
    pending.resolve();
    await flush();
    expect(starter.getState()).toEqual({ starting: true, error: null });
    starter.connected();
    expect(starter.getState()).toEqual(START_IDLE);
    vi.advanceTimersByTime(START_TIMEOUT_MS);
    expect(starter.getState()).toEqual(START_IDLE);
  });

  it("shows the rejected start error and stops the timer", async () => {
    const pending = deferred();
    const starter = new ServiceStarter(() => pending.promise);
    void starter.start();
    const failure = new ApiError("SERVICE_START", {}, SERVICE_START_MESSAGE);
    pending.reject(failure);
    await flush();
    expect(starter.getState()).toEqual({ starting: false, error: failure });
    vi.advanceTimersByTime(START_TIMEOUT_MS * 2);
    expect(starter.getState()).toEqual({ starting: false, error: failure });
  });

  it("times out after 30 s of silence with the two commands and enables the button", async () => {
    const pending = deferred();
    const startService = vi.fn(() => pending.promise);
    const starter = new ServiceStarter(startService);
    void starter.start();
    vi.advanceTimersByTime(START_TIMEOUT_MS - 1);
    expect(starter.getState().starting).toBe(true);
    vi.advanceTimersByTime(1);
    expect(starter.getState().starting).toBe(false);
    expect(starter.getState().error?.kind).toBe("SERVICE_START");
    expect(starter.getState().error?.message).toBe(SERVICE_START_MESSAGE);
    expect(starter.getState().error?.message).toContain("journalctl --user -u factory-graph.service");
    expect(starter.getState().error?.message).toContain("systemctl --user reset-failed factory-graph.service");
    void starter.start();
    await flush();
    expect(startService).toHaveBeenCalledTimes(2);
    expect(starter.getState()).toEqual({ starting: true, error: null });
  });

  it("clears the timeout error when the connection arrives later", async () => {
    const pending = deferred();
    const starter = new ServiceStarter(() => pending.promise);
    void starter.start();
    vi.advanceTimersByTime(START_TIMEOUT_MS);
    expect(starter.getState().error?.kind).toBe("SERVICE_START");
    starter.connected();
    expect(starter.getState()).toEqual(START_IDLE);
  });

  it("cancels the timer and ignores updates after unmounting", async () => {
    const pending = deferred();
    const starter = new ServiceStarter(() => pending.promise);
    const listener = vi.fn();
    starter.subscribe(listener);
    void starter.start();
    vi.advanceTimersByTime(START_TIMEOUT_MS / 2);
    const calls = listener.mock.calls.length;
    starter.dispose();
    vi.advanceTimersByTime(START_TIMEOUT_MS * 2);
    pending.resolve();
    await flush();
    expect(listener).toHaveBeenCalledTimes(calls);
    expect(starter.getState().error).toBeNull();
  });
});
