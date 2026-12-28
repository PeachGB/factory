import { chromium } from "playwright-core";
/** Opens the system Chromium with one page and collects everything the page reports as an error. */
export async function open(viewport, theme = "light") {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM ?? "/usr/bin/chromium" });
  const page = await browser.newPage({ viewport });
  const errors = [];
  page.setDefaultTimeout(10000);
  page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
  page.on("pageerror", (e) => errors.push(e.message));
  await page.addInitScript((t) => { localStorage.setItem("theme", t); localStorage.setItem("lang", "es"); }, theme);
  return { page, errors, close: () => browser.close() };
}
