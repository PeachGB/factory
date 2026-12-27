import { randomBytes } from "node:crypto";
import { connect, type Socket } from "node:net";
import type { IncomingMessage, ServerResponse } from "node:http";
import type { Plugin } from "vite";

type Message = { id?: number; method?: string; result?: unknown; error?: unknown; params?: unknown };

/** One connection to the service, opened for each use: this is a test tool, not the product. */
class Client {
  private next = 1;
  private waiting = new Map<number, (m: Message) => void>();
  onBatch: (params: unknown) => void = () => {};
  private constructor(readonly socket: Socket) {
    let rest = "";
    socket.setEncoding("utf8");
    socket.on("data", (chunk: string) => {
      const lines = (rest + chunk).split("\n");
      rest = lines.pop()!;
      for (const line of lines) {
        const message = JSON.parse(line) as Message;
        if (message.method === "event.batch") this.onBatch(message.params);
        else if (message.id !== undefined) this.waiting.get(message.id)?.(message);
      }
    });
    socket.on("close", () => { for (const done of this.waiting.values()) done({ error: { message: "closed", data: { kind: "DISCONNECTED" } } }); });
  }
  static async open(path: string): Promise<{ client: Client; hello: unknown }> {
    const socket = connect(path);
    await new Promise<void>((ok, fail) => { socket.once("connect", ok); socket.once("error", fail); });
    const client = new Client(socket);
    socket.on("error", () => {});
    const { result } = await client.request("system.hello", { client: "dev", version: "0", notify: false });
    return { client, hello: result };
  }
  request(method: string, params: unknown): Promise<Message> {
    const id = this.next++;
    return new Promise((done) => {
      this.waiting.set(id, (m) => { this.waiting.delete(id); done(m); });
      this.socket.write(JSON.stringify({ jsonrpc: "2.0", id, method, params }) + "\n");
    });
  }
}

async function body(request: IncomingMessage): Promise<any> {
  const chunks: Buffer[] = [];
  for await (const chunk of request) chunks.push(chunk as Buffer);
  return JSON.parse(Buffer.concat(chunks).toString() || "{}");
}

/**
 * Forwards the browser to a service socket while developing. Only in `serve`, only on loopback (vite.config.ts), only with
 * the random token that this page carries, and never to the socket of the user's real service.
 */
export function factoryBridge(): Plugin {
  const path = process.env.FACTORY_GRAPH_DEV_SOCKET;
  const real = `${process.env.XDG_RUNTIME_DIR ?? ""}/factory-graph/api.sock`;
  const token = randomBytes(24).toString("hex");
  return {
    name: "factory-dev-bridge",
    apply: "serve",
    transformIndexHtml: () => [{ tag: "meta", attrs: { name: "factory-dev-token", content: token }, injectTo: "head" }],
    configureServer(server) {
      if (!path) { server.config.logger.warn("FACTORY_GRAPH_DEV_SOCKET is not set: the page will show a stopped service"); }
      if (path === real) throw new Error("refusing to expose the socket of the real service");
      let shared: Promise<{ client: Client; hello: unknown }> | null = null;
      const session = () => {
        if (!path) return Promise.reject(new Error("no socket"));
        shared ??= Client.open(path).then((s) => { s.client.socket.on("close", () => { shared = null; }); return s; });
        shared.catch(() => { shared = null; });
        return shared;
      };
      server.middlewares.use("/__factory", (request: IncomingMessage, response: ServerResponse) => {
        const send = (value: unknown) => { response.setHeader("content-type", "application/json"); response.end(JSON.stringify(value)); };
        void (async () => {
          if (request.method !== "POST" || request.headers["x-factory-token"] !== token) { response.statusCode = 403; return response.end(); }
          const input = await body(request);
          const what = request.url?.split("?")[0];
          if (what === "/state") {
            return send({ result: await session().then((s) => ({ connected: true, hello: s.hello }), () => ({ connected: false })) });
          }
          if (what === "/rpc") {
            const { client } = await session();
            const { result, error } = await client.request(input.method, input.params);
            return send({ result, error });
          }
          if (what === "/events") {
            const { client } = await Client.open(path!);
            response.on("close", () => client.socket.destroy());
            client.socket.on("close", () => response.end());
            client.onBatch = (params) => void response.write(JSON.stringify(params) + "\n");
            await client.request("event.subscribe", input);
            response.setHeader("content-type", "application/x-ndjson");
            return response.write("\n");
          }
          response.statusCode = 404;
          response.end();
        })().catch(() => send({ error: { message: "the service is not running", data: { kind: "DISCONNECTED" } } }));
      });
    },
  };
}
