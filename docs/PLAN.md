# Plan: app de escritorio para la factory (Tauri, solo Linux)

**Objetivo:** mandás un ticket y no volvés hasta que termina; el chat es la red para lo que te olvidaste.
**Base:** repo `factory-graph`. El núcleo sigue en Python como servicio de usuario y la app le habla por un socket Unix. Lo dependiente de Linux queda aislado para un eventual Windows (vía WSL2).

## La app
- **Pestañas por proyecto:** repo, checks, rama de integración y pipeline.
- **Chat:** arma tickets, informa el estado y suma cambios a uno en curso, siempre con tu confirmación.
- **Cambios en curso:** antes del build se suman; después lo reabren e invalidan las reviews; integrando o terminado, pasan a ticket nuevo.
- **Tickets:** templates de feature, bug, refactor e investigación; revisión previa de huecos; ante dudas menores anota el supuesto y sigue.
- **Queue:** manual o automática, por prioridad, con pausar y cancelar.
- **Ticket en vivo:** grafo, herramientas, diff, veredictos, consumo y "needs you" con notificación.
- **Pipeline:** editor de nodos (agente, checks, condición, pregunta, integrar), guardar, cargar y default.
- **Agentes:** fichas tipo personaje con template, modelos, respaldos, esfuerzo, permisos y skills.

## Pipeline y modelos
- La pipeline pasa a ser datos; cada ticket guarda la versión con la que arrancó.
- Las garantías quedan en el motor: nada se integra sin review de esa versión, sin autorevisión y con lazos acotados.
- Default: plan → build → checks → QA, seguridad y review en paralelo → una sola devolución → integrar.
- Respaldo para todos los roles, incluido build, y escalada de modelo tras dos rechazos.

## Etapas (cada una termina en algo que podés probar)
1. Un ticket real de punta a punta, cerrar la revisión de seguridad y dar respaldo a build.
2. Registro por nodo, eventos en vivo y API local.
3. App: proyectos, queue, ticket en vivo y respuestas.
4. Templates, chat, revisión previa y cambios en curso.
5. Pipeline como datos (debe pasar los tests actuales) y después el editor visual.
6. Agentes editables, skills, keyring, empaquetado para Arch y revisión de seguridad.

## Sugerencias
- Usar unos días la etapa 3 antes de diseñar el editor: los datos dirán qué querés cambiar.
- Skills compatibles con `SKILL.md`; herramientas MCP más adelante, porque amplían lo que un agente puede tocar.
- Avisar al importar una configuración ajena: puede cambiar permisos y comandos.
- Un solo ticket a la vez por proyecto al principio.

## Decidido por el usuario (2026-12-26)
- Hay key de OpenCode Go.
- El proveedor de cada nodo se elige a mano, también Claude para el builder. Los permisos vienen del rol, no del modelo.
- Manual: además de arrancar cada ticket, se prueba el resultado y se aprueba antes de integrar.
- Al terminar, la factory hace commit en un worktree dedicado (nunca en la rama del usuario). La interfaz avisa y ofrece mergear.
- Pipeline de devops aparte de la factory: agentes que prueban los merges y resuelven conflictos.
- Los cambios a un ticket en curso esperan el fin de la etapa, con botón para interrumpir. Garantías del motor obligatorias.
- Se construyen todas las etapas; el usuario no prueba hasta que haya interfaz.

---

# Clarifications given with the task (English, binding)

Clarifications beyond the plan:
- Permissions belong to the role, not the model: any node can be set to any provider, so the Claude Code harness must support write/verify roles (the builder on Claude) with guarantees equivalent to the native builder: writes confined to the worktree, commands only through our sandbox, no unsandboxed Bash, no reading outside. If it cannot be done safely, report it instead of weakening it.
- Manual mode: the user starts each ticket AND can try the result and approve or reject (with feedback) before it is integrated.
- Finished work is committed in a dedicated integration worktree per project, never on the user's checked-out branch; the UI shows a notice and offers merge. A separate devops pipeline (its own agents, apart from the factory pipeline) tests merges and resolves conflicts; resolutions are reviewed and checked, the merge into the user's branch is the user's click, never push.
- UI copy in Spanish (Rioplatense voseo); code and docs in English. Use factory-design for the UX (character-style agent cards, node editor) and factory-architect for the pipeline-as-data and API design. Check current docs (Tauri 2, React Flow, LangGraph) instead of relying on memory.
- Test the UI for real (run it, screenshot the screens, drive the main flows against the core with the fake harness), not only unit tests.
- Real-model tests: the OpenCode Go key is, or will be, in ~/.config/factory-graph/env (OPENCODE_API_KEY=...). Load it into the environment only for test runs; never print, log or commit it; keep spend small (tiny scratch repos). If it is still empty, continue with everything else and report it.
- Install nothing system-wide or with sudo (project-local tools are fine); report any system package needed.
- Finish the pending security review (GitWorkspace secure/quarantine) and have factory-security review the socket API, config import, keys, rendering of model text and the Claude write path. If a role stops at a safeguard prompt, do not work around it; report it.

Process: your normal task workflow (worktrees, roles, factory-commit into dev after each stage; do not touch main, do not push; this repo has no remote). Send a short progress note with hc send t147 after each stage, and a final report with hc send t147.

Added later by the user: real-model tests may use both the Claude subscription and OpenCode Go, kept light
(small tasks, tiny scratch repos, cheapest models where the model is not what is being tested, no heavy or
repeated end-to-end runs).
