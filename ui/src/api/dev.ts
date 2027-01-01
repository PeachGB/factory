import type { Batch, BridgeState, Transport } from "./transport";

/** Browser transport for `pnpm dev`: talks to dev/bridge.ts. Never part of a build. */
const token = document.querySelector<HTMLMetaElement>("meta[name=factory-dev-token]")?.content ?? "";
const post = (path: string, body: unknown, signal?: AbortSignal) =>
  fetch(`/__factory/${path}`, { method: "POST", headers: { "content-type": "application/json", "x-factory-token": token }, body: JSON.stringify(body), signal });

async function answer(path: string, body: unknown): Promise<unknown> {
  const reply = (await (await post(path, body)).json()) as { result?: unknown; error?: unknown };
  if (reply.error) throw reply.error;
  return reply.result;
}

export const devTransport: Transport = {
  call: (method, params) => answer("rpc", { method, params }),
  async subscribe(filter, onBatch) {
    const abort = new AbortController();
    const response = await post("events", filter, abort.signal);
    const reader = response.body!.pipeThrough(new TextDecoderStream()).getReader();
    void (async () => {
      let rest = "";
      for (;;) {
        const { done, value } = await reader.read();
        if (done) return;
        const lines = (rest + value).split("\n");
        rest = lines.pop()!;
        for (const line of lines) if (line) onBatch(JSON.parse(line) as Batch);
      }
    })().catch(() => {});
    return () => abort.abort();
  },
  onState(listener) {
    const ask = () => void answer("state", {}).then((s) => listener(s as BridgeState), () => listener({ connected: false }));
    ask();
    const timer = setInterval(ask, 1000);
    return () => clearInterval(timer);
  },
  async openFolder(kind, id) { console.info("open folder", kind, id); },
  async openLink(url) { console.info("open link", url); },
  async pickRepo(_language, forLocation) { return localStorage.getItem(forLocation ? "dev.pickLocation" : "dev.pickRepo"); },
  async pickImport(_language) { return localStorage.getItem("dev.pickImport"); },
  async saveExport(kind, id, _language) { console.info("export", kind, id); return true; },
  async startService(_language) {},
};
