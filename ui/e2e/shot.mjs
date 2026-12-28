// Screenshot a page of the dev server with the system Chromium: node e2e/shot.mjs URL OUT [width] [height]
import { chromium } from "playwright-core";
const [url, out, w = 1440, h = 900] = process.argv.slice(2);
const browser = await chromium.launch({ executablePath: "/usr/bin/chromium" });
const page = await browser.newPage({ viewport: { width: +w, height: +h } });
await page.addInitScript(() => localStorage.setItem("lang", "es"));
page.on("console", (m) => m.type() === "error" && console.error("console:", m.text()));
page.on("pageerror", (e) => console.error("pageerror:", e.message));
await page.goto(url);
await page.waitForSelector(".shell, .gate button", { timeout: 15000 });
await page.screenshot({ path: out });
await browser.close();
