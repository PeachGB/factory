import type { Event, Methods } from "./types.gen";

export type Method = keyof Methods;
export type Params<M extends Method> = Methods[M]["params"];
export type Result<M extends Method> = Methods[M]["result"];
export type Batch = { events: Event[]; cursor: number };
export type BridgeState = { connected: boolean; hello?: { version: string; pid: number; cursor: number }; error?: string };
export type EventFilter = { cursor?: number; ticket_id?: string; project_id?: string; kinds?: string[] };

export class ApiError extends Error {
  constructor(readonly kind: string, readonly data: Record<string, unknown>, message: string) {
    super(message);
  }
}

/** Both transports reject with the error object of the API; everything else is a bug on our side. */
export function toApiError(reason: unknown): ApiError {
  if (reason instanceof ApiError) return reason;
  const raw = reason as { message?: unknown; data?: Record<string, unknown> } | null;
  const data = raw?.data && typeof raw.data === "object" ? raw.data : {};
  return new ApiError(typeof data.kind === "string" ? data.kind : "INTERNAL", data, String(raw?.message ?? reason));
}

export interface Transport {
  call(method: string, params: unknown): Promise<unknown>;
  /** Resolves when the service accepted it; events of a lost connection are delivered after it returns. */
  subscribe(filter: EventFilter, onBatch: (batch: Batch) => void): Promise<() => void>;
  onState(listener: (state: BridgeState) => void): () => void;
  openFolder(kind: "repo" | "integration" | "try", id: string): Promise<void>;
  openLink(url: string): Promise<void>;
  /** A folder; `forLocation` titles the dialog for the place of a new project. */
  pickRepo(language?: string, forLocation?: boolean): Promise<string | null>;
  pickImport(language?: string): Promise<string | null>;
  saveExport(kind: "pipeline" | "agent", id: string, language?: string): Promise<boolean>;
  startService(language?: string): Promise<void>;
}
