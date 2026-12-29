import { describe, expect, it } from "vitest";
import { createText, type MessageKey } from "../text";
import { checksCard, outcomeForCard, outcomeKey } from "./Requests";

const copy: Record<"es" | "en", Partial<Record<MessageKey, string>>> = {
  es: {
    requestAuto: "El proyecto está en automático: al confirmar, empieza cuando le toque.",
    requestManual: "Al confirmar queda en la cola, sin empezar.",
    requestOutcomeApplied: "Al confirmar, se suma al trabajo de este ticket.",
    requestOutcomeRetry: "El ticket falló: el cambio se aplica cuando lo reintentes.",
    requestOutcomeAnswer: "El cambio se aplica después de que respondas la pregunta.",
    requestOutcomeApproval: "El resultado que espera tu aprobación no incluye este cambio. Si lo aprobás, el cambio se suma a este ticket, que vuelve a trabajar y te pide aprobación de nuevo.",
    requestOutcomeNew: "Ese ticket ya terminó o se está integrando: se crea uno nuevo.",
    requestOutcomeNewAuto: "Ese ticket ya terminó o se está integrando: se crea uno nuevo, que empieza solo.",
    requestOutcomeCancelled: "El ticket está cancelado: solo podés descartar el cambio.",
  },
  en: {
    requestAuto: "This project is automatic: once confirmed, it starts when its turn comes.",
    requestManual: "Once confirmed, it waits in the queue without starting.",
    requestOutcomeApplied: "Once confirmed, it is added to the work of this ticket.",
    requestOutcomeRetry: "The ticket failed: the change applies when you retry it.",
    requestOutcomeAnswer: "The change applies after you answer the question.",
    requestOutcomeApproval: "The result waiting for approval does not include this change. If you approve it, the change is added to this ticket, which goes back to work and asks for your approval again.",
    requestOutcomeNew: "That ticket is finished or being integrated: a new one is created.",
    requestOutcomeNewAuto: "That ticket is finished or being integrated: a new one is created and starts by itself.",
    requestOutcomeCancelled: "The ticket is cancelled: you can only discard the change.",
  },
};

describe("request outcome text", () => {
  const outcomes = ["applied", "on_retry", "after_answer", "after_approval", "new_ticket", "cancelled"] as const;

  it("covers all six outcomes in both modes and both languages", () => {
    for (const lang of ["es", "en"] as const) {
      const text = createText(lang);
      for (const mode of ["auto", "manual"] as const) {
        for (const outcome of outcomes) {
          const key = outcomeKey({ kind: "change", outcome }, mode);
          expect(key, `${lang} ${mode} ${outcome}`).not.toBeNull();
          const expectedKey = outcome === "new_ticket"
            ? mode === "auto" ? "requestOutcomeNewAuto" : "requestOutcomeNew"
            : `requestOutcome${{ applied: "Applied", on_retry: "Retry", after_answer: "Answer", after_approval: "Approval", cancelled: "Cancelled" }[outcome]}`;
          expect(key, `${lang} ${mode} ${outcome}`).toBe(expectedKey);
          expect(text.t(key!), `${lang} ${mode} ${outcome}`).toBe(copy[lang][key as MessageKey]);
        }
      }
    }
  });

  it("uses the automatic new-ticket copy when the target starts now", () => {
    expect(outcomeKey({ kind: "change", outcome: "new_ticket" }, "manual", "now")).toBe("requestOutcomeNewAuto");
    expect(outcomeKey({ kind: "change", outcome: "new_ticket" }, "manual", "auto")).toBe("requestOutcomeNew");
    expect(outcomeKey({ kind: "change", outcome: "new_ticket" }, "auto", "hold")).toBe("requestOutcomeNewAuto");
  });

  it("uses the project mode copy for new ticket requests", () => {
    for (const lang of ["es", "en"] as const) {
      const text = createText(lang);
      expect(outcomeKey({ kind: "ticket", outcome: null }, "auto")).toBe("requestAuto");
      expect(outcomeKey({ kind: "ticket", outcome: null }, "manual")).toBe("requestManual");
      expect(text.t(outcomeKey({ kind: "ticket", outcome: null }, "auto")!)).toBe(copy[lang].requestAuto);
      expect(text.t(outcomeKey({ kind: "ticket", outcome: null }, "manual")!)).toBe(copy[lang].requestManual);
    }
    expect(outcomeKey({ kind: "change", outcome: null }, "auto")).toBeNull();
  });

  it("waits for the target start before confirming a manual new-ticket change", () => {
    const request = { kind: "change" as const, outcome: "new_ticket" as const };
    expect(outcomeForCard(request, "manual", { state: "loading" })).toEqual({ key: null, confirmDisabled: true });
    expect(outcomeForCard(request, "manual", { state: "failed" })).toEqual({ key: "requestOutcomeNewAuto", confirmDisabled: false });
    expect(outcomeForCard(request, "manual", { state: "loaded", start: "now" })).toEqual({ key: "requestOutcomeNewAuto", confirmDisabled: false });
    expect(outcomeForCard(request, "manual", { state: "loaded", start: "auto" })).toEqual({ key: "requestOutcomeNew", confirmDisabled: false });
    expect(outcomeForCard(request, "auto", { state: "none", start: "auto" })).toEqual({ key: "requestOutcomeNewAuto", confirmDisabled: false });
  });
});

describe("checks request card", () => {
  it("is stale when the project's checks moved since filing", () => {
    const request = { checks: ["echo one", "echo two"], checks_changed: true };
    expect(checksCard(request, ["echo moved"])).toEqual({ stale: true, empty: false });
    expect(checksCard({ ...request, checks_changed: false }, ["echo one", "echo two"]))
      .toEqual({ stale: false, empty: false });
  });

  it("is not stale when the project already has the proposed checks", () => {
    const request = { checks: ["echo one"], checks_changed: true };
    expect(checksCard(request, ["echo one"])).toEqual({ stale: false, empty: false });
  });

  it("flags an empty proposed list and accepts an empty current list", () => {
    expect(checksCard({ checks: [], checks_changed: false }, ["echo one"]))
      .toEqual({ stale: false, empty: true });
    expect(checksCard({ checks: ["echo one"], checks_changed: false }, []))
      .toEqual({ stale: false, empty: false });
  });
});
