import { useCallback, useEffect, useRef, useState } from "react";
import { transport, useBridge } from "./client";
import { ApiError, toApiError } from "./transport";
import { getLang } from "../text";

export type StartState = { starting: boolean; error: ApiError | null };
export const START_IDLE: StartState = { starting: false, error: null };
export const START_TIMEOUT_MS = 30_000;
export const SERVICE_START_MESSAGE = "El servicio no pudo arrancar. Para ver por qué, corré journalctl --user -u factory-graph.service. Antes de intentar de nuevo, corré systemctl --user reset-failed factory-graph.service.";

export type StartEvent = "click" | "resolved" | "rejected" | "timeout" | "connected";

/** State of the start button: busy until the service connects, the command fails, or the limit expires. */
export function startTransition(state: StartState, event: StartEvent, error: ApiError | null = null): StartState {
  switch (event) {
    case "click":
      return state.starting ? state : { starting: true, error: null };
    case "resolved":
      return state;
    case "rejected":
      return state.starting ? { starting: false, error } : state;
    case "timeout":
      return state.starting ? { starting: false, error: new ApiError("SERVICE_START", {}, SERVICE_START_MESSAGE) } : state;
    case "connected":
      return state.starting || state.error ? START_IDLE : state;
  }
}

/** Timer, transport call and state, kept outside React so it can be exercised with fake timers. */
export class ServiceStarter {
  private state: StartState = START_IDLE;
  private readonly listeners = new Set<() => void>();
  private timer: ReturnType<typeof setTimeout> | null = null;
  private active = false;
  private disposed = false;

  constructor(
    private readonly startService: () => Promise<void>,
    private readonly timeoutMs: number = START_TIMEOUT_MS,
  ) {}

  getState = (): StartState => this.state;

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  private update(next: StartState) {
    if (next === this.state || this.disposed) return;
    this.state = next;
    for (const listener of this.listeners) listener();
  }

  private clearTimer() {
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
  }

  connected() {
    if (this.disposed) return;
    this.clearTimer();
    this.active = false;
    this.update(startTransition(this.state, "connected"));
  }

  async start(): Promise<void> {
    if (this.disposed || this.active || this.state.starting) return;
    this.active = true;
    this.update(startTransition(this.state, "click"));
    this.clearTimer();
    this.timer = setTimeout(() => {
      this.timer = null;
      if (this.disposed || !this.active) return;
      this.active = false;
      this.update(startTransition(this.state, "timeout"));
    }, this.timeoutMs);
    try {
      await this.startService();
      if (!this.disposed) this.update(startTransition(this.state, "resolved"));
    } catch (reason) {
      if (this.disposed || !this.active) return;
      this.active = false;
      this.clearTimer();
      this.update(startTransition(this.state, "rejected", toApiError(reason)));
    }
  }

  dispose() {
    this.disposed = true;
    this.active = false;
    this.clearTimer();
    this.listeners.clear();
  }
}

export function useServiceStart() {
  const bridge = useBridge();
  const starterRef = useRef<ServiceStarter | null>(null);
  const [state, setState] = useState<StartState>(START_IDLE);
  useEffect(() => {
    const starter = new ServiceStarter(() => transport.startService(getLang()));
    starterRef.current = starter;
    setState(starter.getState());
    const off = starter.subscribe(() => setState(starter.getState()));
    return () => {
      off();
      starter.dispose();
      if (starterRef.current === starter) starterRef.current = null;
    };
  }, []);
  useEffect(() => {
    if (bridge.connected) starterRef.current?.connected();
  }, [bridge.connected]);
  const start = useCallback(async () => {
    if (bridge.connected) return;
    await starterRef.current?.start();
  }, [bridge.connected]);
  return { starting: state.starting, error: state.error, start };
}
