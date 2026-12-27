import { useMemo, useState } from "react";
import { useQuery } from "../../api/client";
import type { Ticket } from "../../api/types.gen";
import { plural, visible } from "../../text/es";
import { Empty } from "../../ui/kit";
import { Loaded } from "../../ui/kit-extra";

const PAGE = 200_000;

export function DiffView({ ticket }: { ticket: Ticket }) {
  const [path, setPath] = useState<string | null>(null);
  const query = useQuery("ticket.diff", { id: ticket.id, path, offset: 0, limit: PAGE }, (e) => e.ticket_id === ticket.id && (e.kind === "run_finished" || e.kind === "checks"));
  const [files, setFiles] = useState<string[]>([]);
  // The list of files stays while one of them is being read.
  if (query.data && !path && query.data.files !== files && query.data.files.join() !== files.join()) setFiles(query.data.files);
  const noneYet = <Empty title="Todavía no hay cambios"><p>Aparecen cuando el constructor toca el primer archivo.</p></Empty>;
  if (!query.data && query.error?.kind === "NOT_FOUND") return <div className="diff">{noneYet}</div>;
  return (
    <div className="diff">
      <Loaded query={query} lines={6}>{(data) => (data.total === 0 && !path ? noneYet : <>
        <nav className="diff-files" aria-label="Archivos cambiados">
          <button type="button" aria-pressed={path === null} onClick={() => setPath(null)}>{plural(files.length, "archivo", "archivos")}</button>
          {files.map((f) => <button key={f} type="button" aria-pressed={f === path} className="mono" title={visible(f)} onClick={() => setPath(f)}>{visible(f)}</button>)}
        </nav>
        <div className="grow stack">
          <Lines text={data.text} />
          {data.truncated && <p className="muted">El cambio es muy largo y se cortó acá. Elegí un archivo de la lista para verlo entero.</p>}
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
