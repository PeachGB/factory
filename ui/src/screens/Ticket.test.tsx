import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { Project, Ticket as TicketDoc } from "../api/types.gen";
import { setLang } from "../text";
import { Done, late, splitChildren, splitReason } from "./Ticket";

const project = {
  doc: { id: "demo", name: "Demo" },
} as unknown as Project;

const splitTicket = {
  id: "t-parent",
  project_id: "demo",
  title: "Tarea grande",
  kind: "work",
  template: "feature",
  priority: "normal",
  state: "split",
  phase: "subdivide",
  start: "auto",
  created_at: "2026-12-30T00:00:00.000000+00:00",
  updated_at: "2026-12-30T00:00:00.000000+00:00",
  details: "",
  fields: {},
  assumptions: [],
  plan_assumptions: [],
  checks: [],
  changes: [],
  generation: 2,
  attempts: 1,
  repairs: [],
  result: {
    status: "split",
    reason: "Son dos entregables <independientes>",
    children: [
      { id: "t-child-1", title: "Parte 1 <uno>" },
      { id: "t-child-2", title: "Parte 2" },
    ],
  },
} as unknown as TicketDoc;

describe("split ticket view", () => {
  it("reads children and the reason safely from the stored result", () => {
    expect(splitChildren(splitTicket.result)).toEqual([
      { id: "t-child-1", title: "Parte 1 <uno>" },
      { id: "t-child-2", title: "Parte 2" },
    ]);
    expect(splitReason(splitTicket.result)).toBe("Son dos entregables <independientes>");
    expect(splitChildren({ children: [{ id: "t-1" }, { title: "bad" }, null] })).toEqual([
      { id: "t-1", title: "t-1" },
    ]);
    expect(splitChildren(null)).toEqual([]);
    expect(splitReason({})).toBeNull();
  });

  it("renders the split done notice with the reason and linked children", () => {
    setLang("es");
    const html = renderToStaticMarkup(createElement(Done, { ticket: splitTicket, project }));
    expect(html).toContain("Se partió en 2 subtickets");
    expect(html).toContain("Motivo: Son dos entregables &lt;independientes&gt;");
    expect(html).toContain("Parte 1 &lt;uno&gt;");
    expect(html).toContain("t-child-1");
    expect(html).toContain("#/p/demo/t/t-child-2");
    expect(html).toContain("Parte 2");
  });

  it("renders the split done notice in English", () => {
    setLang("en");
    const html = renderToStaticMarkup(createElement(Done, { ticket: splitTicket, project }));
    expect(html).toContain("Split into 2 subtickets");
    expect(html).toContain("Reason: Son dos entregables &lt;independientes&gt;");
    setLang("es");
  });

  it("treats a split ticket as finished for late changes", () => {
    expect(late({ state: "split", stage: null })).toBe(true);
    expect(late({ state: "done", stage: null })).toBe(true);
    expect(late({ state: "running", stage: "integrate" })).toBe(true);
    expect(late({ state: "queued", stage: null })).toBe(false);
  });
});
