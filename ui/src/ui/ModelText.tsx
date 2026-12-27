import { useState } from "react";
import Markdown from "react-markdown";
import { transport } from "../api/client";
import { visible } from "../text/es";
import { Button, Dialog } from "./kit";

/** Markdown written by a model or a repository: no HTML, no images, and links show their address before they open. */
export function ModelText({ children }: { children: string }) {
  const [link, setLink] = useState<string | null>(null);
  return (
    <div className="prose">
      <Markdown
        skipHtml disallowedElements={["img"]}
        components={{
          a: ({ href, children: text }) => /^https?:\/\//.test(href ?? "")
            ? <a href="#" onClick={(e) => { e.preventDefault(); setLink(href!); }}>{text}</a> : <span>{text}</span>,
        }}
      >{children}</Markdown>
      {link && (
        <Dialog title="¿Abrir este link?" onClose={() => setLink(null)} footer={<>
          <Button onClick={() => setLink(null)}>No abrir</Button>
          <Button kind="primary" onClick={() => { void transport.openLink(link).catch(() => {}); setLink(null); }}>Abrir en el navegador</Button>
        </>}>
          <p>Lo escribió un modelo. Va a esta dirección:</p>
          <pre className="well wrap-anywhere" style={{ whiteSpace: "pre-wrap" }}>{visible(link)}</pre>
        </Dialog>
      )}
    </div>
  );
}
