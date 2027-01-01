import { describe, expect, it } from "vitest";
import { ApiError } from "../api/transport";
import { chooseLang, createText, formatMessage, getLang, langForLocale, messageKeys, setLang, visible } from "./index";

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

describe("visible text", () => {
  it("keeps its existing escapes and leaves newline and tab alone", () => {
    expect(visible("a\u0000b\u0008c\u000bd\u001fe\u007ff\u009fg\u200bh\u200fi\u202aj\u202ek\u2060l\u2069m\ufeffn"))
      .toBe("a\\u0000b\\u0008c\\u000bd\\u001fe\\u007ff\\u009fg\\u200bh\\u200fi\\u202aj\\u202ek\\u2060l\\u2069m\\ufeffn");
    expect(visible("a\nb\tc\r")).toBe("a\nb\tc\\u000d");
  });

  it("escapes invisible and unsafe characters by Unicode category", () => {
    expect(visible("a\u00adb\u061cc\u034fd\u3164e\u115ff\u1160g\u2800h\uffa0i")).toBe("a\\u00adb\\u061cc\\u034fd\\u3164e\\u115ff\\u1160g\\u2800h\\uffa0i");
    expect(visible("a\u2028b\u2029c\ue000d\u0378e\ud800")).toBe("a\\u2028b\\u2029c\\ue000d\\u0378e\\ud800");
    expect(visible("a\ue0000b\ue0020c\ue007fd")).toBe("a\\ue0000b\\ue0020c\\ue007fd");
  });

  it("escapes default-ignorables and non-ordinary whitespace", () => {
    expect(visible("a\ufe0fb\u180bc\u00a0d\u2003e\u3000f\u200bg")).toBe("a\\ufe0fb\\u180bc\\u00a0d\\u2003e\\u3000f\\u200bg");
    expect(visible("a b\tc\nd")).toBe("a b\tc\nd");
  });

  it("leaves accents and emoji without joiners unchanged", () => {
    const normal = "Café, niño, 日本語, 😀 🚀 👍🏽, mañana";
    expect(visible(normal)).toBe(normal);
  });
});

describe("branch merge copy", () => {
  it("uses the agreed texts in both languages", () => {
    const es = createText("es");
    const en = createText("en");
    const cases: [Parameters<typeof es.t>[0], string, string][] = [
      ["branchesButton", "Mergear ramas", "Merge branches"],
      ["branchesInto", "Rama de destino", "Destination branch"],
      ["branchesPick", "Ramas para mergear", "Branches to merge"],
      ["branchesSearch", "Buscar una rama", "Search branches"],
      ["branchesOrder", "Orden", "Order"],
      ["branchesExplain", "DevOps mergea las ramas de a una en una copia, resuelve los conflictos, corre los checks y revisa cada una. Tus ramas no se tocan, y el destino no avanza hasta que lo aceptes.", "DevOps merges the branches one at a time in a copy, resolves conflicts, runs the checks and reviews each one. Your branches are not touched, and the destination does not move until you accept."],
      ["branchesCreate", "Crear el ticket", "Create ticket"],
      ["branchesMax", "Podés elegir hasta 10 ramas.", "You can choose up to 10 branches."],
      ["branchesDirty", "Tiene cambios sin commitear; no se incluyen", "Has uncommitted changes; they are not included"],
      ["branchesTruncated", "Se muestran las 500 ramas más recientes.", "Showing the 500 most recent branches."],
      ["branchesNone", "No hay otras ramas locales para mergear.", "There are no other local branches to merge."],
      ["branchStep", "Rama {i} de {n}", "Branch {i} of {n}"],
      ["branchStepTarget", "Sumando los commits nuevos del destino", "Bringing in the destination's new commits"],
      ["branchFinishing", "Terminando el merge", "Finishing the merge"],
      ["branchDone", "Lista", "Done"],
      ["branchCurrent", "En curso", "In progress"],
      ["branchNeedsYouNow", "Te necesita", "Needs you"],
      ["branchWaiting", "En espera", "Waiting"],
      ["branchMoved", "La rama avanzó después; se mergea {sha}", "The branch moved since; {sha} is merged"],
      ["branchGone", "La rama ya no existe; se mergea {sha}", "The branch is gone; {sha} is merged"],
      ["branchInside", "Ya está incluida en {name}; no se mergea aparte.", "Already included in {name}; not merged separately."],
      ["branchMoreFilesOne", "y {n} archivo más", "and {n} more file"],
      ["branchMoreFilesMany", "y {n} archivos más", "and {n} more files"],
      ["branchNotChecked", "No se pudo comprobar el estado de las ramas: el servicio está ocupado.", "The state of the branches could not be checked: the service is busy."],
      ["branchCheckAgain", "Volver a comprobar", "Check again"],
      ["branchStaleUnknown", "Este merge ya no se puede aceptar así. Preparalo de nuevo.", "This merge can no longer be accepted as it is. Prepare it again."],
      ["branchNeedsYouGeneric", "DevOps te necesita para seguir con el merge.", "DevOps needs you to go on with the merge."],
      ["branchReady", "Ramas mergeadas, con checks y revisión. Al aceptar, el destino avanza a este resultado. No se hace push.", "Branches merged, checked and reviewed. When you accept, the destination moves to this result. Nothing is pushed."],
      ["branchReadyNoChecks", "Ramas mergeadas y revisadas. El proyecto no tiene checks. Al aceptar, el destino avanza a este resultado. No se hace push.", "Branches merged and reviewed. The project has no checks. When you accept, the destination moves to this result. Nothing is pushed."],
      ["branchResult", "Resultado:", "Result:"],
      ["branchNoticePrefix", "Merge de {branches} en {target}: ", "Merge of {branches} into {target}: "],
      ["branchNoticeAnd", " y ", " and "],
      ["branchNoticeMore", "y {n} más", "and {n} more"],
      ["branchNeedsYou", "DevOps te necesita con la rama {name}.", "DevOps needs you on branch {name}."],
      ["ticketTitleMergeBranchesOne", "Merge de {n} rama en {target}", "Merge of {n} branch into {target}"],
      ["ticketTitleMergeBranchesMany", "Merge de {n} ramas en {target}", "Merge of {n} branches into {target}"],
      ["ticketTitleMergeFactory", "Merge de {left} con {right}", "Merge of {left} with {right}"],
      ["branchMerged", "El destino ya tiene estas ramas. No se hizo push y tus ramas siguen igual.", "The destination has these branches. Nothing was pushed and your branches are unchanged."],
      ["branchDiscarded", "Este merge se descartó. Tus ramas siguen igual.", "This merge was discarded. Your branches are unchanged."],
      ["mergeErrBranches", "Algunas ramas ya no se pueden elegir. Revisá las marcadas.", "Some branches can't be chosen any more. Check the marked ones."],
      ["mergeErrBranchesPlain", "Algunas ramas ya no se pueden elegir.", "Some branches can't be chosen any more."],
      ["mergeErrDestinationMoved", "La rama de destino cambió. Se actualizó la lista: podés crear el ticket de nuevo.", "The destination branch changed. The list is up to date: you can create the ticket again."],
      ["mergeErrTargetRewritten", "La rama de destino se reescribió desde que se preparó este merge. Preparalo de nuevo.", "The destination was rewritten since this merge was prepared. Prepare it again."],
      ["mergeErrTooMany", "Ya hay 5 merges de ramas abiertos. Terminá o descartá alguno.", "There are already 5 open branch merges. Finish or discard one."],
      ["questionMergeStuckTitle", "Esta rama no se puede mergear sola", "This branch can't be merged automatically"],
      ["questionMergeStuckHelp", "Corregilo en tu repositorio y reintentá, o descartá el merge.", "Fix it in your repository and retry, or discard the merge."],
      ["questionMergeStuckSourceHelp", "Corregí la rama, descartá este merge y creá otro: este ticket mergea el commit que elegiste.", "Fix the branch, discard this merge and create another one: this ticket merges the commit you chose."],
      ["questionMergeStuckQuick", "Reintentar", "Retry"],
      ["questionBranchConflictTitle", "El conflicto con esta rama no se resolvió", "The conflict with this branch was not resolved"],
      ["questionBranchMovedTitle", "La rama de destino no deja de moverse", "The destination keeps moving"],
      ["branchReasonEncoding", "El nombre no es UTF-8", "The name is not UTF-8"],
      ["branchReasonName", "El nombre no es válido o es muy largo", "The name is invalid or too long"],
      ["branchReasonSymbolic", "Es un alias de otra rama", "Alias of another branch"],
      ["branchReasonNotCommit", "No apunta a un commit", "Does not point to a commit"],
      ["branchReasonMissing", "Ya no existe", "No longer exists"],
      ["branchReasonMoved", "Cambió desde que la elegiste", "Changed since you chose it"],
      ["branchReasonIntegration", "Es la rama de la factory", "It is the factory's branch"],
      ["branchReasonTicket", "Es la rama de un ticket", "It is a ticket's branch"],
      ["branchReasonDestination", "Es el destino", "It is the destination"],
      ["branchReasonDuplicate", "Está repetida", "It is repeated"],
      ["branchReasonContained", "Ya está en el destino", "Already in the destination"],
      ["branchReasonUnrelated", "No comparte historia con el destino", "Shares no history with the destination"],
      ["branchReasonFilters", "Usa filtros de git, como LFS", "Uses git filters such as LFS"],
      ["branchCommitOne", "commit", "commit"],
      ["branchCommitMany", "commits", "commits"],
      ["branchCheckedOut", "En uso: {path}", "Checked out: {path}"],
      ["branchMoveUp", "Subir {name}", "Move {name} up"],
      ["branchMoveDown", "Bajar {name}", "Move {name} down"],
      ["branchRemove", "Quitar {name}", "Remove {name}"],
    ];
    for (const [key, expectedEs, expectedEn] of cases) {
      expect(es.t(key), `es ${key}`).toBe(expectedEs);
      expect(en.t(key), `en ${key}`).toBe(expectedEn);
    }
  });

  it("maps MERGE and branch reasons in both languages", () => {
    const es = createText("es");
    const en = createText("en");
    for (const reason of ["branches", "target_rewritten", "too_many", "changes_gone"]) {
      expect(es.mergeReason(reason)).toBe(es.errorText(new ApiError("MERGE", { reason }, "")));
      expect(en.mergeReason(reason)).toBe(en.errorText(new ApiError("MERGE", { reason }, "")));
    }
    expect(es.mergeReason("branches")).toBe("Algunas ramas ya no se pueden elegir. Revisá las marcadas.");
    expect(en.mergeReason("too_many")).toBe("There are already 5 open branch merges. Finish or discard one.");
    expect(es.errorText(new ApiError("MERGE", { reason: "failed", saved: "refs/x/1" }, ""))).toContain("refs/x/1");
    const reasons = ["encoding", "name", "symbolic", "not_commit", "missing", "moved", "integration", "ticket", "destination", "duplicate", "contained", "unrelated", "filters"];
    for (const reason of reasons) {
      expect(es.branchReason(reason), reason).not.toBe("");
      expect(en.branchReason(reason), reason).not.toBe("");
    }
    expect(es.branchReason("filters")).toBe("Usa filtros de git, como LFS");
    expect(en.branchReason("filters")).toBe("Uses git filters such as LFS");
    expect(es.branchReason("unknown")).toBe("unknown");
  });

  it("uses branch-specific question copy when context.merge is present", () => {
    const es = createText("es");
    const en = createText("en");
    expect(es.question("merge_stuck")?.title).toBe("Esta rama no se puede mergear sola");
    expect(es.question("merge_stuck")?.quick).toEqual({ label: "Reintentar", text: "retry" });
    expect(es.question("merge_stuck")?.help).toBe("Corregilo en tu repositorio y reintentá, o descartá el merge.");
    expect(es.question("merge_stuck", { kind: "source" })?.help).toBe("Corregí la rama, descartá este merge y creá otro: este ticket mergea el commit que elegiste.");
    expect(en.question("merge_stuck", { kind: "source" })?.help).toBe("Fix the branch, discard this merge and create another one: this ticket merges the commit you chose.");
    expect(en.question("merge_stuck", { kind: "destination" })?.help).toBe("Fix it in your repository and retry, or discard the merge.");
    expect(en.question("merge_stuck")?.title).toBe("This branch can't be merged automatically");
    expect(es.question("conflict_limit")?.title).toBe("El conflicto con la rama de integración no se resolvió");
    expect(es.question("conflict_limit", true)?.title).toBe("El conflicto con esta rama no se resolvió");
    expect(en.question("moved_limit", true)?.title).toBe("The destination keeps moving");
    expect(en.question("moved_limit", true)?.quick).toEqual({ label: "Retry", text: "retry" });
  });
});

describe("merge ticket titles", () => {
  it("translates stored Spanish merge titles by UI language and leaves unknown titles alone", () => {
    const es = createText("es");
    const en = createText("en");
    expect(es.ticketTitle("Merge de 1 rama en main", "merge")).toBe("Merge de 1 rama en main");
    expect(en.ticketTitle("Merge de 1 rama en main", "merge")).toBe("Merge of 1 branch into main");
    expect(es.ticketTitle("Merge de 2 ramas en main", "merge")).toBe("Merge de 2 ramas en main");
    expect(en.ticketTitle("Merge de 2 ramas en main", "merge")).toBe("Merge of 2 branches into main");
    expect(en.ticketTitle("Merge de feature con main", "merge")).toBe("Merge of feature with main");
    expect(es.ticketTitle("Merge de feature con main", "merge")).toBe("Merge de feature con main");
    expect(en.ticketTitle("Fix the login", "merge")).toBe("Fix the login");
    expect(en.ticketTitle("Merge de 2 ramas en main", "work")).toBe("Merge de 2 ramas en main");
  });
});

describe("models and agent panel copy", () => {
  it("has both language texts for every key of both designs", () => {
    const es = createText("es");
    const en = createText("en");
    const cases: [Parameters<typeof es.t>[0], string, string][] = [
      ["modelChoose", "Elegí un modelo", "Choose a model"],
      ["modelSearch", "Buscar o escribir un modelo", "Search or type a model"],
      ["modelUse", "Usar \"{text}\"", "Use \"{text}\""],
      ["modelNotListed", "No está en la lista del proveedor", "Not in the provider's list"],
      ["modelLoading", "Pidiendo la lista…", "Getting the list…"],
      ["modelRefresh", "Actualizar", "Refresh"],
      ["modelFixed", "Lista fija: Claude Code no devolvió la suya.", "Fixed list: Claude Code did not return its own."],
      ["modelMore", "Hay {n} más: escribí para filtrar", "{n} more: type to filter"],
      ["modelTruncated", "La lista está recortada.", "The list is cut short."],
      ["modelOld", "Lista de {ago}.", "List from {ago}."],
      ["modelRowsIncomplete", "Elegí un modelo en cada fila", "Choose a model in every row"],
      ["modelNoKey", "Falta la key de este proveedor. Cargala en Ajustes o escribí el modelo.", "This provider has no key. Add it in Settings or type the model."],
      ["modelRefused", "El proveedor rechazó la key. Revisala en Ajustes.", "The provider refused the key. Check it in Settings."],
      ["modelUnreachable", "No se pudo contactar al proveedor. Podés escribir el modelo.", "Could not reach the provider. You can type the model."],
      ["modelTimeout", "El proveedor tardó demasiado. Podés escribir el modelo.", "The provider took too long. You can type the model."],
      ["modelBadReply", "El proveedor devolvió algo que no es una lista de modelos.", "The provider returned something that is not a model list."],
      ["modelNotOffered", "Este proveedor no ofrece una lista. Escribí el modelo.", "This provider offers no list. Type the model."],
      ["modelAddress", "La dirección del proveedor no es segura: tiene que ser https.", "The provider's address is not safe: it must be https."],
      ["panelAria", "Detalle de {name}", "Details of {name}"],
      ["panelEdit", "Editar en Agentes", "Edit in Agents"],
      ["panelFallback", "si no está disponible el anterior", "if the previous one is unavailable"],
      ["panelEscalation", "Refuerzo, después de {n} rechazos", "Backup, after {n} rejections"],
      ["panelAccessHint", "El tope lo pone el rol.", "The role sets the ceiling."],
      ["panelInstructions", "Instrucciones que recibe", "Instructions it receives"],
      ["panelNoSkills", "Sin skills", "No skills"],
      ["panelSkillGone", "{id} (ya no existe)", "{id} (no longer exists)"],
      ["panelMixed", "Modelos y esfuerzo: los que el agente tiene ahora. Permisos, instrucciones y skills: los del comienzo de este ticket.", "Models and effort: what the agent has now. Permissions, instructions and skills: from the start of this ticket."],
      ["panelLastOutput", "Última entrega", "Last output"],
      ["panelNoOutput", "Todavía no entregó nada.", "Nothing delivered yet."],
      ["panelFindingsOne", "observación", "finding"],
      ["panelFindingsMany", "observaciones", "findings"],
      ["panelSeeActivity", "Ver la actividad", "See the activity"],
      ["draftRestored", "Recuperamos tus cambios sin guardar.", "Your unsaved changes were restored."],
      ["draftDiscard", "Descartar", "Discard"],
      ["backToPipeline", "Volver al pipeline", "Back to the pipeline"],
      ["backToTicket", "Volver al ticket", "Back to the ticket"],
    ];
    for (const [key, expectedEs, expectedEn] of cases) {
      expect(es.t(key), `es ${key}`).toBe(expectedEs);
      expect(en.t(key), `en ${key}`).toBe(expectedEn);
    }
  });
});

describe("split and subdivide copy", () => {
  it("has Spanish and English text for every split surface", () => {
    const es = createText("es");
    const en = createText("en");
    const cases: [Parameters<typeof es.t>[0], string, string][] = [
      ["stateSplit", "Partido", "Split"],
      ["ticketSplitDone", "Se partió en 2 subtickets", "Split into 2 subtickets"],
      ["ticketSplitReason", "Motivo: dos partes", "Reason: two parts"],
      ["ticketSplitChildren", "Subtickets", "Subtickets"],
      ["ticketSubdivideNotice", "Se está partiendo en subtickets. Motivo: dos partes", "Being split into subtickets. Reason: two parts"],
      ["ticketSubdivideNoticeNoReason", "Se está partiendo en subtickets.", "Being split into subtickets."],
      ["ticketOrigin", "Viene del ticket t-1", "Comes from ticket t-1"],
      ["pipelinesSubdivide", "Subdivisión", "Subdivision"],
      ["pipelineKindSubdivide", "Subdivisión", "Subdivision"],
      ["pipelineKindSubdivideHelp", "Parte un ticket demasiado grande en subtickets.", "Splits a ticket that is too large into subtickets."],
      ["pipelinesForSubdivide", "Para subdividir", "For splitting"],
      ["pieceSplit", "Partir", "Split"],
      ["aboutSplit", "Carga los subtickets que armó el splitter. Es siempre el final.", "Queues the subtickets the splitter made. Always the end."],
      ["questionSplitDepthTitle", "Se llegó al límite de subdivisiones", "The split depth limit was reached"],
      ["questionSplitDepthHelp", "El lead quiere volver a partir este ticket, pero ya está en la profundidad máxima. Dejale una indicación para que lo planifique como un solo ticket, o abandonalo.", "The lead wants to split this ticket again, but it is already at the maximum depth. Leave an instruction so it plans it as one ticket, or abandon it."],
    ];
    for (const [key, expectedEs, expectedEn] of cases) {
      expect(es.t(key, { n: 2, reason: "dos partes", id: "t-1" }), `es ${key}`).toBe(expectedEs);
      expect(en.t(key, { n: 2, reason: "two parts", id: "t-1" }), `en ${key}`).toBe(expectedEn);
    }
    expect(es.pieceName("split")).toBe("Partir");
    expect(en.pieceName("split")).toBe("Split");
    expect(es.roleName("splitter")).toBe("División");
    expect(en.roleName("splitter")).toBe("Splitter");
    const question = es.question("split_depth");
    expect(question?.title).toBe("Se llegó al límite de subdivisiones");
    expect(question?.quick).toBeUndefined();
    expect(en.question("split_depth")?.title).toBe("The split depth limit was reached");
  });

  it("maps the split state to its chip tone and icon", () => {
    const es = createText("es");
    const en = createText("en");
    const row = { state: "split" as const, start: "auto" as const, question_kind: null, not_before: null };
    expect(es.ticketState(row, false)).toEqual({ text: "Partido", tone: "ok", icon: "pipe" });
    expect(en.ticketState(row, false)).toEqual({ text: "Split", tone: "ok", icon: "pipe" });
  });

  it("translates the subdivide pipeline validation issues in English", () => {
    const en = createText("en");
    const cases: [string, string][] = [
      ["La entrada de una pipeline de subdivisión tiene que ser el splitter.", "A subdivide pipeline must start with the splitter."],
      ["Tiene que haber un solo agente en una pipeline de subdivisión.", "A subdivide pipeline must have exactly one agent."],
      ["La subdivisión tiene que terminar en un solo nodo split.", "Subdivision must finish at exactly one split node."],
      ["La subdivisión no puede tener nodos de aprobación.", "Subdivision cannot have approval nodes."],
      ["La subdivisión no puede hacer preguntas.", "Subdivision cannot ask questions."],
      ["La subdivisión no usa el nodo integrate.", "Subdivision does not use the integrate node."],
      ["La subdivisión no puede tener condiciones.", "Subdivision cannot have conditions."],
      ["La subdivisión no puede tener grupos.", "Subdivision cannot have groups."],
      ["La subdivisión no puede tener agentes que escriban.", "Subdivision cannot have writing agents."],
      ["La subdivisión no puede tener checks.", "Subdivision cannot have checks."],
      ["La subdivisión no tiene fixer.", "Subdivision has no fixer."],
    ];
    for (const [message, expected] of cases) {
      expect(en.issueText({ message }), message).toBe(expected);
    }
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
    expect(es.errorText(new ApiError("LIMIT", { what: "branches" }, ""))).toBe("Hay demasiadas lecturas de ramas a la vez. Probá de nuevo en un momento.");
    expect(en.errorText(new ApiError("LIMIT", { what: "branches" }, ""))).toBe("Too many branch reads at once. Try again in a moment.");
    expect(es.errorText(new ApiError("LIMIT", { what: "try" }, ""))).toBe("Hay demasiadas tareas de este tipo en curso. Esperá a que termine alguna.");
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
