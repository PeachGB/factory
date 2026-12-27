import { useCallback, useEffect, useRef, useState } from "react";
import { transport, useBridge } from "./client";
import { toApiError, type ApiError } from "./transport";

export type StartState = { starting: boolean; error: ApiError | null };
export const START_IDLE: StartState = { starting: false, error: null };

export type StartEvent = "click" | "resolved" | "rejected" | "connected";

/** State of the start button: busy until the service connects or the start command fails. */
export function startTransition(state: StartState, event: StartEvent, error: ApiError | null = null): StartState {
  switch (event) {
    case "click":
      return state.starting ? state : { starting: true, error: null };
    case "resolved":
      return state;
    case "rejected":
      return state.starting ? { starting: false, error } : state;
    case "connected":
      return state.starting ? START_IDLE : state;
  }
}

export function useServiceStart() {
  const bridge = useBridge();
  const [state, setState] = useState<StartState>(START_IDLE);
  const starting = useRef(false);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, []);
  useEffect(() => {
    if (!bridge.connected || !starting.current) return;
    starting.current = false;
    if (alive.current) setState((current) => startTransition(current, "connected"));
  }, [bridge.connected]);
  const start = useCallback(async () => {
    if (starting.current || bridge.connected) return;
    starting.current = true;
    setState((current) => startTransition(current, "click"));
    try {
      await transport.startService();
      if (alive.current) setState((current) => startTransition(current, "resolved"));
    } catch (reason) {
      if (!starting.current) return;
      starting.current = false;
      if (alive.current) setState((current) => startTransition(current, "rejected", toApiError(reason)));
    }
  }, [bridge.connected]);
  return { starting: state.starting, error: state.error, start };
}
