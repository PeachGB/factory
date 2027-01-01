import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { Ticket } from "../../api/types.gen";
import { PlanApproval, readPlan } from "./PlanApproval";

const plan = { reason: "Una app de notas", checks: ["make test"], tickets: [{ title: "Esqueleto", details: "Crear la app", acceptance: ["Arranca"] }, { title: "Guardar", details: "", acceptance: [] }] };

describe("the list of a plan", () => {
  it("shows every ticket, the checks and one button for all", () => {
    const ticket = { id: "t-1", question: { interrupt_id: "i", kind: "approval", question: "", context: { tree: "a", plan } } } as unknown as Ticket;
    const html = renderToStaticMarkup(<PlanApproval ticket={ticket} manual={false} />);
    expect(html).not.toMatch(/manual/);
    expect(renderToStaticMarkup(<PlanApproval ticket={ticket} manual />)).toMatch(/manual/);
    for (const text of ["Una app de notas", "Esqueleto", "Arranca", "Guardar", "make test"]) expect(html).toContain(text);
    expect(html).toMatch(/2 tickets/);
  });
  it("leaves the approval of a result alone", () => {
    expect(readPlan({ tree: "a", files: [] })).toBeNull();
    expect(readPlan(null)).toBeNull();
    expect(readPlan({ plan: { tickets: [null, { title: 3 }, { title: "x" }] } })?.tickets).toHaveLength(1);
  });
});
