import { useState } from "react";
import Markdown from "react-markdown";
import { transport } from "../api/client";
import { toApiError, type ApiError } from "../api/transport";
import { useText, visible } from "../text";
import { Button, Dialog } from "./kit";
import { ErrorNote } from "./kit-extra";

/** Markdown written by a model or a repository: no HTML, no images, and links show their address before they open. */
export function ModelText({ children }: { children: string }) {
  const { t } = useText();
  const [link, setLink] = useState<string | null>(null);
  const [failed, setFailed] = useState<ApiError | null>(null);
  const open = (url: string) => {
    void transport.openLink(url).then(() => setLink(null), (reason) => { setLink(null); setFailed(toApiError(reason)); });
  };
  return (
    <div className="prose">
      <Markdown
        skipHtml disallowedElements={["img"]}
        components={{
          a: ({ href, children: text }) => /^https?:\/\//.test(href ?? "")
            ? <a href="#" onClick={(e) => { e.preventDefault(); setFailed(null); setLink(href!); }}>{text}</a> : <span>{text}</span>,
        }}
      >{children}</Markdown>
      <ErrorNote error={failed} />
      {link && (
        <Dialog title={t("openLinkTitle")} onClose={() => setLink(null)} footer={<>
          <Button onClick={() => setLink(null)}>{t("doNotOpen")}</Button>
          <Button kind="primary" onClick={() => open(link)}>{t("openInBrowser")}</Button>
        </>}>
          <p>{t("openLinkBody")}</p>
          <pre className="well wrap-anywhere" style={{ whiteSpace: "pre-wrap" }}>{visible(link)}</pre>
        </Dialog>
      )}
    </div>
  );
}
