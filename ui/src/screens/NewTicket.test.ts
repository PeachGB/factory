import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { setLang } from "../text";
import { ComplexitySuggestion } from "./NewTicket";

const render = (complexity?: { level: "small" | "medium" | "large"; why: string } | null) =>
  renderToStaticMarkup(createElement(ComplexitySuggestion, { complexity }));

describe("intake complexity suggestion", () => {
  it("shows the card with the agent's why only when large, in Spanish", () => {
    setLang("es");
    const html = render({ level: "large", why: "cli and API subsystems <both>" });
    expect(html).toContain("Puede que este pedido sea demasiado grande para un solo ticket.");
    expect(html).toContain("lo parte en subtickets automáticamente.");
    expect(html).toContain("cli and API subsystems &lt;both&gt;");
    expect(html).not.toContain("<button");
    setLang("es");
  });

  it("shows the card in English", () => {
    setLang("en");
    const html = render({ level: "large", why: "cli and API subsystems" });
    expect(html).toContain("This request may be too large for a single ticket.");
    expect(html).toContain("it splits it into subtickets automatically.");
    expect(html).toContain("cli and API subsystems");
    expect(html).not.toContain("<button");
    setLang("es");
  });

  it("renders nothing for medium, small or a missing estimate", () => {
    setLang("es");
    expect(render({ level: "medium", why: "two files" })).toBe("");
    expect(render({ level: "small", why: "one line" })).toBe("");
    expect(render(null)).toBe("");
    expect(render(undefined)).toBe("");
    setLang("en");
    expect(render({ level: "medium", why: "two files" })).toBe("");
    expect(render({ level: "small", why: "one line" })).toBe("");
    expect(render(null)).toBe("");
    expect(render(undefined)).toBe("");
    setLang("es");
  });
});
