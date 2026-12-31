import { useEffect, useMemo, useState } from "react";
import { useQuery } from "../../api/client";
import type { Ticket } from "../../api/types.gen";
import { useText, visible } from "../../text";
import { Empty } from "../../ui/kit";
import { Loaded } from "../../ui/kit-extra";

const PAGE = 200_000;
const REFRESH_MS = 10_000;

export function DiffView({ ticket }: { ticket: Ticket }) {
  const { t } = useText();
  const [path, setPath] = useState<string | null>(null);
  const query = useQuery("ticket.diff", { id: ticket.id, path, offset: 0, limit: PAGE }, (e) => e.ticket_id === ticket.id && (e.kind === "run_finished" || e.kind === "checks"));
  // An agent at work gives no event for each file it changes.
  const { reload } = query;
  const running = ticket.state === "running";
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(reload, REFRESH_MS);
    return () => clearInterval(timer);
  }, [running, reload]);
  const [files, setFiles] = useState<string[]>([]);
  // The list of files stays while one of them is being read.
  if (query.data && !path && query.data.files !== files && query.data.files.join() !== files.join()) setFiles(query.data.files);
  const noneYet = <Empty title={t("diffEmptyTitle")}><p>{t("diffEmptyBody")}</p></Empty>;
  if (!query.data && query.error?.kind === "NOT_FOUND") return <div className="diff">{noneYet}</div>;
  return (
    <div className="diff">
      <Loaded query={query} lines={6}>{(data) => (data.total === 0 && !path ? noneYet : <>
        <nav className="diff-files" aria-label={t("diffFilesAria")}>
          <button type="button" aria-pressed={path === null} onClick={() => setPath(null)}>{`${files.length} ${files.length === 1 ? t("needsYouFilesOne") : t("needsYouFilesMany")}`}</button>
          {files.map((f) => <button key={f} type="button" aria-pressed={f === path} className="mono" title={visible(f)} onClick={() => setPath(f)}>{visible(f)}</button>)}
        </nav>
        <div className="grow stack">
          <Lines text={data.text} />
          {data.truncated && <p className="muted">{t("diffTruncated")}</p>}
        </div>
      </>)}</Loaded>
    </div>
  );
}

export function Lines({ text }: { text: string }) {
  const lines = useMemo(() => text.replace(/\n$/, "").split("\n"), [text]);
  return (
    <pre className="diff-text">
      {lines.map((line, i) => {
        const kind = line.startsWith("diff ") ? "file" : /^(index|---|\+\+\+|new file|deleted file|similarity|rename) ?/.test(line) ? "meta" : line.startsWith("@@") ? "hunk" : line[0] === "+" ? "add" : line[0] === "-" ? "del" : "same";
        return <span key={i} className={`d-${kind}`}>{visible(line) || " "}{"\n"}</span>;
      })}
    </pre>
  );
}
