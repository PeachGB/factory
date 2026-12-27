// Smoke check that the built bundle mounts: node e2e/mount.mjs (run `pnpm build` first).
// Serves ui/dist and stubs the Tauri IPC so a blank window or a module-load error fails loudly.
import { createServer } from "node:http";
import { readFile, stat } from "node:fs/promises";
import { extname, join, normalize, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { open } from "./browser.mjs";

const root = fileURLToPath(new URL("../dist", import.meta.url));
const types = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".woff2": "font/woff2", ".png": "image/png" };
const server = createServer(async (req, res) => {
  try {
    const raw = decodeURIComponent((req.url ?? "/").split("?")[0]);
    const name = raw === "/" ? "index.html" : raw.replace(/^\/+/, "");
    const file = normalize(join(root, name));
    if (!file.startsWith(root + sep) && file !== root) { res.writeHead(403).end(); return; }
    await stat(file);
    res.writeHead(200, { "content-type": types[extname(file)] ?? "application/octet-stream" });
    res.end(await readFile(file));
  } catch {
    res.writeHead(404).end();
  }
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
const { port } = server.address();
const { page, errors, close } = await open({ width: 1440, height: 900 });
try {
  await page.addInitScript(() => {
    let next = 1;
    const callbacks = new Map();
    window.__TAURI_INTERNALS__ = {
      transformCallback: (callback) => { const id = next++; callbacks.set(id, callback); return id; },
      invoke: async (cmd) => {
        if (cmd === "bridge_state") return { connected: false };
        if (cmd === "plugin:event|listen") return 1;
        if (cmd === "plugin:event|unlisten") return null;
        return null;
      },
    };
    window.__TAURI_EVENT_PLUGIN_INTERNALS__ = { unregisterListener: () => {} };
  });
  await page.goto(`http://127.0.0.1:${port}/`);
  await page.waitForSelector(".shell, .gate", { timeout: 15000 });
  const mounted = await page.evaluate(() => ({
    children: document.getElementById("root")?.childElementCount ?? 0,
    text: document.body.innerText.trim(),
  }));
  if (!mounted.children || !mounted.text) throw new Error("the built bundle mounted an empty page");
  if (errors.length) throw new Error("page errors: " + errors.join(" | "));
  console.log("built bundle mounts");
} catch (error) {
  if (errors.length) console.error("page errors:", errors);
  console.error(error);
  process.exitCode = 1;
} finally {
  await close();
  server.close();
}
