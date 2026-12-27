// Screenshot several routes in one browser: node e2e/shots.mjs BASE OUTDIR [light|dark] [WxH] name=#/route ...
import { open } from "./browser.mjs";
const [base, out, theme = "light", size = "1440x900", ...routes] = process.argv.slice(2);
const [width, height] = size.split("x").map(Number);
const { page, errors, close } = await open({ width, height }, theme);
await page.goto(base);
await page.waitForSelector(".shell, .gate button", { timeout: 15000 });
for (const route of routes) {
  const at = route.indexOf("=");
  await page.evaluate((hash) => { location.hash = hash; }, route.slice(at + 1));
  await page.waitForTimeout(900);
  await page.screenshot({ path: `${out}/${route.slice(0, at)}-${theme}-${width}.png` });
}
for (const e of errors) console.error("page error:", e);
await close();
