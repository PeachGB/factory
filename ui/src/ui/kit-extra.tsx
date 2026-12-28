import { useEffect, useState, type ReactNode } from "react";
import type { ApiError } from "../api/transport";
import type { Query } from "../api/client";
import { useText } from "../text";
import { Icon } from "./Icon";
import { Button } from "./kit";

export function ErrorNote({ error, retry }: { error: ApiError | null; retry?: () => void }) {
  const { t, errorText } = useText();
  if (!error) return null;
  return <div className="notice notice-bad" role="alert"><Icon name="warn" /><span className="grow wrap-anywhere">{errorText(error)}</span>{retry && <Button small onClick={retry}>{t("retry")}</Button>}</div>;
}

/** Loading and failure of one query. A reload that fails keeps the data on screen and adds the note. */
export function Loaded<T>({ query, children, lines = 3 }: { query: Query<T>; children: (data: T) => ReactNode; lines?: number }) {
  if (query.data === undefined) return query.error ? <ErrorNote error={query.error} retry={query.reload} /> : <Skeleton lines={lines} />;
  return <>{query.error && <ErrorNote error={query.error} retry={query.reload} />}{children(query.data)}</>;
}

export function Skeleton({ lines = 3 }: { lines?: number }) {
  const { t } = useText();
  return <div className="skeleton" role="status" aria-label={t("loading")}>{Array.from({ length: lines }, (_, i) => <span key={i} />)}</div>;
}

/** A clock for "hace 3 min" texts: one timer for each screen that shows them. */
export function useNow(everyMs = 1000): number {
  const [now, setNow] = useState(Date.now);
  useEffect(() => { const t = setInterval(() => setNow(Date.now()), everyMs); return () => clearInterval(t); }, [everyMs]);
  return now;
}

/** Asks once more, in place, before something that cannot be undone. */
export function Confirm({ label, ask, onYes, busy, kind = "danger", small }: { label: string; ask: string; onYes: () => void; busy?: boolean; kind?: "danger" | "quiet"; small?: boolean }) {
  const { t } = useText();
  const [open, setOpen] = useState(false);
  if (!open) return <Button kind={kind} small={small} busy={busy} onClick={() => setOpen(true)}>{label}</Button>;
  return <span className="row"><span className="small">{ask}</span><Button kind="danger" small busy={busy} autoFocus onClick={() => { setOpen(false); onYes(); }}>{t("confirmYes", { label: label.toLowerCase() })}</Button><Button kind="quiet" small onClick={() => setOpen(false)}>{t("no")}</Button></span>;
}
