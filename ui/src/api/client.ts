import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import type { Event } from "./types.gen";
import { tauriTransport } from "./tauri";
import { toApiError, type ApiError, type BridgeState, type Method, type Params, type Result, type Transport } from "./transport";

// The dev transport is imported dynamically so that a production bundle does not contain it.
export let transport: Transport = tauriTransport;
export async function chooseTransport() {
  if (import.meta.env.DEV && !("__TAURI_INTERNALS__" in window)) transport = (await import("./dev")).devTransport;
}

export async function call<M extends Method>(method: M, params: Params<M>): Promise<Result<M>> {
  try {
    return (await transport.call(method, params)) as Result<M>;
  } catch (reason) {
    throw toApiError(reason);
  }
}

/** Everything the lists need. The noisy kinds (tool, text, usage) are read only by the screen that shows them. */
const SUMMARY_KINDS = [
  "created", "claimed", "needs_you", "answered", "released", "done", "split", "split_requested", "failed", "cancelled",
  "cancel_requested", "new_generation", "secure_error", "stage", "run_started", "run_finished", "run_model", "checks",
  "change", "project", "document", "settings", "job", "chat", "merge", "try", "notice", "retried", "priority",
  "started", "interrupted", "warning", "turn_continued",
];

type Listener = (events: Event[]) => void;
const listeners = new Set<Listener>();
let bridge: BridgeState & { ready: boolean } = { connected: false, ready: false };
const watchers = new Set<() => void>();
const setBridge = (next: typeof bridge) => { bridge = next; for (const w of watchers) w(); };

export function startEvents() {
  let subscribed = false;
  transport.onState((state) => {
    if (!state.connected) return setBridge({ ...state, ready: false });
    if (subscribed) return bridge.ready || setBridge({ ...state, ready: true });
    subscribed = true;
    // Screens render only after this subscription exists, so nothing can change unseen after their first read.
    transport.subscribe({ kinds: SUMMARY_KINDS }, (batch) => { for (const l of listeners) l(batch.events); })
      .then(() => setBridge({ ...state, ready: true }), () => { subscribed = false; });
  });
}

export function useBridge() {
  return useSyncExternalStore((cb) => { watchers.add(cb); return () => watchers.delete(cb); }, () => bridge);
}

export function useEvents(listener: Listener) {
  const latest = useRef(listener);
  latest.current = listener;
  useEffect(() => {
    const own: Listener = (events) => latest.current(events);
    listeners.add(own);
    return () => { listeners.delete(own); };
  }, []);
}

export type Query<T> = { data: T | undefined; error: ApiError | null; loading: boolean; reload: () => void };

/**
 * Reads a method and reads it again when an event that matters arrives. `params: null` waits. Reloads are joined: at most
 * one is running and one is waiting, however many events come.
 */
export function useQuery<M extends Method>(method: M, params: Params<M> | null, matters: (event: Event) => boolean = () => false): Query<Result<M>> {
  const key = params === null ? null : JSON.stringify(params);
  const [state, setState] = useState<{ key: string | null; data?: Result<M>; error: ApiError | null }>({ key: null, error: null });
  const run = useRef({ busy: false, again: false, key });
  run.current.key = key;

  const load = useCallback(async () => {
    const now = run.current;
    if (now.busy) { now.again = true; return; }
    now.busy = true;
    do {
      now.again = false;
      const asked = now.key;
      if (asked === null) break;
      try {
        const data = await call(method, JSON.parse(asked) as Params<M>);
        if (now.key === asked) setState({ key: asked, data, error: null });
      } catch (reason) {
        if (now.key === asked) setState((old) => ({ key: asked, data: old.key === asked ? old.data : undefined, error: toApiError(reason) }));
      }
      if (now.key !== asked) now.again = true;
    } while (now.again);
    now.busy = false;
  }, [method]);

  useEffect(() => { if (key !== null) void load(); }, [key, load]);
  const { connected } = useBridge();
  const wasConnected = useRef(connected);
  useEffect(() => {
    const before = wasConnected.current;
    wasConnected.current = connected;
    if (connected && !before && key !== null) void load();
  }, [connected, key, load]);
  useEvents((events) => { if (key !== null && events.some(matters)) void load(); });
  const fresh = state.key === key;
  return { data: fresh ? state.data : undefined, error: fresh ? state.error : null, loading: key !== null && !fresh, reload: load };
}

/** Runs one action at a time and keeps its error next to the button that caused it. */
export function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  const run = useCallback(async (work: () => Promise<unknown>): Promise<boolean> => {
    setBusy(true);
    setError(null);
    try {
      await work();
      return true;
    } catch (reason) {
      if (alive.current) setError(toApiError(reason));
      return false;
    } finally {
      if (alive.current) setBusy(false);
    }
  }, []);
  return { busy, error, run, clear: () => setError(null) };
}
