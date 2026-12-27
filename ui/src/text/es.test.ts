import { describe, expect, it } from "vitest";
import { ApiError } from "../api/transport";
import { QUESTION, backendText, errorText, handoverText } from "./es";

const api = (kind: string, message = "") => new ApiError(kind, {}, message);

describe("question copy", () => {
  it("explains the no-provider stop and offers retry and settings", () => {
    expect(QUESTION.providers_unavailable?.title).toBe("No hay modelos disponibles");
    expect(QUESTION.providers_unavailable?.quick).toEqual({ label: "Reintentar", text: "retry" });
    expect(QUESTION.providers_unavailable?.settings).toBe(true);
    expect(QUESTION.integrate_error?.quick?.text).toBe("retry");
    expect(QUESTION.blocked?.quick?.text).toBe("retry");
  });
});

describe("error copy", () => {
  it("translates bridge errors", () => {
    expect(errorText(api("READ"))).toBe("No se pudo leer el archivo.");
    expect(errorText(api("WRITE"))).toBe("No se pudo escribir el archivo.");
    expect(errorText(api("OPEN"))).toBe("No se pudo abrir con el programa del sistema.");
    expect(errorText(api("BAD_LINK"))).toBe("Ese link no es seguro: solo se abren links http y https.");
    expect(errorText(api("SERVICE_START"))).toContain("journalctl --user -u factory-graph.service");
    expect(errorText(api("SERVICE_START"))).toContain("systemctl --user reset-failed factory-graph.service");
    expect(errorText(api("SERVICE_START", "El servicio está enmascarado."))).toBe("El servicio está enmascarado.");
  });

  it("translates worker, job and warning text", () => {
    expect(backendText("worker crash limit exceeded")).toBe("El ticket se cayó demasiadas veces seguidas.");
    expect(backendText("the agent ended with limit")).toBe("No hay modelos disponibles para este agente.");
    expect(backendText("The worktree may not be safe for git: x. Do not run git there."))
      .toBe("La copia de trabajo puede no ser segura para git: x. No corras git ahí.");
    expect(backendText("worker crash limit exceeded The worktree may not be safe for git: x. Do not run git there."))
      .toContain("El ticket se cayó demasiadas veces seguidas. La copia de trabajo");
  });

  it("renders model changes in Spanish", () => {
    expect(handoverText("claude-code/opus -> opencode-go/glm-5.3: cooling down"))
      .toBe("claude-code/opus → opencode-go/glm-5.3: sin disponibilidad por un rato");
    expect(handoverText("a/b -> c/d: not signed in with a Claude subscription"))
      .toBe("a/b → c/d: sin sesión de Claude");
  });
});
