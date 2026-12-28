import { describe, expect, it } from "vitest";
import { ApiError } from "../api/transport";
import { chooseLang, createText, formatMessage, getLang, langForLocale, messageKeys, setLang } from "./index";

const api = (kind: string, message = "") => new ApiError(kind, {}, message);

describe("message catalogue", () => {
  it("has non-empty Spanish and English copy for every key", () => {
    setLang("es");
    const esText = createText("es");
    const enText = createText("en");
    for (const key of messageKeys) {
      expect(formatMessage("es", key).trim(), `es ${key}`).not.toBe("");
      expect(formatMessage("en", key).trim(), `en ${key}`).not.toBe("");
    }
    expect(formatMessage("es", "save")).toBe("Guardar");
    expect(formatMessage("en", "save")).toBe("Save");
    expect(esText.t("agentsTitle")).toBe("Agentes");
    expect(enText.t("agentsTitle")).toBe("Agents");
    expect(esText.t("questionProvidersUnavailableTitle")).not.toBe(enText.t("questionProvidersUnavailableTitle"));
  });

  it("fixes English copy and keeps Spanish 'creado'", () => {
    const es = createText("es");
    const en = createText("en");
    expect(en.t("ticketNoModelNotice", { when: "in 5 minutes" })).toBe("No model for this stage is available. It will retry automatically in 5 minutes.");
    expect(en.t("newTicketReviewStopped")).toBe("The ticket review was cut off.");
    expect(en.t("duplicateTitle", { name: "Builder 2" })).toBe("Duplicate Builder 2");
    expect(en.t("outcomeSuffix", { when: en.whenName("ok") })).toBe("If it finishes, continue to");
    expect(en.t("outcomeSuffix", { when: en.whenName("answered") })).toBe("If you answer, continue to");
    expect(en.t("inboxMeta", { project: "App", state: "working", ago: "5 minutes ago" })).toBe("App, working 5 minutes ago");
    expect(en.t("pipelinesForResearch")).toBe("For research");
    expect(en.t("ticketCreatedAt", { ago: "just now" })).toBe("created just now");
    expect(es.t("ticketCreatedAt", { ago: "recién" })).toBe("creado recién");
    expect(en.t("homePriority", { priority: "normal" })).toBe(", normal priority");
    expect(en.t("proposalPrioritySummary", { priority: "normal" })).toBe("normal priority");
    expect(en.t("serviceWorkersOne", { n: 1, ago: "5 minutes ago" })).toBe("Working on 1 ticket, the first started 5 minutes ago.");
    const reviews = en.approvalReviews(2, 3);
    expect(reviews).toBe("2 reviews accepted this result, with 3 minor observations. ");
    expect(reviews).not.toContain(", ,");
    expect(es.approvalReviews(2, 3)).toBe("2 revisiones aceptaron este resultado, con 3 observaciones menores. ");
  });

  it("translates service issues in English", () => {
    const en = createText("en");
    const es = createText("es");
    const cases: [{ code: string; path: string; message: string }, string][] = [
      [{ code: "A1", path: "access", message: "El acceso 'write' supera el del rol build." }, "Access 'write' exceeds the build role."],
      [{ code: "A3", path: "models[0]", message: "El proveedor 'x' no está configurado." }, "Provider 'x' is not configured."],
      [{ code: "A6", path: "role", message: "El rol de un agente incorporado no se puede cambiar (es 'build')." }, "A built-in agent's role cannot be changed (it is 'build')."],
      [{ code: "P3", path: "target_branch", message: "La rama 'main' no es válida." }, "Branch 'main' is not valid."],
      [{ code: "P4", path: "pipeline", message: "El pipeline 'x' no existe o no es de tipo 'work'." }, "Pipeline 'x' does not exist or is not of type 'work'."],
      [{ code: "V9", path: "nodes", message: "El grupo indicado no existe." }, "The indicated group does not exist."],
      [{ code: "V10", path: "nodes[0].agent", message: "El agente 'chat' no se puede usar en una pipeline." }, "Agent 'chat' cannot be used in a pipeline."],
      [{ code: "W1", path: "models", message: "El agente Builder tiene un solo modelo, sin respaldo." }, "Agent Builder has only one model, with no backup."],
      [{ code: "W3", path: "agents", message: "El agente 'qa' no se usa en esta pipeline." }, "Agent 'qa' is not used in this pipeline."],
      [{ code: "D4", path: "models", message: "Falta el campo 'models'." }, "Missing field 'models'."],
      [{ code: "D5", path: "id", message: "El nombre del archivo 'a.json' no coincide con el id 'b'." }, "File name 'a.json' does not match id 'b'."],
      [{ code: "B3", path: "agents[0].role", message: "El rol de un agente incorporado no se puede cambiar (es 'build')." }, "A built-in agent's role cannot be changed (it is 'build')."],
      [{ code: "S1", path: "front_matter.name", message: "Falta la clave 'name' en el front matter." }, "The 'name' key is missing in the front matter."],
      [{ code: "too_long", path: "fields.x", message: "Es demasiado largo: entran 500 caracteres." }, "It is too long: at most 500 characters fit."],
      [{ code: "required", path: "text", message: "Falta decir qué cambia." }, "Say what should change."],
      [{ code: "merge", path: "merge", message: "No se pudo leer el estado del merge: boom" }, "Could not read merge status: boom"],
      [{ code: "P1", path: "id", message: "El id 'x' del proyecto no es válido." }, "The project id 'x' is not valid."],
      [{ code: "P1", path: "id", message: "Ya existe un proyecto con el id 'x'." }, "A project with id 'x' already exists."],
      [{ code: "P2", path: "name", message: "El nombre del proyecto no puede estar vacío." }, "The project name cannot be empty."],
      [{ code: "P5", path: "extra_ro_paths", message: "La ruta extra no puede contener NUL." }, "Extra path cannot contain NUL."],
      [{ code: "P6", path: "checks[0]", message: "Cada check tiene que ser un texto no vacío sin NUL." }, "Each check must be non-empty text without NUL."],
      [{ code: "P7", path: "try_command", message: "El comando de prueba tiene que ser un texto no vacío sin NUL." }, "The try command must be non-empty text without NUL."],
      [{ code: "P8", path: "repo", message: "No se puede cambiar el repositorio de un proyecto." }, "A project's repository cannot be changed."],
      [{ code: "V1", path: "nodes[0].id", message: "El id 'build' está repetido." }, "The id 'build' is repeated."],
      [{ code: "V2", path: "nodes", message: "La entrada de una pipeline de trabajo tiene que ser el plan del lead." }, "A work pipeline must start with the lead plan."],
      [{ code: "V3", path: "edges[0]", message: "La arista sale de un nodo que no existe." }, "The edge starts at a node that does not exist."],
      [{ code: "V4", path: "fixer", message: "Falta el agente que arregla." }, "The fixing agent is missing."],
      [{ code: "V5", path: "nodes", message: "Hay un ciclo que no pasa por un nodo que escribe." }, "There is a cycle that does not pass through a writing node."],
      [{ code: "V6", path: "nodes", message: "Se puede llegar acá sin pasar por checks." }, "This can be reached without passing through checks."],
      [{ code: "V7", path: "nodes", message: "Falta una revisión en el camino a la terminal." }, "A review is missing on the way to the terminal."],
      [{ code: "V8", path: "edges[0]", message: "La salida 'fail' llega a la terminal sin volver a escribir." }, "Outcome 'fail' reaches the terminal without writing again."],
      [{ code: "V9", path: "nodes", message: "Un grupo tiene que tener entre 2 y 6 integrantes." }, "A group must have between 2 and 6 members."],
      [{ code: "V11", path: "nodes[0].test", message: "El campo round solo se prueba con 'gt' y un entero." }, "Field round can only be tested with 'gt' and an integer."],
      [{ code: "W2", path: "nodes", message: "No hay nodos de QA ni de seguridad." }, "There are no QA or security nodes."],
      [{ code: "S2", path: "id", message: "El id 'bad' del skill no es válido." }, "The skill id 'bad' is not valid."],
      [{ code: "S3", path: "text", message: "El skill supera el tamaño máximo de 64 KiB." }, "The skill exceeds the 64 KiB maximum size."],
      [{ code: "B1", path: "content", message: "El paquete no es UTF-8 válido." }, "The bundle is not valid UTF-8."],
      [{ code: "B2", path: "agents[0].id", message: "El agente 'build' está repetido en el paquete." }, "Agent 'build' is repeated in the bundle."],
      [{ code: "D2", path: "file", message: "El JSON tiene la clave repetida 'name'." }, "The JSON has duplicate key 'name'."],
      [{ code: "D3", path: "id", message: "El id 'x' de agente no es válido." }, "The id 'x' of agente is not valid."],
      [{ code: "required", path: "title", message: "Falta el título." }, "The title is missing."],
      [{ code: "approval", path: "text", message: "Este ticket espera que apruebes o rechaces el resultado." }, "This ticket is waiting for you to approve or reject the result."],
      [{ code: "not_proposable", path: "kind", message: "Eso no se puede proponer." }, "That cannot be proposed."],
    ];
    for (const [issue, expected] of cases) {
      expect(en.issueText(issue), issue.message).toBe(expected);
      expect(es.issueText(issue)).toBe(issue.message);
    }
  });

  it("localizes built-in pipeline names and review group label", () => {
    expect(createText("es").pipelineName({ id: "default", name: "Estándar", builtin: true })).toBe("Estándar");
    expect(createText("en").pipelineName({ id: "default", name: "Estándar", builtin: true })).toBe("Standard");
    expect(createText("en").pipelineName({ id: "mine", name: "Mine" })).toBe("Mine");
    expect(createText("es").pipelineNodeLabel("Revisión", "verify")).toBe("Revisión");
    expect(createText("en").pipelineNodeLabel("Revisión", "verify")).toBe("Review");
    expect(createText("en").pipelineNodeLabel("Custom", "verify")).toBe("Custom");
  });

  it("defaults from the system locale and persists the selected language", () => {
    expect(langForLocale("es-AR")).toBe("es");
    expect(langForLocale("es")).toBe("es");
    expect(langForLocale("en-US")).toBe("en");
    expect(langForLocale("fr-FR")).toBe("en");
    expect(langForLocale(undefined)).toBe("en");
    expect(chooseLang("en", "es-AR")).toBe("en");
    expect(chooseLang(null, "es-AR")).toBe("es");
    expect(chooseLang(null, "en-US")).toBe("en");
    const before = getLang();
    const store = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", {
      configurable: true,
      value: { getItem: (key: string) => store.get(key) ?? null, setItem: (key: string, value: string) => store.set(key, value) },
    });
    setLang("en");
    expect(getLang()).toBe("en");
    expect(store.get("lang")).toBe("en");
    expect(createText("en").ticketState({ state: "running", start: "auto", question_kind: null, not_before: null }, false).text).toBe("working");
    setLang("es");
    expect(getLang()).toBe("es");
    expect(store.get("lang")).toBe("es");
    expect(createText("es").ticketState({ state: "running", start: "auto", question_kind: null, not_before: null }, false).text).toBe("trabajando");
    setLang(before);
  });
});

describe("question copy", () => {
  it("explains the no-provider stop and offers retry and settings", () => {
    const es = createText("es");
    const question = es.question("providers_unavailable");
    expect(question?.title).toBe("No hay modelos disponibles");
    expect(question?.quick).toEqual({ label: "Reintentar", text: "retry" });
    expect(question?.settings).toBe(true);
    expect(es.question("integrate_error")?.quick?.text).toBe("retry");
    expect(es.question("blocked")?.quick?.text).toBe("retry");
    const en = createText("en").question("providers_unavailable");
    expect(en?.title).toBe("No models available");
    expect(en?.quick?.label).toBe("Retry");
  });
});

describe("error copy", () => {
  it("translates bridge errors in both languages", () => {
    const es = createText("es");
    const en = createText("en");
    expect(es.errorText(api("READ"))).toBe("No se pudo leer el archivo.");
    expect(en.errorText(api("READ"))).toBe("The file could not be read.");
    expect(es.errorText(api("WRITE"))).toBe("No se pudo escribir el archivo.");
    expect(es.errorText(api("OPEN"))).toBe("No se pudo abrir con el programa del sistema.");
    expect(es.errorText(api("BAD_LINK"))).toBe("Ese link no es seguro: solo se abren links http y https.");
    expect(es.errorText(api("SERVICE_START"))).toContain("journalctl --user -u factory-graph.service");
    expect(es.errorText(api("SERVICE_START"))).toContain("systemctl --user reset-failed factory-graph.service");
    expect(es.errorText(api("SERVICE_START", "El servicio está enmascarado."))).toBe("El servicio está enmascarado.");
    expect(en.errorText(api("SERVICE_START"))).toContain("journalctl --user -u factory-graph.service");
  });

  it("translates worker, job and warning text in both languages", () => {
    const es = createText("es");
    const en = createText("en");
    expect(es.backendText("worker crash limit exceeded")).toBe("El ticket se cayó demasiadas veces seguidas.");
    expect(en.backendText("worker crash limit exceeded")).toBe("The ticket crashed too many times in a row.");
    expect(es.backendText("the agent ended with limit")).toBe("No hay modelos disponibles para este agente.");
    expect(es.backendText("The worktree may not be safe for git: x. Do not run git there."))
      .toBe("La copia de trabajo puede no ser segura para git: x. No corras git ahí.");
    expect(es.backendText("worker crash limit exceeded The worktree may not be safe for git: x. Do not run git there."))
      .toContain("El ticket se cayó demasiadas veces seguidas. La copia de trabajo");
  });

  it("renders model changes in both languages", () => {
    const es = createText("es");
    const en = createText("en");
    expect(es.handoverText("claude-code/opus -> opencode-go/glm-5.3: cooling down"))
      .toBe("claude-code/opus → opencode-go/glm-5.3: sin disponibilidad por un rato");
    expect(es.handoverText("a/b -> c/d: not signed in with a Claude subscription"))
      .toBe("a/b → c/d: sin sesión de Claude");
    expect(en.handoverText("claude-code/opus -> opencode-go/glm-5.3: cooling down"))
      .toBe("claude-code/opus → opencode-go/glm-5.3: cooling down");
  });
});
