# UX Specification — factory-graph desktop

> **Producto:** app de escritorio Linux (Tauri + React) para una factory de software autónoma.
> **Principio rector:** *mandás un ticket y no volvés hasta que termina; el chat es la red para lo que te olvidaste.*
> **Idioma de la interfaz:** español rioplatense con voseo por defecto cuando el locale del sistema empieza con `es`, e inglés en
> cualquier otro caso. El idioma se elige en Ajustes, se guarda en la app y toda la copia de las pantallas pasa por
> `ui/src/text/index.ts` con catálogos `es`/`en` tipados (una clave faltante no compila). Los mensajes de validación del
> servicio (`Issue`) se traducen en la UI por código y parámetros. El servicio y las notificaciones de escritorio leen el mismo
> idioma guardado por la app, con el locale del sistema (`LANG`/`LC_ALL`) como respaldo.

> **Nota del lead.** Donde este documento difiere de `ARCHITECTURE.md` manda la arquitectura (ver su sección 11). La dirección
> visual vigente es la de `ui/src/styles` y `ui/src/ui`: cada agente se representa con un robot ilustrado de su rol, las
> etapas de la pipeline son nodos conectados en un grafo neutral, Archivo y Chivo Mono van empaquetadas, y el único color
> que grita es el de "te necesita". No hay barra lateral: los proyectos son las pestañas de arriba. Los textos, estados e
> interacciones de abajo siguen valiendo.

---

## Índice

1. [Dirección visual](#1-dirección-visual)
2. [Inventario de componentes](#2-inventario-de-componentes)
3. [Accesibilidad](#3-accesibilidad)
4. [Responsive y ventanas](#4-responsive-y-ventanas)
5. [Pantalla 1 — App shell](#5-pantalla-1--app-shell)
6. [Pantalla 2 — Project home](#6-pantalla-2--project-home)
7. [Pantalla 3 — Nuevo ticket](#7-pantalla-3--nuevo-ticket)
8. [Pantalla 4 — Ticket en vivo](#8-pantalla-4--ticket-en-vivo)
9. [Pantalla 5 — Chat](#9-pantalla-5--chat)
10. [Pantalla 6 — Editor de pipeline](#10-pantalla-6--editor-de-pipeline)
11. [Pantalla 7 — Agentes](#11-pantalla-7--agentes)
12. [Pantalla 8 — Merge](#12-pantalla-8--merge)
13. [Pantalla 9 — Configuración](#13-pantalla-9--configuración)
14. [Notificaciones del sistema](#14-notificaciones-del-sistema)
15. [Criterios de aceptación](#15-criterios-de-aceptación)

---

## 1. Dirección visual

### 1.1 La idea memorable

**El taller.** La interfaz no disfraza la máquina: muestra el taller. La línea de producción del pipeline se dibuja como un grafo plano — nodos conectados que muestran la etapa activa, los veredictos y el estado de cada paso. No hay gradientes, no hay vidrio esmerilado, no hay tarjetas redondeadas flotando en el vacío. La información técnica va en monoespaciada. El color de acento es un solo tono: **ámbar** (`#D97706` light / `#F59E0B` dark) — el color de las luces de una máquina encendida. Evoca el taller, no el SaaS genérico de IA.

### 1.2 Color

#### Modo claro

| Token | Valor | Uso |
|---|---|---|
| `--bg-app` | `#FAFAF9` | fondo general de la app |
| `--bg-surface` | `#FFFFFF` | paneles, tarjetas |
| `--bg-raised` | `#F5F5F4` | inputs, hover sobre surface |
| `--bg-subtle` | `#EDEDEC` | secciones agrupadas, sidebar activo |
| `--bg-inverse` | `#1C1917` | tooltips oscuros, badge de error |
| `--text-primary` | `#1C1917` | texto principal |
| `--text-secondary` | `#57534E` | texto secundario, labels |
| `--text-tertiary` | `#A8A29E` | placeholders, disabled |
| `--text-inverse` | `#FAFAF9` | texto sobre fondo oscuro |
| `--border-default` | `#D6D3D1` | bordes, divisores |
| `--border-strong` | `#A8A29E` | bordes de foco, emphasis |
| `--accent` | `#D97706` | acento principal, acciones clave, estado activo |
| `--accent-hover` | `#B45309` | hover del acento |
| `--accent-subtle` | `#FEF3C7` | fondos sutiles ámbar, badges claros |
| `--success` | `#15803D` | done, aceptado, integrado |
| `--success-subtle` | `#DCFCE7` | fondo success |
| `--warning` | `#A16207` | needs_you, atención |
| `--warning-subtle` | `#FEF9C3` | fondo warning |
| `--error` | `#B91C1C` | failed, error, rechazo |
| `--error-subtle` | `#FEE2E2` | fondo error |
| `--info` | `#1D4ED8` | info neutral, links |
| `--info-subtle` | `#DBEAFE` | fondo info |

#### Modo oscuro

| Token | Valor | Uso |
|---|---|---|
| `--bg-app` | `#1A1A18` | fondo general |
| `--bg-surface` | `#262623` | paneles |
| `--bg-raised` | `#2E2E2A` | inputs, hover |
| `--bg-subtle` | `#1F1F1D` | sidebar activo |
| `--bg-inverse` | `#FAFAF9` | tooltips claros |
| `--text-primary` | `#E7E5E4` | texto principal |
| `--text-secondary` | `#A8A29E` | texto secundario |
| `--text-tertiary` | `#78716C` | placeholders, disabled |
| `--text-inverse` | `#1C1917` | texto sobre fondo claro |
| `--border-default` | `#3F3F3B` | bordes |
| `--border-strong` | `#57534E` | foco |
| `--accent` | `#F59E0B` | acento |
| `--accent-hover` | `#FBBF24` | hover acento |
| `--accent-subtle` | `#451A03` | fondos sutiles ámbar |
| `--success` | `#22C55E` | done |
| `--success-subtle` | `#052E16` | fondo success |
| `--warning` | `#EAB308` | needs_you |
| `--warning-subtle` | `#422006` | fondo warning |
| `--error` | `#EF4444` | failed |
| `--error-subtle` | `#450A0A` | fondo error |
| `--info` | `#60A5FA` | info |
| `--info-subtle` | `#172554` | fondo info |

Los colores semánticos (success, warning, error, info) se usan solo para su significado; el acento ámbar nunca compite con ellos.

### 1.3 Tipografía

Todas las fuentes son del sistema — nada se descarga ni se empaqueta:

| Uso | Familia | Tamaño | Peso |
|---|---|---|---|
| UI general | `system-ui, -apple-system, "Segoe UI", sans-serif` | | |
| Títulos de pantalla | misma sans-serif | 20px / 1.3 | 600 |
| Títulos de sección | misma sans-serif | 15px / 1.4 | 600 |
| Cuerpo | misma sans-serif | 14px / 1.5 | 400 |
| Cuerpo pequeño / metadata | misma sans-serif | 12px / 1.4 | 400 |
| Labels de campo | misma sans-serif | 12px / 1.4 | 500, uppercase, letter-spacing 0.04em |
| Código, diff, log, datos técnicos | `ui-monospace, "Cascadia Code", "Source Code Pro", Menlo, Consolas, monospace` | 13px / 1.6 | 400 |
| Números en tablas | misma monoespaciada | 13px | 400, tabular-nums |

**Escala de tamaños (de mayor a menor):** 20 → 15 → 14 → 13 → 12 → 11 px. No se usan tamaños fuera de esta escala.

### 1.4 Espaciado

Base de 4px. Todos los múltiplos de 4.

| Token | Valor | Uso |
|---|---|---|
| `--sp-1` | 4px | padding interno de chips, gap entre iconos y texto |
| `--sp-2` | 8px | padding de botones small, gap entre elementos relacionados |
| `--sp-3` | 12px | padding de inputs, gap entre grupos |
| `--sp-4` | 16px | padding de tarjetas, gap entre secciones |
| `--sp-5` | 20px | padding de paneles |
| `--sp-6` | 24px | gap entre columnas principales |
| `--sp-8` | 32px | separación de secciones grandes |
| `--sp-10` | 40px | padding de pantalla |

### 1.5 Radio de borde

No se usan bordes muy redondeados. La estética es técnica, no amigable-consumidor.

| Token | Valor | Uso |
|---|---|---|
| `--radius-sm` | 2px | badges, chips, tags |
| `--radius-md` | 4px | botones, inputs, tarjetas |
| `--radius-lg` | 6px | paneles, modales |

Nada usa `border-radius: 50%` excepto los dots de estado y las marcas de veredicto.

### 1.6 Elevación

Sin sombras difusas. Se usa borde + cambio sutil de fondo para jerarquía.

| Token | Valor | Uso |
|---|---|---|
| `--shadow-none` | none | estado por defecto |
| `--shadow-sm` | `0 1px 2px rgba(0,0,0,0.05)` | dropdowns, popovers |
| `--shadow-md` | `0 4px 12px rgba(0,0,0,0.08)` | modales, dialogs |

En modo oscuro, las sombras se reemplazan por un borde más claro (`--border-default`).

### 1.7 Movimiento

| Tipo | Duración | Easing | Uso |
|---|---|---|---|
| Instantáneo | 100ms | `ease-out` | hover de botones, cambio de color |
| Rápido | 200ms | `ease-out` | apertura de dropdown, transición de paneles |
| Normal | 300ms | `ease-in-out` | transición entre pantallas, colapso de secciones |
| Lento | 500ms | `ease-in-out` | entrada de modales |
| Conveyor | 1000ms | `linear infinite` | animación de la cinta transportadora en el pipeline cuando hay trabajo activo |

**`prefers-reduced-motion: reduce`** → toda animación se reemplaza por un fade de 100ms o se elimina. La animación de la cinta transportadora se reemplaza por un borde pulsante del nodo activo.

### 1.8 Iconografía

Set de iconos: **Lucide** (MIT, SVG, ~1.2px stroke). Se usan en 16px inline y 20px en navegación. Los iconos se heredan del color de texto; solo se colorean cuando refuerzan un estado semántico (success verde, error rojo, warning ámbar).

Iconos clave:
- Ticket: `FileText`
- Cola: `ListOrdered`
- Chat: `MessageSquare`
- Pipeline: `GitBranch`
- Agente: robot ilustrado de su rol (ver §2.14)
- Merge: `GitMerge`
- Settings: `Settings`
- Status running: `Loader` (con animación)
- Status done: `CheckCircle2`
- Status failed: `XCircle`
- Status needs_you: `Bell`
- Pause: `Pause`
- Cancel: `X`
- Priority high: `ArrowUp`
- Play: `Play`

---

## 2. Inventario de componentes

### 2.1 Botón

**Variantes:**

| Variante | Fondo | Texto | Borde | Uso |
|---|---|---|---|---|
| `primary` | `--accent` | `--text-inverse` (light) / `--text-primary` (dark) | ninguno | Acción principal de la pantalla |
| `secondary` | `transparent` | `--text-primary` | `--border-default` | Acciones secundarias |
| `ghost` | `transparent` | `--text-secondary` | ninguno | Acciones terciarias, toolbar |
| `danger` | `--error` | white | ninguno | Confirmaciones destructivas |

**Estados:** default, hover (oscurece 8%), focus-visible (outline 2px `--accent`, offset 2px), active (oscurece 12%), disabled (opacity 0.4, cursor not-allowed), loading (spinner reemplaza texto, botón deshabilitado).

**Tamaños:**
- `sm`: padding 4px 8px, font 12px
- `md` (default): padding 6px 12px, font 14px
- `lg`: padding 10px 20px, font 14px

### 2.2 Input de texto

Fondo `--bg-raised`, borde `--border-default`, padding 8px 12px, font 14px. Focus: borde `--accent`, ring sutil 0 0 0 3px `--accent-subtle`. Error: borde `--error`, mensaje debajo en 12px. Disabled: opacity 0.5.

Tipos: text, textarea (resize vertical), number, password (con toggle de visibilidad), search (con icono de lupa).

### 2.3 Select

Igual que input pero con flecha a la derecha (`ChevronDown`). Opciones en dropdown con fondo `--bg-surface`, shadow `--shadow-sm`, max-height 280px con scroll. Opción seleccionada: check a la izquierda + fondo `--accent-subtle`. Grupos con label en `--text-secondary` 11px uppercase.

### 2.4 Checkbox y radio

Cuadrado de 16px con borde `--border-default`. Checked: fondo `--accent`, check blanco. Indeterminate: línea horizontal. Label al lado con 8px de gap. Focus-visible: ring alrededor.

### 2.5 Toggle (switch)

Track 36×20px, thumb 16×16px. Off: track `--border-default`, thumb blanco. On: track `--accent`, thumb blanco desplazado. Transición 200ms.

### 2.6 Badge / tag

Padding 2px 8px, radius 2px, font 11px font-weight 500.

| Variante | Fondo | Texto |
|---|---|---|
| `default` | `--bg-raised` | `--text-secondary` |
| `accent` | `--accent-subtle` | `--accent` |
| `success` | `--success-subtle` | `--success` |
| `warning` | `--warning-subtle` | `--warning` |
| `error` | `--error-subtle` | `--error` |
| `info` | `--info-subtle` | `--info` |

### 2.7 Tooltip

Fondo `--bg-inverse`, texto `--text-inverse`, padding 4px 8px, radius 4px, font 12px. Aparece con delay de 400ms, desaparece instantáneo al salir. Posición preferida: arriba. Flecha de 4px apuntando al trigger. Max-width 280px.

### 2.8 Modal / dialog

Overlay: fondo negro 40% opacidad. Contenido: fondo `--bg-surface`, radius 6px, padding 24px, shadow `--shadow-md`, max-width según contexto (480px confirmación, 640px formulario, 960px editor). Focus trap. Escape cierra. Título 20px, cuerpo 14px, footer con acciones alineadas a la derecha.

### 2.9 Toast / snackbar

Entra desde abajo-derecha. Fondo `--bg-surface`, borde izquierdo de 3px con color semántico, padding 12px 16px, shadow `--shadow-sm`. Auto-dismiss en 5s para info/success, manual para warning/error (con botón cerrar). Stack de máximo 3.

### 2.10 Card

Fondo `--bg-surface`, borde `--border-default`, radius 4px, padding 16px. Hover: sin cambio (las cards no son clickeables por defecto). Card clickeable: cursor pointer, hover eleva a `--shadow-sm`, active `--shadow-none`.

### 2.11 Tabs

Barra horizontal con bottom-border. Tab inactivo: texto `--text-secondary`, sin borde inferior, padding 8px 16px. Tab activo: texto `--text-primary`, borde inferior 2px `--accent`. Hover en inactivo: texto `--text-primary`. Focus-visible: ring interior.

### 2.12 Empty state

Centrado en el área de contenido. Icono 48px en `--text-tertiary`. Título 15px `--text-primary`. Descripción 14px `--text-secondary`. Acción principal como botón. Máximo 320px de ancho.

### 2.13 Skeleton loader

Rectángulos con fondo `--bg-raised`, animación de shimmer (gradient que se mueve de izquierda a derecha, 1.5s infinite). Respeta `prefers-reduced-motion`: sin animación, solo pulso de opacidad.

### 2.14 Icono de rol

Sin imágenes externas, sin caras humanas, cuerpos, iniciales ni mascotas. Cada rol se representa con una cabeza de robot ilustrada original (`RoleIcon`), del mismo estilo serio en todos los roles: contorno de línea, casco con gradiente y profundidad, visor oscuro con dos sensores, antena y orejas, y un color propio por rol (`lead`, `product`, `architect`, `design`, `build`, `qa`, `security`, `release`, `review`, `chat`, `intake`). En la esquina lleva una insignia pequeña con el glifo del rol (`ui/src/ui/Icon.tsx`). Tamaños: 24–30px (compacto), 44–56px (cards y detalle), 76px (editor); se mantiene legible en tema claro y oscuro. Los estados activo/te necesita pulsan suavemente sin cambiar la figura. Tampoco hay ícono de persona en los estados vacíos: se usa el robot genérico de agentes.

### 2.15 Diff viewer

Monoespaciada 13px. Líneas agregadas: fondo `--success-subtle`, gutter verde. Líneas eliminadas: fondo `--error-subtle`, gutter rojo. Números de línea en `--text-tertiary`. Header de archivo como badge. Colapso de secciones sin cambios (`... 4 líneas sin cambios ...`).

### 2.16 Pipeline graph

Nodos como rectángulos 180×64px, radius 4px, borde 1px. Estados del nodo:

| Estado | Borde | Fondo | Icono |
|---|---|---|---|
| Pendiente | `--border-default` | `--bg-surface` | círculo vacío |
| Activo (corriendo) | `--accent` 2px | `--accent-subtle` | spinner |
| Completado | `--success` | `--success-subtle` | check |
| Rechazado | `--error` | `--error-subtle` | X |
| Esperando usuario | `--warning` 2px | `--warning-subtle` | bell |
| Saltado | `--border-default` dashed | `--bg-subtle` | menos |

Aristas: líneas con flecha, color `--border-default`. Flujo activo: segmentos animados en `--accent` (la "cinta transportadora"). Grupos paralelos: recuadro punteado alrededor de los nodos en paralelo, label "en paralelo" arriba.

### 2.17 Propuesta del chat (proposal card)

Card dentro del flujo del chat con borde izquierdo de 3px `--accent`. Título de la propuesta, resumen, y botones de acción: confirmar / editar / descartar. Icono según tipo (ticket nuevo, cambio, reapertura, etc.).

---

## 3. Accesibilidad

### 3.1 Contraste

Todos los textos cumplen **WCAG 2.1 AA** (4.5:1 texto normal, 3:1 texto grande y componentes de UI). Los colores se verifican en ambos modos (claro y oscuro). Los badges semánticos no transmiten información solo por color: siempre van acompañados de un icono o texto.

### 3.2 Orden de foco

El orden de tab sigue el orden visual de lectura: izquierda a derecha, arriba a abajo. En layouts de dos columnas, la columna izquierda se recorre primero. Los elementos interactivos reciben foco visible: outline de 2px `--accent`, offset 2px. No se elimina `outline` en ningún elemento.

### 3.3 Navegación por teclado

| Tecla | Acción |
|---|---|
| `Tab` / `Shift+Tab` | Mover foco entre elementos interactivos |
| `Enter` / `Space` | Activar botón, link, toggle |
| `Escape` | Cerrar modal, dropdown, toast; cancelar edición |
| `Arrow` | Navegar dentro de tabs, menús, pipeline graph |
| `Ctrl+Tab` | Siguiente pestaña de proyecto |
| `Ctrl+Shift+Tab` | Pestaña anterior |
| `Ctrl+N` | Nuevo ticket |
| `Ctrl+K` | Búsqueda rápida (command palette) |
| `Ctrl+,` | Abrir configuración |
| `Ctrl+1..9` | Ir a pestaña de proyecto N |
| `Ctrl+L` | Focus en el chat |
| `?` | Mostrar atajos de teclado |

### 3.4 Pipeline desde el teclado

El grafo del pipeline en vivo tiene una **vista de lista alternativa** (toggle con botón o tecla `V`). La vista de lista muestra los nodos en orden de ejecución como una lista vertical, con el estado de cada uno. En el grafo, las flechas permiten navegar de nodo en nodo; Enter abre el detalle del nodo.

### 3.5 Reduced motion

`prefers-reduced-motion: reduce`:
- Se eliminan todas las animaciones de movimiento (slide, fade, scale).
- La cinta transportadora del pipeline se reemplaza por un borde pulsante.
- Los toasts aparecen sin transición.
- Los modales aparecen instantáneamente.

### 3.6 Screen reader

- Los estados del pipeline se anuncian con `aria-live="polite"` cuando cambian.
- Los iconos sin texto tienen `aria-label`.
- Los badges de estado incluyen el texto legible (no solo el color).
- Los modales usan `role="dialog"`, `aria-modal="true"`, `aria-labelledby`.
- El diff viewer tiene `role="region"` con `aria-label` descriptivo.

### 3.7 Lectura legible

El texto de modelos se renderiza como texto plano o Markdown sanitizado (sin HTML raw, sin imágenes remotas, links solo http(s) con confirmación). Se usa `lang="es"` en el documento.

---

## 4. Responsive y ventanas

### 4.1 Ventana mínima: 1100×700

En este tamaño:
- La sidebar de proyectos se colapsa a iconos (48px de ancho).
- El layout de dos columnas (chat/queue, ticket graph/log) se mantiene pero con proporción 40/60.
- El editor de pipeline muestra solo canvas + inspector (la paleta se oculta detrás de un toggle).
- Los modales ocupan el 90% del viewport.

### 4.2 1440px (típico laptop externo)

Layout completo. Sidebar expandida (240px). Dos columnas con proporción 35/65. El pipeline editor muestra paleta + canvas + inspector.

### 4.3 1920px+ (monitor externo)

Se aprovecha el espacio horizontal:
- El pipeline editor expande el canvas.
- El diff viewer muestra hasta 120 caracteres por línea.
- El log de herramientas puede mostrarse como panel lateral en vez de overlay.
- Máximo de contenido: 1440px centrado para texto largo (chat, templates).

### 4.4 Comportamiento general

No hay breakpoint móvil — es una app de escritorio. Pero los paneles son redimensionables (drag divider) y recuerdan su tamaño. Los layouts usan CSS Grid con `minmax()` para que nada se rompa entre 1100 y cualquier tamaño superior.

---

## 5. Pantalla 1 — App shell

### 5.1 Layout

```
┌─────────────────────────────────────────────────────────────────┐
│ ⚙ factory-graph        [● servicio activo]    🔔 3   ⚙   ◑/◐  │
├────┬────────────────────────────────────────────────────────────┤
│    │  ┌─ pestañas de proyecto ────────────────────────────────┐ │
│ 📁 │  │ [mi-app ●] [web-landing] [+ agregar]                 │ │
│ M  │  └───────────────────────────────────────────────────────┘ │
│ I  │                                                            │
│ 📁 │  ┌──────────────────────────────────────────────────────┐  │
│ O  │  │                                                      │  │
│ T  │  │           CONTENIDO DE LA PESTAÑA ACTIVA             │  │
│ R  │  │                                                      │  │
│ A  │  │                                                      │  │
│ 📁 │  │                                                      │  │
│ P  │  │                                                      │  │
│ 3  │  │                                                      │  │
│    │  └──────────────────────────────────────────────────────┘  │
│    │                                                            │
│ ⚙ │  [💬 Te necesita: 2]                                      │
└────┴────────────────────────────────────────────────────────────┘
```

**Header (48px de alto):**
- Izquierda: logo/texto "factory-graph" + estado del servicio.
- Derecha: inbox "te necesita" con contador, settings, toggle tema.

**Sidebar izquierda (48px colapsada / 240px expandida):**
- Lista de proyectos agregados. Cada uno muestra: icono de carpeta, nombre (cortado con ellipsis), dot de estado (verde = idle, ámbar = corriendo, rojo = error, gris = sin conectar).
- Botón "+ agregar proyecto" al final.
- Botón de settings al fondo.

**Barra de pestañas (36px):**
- Pestañas horizontales con el nombre de cada proyecto abierto y un botón × visible para cerrarla. El botón tiene etiqueta accesible con el nombre del proyecto y funciona con teclado (Tab, Enter y Espacio).
- La activa tiene borde inferior ámbar.
- "+ agregar" al final como ghost button.
- Si hay pestañas cerradas, junto al inbox aparece "Cerradas N": un menú con los proyectos cerrados para volver a abrirlos sin agregarlos de nuevo. Se cierra con Escape o con un click afuera.
- Cerrar una pestaña no borra, pausa ni cambia el proyecto: solo la oculta. Las pestañas cerradas se recuerdan entre reinicios.
- Si se cierra la última pestaña abierta estando activa, se muestra una pantalla con los proyectos cerrados para reabrir y el botón para agregar un proyecto. Si no hay proyectos, queda el welcome de siempre. Con proyectos pero todos cerrados, la pantalla inicial muestra esa misma lista en lugar de redirigir a un proyecto cerrado.
- Ir a cualquier pantalla de un proyecto cerrado (el menú, un ticket del inbox o un link directo) vuelve a abrir su pestaña, en su lugar original de la lista.

**Footer (32px, solo cuando hay algo):**
- Barra "Te necesita: N" — link directo al inbox.

### 5.2 Estados

#### Servicio no corriendo

El header muestra `[○ servicio detenido]` en `--error`. Toda el área de contenido muestra un empty state:

```
┌──────────────────────────────────────┐
│                                      │
│              ⊘                       │
│                                      │
│     El servicio no está corriendo    │
│                                      │
│     La factory necesita el servicio  │
│     para trabajar.                   │
│                                      │
│     [ Iniciar servicio ]             │
│                                      │
└──────────────────────────────────────┘
```

El botón ejecuta `systemctl --user start factory-graph`. Si falla, se muestra un toast con el error.

#### Sin proyectos

Empty state en el área de contenido:

```
┌────────────────────────────────────────────┐
│                                            │
│                    📁                      │
│                                            │
│          Todavía no hay proyectos          │
│                                            │
│     Agregá un repo para empezar a          │
│     mandar tickets.                        │
│                                            │
│     [ Agregar proyecto ]                   │
│                                            │
└────────────────────────────────────────────┘
```

#### Cargando proyecto

Skeleton loader con la forma del project home.

### 5.3 Agregar proyecto

Modal de 640px. Secciones:

**Paso 1: Elegir repo**
```
┌───────────────────────────────────────────────┐
│  Agregar proyecto                        [✕]  │
├───────────────────────────────────────────────┤
│                                               │
│  REPOSITORIO                                  │
│  ┌─────────────────────────────────┐ [📂]    │
│  │ /home/arian/code/mi-app         │         │
│  └─────────────────────────────────┘         │
│                                               │
│  ┌─ Verificaciones ─────────────────────────┐ │
│  │ ✓ Es un repositorio git                  │ │
│  │ ✓ Tiene al menos un commit               │ │
│  │ ✓ No usa Git LFS                         │ │
│  │ ✓ Working copy limpia                    │ │
│  │   (o: ⚠ Tiene cambios sin commitear —   │ │
│  │    la factory trabaja en worktree        │ │
│  │    aparte, no afecta tu checkout)        │ │
│  └──────────────────────────────────────────┘ │
│                                               │
│              [ Cancelar ]  [ Siguiente ]       │
└───────────────────────────────────────────────┘
```

Las verificaciones se ejecutan al seleccionar la carpeta y se muestran en tiempo real (cada una con spinner → check/X).

**Paso 2: Configuración**
```
┌───────────────────────────────────────────────┐
│  Agregar proyecto                        [✕]  │
├───────────────────────────────────────────────┤
│                                               │
│  RAMA DE INTEGRACIÓN                          │
│  ┌──────────────────────────┐                 │
│  │ dev                  ▾   │  ← select de   │
│  └──────────────────────────┘    ramas        │
│                               existentes      │
│  CHECKS                                       │
│  ┌──────────────────────────────────┐         │
│  │ make test                    [✕] │         │
│  └──────────────────────────────────┘         │
│  ┌──────────────────────────────────┐         │
│  │ make lint                    [✕] │         │
│  └──────────────────────────────────┘         │
│  [+ Agregar check]                            │
│                                               │
│  PIPELINE                                     │
│  ○ Usar la pipeline por defecto              │
│  ○ Cargar desde archivo...                    │
│                                               │
│  MODO                                         │
│  ┌──────────────────────────────────────┐     │
│  │ ○ Automático                         │     │
│  │   Mandás el ticket y la factory      │     │
│  │   trabaja sola hasta integrar.       │     │
│  │                                      │     │
│  │ ○ Manual                             │     │
│  │   Arrancás cada ticket, probás el    │     │
│  │   resultado y aprobás antes de       │     │
│  │   integrar.                          │     │
│  └──────────────────────────────────────┘     │
│                                               │
│         [ Atrás ]           [ Agregar ]       │
└───────────────────────────────────────────────┘
```

**Copys de verificación:**
- ✓ "Es un repositorio git"
- ✓ "Tiene al menos un commit"
- ✗ "No es un repositorio git" → "Elegí una carpeta que sea un repo git."
- ✗ "No tiene commits" → "El repo no tiene ningún commit. Hacé al menos uno antes de agregarlo."
- ✗ "Usa Git LFS" → "La factory no soporta repositorios con Git LFS. Quitá los atributos `filter=` antes de continuar."
- ⚠ "Tiene cambios sin commitear" → "Tu working copy tiene cambios. La factory trabaja en un worktree aparte, así que no afecta, pero es buena idea commitear antes."

### 5.4 Interacciones

- **Click en proyecto de sidebar:** cambia a ese proyecto.
- **Ctrl+1..9:** salta a la pestaña N visible (nunca a una cerrada).
- **Ctrl+Tab / Ctrl+Shift+Tab:** cicla pestañas.
- **Click en 🔔 contador:** abre el inbox "te necesita".
- **Click en ◑/◐:** toggle tema claro/oscuro.
- **Middle-click en tab:** cierra la pestaña (el proyecto sigue agregado).
- **Botón × en tab:** cierra la pestaña sin pedir confirmación. Si era la activa, va a la pestaña de la derecha o, si no hay, a la de la izquierda; si no queda ninguna, va a la pantalla de pestañas cerradas. Si no era la activa, no cambia la pantalla actual.
- **Menú "Cerradas":** lista los proyectos cerrados; elegir uno lo abre de nuevo y va a su pantalla.

### 5.5 Inbox "Te necesita" (global)

Se accede desde el header. Es un panel lateral o vista que lista todos los tickets en estado `needs_you` de todos los proyectos, agrupados por proyecto. Cada entrada muestra:
- Título del ticket
- Motivo (pregunta del pipeline, proveedor sin key, error de sandbox, etc.)
- Hace cuánto
- Badge de prioridad

Click en una entrada → lleva al ticket en vivo.

---

## 6. Pantalla 2 — Project home

### 6.1 Layout

```
┌────────────────────────────────────────────────────────────────┐
│  mi-app                          ● idle   [▶ nuevo ticket]     │
├─────────────────────────────┬──────────────────────────────────┤
│                             │                                  │
│  CHAT                       │  COLA                            │
│                             │                                  │
│  ┌───────────────────────┐  │  ┌────────────────────────────┐  │
│  │ 💬 Mensaje del chat   │  │  │ #1  ● Agregar health EP    │  │
│  │                       │  │  │     high · manual · queued  │  │
│  │ [input de chat...]    │  │  ├────────────────────────────┤  │
│  │                       │  │  │ #2  ○ Refactor de auth     │  │
│  └───────────────────────┘  │  │     normal · auto · queued  │  │
│                             │  ├────────────────────────────┤  │
│                             │  │ #3  ○ Fix de validación    │  │
│                             │  │     low · auto · queued     │  │
│                             │  └────────────────────────────┘  │
│                             │                                  │
│                             │  [▶ Arrancar] [⏸ Pausar todo]   │
│                             │                                  │
├─────────────────────────────┴──────────────────────────────────┤
│  ✅ Trabajo terminado listo para mergear                       │
│  ┌──────────────────────────────────────────────────────────┐  │
│  │ #t-a1b2c3d4  "Agregar endpoint de salud"                │  │
│  │  Review: accept · Checks: 3/3 pass · Listo en dev       │  │
│  │                                        [ Mergear → ]     │  │
│  └──────────────────────────────────────────────────────────┘  │
└────────────────────────────────────────────────────────────────┘
```

**Header del proyecto:** nombre, estado global (idle/running/waiting), botón de nuevo ticket.

**Columna izquierda — Chat (40% del ancho):**
- Flujo de mensajes del chat (ver Pantalla 5 para detalle).
- Input al pie.

**Columna derecha — Cola (60% del ancho):**
- Lista de tickets en la cola, ordenados por prioridad.
- Cada ticket muestra: número, estado (dot), título, prioridad, modo, estado de la cola.
- Click en ticket → lo abre en la vista de ticket en vivo.

**Panel inferior — "Trabajo terminado" (solo cuando hay):**
- Aparece cuando un ticket terminó y está en la rama de integración.
- Click en "Mergear" → lleva a la pantalla de Merge.

### 6.2 Estados de la cola

| Estado | Badge | Copys |
|---|---|---|
| queued, manual | ○ gris | "esperando que arranques" |
| queued, auto | ○ gris | "en cola" |
| running | ● ámbar pulsante | "trabajando…" |
| paused | ◼ gris | "en pausa" |
| needs_you | 🔔 ámbar | "te necesita" |
| done | ● verde | "terminado" |
| failed | ● rojo | "falló" |
| cancelled | ○ tachado | "cancelado" |

### 6.3 Estados de la pantalla

#### Cola vacía (sin tickets)

```
┌────────────────────────────────────┐
│                                    │
│            📋                      │
│                                    │
│     La cola está vacía             │
│                                    │
│     Mandá un ticket para           │
│     que la factory empiece         │
│     a trabajar.                    │
│                                    │
│     [ Nuevo ticket ]               │
│                                    │
└────────────────────────────────────┘
```

#### Cargando

Skeleton: 3 filas de la cola con shimmer, el chat con 2 bloques de mensaje.

#### Error de conexión con el servicio

El header muestra "○ servicio detenido" y el área de contenido se reemplaza con el empty state de servicio no corriendo (ver §5.3).

#### Provider sin key

Si un proyecto necesita un provider que no tiene key configurada, el ticket correspondiente en la cola muestra un badge "⚠ sin key" y al hacer click se ve el motivo en el detalle: "Este ticket necesita OpenCode Go pero no hay key configurada. Configurá la key en Ajustes."

### 6.4 Interacciones en la cola

- **Click en ticket:** lo abre en la vista de ticket en vivo.
- **Click derecho (context menu):** Prioridad (high/normal/low), Pausar, Reanudar, Cancelar, Eliminar.
- **Drag & drop:** reordena los tickets manuales (cambia prioridad implícita).
- **Botón "Arrancar":** (solo en modo manual) arranca el siguiente ticket de la cola.
- **Botón "Pausar todo":** pausa todos los tickets en cola.

### 6.5 Teclado

- `Ctrl+N` → nuevo ticket.
- `Enter` en un ticket de la cola → abre ticket en vivo.
- `Delete` con ticket seleccionado → confirma cancelación.

---

## 7. Pantalla 3 — Nuevo ticket

### 7.1 Layout

```
┌─────────────────────────────────────────────────────────────┐
│  ← Volver a mi-app          Nuevo ticket                    │
├─────────────────────────────────────────────────────────────┤
│                                                             │
│  TIPO DE TICKET                                             │
│  ┌──────────┬──────────┬──────────┬───────────┐            │
│  │ 🚀       │ 🐛       │ 🔧       │ 🔬        │            │
│  │ Feature  │ Bug      │ Refactor │ Invest-   │            │
│  │          │          │          │ igación   │            │
│  └──────────┴──────────┴──────────┴───────────┘            │
│                                                             │
│  ┌─ Formulario dinámico según tipo ──────────────────────┐  │
│  │                                                        │  │
│  │  TÍTULO                                                │  │
│  │  ┌──────────────────────────────────────────────┐      │  │
│  │  │ Agregar endpoint de salud                    │      │  │
│  │  └──────────────────────────────────────────────┘      │  │
│  │                                                        │  │
│  │  DESCRIPCIÓN                                           │  │
│  │  ┌──────────────────────────────────────────────┐      │  │
│  │  │ POST /health debe devolver 200 con el        │      │  │
│  │  │ estado de las dependencias.                   │      │  │
│  │  │                                              │      │  │
│  │  └──────────────────────────────────────────────┘      │  │
│  │                                                        │  │
│  │  CRITERIOS DE ACEPTACIÓN (opcional)                   │  │
│  │  ┌──────────────────────────────────────────────┐      │  │
│  │  │ - GET /health devuelve 200                   │      │  │
│  │  │ - Responde en menos de 100ms                 │      │  │
│  │  └──────────────────────────────────────────────┘      │  │
│  │  [+ Agregar criterio]                                  │  │
│  │                                                        │  │
│  │  CONTEXTO ADICIONAL (opcional)                         │  │
│  │  ┌──────────────────────────────────────────────┐      │  │
│  │  │                                              │      │  │
│  │  └──────────────────────────────────────────────┘      │  │
│  │                                                        │  │
│  └────────────────────────────────────────────────────────┘  │
│                                                             │
│                              [ Descartar ]  [ Revisar → ]   │
└─────────────────────────────────────────────────────────────┘
```

### 7.2 Templates

Cada tipo de ticket tiene campos predefinidos:

| Campo | Feature | Bug | Refactor | Investigación |
|---|---|---|---|---|
| Título | required | required | required | required |
| Descripción | required | required | required | required |
| Criterios de aceptación | optional | optional | optional | Hipótesis a verificar |
| Comportamiento actual | — | required | — | — |
| Comportamiento esperado | — | required | — | — |
| Pasos para reproducir | — | optional | — | — |
| Código / módulo objetivo | — | — | required | — |
| Motivación | optional | — | required | optional |
| Pregunta a responder | — | — | — | required |
| Alcance de la búsqueda | — | — | — | optional |
| Contexto adicional | optional | optional | optional | optional |

**Copys de placeholder:**
- Feature descripción: "Contá qué tiene que hacer y por qué."
- Bug descripción: "¿Qué pasa? ¿Qué debería pasar?"
- Refactor descripción: "¿Qué querés cambiar y por qué?"
- Investigación descripción: "¿Qué querés investigar y por qué?"

### 7.3 Revisión previa (preflight)

Después de "Revisar", la pantalla muestra lo que la factory entiende y lo que necesita resolver:

```
┌─────────────────────────────────────────────────────────────┐
│  ← Volver              Revisión previa                       │
├─────────────────────────────────────────────────────────────┤
│                                                             │
│  LO QUE SE ENTIENDE                                         │
│  ┌─────────────────────────────────────────────────────┐    │
│  │  ✓ Título claro                                     │    │
│  │  ✓ Descripción con lo suficiente para arrancar      │    │
│  │  ✓ 2 criterios de aceptación                        │    │
│  └─────────────────────────────────────────────────────┘    │
│                                                             │
│  SUPUESTOS QUE LA FACTORY VA A HACER                        │
│  ┌─────────────────────────────────────────────────────┐    │
│  │  ⚙ No mencionaste framework de testing — la         │    │
│  │    factory va a usar el que ya hay en el proyecto.  │    │
│  │                                                     │    │
│  │  ⚙ No especificaste el formato de respuesta —       │    │
│  │    la factory va a usar JSON estándar.              │    │
│  └─────────────────────────────────────────────────────┘    │
│                                                             │
│  PREGUNTAS QUE BLOQUEAN                                     │
│  ┌─────────────────────────────────────────────────────┐    │
│  │  (ninguna — se puede arrancar)                      │    │
│  └─────────────────────────────────────────────────────┘    │
│                                                             │
│  Si los supuestos no te cierran, volvé y ajustalos.        │
│  Si no, la factory los resuelve sola.                       │
│                                                             │
│                       [ ← Volver a editar ]  [ Mandar ]    │
└─────────────────────────────────────────────────────────────┘
```

Si hay preguntas que bloquean, se muestran en rojo y el botón "Mandar" se deshabilita hasta responderlas o marcarlas como "la factory decide":

```
│  PREGUNTAS QUE BLOQUEAN                                     │
│  ┌─────────────────────────────────────────────────────┐    │
│  │  ? ¿Qué puerto debe escuchar el health endpoint?    │    │
│  │    ┌─────────────────────────────────────────┐      │    │
│  │    │                                          │      │    │
│  │    └─────────────────────────────────────────┘      │    │
│  │    ○ La factory decide                              │    │
│  └─────────────────────────────────────────────────────┘    │
```

### 7.4 Estados

- **Campos incompletos required:** borde rojo en el campo, mensaje "Este campo es necesario."
- **Título demasiado largo (>120 chars):** warning "El título es largo. Tratá de resumirlo en una línea."
- **Ticket duplicado probable:** si existe un ticket similar en la cola, muestra "Ya hay un ticket parecido en la cola: #t-a1b2 — ¿querés abrirlo a él?"

### 7.5 Texto largo

Si el usuario pega texto muy largo (>5000 chars) en cualquier campo, se muestra: "Esto es mucho texto. ¿Seguro que querés mandarlo todo? La factory lo lee, pero los tickets cortos salen mejor."

### 7.6 Interacciones

- `Tab` navega entre campos.
- `Ctrl+Enter` en el último campo → "Revisar".
- `Escape` → vuelve a la edición del formulario.
- Links en los supuestos son no-clickeables (son texto informativo).

---

## 8. Pantalla 4 — Ticket en vivo

### 8.1 Layout

```
┌──────────────────────────────────────────────────────────────────┐
│  ← mi-app    #t-a1b2  "Agregar health endpoint"   🔔 2         │
│              ● running · hace 3 min · deepseek-v4.1-flash       │
├──────────────────────────┬───────────────────────────────────────┤
│                          │                                       │
│  PIPELINE                │  DETALLE                              │
│                          │                                       │
│  ┌──────────────────┐    │  ┌─ Log de herramientas ──────────┐  │
│  │ plan ✓           │    │  │ 14:32 read_file("src/app.py")  │  │
│  │    ↓              │    │  │ 14:32 search("health")         │  │
│  │ build ● ─────────│──→ │  │ 14:33 write_file("src/health…  │  │
│  │    ↓              │    │  │ 14:33 run_command("make test") │  │
│  │ checks ○         │    │  │ 14:34   ↳ exit 0 (2.3s)       │  │
│  │    ↓              │    │  └────────────────────────────────┘  │
│  │ ┌─── paralelo ──┐│    │                                       │
│  │ │ qa ○          ││    │  ┌─ Diff ─────────────────────────┐  │
│  │ │ security ○    ││    │  │ + src/health.py         +42    │  │
│  │ │ review ○      ││    │  │ + tests/test_health.py  +28    │  │
│  │ └───────────────┘│    │  │                                  │  │
│  │    ↓              │    │  │  --- a/src/app.py               │  │
│  │ integrate ○       │    │  │  +++ b/src/app.py               │  │
│  └──────────────────┘    │  │  @@ -12,3 +12,8 @@              │  │
│                          │  │  +from .health import health_bp   │  │
│  [Vista lista ▾]         │  │  +app.register_blueprint(...)    │  │
│                          │  └──────────────────────────────────┘  │
│                          │                                       │
│                          │  ┌─ Consumo ──────────────────────┐  │
│                          │  │ tokens in: 45.2k  out: 12.1k   │  │
│                          │  │ costo estimado: $0.03           │  │
│                          │  │ tiempo: 3m 12s                  │  │
│                          │  └────────────────────────────────┘  │
├──────────────────────────┴───────────────────────────────────────┤
│  ┌─ Te necesita ─────────────────────────────────────────────┐   │
│  │ ? ¿Qué formato de respuesta preferís para /health?        │   │
│  │   ┌────────────────────────────────────────────────┐      │   │
│  │   │                                                 │      │   │
│  │   └────────────────────────────────────────────────┘      │   │
│  │                                     [ Responder ]         │   │
│  └────────────────────────────────────────────────────────────┘   │
└──────────────────────────────────────────────────────────────────┘
```

### 8.2 Secciones

**Header del ticket:**
- Botón de volver al project home.
- ID del ticket, título.
- Estado actual con dot de color.
- Hace cuánto empezó.
- Modelo actual del nodo activo.
- Contador de "te necesita" si hay preguntas pendientes.

**Panel izquierdo — Pipeline:**
- Grafo vertical de la pipeline (ver §2.16 para estados de nodo).
- Click en un nodo → muestra el detalle de ese nodo en el panel derecho.
- Toggle "Vista lista" para alternativa accesible.
- Los grupos paralelos se muestran con recuadro punteado.

**Panel derecho — Detalle:**

El detalle cambia según lo que se selecciona:

- **Por defecto (nodo activo):** log de herramientas en tiempo real.
- **Click en "Diff":** diff viewer con los cambios del worktree.
- **Click en "Consumo":** tablas de tokens y costo por modelo.
- **Click en un nodo completado:** veredicto de ese nodo (accept/reject + findings).
- **Click en un nodo de QA/Security/Review:** findings detallados.

**Panel inferior — "Te necesita":**
- Solo visible cuando hay una pregunta o decisión pendiente.
- Input para responder.
- Si es un límite de proveedor: "Todos los modelos de este rol están sin disponibilidad. Podés esperar o configurar otra key."

### 8.3 Veredictos con findings

Cuando un nodo de review muestra un veredicto rechazado:

```
┌─ Veredicto de review ──────────────────────────────────────┐
│                                                              │
│  ✗ Rechazado                                                  │
│  Tree: a1b2c3d                                                │
│                                                              │
│  Findings:                                                    │
│  ┌──────────────────────────────────────────────────────┐    │
│  │ 🔴 Major: El endpoint no valida el Content-Type     │    │
│  │    Puede devolver XML si el cliente lo pide.        │    │
│  │    src/health.py:15                                 │    │
│  ├──────────────────────────────────────────────────────┤    │
│  │ 🟡 Minor: Falta docstring en la función health()    │    │
│  │    src/health.py:3                                  │    │
│  └──────────────────────────────────────────────────────┘    │
│                                                              │
│  Feedback al builder:                                         │
│  "Forzá Content-Type: application/json y agregá docstring." │
└──────────────────────────────────────────────────────────────┘
```

### 8.4 Consumo por modelo

```
┌─ Consumo ────────────────────────────────────────────────────┐
│                                                               │
│  lead (claude-code/opus)                                      │
│  ┌──────────┬──────────┬──────────┬────────┐                 │
│  │ tokens in│ tokens out│ llamadas│ costo  │                 │
│  │   12.4k  │   3.2k   │    2    │ $0.02  │                 │
│  └──────────┴──────────┴──────────┴────────┘                 │
│                                                               │
│  build (opencode-go/deepseek-v4.1-flash)                      │
│  ┌──────────┬──────────┬──────────┬────────┐                 │
│  │ tokens in│ tokens out│ llamadas│ costo  │                 │
│  │   45.2k  │   12.1k  │    8    │ $0.003 │                 │
│  └──────────┴──────────┴──────────┴────────┘                 │
│                                                               │
│  Total estimado: $0.023                                       │
└───────────────────────────────────────────────────────────────┘
```

### 8.5 Cambio sobre ticket en curso

Si el usuario quiere agregar un cambio a un ticket que ya está corriendo, aparece un diálogo:

```
┌───────────────────────────────────────────────────┐
│  Agregar cambio a este ticket               [✕]  │
├───────────────────────────────────────────────────┤
│                                                   │
│  El ticket está en la etapa "build".              │
│                                                   │
│  ○ Esperar al fin de la etapa                     │
│    El cambio se agrega cuando termine la          │
│    etapa actual. Es más seguro.                   │
│                                                   │
│  ○ Interrumpir ahora                              │
│    La etapa actual se cancela y el ticket         │
│    arranca de nuevo con el cambio.                │
│    Pierde el trabajo de esta etapa.               │
│                                                   │
│  ┌───────────────────────────────────────────┐    │
│  │ Cambios a agregar:                         │    │
│  │ ┌───────────────────────────────────────┐  │    │
│  │ │ También validar el header Accept      │  │    │
│  │ └───────────────────────────────────────┘  │    │
│  └───────────────────────────────────────────┘    │
│                                                   │
│                   [ Cancelar ]  [ Aplicar ]       │
└───────────────────────────────────────────────────┘
```

### 8.6 Modo manual: probar, aprobar o rechazar

Cuando el pipeline llega al gate de aprobación (después de review, antes de integrar):

```
┌──────────────────────────────────────────────────────────────┐
│  🔔 Trabajo listo para probar                                │
├──────────────────────────────────────────────────────────────┤
│                                                               │
│  El ticket pasó la review. El resultado está en el worktree  │
│  de integración. Podés probarlo antes de aprobar.            │
│                                                               │
│  ┌──────────────────────────────────────────────────────┐     │
│  │  Diff: 2 archivos, +70 líneas                        │     │
│  │  Checks: 3/3 pasaron                                 │     │
│  │  Review: accept (0 major, 1 minor)                   │     │
│  │  Worktree: ~/.local/state/factory-graph/worktrees/…  │     │
│  │                                                      │     │
│  │  [ Ver diff ]  [ Abrir worktree ]                    │     │
│  └──────────────────────────────────────────────────────┘     │
│                                                               │
│  ¿Qué querés hacer?                                           │
│                                                               │
│  [ ✓ Aprobar e integrar ]                                     │
│  [ ✗ Rechazar con comentarios ]                               │
│                                                               │
│  ┌──────────────────────────────────────────────────────┐     │
│  │ (si rechazás)                                         │     │
│  │ Comentarios para el builder:                          │     │
│  │ ┌──────────────────────────────────────────────────┐ │     │
│  │ │ El manejo de error debería ser más específico…   │ │     │
│  │ └──────────────────────────────────────────────────┘ │     │
│  └──────────────────────────────────────────────────────┘     │
└──────────────────────────────────────────────────────────────┘
```

### 8.7 Estados

#### Ticket loading

Skeleton del layout completo.

#### Ticket finished (done)

El header cambia a verde:
```
│  #t-a1b2  "Agregar health endpoint"   ✅ terminado          │
│  Integrado en dev · hace 12 min · costo total: $0.04        │
```

El panel de pipeline muestra todo en verde. El panel derecho muestra un resumen final.

#### Ticket failed

Header rojo:
```
│  #t-a1b2  "Agregar health endpoint"   ✗ falló               │
│  Motivo: 3 rondas de build sin pasar review                 │
```

Se muestra la pregunta que generó el fallo y opciones: "Reintentar", "Editar y reintentar", "Descartar".

#### Ticket cancelled

Header gris:
```
│  #t-a1b2  "Agregar health endpoint"   ○ cancelado           │
```

#### Long text en log

El log de herramientas tiene scroll interno con max-height. Si una línea es muy larga (>200 chars), se trunca con "… (1.2kB)" y se expande al hacer click.

### 8.8 Teclado

- `1..9` → selecciona el nodo N del pipeline.
- `L` → focus en el log.
- `D` → muestra el diff.
- `R` → si hay pregunta pendiente, focus en el input de respuesta.
- `Escape` → vuelve al project home.

---

## 9. Pantalla 5 — Chat

### 9.1 Layout

```
┌─────────────────────────────────────────┐
│  💬 Chat de mi-app                       │
├─────────────────────────────────────────┤
│                                         │
│  ┌───────────────────────────────────┐  │
│  │ 🧑 Vos                            │  │
│  │ Hacé un endpoint de health        │  │
│  └───────────────────────────────────┘  │
│                                         │
│  ┌───────────────────────────────────┐  │
│  │ 🤖 Factory                        │  │
│  │ Entendido. Armo un ticket?        │  │
│  │                                   │  │
│  │ ┌─ Propuesta ──────────────────┐ │  │
│  │ │ 📝 Crear ticket:             │ │  │
│  │ │ "Agregar endpoint de health" │ │  │
│  │ │ Tipo: feature                │ │  │
│  │ │ Prioridad: normal            │ │  │
│  │ │                              │ │  │
│  │ │ [ ✓ Confirmar ] [ ✏ Editar ]│ │  │
│  │ └──────────────────────────────┘ │  │
│  └───────────────────────────────────┘  │
│                                         │
│  ┌───────────────────────────────────┐  │
│  │ 🧑 Vos                            │  │
│  │ (confirmó la propuesta)           │  │
│  └───────────────────────────────────┘  │
│                                         │
│  ┌───────────────────────────────────┐  │
│  │ 🤖 Factory                        │  │
│  │ Listo, ticket #t-a1b2 creado y   │  │
│  │ en cola. ¿Querés que lo arranque │  │
│  │ ahora?                            │  │
│  │                                   │  │
│  │ ┌─ Propuesta ──────────────────┐ │  │
│  │ │ ▶ Arrancar ticket #t-a1b2    │ │  │
│  │ │ [ ✓ Dale ]  [ Después ]     │ │  │
│  │ └──────────────────────────────┘ │  │
│  └───────────────────────────────────┘  │
│                                         │
│  ┌───────────────────────────────────┐  │
│  │ 🤖 Factory                        │  │
│  │ El ticket #t-a1b2 terminó.       │  │
│  │ Pasó review y está en dev.       │  │
│  │                                   │  │
│  │ ┌─ Propuesta ──────────────────┐ │  │
│  │ │ ✅ Listo para mergear        │ │  │
│  │ │ 2 archivos, +70 líneas       │ │  │
│  │ │ [ Mergear → ]  [ Ver diff ] │ │  │
│  │ └──────────────────────────────┘ │  │
│  └───────────────────────────────────┘  │
│                                         │
├─────────────────────────────────────────┤
│  ┌──────────────────────────────┐ [➤]   │
│  │ Escribí un mensaje…          │       │
│  └──────────────────────────────┘       │
└─────────────────────────────────────────┘
```

### 9.1.1 Historial y modelo del chat

- El selector de conversaciones está siempre que exista al menos una, incluso parado en una conversación nueva vacía. Cada opción muestra el título (o "Sin título") y la fecha/hora de última actividad, y se mantiene entre reinicios de la app y del servicio.
- "Nueva" abre una conversación vacía; "Archivar" pide confirmación y saca la conversación de la lista sin borrar sus mensajes.
- El selector de modelo (proveedor + modelo, como en el editor de agentes) se recuerda por conversación en `threads.model`; si no se elige ninguno usa el modelo del agente de chat. Los proveedores sin key o sin sesión aparecen marcados y el trabajo realmente usa el modelo elegido con los permisos del rol `chat`.
- Si otra conversación está generando una respuesta, su opción lo marca ("generando…"). Dentro de la conversación, "Detener" cancela el job y termina el proceso del modelo.

### 9.2 Tipos de mensaje

**Mensaje del usuario:**
- Fondo `--bg-raised`, alineado a la izquierda.
- El mensaje del usuario va a la derecha, sin imagen de persona ni iniciales; el de la factory a la izquierda.
- Label "Vos".

**Mensaje de la factory:**
- Fondo `--bg-surface`, sin imagen de persona ni iniciales; en el estado vacío se muestra el robot de chat.
- Label "Factory".
- Puede contener **propuestas** (cards interactivas).

### 9.3 Propuestas (proposal cards)

Las propuestas son cards dentro del chat con borde izquierdo ámbar. Tipos:

| Tipo | Icono | Acciones |
|---|---|---|
| Crear ticket | 📝 | Confirmar, Editar, Descartar |
| Agregar cambio a ticket en curso | ➕ | Confirmar, Editar, Descartar |
| Arrancar ticket | ▶ | "Dale", "Después" |
| Reabrir ticket | 🔄 | Confirmar, Descartar |
| Cancelar ticket | ✗ | Confirmar, Descartar |
| Cambiar prioridad | ↑ | Confirmar, Descartar |
| Ticket terminado | ✅ | "Mergear →", "Ver diff" |
| Necesita respuesta | ❓ | "Responder" (abre input en ticket en vivo) |

Cada propuesta tiene un estado: pendiente (botones activos), confirmada (check verde, sin botones), descartada (tachada, gris).

### 9.4 Estados

#### Chat vacío (proyecto recién creado)

```
┌─────────────────────────────────────┐
│                                     │
│            💬                       │
│                                     │
│     Empezá una conversación         │
│                                     │
│     Contale a la factory qué        │
│     necesitás y ella arma el        │
│     ticket por vos.                 │
│                                     │
│     Ejemplos:                       │
│     • "Agregá un endpoint de       │
│        health"                      │
│     • "El login no valida el       │
│        email"                       │
│     • "Refactorá el módulo de      │
│        auth"                        │
│                                     │
└─────────────────────────────────────┘
```

#### Chat loading

Skeleton de 2-3 mensajes.

#### Error de envío

Toast: "No se pudo enviar el mensaje. El servicio puede estar caído." + botón "Reintentar".

#### Mensaje largo

El texto del modelo se trunca a 500px de alto con un gradiente y un botón "Ver más". Al expandir, muestra todo el texto.

### 9.5 Interacciones

- `Enter` envía el mensaje.
- `Shift+Enter` agrega una línea nueva.
- `Escape` en una propuesta → la descarta.
- Click en "Editar" de una propuesta → abre un formulario inline para modificar los campos antes de confirmar.
- `Ctrl+L` → focus en el input del chat.
- Scroll arriba carga mensajes anteriores (paginación).

---

## 10. Pantalla 6 — Editor de pipeline

### 10.1 Layout

```
┌──────────────────────────────────────────────────────────────────────┐
│  ← Volver    Pipeline: "default"              [💾 Guardar] [▶ Probar]│
├──────────┬────────────────────────────────────────┬──────────────────┤
│          │                                        │                  │
│ PALETA   │  CANVAS                                │  INSPECTOR       │
│          │                                        │                  │
│ ┌──────┐ │  ┌────┐    ┌────┐    ┌────┐           │  Nodo: build     │
│ │⚙ Agente│ │  │plan│───→│bld │───→│chk │──┐      │                  │
│ ├──────┤ │  └────┘    └────┘    └────┘  │      │  ROLE              │
│ │✓ Checks│ │              │              │      │  ┌──────────────┐  │
│ ├──────┤ │         ┌──────┼──────┐      │      │  │ build        │  │
│ │◇ Cond.│ │         ↓      ↓      ↓      │      │  └──────────────┘  │
│ ├──────┤ │      ┌────┐ ┌────┐ ┌────┐    │      │                  │
│ │? Prega│ │      │ qa │ │sec │ │rev │    │      │  PROVIDER        │
│ ├──────┤ │      └──┬─┘ └──┬─┘ └──┬─┘    │      │  ┌──────────────┐  │
│ │⚑ Aprov│ │         └──────┼──────┘      │      │  │ opencode-go/ │  │
│ ├──────┤ │                ↓             ↓      │  │ deepseek-    │  │
│ │⎇ Inte-│ │           ┌────────┐ ┌────────┐    │  │ v4.1-flash   │  │
│ │  grar │ │           │ review │→│integr. │    │  └──────────────┘  │
│ └──────┘ │           └────────┘ └────────┘    │                  │
│          │                                        │  FALLBACK        │
│          │  [─ paralelo ───────────────]          │  ┌──────────────┐  │
│          │                                        │  │ (ninguno)    │  │
│          │                                        │  └──────────────┘  │
│          │                                        │                  │
│          │                                        │  ESFUERZO        │
│          │                                        │  ┌──────────────┐  │
│          │                                        │  │ high      ▾  │  │
│          │                                        │  └──────────────┘  │
│          │                                        │                  │
│          │                                        │  PERMISOS        │
│          │                                        │  ┌──────────────┐  │
│          │                                        │  │ 🔒 write     │  │
│          │                                        │  │ 🔒 worktree  │  │
│          │                                        │  └──────────────┘  │
│          │                                        │                  │
├──────────┴────────────────────────────────────────┴──────────────────┤
│  ✓ Pipeline válida  ·  8 nodos  ·  2 grupos paralelos               │
└──────────────────────────────────────────────────────────────────────┘
```

### 10.2 Paleta

Los nodos se arrastran al canvas (drag & drop):

| Icono | Tipo | Descripción |
|---|---|---|
| ⚙ | Agente | Un rol que usa un modelo para hacer trabajo (plan, build, review, qa, security, etc.) |
| ✓ | Checks | Ejecuta los checks configurados del proyecto |
| ◇ | Condición | Bifurcación basada en el resultado del nodo anterior |
| ? | Pregunta | Pausa y pregunta al usuario |
| ⚑ | Aprobación | Gate manual: el usuario prueba y aprueba/rechaza |
| ⎇ | Integrar | Commitea y mueve la rama de integración |

### 10.3 Canvas

- Grid de puntos sutiles como fondo.
- Nodos arrastrables y conectables.
- Zoom: rueda del mouse o botones +/- en la toolbar.
- Minimap en la esquina inferior derecha.
- Las conexiones son líneas con flecha; las que forman un grupo paralelo se envuelven en un rectángulo punteado con label.

### 10.4 Inspector

Panel derecho que muestra las propiedades del nodo seleccionado. Cambia según el tipo de nodo:

**Agente:**
- Rol (select de roles disponibles)
- Provider/modelo (select)
- Fallback chain (lista ordenada)
- Escalación: "Tras 2 rechazos, cambiar a [select]"
- Esfuerzo (low/medium/high)
- Permisos: mostrados como badges con 🔒 (indicando que son del rol y no editables desde la pipeline)

**Checks:**
- Comandos (lista editable)
- Timeout por comando
- Red de sandbox (toggle)

**Condición:**
- Campo a evaluar (select: verdict, exit_code, etc.)
- Operador (==, !=, contains, etc.)
- Valor
- Ruta si true, ruta si false

**Pregunta:**
- Texto de la pregunta
- Placeholder del input

**Aprobación:**
- Instrucciones para el usuario
- Timeout (opcional)

**Integrar:**
- Rama de destino (lectura, viene del proyecto)

### 10.5 Garantías del motor (bloqueadas)

Al pie del inspector, un bloque siempre visible muestra las garantías que el motor impone y que la pipeline no puede cambiar:

```
┌─ Garantías del motor (no editables) ──────────────────┐
│                                                         │
│  🔒 Nada se integra sin review que acepte              │
│  🔒 La review es de un rol que no construyó            │
│  🔒 Los checks corren sobre el árbol exacto            │
│  🔒 Todo lazo tiene límite de rondas                   │
│  🔒 El acceso nunca excede el del rol                  │
│                                                         │
│  Estas garantías las impone el motor, no la pipeline.  │
│  No se pueden desactivar.                              │
└─────────────────────────────────────────────────────────┘
```

### 10.6 Validación

La barra inferior muestra el estado de validez:

- ✓ "Pipeline válida · 8 nodos · 2 grupos paralelos" (verde)
- ✗ "Pipeline inválida" (rojo) + lista de errores debajo:
  - "El nodo 'build' no tiene provider configurado."
  - "Hay un nodo sin conectar: 'qa'."
  - "El grupo paralelo no tiene nodo de merge."
- ⚠ "Pipeline válida con advertencias" (ámbar):
  - "El nodo 'security' no tiene fallback. Si el provider falla, el ticket se detiene."

Los mensajes de validación son en español claro y explican qué hacer.

### 10.7 Guardar / Cargar / Default / Importar

Menu en la toolbar:

- **Guardar:** guarda la pipeline actual (overwrite si ya existe, o save-as).
- **Cargar:** lista de pipelines guardadas + default.
- **Default:** carga la pipeline por defecto (plan → build → checks → qa/security/review → integrate).
- **Importar:** abre un archivo JSON. Antes de aplicar, muestra un diff de permisos:

```
┌───────────────────────────────────────────────────┐
│  Importar pipeline                          [✕]   │
├───────────────────────────────────────────────────┤
│                                                   │
│  Vas a importar "pipeline-propia.json".           │
│  Esto cambia:                                     │
│                                                   │
│  ┌─────────────────────────────────────────────┐  │
│  │  + Se agrega el rol "devops"                │  │
│  │  + El rol "build" cambia a provider          │  │
│  │    "openai/gpt-4.1" (requiere OPENAI_API_KEY)│  │
│  │  + Se agregan 2 comandos de check            │  │
│  │  + El acceso de "review" sube a "verify"     │  │
│  └─────────────────────────────────────────────┘  │
│                                                   │
│  ⚠ Esto puede cambiar permisos y comandos que    │
│  se ejecutan. Revisá los cambios antes de        │
│  aceptar.                                         │
│                                                   │
│             [ Cancelar ]  [ Importar ]            │
└───────────────────────────────────────────────────┘
```

### 10.8 Estados

#### Canvas vacío

```
┌────────────────────────────────────┐
│                                    │
│         Arrastrá nodos de          │
│         la paleta para empezar     │
│                                    │
│         o cargá la pipeline        │
│         por defecto →              │
│                                    │
└────────────────────────────────────┘
```

#### Loading

Skeleton del layout.

#### Error de guardado

Toast: "No se pudo guardar. Verificá los permisos del archivo."

### 10.9 Teclado

- `Delete` / `Backspace` → elimina nodo seleccionado.
- `Ctrl+Z` / `Ctrl+Shift+Z` → undo/redo.
- `Ctrl+S` → guardar.
- `Ctrl+A` → seleccionar todo.
- `Ctrl+D` → duplicar nodo seleccionado.
- Flechas → navegar nodos.
- `Enter` → seleccionar nodo y mostrar en inspector.
- `Escape` → deseleccionar.

---

## 11. Pantalla 7 — Agentes

### 11.1 Layout

```
┌──────────────────────────────────────────────────────────────────┐
│  ← Volver    Agentes                              [+ Nuevo] [⬇]  │
├──────────────────────────────────────────────────────────────────┤
│                                                                  │
│  ┌────────────┐  ┌────────────┐  ┌────────────┐                 │
│  │  ┌──────┐  │  │  ┌──────┐  │  │  ┌──────┐  │                 │
│  │  │ ╱╲   │  │  │  │ ╱──╲ │  │  │  │ ╱╲   │  │                 │
│  │  │ ╲╱   │  │  │  │ ╲──╱ │  │  │  │ ╲╱   │  │                 │
│  │  └──────┘  │  │  └──────┘  │  │  └──────┘  │                 │
│  │            │  │            │  │            │                  │
│  │  Lead      │  │  Builder   │  │  Reviewer  │                 │
│  │  lead      │  │  build     │  │  review    │                 │
│  │            │  │            │  │            │                  │
│  │  Planifica │  │  Implementa│  │  Revisa    │                 │
│  │  el ticket │  │  y corrige │  │  el código │                 │
│  │  y reparte │  │  lo que    │  │  y deja    │                 │
│  │  tareas.   │  │  falla.    │  │  hallazgos │                  │
│  │            │  │            │  │            │                  │
│  │  claude-   │  │  deepseek- │  │  claude-   │                 │
│  │  code/opus │  │  v4.1-flash│  │  code/opus │                 │
│  │            │  │            │  │            │                  │
│  │  🔒read    │  │  🔒write   │  │  🔒read    │                 │
│  │  📋plan    │  │  📋report  │  │  📋verdict │                 │
│  │            │  │            │  │            │                  │
│  │  [ ✏ ]     │  │  [ ✏ ]     │  │  [ ✏ ]     │                 │
│  └────────────┘  └────────────┘  └────────────┘                 │
│                                                                  │
│  ┌────────────┐  ┌ ─ ─ ─ ─ ─ ┐                                  │
│  │  ┌──────┐  │    ┌──────┐                                      │
│  │  │ ╱──╲ │  │  │ ╱╲   │                                       │
│  │  │ ╲──╱ │  │  │ ╲╱   │    + Nuevo agente                     │
│  │  └──────┘  │    └──────┘                                      │
│  │            │                                                    │
│  │  Security  │   O importá un agente desde                      │
│  │  security  │   archivo...                                      │
│  └────────────┘                                                    │
│                                                                  │
└──────────────────────────────────────────────────────────────────┘
```

### 11.2 Card de agente

Cada card muestra:

| Campo | Detalle |
|---|---|
| Icono de rol | Cabeza de robot ilustrada del rol (ver §2.14). 44px. |
| Nombre | Etiqueta del agente: 15px, font-weight 600. Los incorporados usan el nombre de su rol. |
| Rol | Badge con el nombre del rol (lead, build, review, etc.). |
| Descripción | Una línea factual sobre qué hace, 13px, `--text-secondary`. |
| Modelo principal | 12px monoespaciada: provider/modelo. |
| Fallback chain | Lista de modelos de respaldo, 11px. |
| Escalación | "Tras 2 rechazos → [modelo]" |
| Esfuerzo | Badge: low / medium / high. |
| Permisos | Badges con 🔒: `read`, `write`, `verify`. Son del rol, no editables desde acá. |
| Skills | Badges con 📋: items equipados (ej: "git", "python", "testing"). |
| Botón editar | Icono de lápiz, abre el editor. |

### 11.3 Editor de agente

Modal de 640px:

```
┌───────────────────────────────────────────────┐
│  Editar agente                          [✕]   │
├───────────────────────────────────────────────┤
│                                               │
│  ICONO DE ROL     NOMBRE                      │
│  ┌──────┐         ┌──────────────────────┐    │
│  │ ⬡    │         │ Lead                 │    │
│  └──────┘         └──────────────────────┘    │
│                                               │
│  ROL                                          │
│  ┌──────────────────────────────────────┐     │
│  │ lead                             ▾   │     │
│  └──────────────────────────────────────┘     │
│                                               │
│  DESCRIPCIÓN                                  │
│  ┌──────────────────────────────────────┐     │
│  │ Planifica el ticket y reparte tareas │     │
│  └──────────────────────────────────────┘     │
│                                               │
│  MODELO PRINCIPAL                             │
│  ┌──────────────────────────────────────┐     │
│  │ claude-code/opus                 ▾   │     │
│  └──────────────────────────────────────┘     │
│                                               │
│  CADENA DE RESPALDO                           │
│  ┌──────────────────────────────────────┐     │
│  │ 1. opencode-go/glm-5.3          [✕] │     │
│  └──────────────────────────────────────┘     │
│  [+ Agregar modelo]                           │
│                                               │
│  ESCALACIÓN                                   │
│  Tras ┌──2──┐ rechazos consecutivos,          │
│  cambiar a ┌────────────────────────┐         │
│  │ opencode-go/glm-5.3         ▾   │         │
│  └────────────────────────────────┘         │
│                                               │
│  ESFUERZO                                     │
│  ○ low   ● medium   ○ high                   │
│                                               │
│  PERMISOS (del rol, no editables)             │
│  ┌──────────────────────────────────────┐     │
│  │ 🔒 read   🔒 plan                    │     │
│  └──────────────────────────────────────┘     │
│                                               │
│  SKILLS                                       │
│  ┌────────┐ ┌────────┐ ┌────────┐            │
│  │ git    │ │ python │ │ testing│  [+ Agregar]│
│  └────────┘ └────────┘ └────────┘            │
│                                               │
│              [ Eliminar ]  [ Guardar ]        │
└───────────────────────────────────────────────┘
```

### 11.4 Duplicar

Click derecho en una card → "Duplicar". Crea una copia con nombre "Nombre (copia)" y abre el editor.

### 11.5 Importar

Botón "⬇" en el header. Abre un archivo JSON. Antes de importar, muestra un diff de permisos:

```
┌───────────────────────────────────────────────┐
│  Importar agente                        [✕]   │
├───────────────────────────────────────────────┤
│                                               │
│  Agente: "Builder v2" (de agente-propio.json) │
│                                               │
│  Cambios respecto al agente actual:           │
│                                               │
│  ┌─────────────────────────────────────────┐  │
│  │  ~ El modelo cambia de claude-code/    │  │
│  │    opus a anthropic/claude-opus-5-6    │  │
│  │  + Se agrega el skill "terraform"      │  │
│  │  + Se agrega el permiso "verify"       │  │
│  │    (antes solo tenía "read")            │  │
│  └─────────────────────────────────────────┘  │
│                                               │
│  ⚠ Esto cambia permisos y comandos que el    │
│  agente puede ejecutar.                        │
│                                               │
│             [ Cancelar ]  [ Importar ]        │
└───────────────────────────────────────────────┘
```

### 11.6 Estados

#### Sin agentes (imposible, siempre hay defaults)

No aplica — la factory siempre carga los agentes por defecto.

#### Loading

Skeleton de 3-4 cards.

#### Error

Toast con el error.

#### Nombre duplicado

El campo nombre muestra: "Ya existe un agente con ese nombre."

---

## 12. Pantalla 8 — Merge

### 12.1 Layout

```
┌──────────────────────────────────────────────────────────────────┐
│  ← mi-app    Merge: #t-a1b2 "Agregar health endpoint"           │
├──────────────────────────────────────────────────────────────────┤
│                                                                  │
│  ┌─ Pipeline de devops ──────────────────────────────────────┐   │
│  │                                                            │   │
│  │  ┌──────┐    ┌──────────┐    ┌───────┐    ┌───────────┐   │   │
│  │  │tester│───→│resolver  │───→│review │───→│  listo    │   │   │
│  │  │  ✓   │    │  ✓       │    │  ✓    │    │  ●        │   │   │
│  │  └──────┘    └──────────┘    └───────┘    └───────────┘   │   │
│  │                                                            │   │
│  └────────────────────────────────────────────────────────────┘   │
│                                                                  │
│  ┌─ Conflictos resueltos ────────────────────────────────────┐   │
│  │  (ninguno — merge limpio)                                  │   │
│  └────────────────────────────────────────────────────────────┘   │
│                                                                  │
│  ┌─ Checks ──────────────────────────────────────────────────┐   │
│  │  ✓ make test        pass    2.3s                          │   │
│  │  ✓ make lint        pass    1.1s                          │   │
│  │  ✓ make typecheck   pass    4.2s                          │   │
│  └────────────────────────────────────────────────────────────┘   │
│                                                                  │
│  ┌─ Diff final ──────────────────────────────────────────────┐   │
│  │  src/health.py         +42  (nuevo)                       │   │
│  │  src/app.py            +3   (modificado)                  │   │
│  │  tests/test_health.py  +28  (nuevo)                       │   │
│  │                                            [ Ver diff → ]  │   │
│  └────────────────────────────────────────────────────────────┘   │
│                                                                  │
│  ┌────────────────────────────────────────────────────────────┐   │
│  │                                                            │   │
│  │   El merge va a mover la rama dev al commit de este       │   │
│  │   ticket (fast-forward). Tu checkout no se toca.          │   │
│  │                                                            │   │
│  │              [ Mergear a dev ]                             │   │
│  │                                                            │   │
│  └────────────────────────────────────────────────────────────┘   │
│                                                                  │
└──────────────────────────────────────────────────────────────────┘
```

### 12.2 Secciones

**Pipeline de devops:** los pasos que ya se ejecutaron antes de llegar acá (merge tester, conflict resolver, reviewer). Cada uno con su estado.

**Conflictos resueltos:** si hubo conflictos, lista los archivos y cómo se resolvieron. Si fue limpio, dice "(ninguno — merge limpio)".

**Checks:** los checks que pasaron en el árbol mergeado.

**Diff final:** resumen del diff que se va a integrar.

**Botón de merge:** el click final del usuario.

### 12.3 Casos bloqueados

#### Working copy con cambios

Si el usuario tiene cambios en su working copy de la rama de integración:

```
┌──────────────────────────────────────────────────────────────┐
│  ⚠ No se puede mergear automáticamente                       │
│                                                              │
│  Tu rama dev tiene cambios sin commitear en tu checkout.     │
│  La factory no va a mover la rama debajo tuyo.              │
│                                                              │
│  Para mergear, ejecutá en tu terminal:                       │
│                                                              │
│  ┌──────────────────────────────────────────────────────┐    │
│  │ cd /home/arian/code/mi-app                            │    │
│  │ git stash  # o commiteá tus cambios                   │    │
│  │ git merge --ff-only factory/t-a1b2                    │    │
│  └──────────────────────────────────────────────────────┘    │
│                                                              │
│  [ 📋 Copiar comando ]                                       │
│                                                              │
│  Cuando termines, la factory lo detecta y marca el ticket   │
│  como integrado.                                             │
└──────────────────────────────────────────────────────────────┘
```

#### Rama movida

Si la rama de integración fue movida por otro proceso (no fast-forward):

```
┌──────────────────────────────────────────────────────────────┐
│  ⚠ La rama dev se movió                                      │
│                                                              │
│  Alguien (o algo) movió la rama dev desde que este ticket   │
│  terminó. El merge ya no es fast-forward.                    │
│                                                              │
│  Opciones:                                                    │
│  [ Rebase y mergear ]   [ Descartar merge ]                  │
└──────────────────────────────────────────────────────────────┘
```

#### Merge en progreso

Si ya hay un merge en progreso:

```
┌──────────────────────────────────────────────────────────────┐
│  ● Merge en progreso...                                      │
│                                                              │
│  La factory está moviendo la rama dev.                       │
│                                                              │
│  ━━━━━━━━━━━━━━━━━━━━━━━━░░░░░░░░░░░░░░░░░░░                │
│                                                              │
│  Esto tarda unos segundos.                                   │
└──────────────────────────────────────────────────────────────┘
```

### 12.4 Merge exitoso

```
┌──────────────────────────────────────────────────────────────┐
│  ✅ Merge completado                                         │
│                                                              │
│  La rama dev ahora apunta al commit del ticket.             │
│                                                              │
│  Commit: a1b2c3d4                                            │
│  Archivos: 3                                                 │
│  Líneas: +70                                                 │
│                                                              │
│  [ Volver al proyecto ]                                      │
└──────────────────────────────────────────────────────────────┘
```

### 12.5 Estados

#### Pipeline de devops corriendo

Los nodos se van iluminando a medida que avanzan. El usuario espera.

#### Error en pipeline de devops

Un nodo falla → se muestra el error y opciones: "Reintentar", "Ver log", "Cancelar merge".

#### Loading

Skeleton de la pantalla completa.

---

## 13. Pantalla 9 — Configuración

La primera sección es **Idioma**: selector Español / English, persistido en la app; el valor inicial sale del locale del sistema (`es*` → español, si no → inglés).

### 13.1 Layout

```
┌──────────────────────────────────────────────────────────────────┐
│  ← Volver    Configuración                                       │
├──────────┬───────────────────────────────────────────────────────┤
│          │                                                       │
│  NAV     │  CONTENIDO DE SECCIÓN                                 │
│          │                                                       │
│  Provee- │  (ver secciones abajo)                                │
│  dores   │                                                       │
│          │                                                       │
│  Límites │                                                       │
│          │                                                       │
│  Sandbox │                                                       │
│          │                                                       │
│  Doctor  │                                                       │
│          │                                                       │
│  Servi-  │                                                       │
│  cio     │                                                       │
│          │                                                       │
└──────────┴───────────────────────────────────────────────────────┘
```

### 13.2 Sección: Proveedores y keys

```
┌──────────────────────────────────────────────────────────────┐
│  Proveedores                                                  │
├──────────────────────────────────────────────────────────────┤
│                                                               │
│  ┌─ Claude Code ─────────────────────────────────────────┐   │
│  │  Estado: ● conectado (suscripción activa)              │   │
│  │  Método: Claude Code (login del usuario)               │   │
│  │  La factory no lee ni guarda tus credenciales de      │   │
│  │  Claude.                                               │   │
│  │                                                        │   │
│  │  Modelos disponibles:                                  │   │
│  │  claude-code/opus    claude-code/sonnet                │   │
│  │                                                        │   │
│  └────────────────────────────────────────────────────────┘   │
│                                                               │
│  ┌─ OpenCode Go ─────────────────────────────────────────┐   │
│  │  Estado: ● key presente                                │   │
│  │  Key: •••••••••••• (no se muestra)                     │   │
│  │                                                        │   │
│  │  [ Cambiar key ]                                       │   │
│  │  La key se guarda en el keyring del sistema.           │   │
│  │  Nunca se muestra de vuelta.                           │   │
│  └────────────────────────────────────────────────────────┘   │
│                                                               │
│  ┌─ Anthropic (API) ─────────────────────────────────────┐   │
│  │  Estado: ○ no configurado                               │   │
│  │                                                        │   │
│  │  [ Configurar ]                                        │   │
│  └────────────────────────────────────────────────────────┘   │
│                                                               │
└───────────────────────────────────────────────────────────────┘
```

**"Cambiar key":** abre un input password. Al guardar, reemplaza la key anterior. Nunca se muestra la key actual.

**"Configurar" (provider nuevo):** pide el tipo de provider, la URL base (si OpenAI-compatible), y la key o variable de entorno.

### 13.3 Sección: Límites

```
┌──────────────────────────────────────────────────────────────┐
│  Límites                                                      │
├──────────────────────────────────────────────────────────────┤
│                                                               │
│  Rondas máximas de build          ┌────3──┐                  │
│  Cuántas veces el builder puede intentar antes de preguntar.│
│                                                               │
│  Rondas de conflicto              ┌────2──┐                  │
│  Cuántas veces se intenta resolver conflictos de merge.     │
│                                                               │
│  Esperas por provider             ┌───24──┐                  │
│  Cuántas veces espera a que un provider se libere antes     │
│  de preguntar.                                                │
│                                                               │
│  Follow-ups por ticket            ┌────5──┐                  │
│  Tickets sugeridos que un rol puede generar.                │
│                                                               │
│  Follow-up depth                  ┌────1──┐                  │
│  Profundidad máxima de tickets sugeridos.                    │
│                                                               │
│  Crash claims                     ┌────3──┐                  │
│  Cuántas veces se reintenta un ticket cuyo worker murió.    │
│                                                               │
│  Tamaño máximo de diff            ┌200000─┐                  │
│  Un diff más grande pide confirmación antes de review.      │
│                                                               │
│                                          [ Guardar ]         │
└───────────────────────────────────────────────────────────────┘
```

### 13.4 Sección: Sandbox

```
┌──────────────────────────────────────────────────────────────┐
│  Sandbox                                                      │
├──────────────────────────────────────────────────────────────┤
│                                                               │
│  Modo                                                         │
│  ● Requerido (recomendado)                                    │
│    Los comandos corren en bubblewrap. Sin bwrap, nada        │
│    se ejecuta.                                                │
│  ○ Apagado                                                    │
│    Los comandos corren sueltos. PELIGROSO: pueden hacer     │
│    lo que tu usuario pueda hacer, incluyendo leer tus keys.  │
│                                                               │
│  Red                                                          │
│  ○ Permitida                                                  │
│  ● Bloqueada (default)                                        │
│    Los comandos no tienen acceso a internet.                 │
│                                                               │
│  Rutas de solo lectura extra                                  │
│  ┌──────────────────────────────────────────────────────┐    │
│  │ ~/.cargo/bin                                     [✕] │    │
│  └──────────────────────────────────────────────────────┘    │
│  [+ Agregar ruta]                                             │
│  Toolchains fuera de /usr que los comandos necesitan.        │
│  Nunca pongas un directorio que contenga tokens o keys.      │
│                                                               │
│  Timeout de comando (segundos)    ┌──600──┐                  │
│  Max output (caracteres)          ┌30000─┐                   │
│                                                               │
│                                          [ Guardar ]         │
└───────────────────────────────────────────────────────────────┘
```

### 13.5 Sección: Doctor

Un panel que ejecuta `factory-graph doctor` y muestra los resultados:

```
┌──────────────────────────────────────────────────────────────┐
│  Doctor                                                       │
├──────────────────────────────────────────────────────────────┤
│                                                               │
│  ┌──────────────────────────────────────────────────────┐    │
│  │ ✓ git 2.48.0                                         │    │
│  │ ✓ bwrap 0.11.0                                       │    │
│  │ ✓ Python 3.12.1                                      │    │
│  │ ✓ Sandbox: OK (self-test pasó)                       │    │
│  │ ✓ Claude Code: conectado (suscripción activa)         │    │
│  │ ✓ OpenCode Go: key presente                          │    │
│  │ ✗ Anthropic API: sin key (no es problema si usás     │    │
│  │   Claude Code)                                        │    │
│  └──────────────────────────────────────────────────────┘    │
│                                                               │
│  [ Ejecutar de nuevo ]                                        │
└──────────────────────────────────────────────────────────────┘
```

### 13.6 Sección: Servicio

```
┌──────────────────────────────────────────────────────────────┐
│  Servicio                                                     │
├──────────────────────────────────────────────────────────────┤
│                                                               │
│  Estado: ● corriendo (PID 12345)                             │
│  Unidad: factory-graph.service (systemd user)                │
│  Socket: /run/user/1000/factory-graph/api.sock               │
│                                                               │
│  Uptime: 3h 24m                                              │
│  Tickets procesados: 12                                      │
│  En cola: 3                                                  │
│                                                               │
│  [ Reiniciar ]   [ Ver logs ]   [ Detener ]                  │
│                                                               │
│  Socket API                                                   │
│  La app se comunica con el servicio por un socket Unix.      │
│  No hay puerto TCP. El socket es solo para tu usuario.       │
└──────────────────────────────────────────────────────────────┘
```

### 13.7 Estados

- **Loading:** skeleton de la sección.
- **Error al guardar:** toast "No se pudo guardar la configuración. Verificá el formato."
- **Cambio sin guardar:** si hay cambios pendientes, un banner ámbar al pie: "Tenés cambios sin guardar. [ Guardar ]  [ Descartar ]"

---

## 14. Notificaciones del sistema

La app usa las notificaciones del sistema operativo (vía Tauri) para avisar cuando:

### 14.1 Ticket terminado

```
factory-graph
✅ Ticket terminado
"Agregar health endpoint" está listo para mergear en mi-app.
```

### 14.2 Ticket necesita respuesta

```
factory-graph
❓ Ticket necesita respuesta
#t-a1b2 en mi-app tiene una pregunta pendiente.
```

### 14.3 Ticket falló

```
factory-graph
✗ Ticket falló
"Refactor de auth" en mi-app falló: 3 rondas sin pasar review.
```

### 14.4 Provider sin disponibilidad

```
factory-graph
⚠ Provider sin disponibilidad
Todos los modelos de "build" están al límite en mi-app.
```

---

## 15. Criterios de aceptación

### Pantalla 1 — App shell

- [ ] Al abrir la app sin servicio, se ve el empty state con el botón "Iniciar servicio".
- [ ] Al abrir la app sin proyectos, se ve el empty state con el botón "Agregar proyecto".
- [ ] Se puede agregar un proyecto eligiendo una carpeta; las verificaciones se muestran en tiempo real.
- [ ] Agregar un repo sin git muestra "No es un repositorio git."
- [ ] Agregar un repo con LFS muestra el error correspondiente.
- [ ] Las pestañas de proyecto se pueden abrir, cerrar y cambiar con Ctrl+1..9 y Ctrl+Tab.
- [ ] El dot de estado de cada proyecto refleja el estado real.
- [ ] El inbox "Te necesita" muestra todos los tickets `needs_you` de todos los proyectos.
- [ ] El toggle de tema cambia entre claro y oscuro y persiste.
- [ ] En 1100px de ancho, la sidebar se colapsa a iconos.
- [ ] Todos los textos están en español rioplatense con voseo o en inglés según el idioma elegido en Ajustes.

### Pantalla 2 — Project home

- [ ] El chat y la cola se muestran lado a lado.
- [ ] La cola vacía muestra el empty state correspondiente.
- [ ] Cada ticket en la cola muestra estado, prioridad, modo y título.
- [ ] Click en ticket → abre el ticket en vivo.
- [ ] Click derecho en ticket → menú contextual con acciones.
- [ ] El botón "Arrancar" solo aparece en modo manual.
- [ ] El panel "Trabajo terminado" aparece solo cuando hay un ticket listo para mergear.
- [ ] El estado global del proyecto (idle/running/waiting) se actualiza en tiempo real.

### Pantalla 3 — Nuevo ticket

- [ ] Los 4 templates (feature, bug, refactor, investigación) muestran sus campos específicos.
- [ ] Los campos required no permiten avanzar vacíos.
- [ ] La revisión previa muestra supuestos, checks y preguntas que bloquean.
- [ ] Con preguntas bloqueantes, "Mandar" está deshabilitado.
- [ ] "La factory decide" permite saltear una pregunta.
- [ ] Texto largo (>5000 chars) muestra advertencia.
- [ ] Se detectan tickets duplicados probables.

### Pantalla 4 — Ticket en vivo

- [ ] El pipeline se muestra como grafo con estados de nodo correctos.
- [ ] La vista de lista alternativa es accesible por teclado y muestra la misma información.
- [ ] El log de herramientas se actualiza en tiempo real.
- [ ] El diff viewer muestra changesets con coloreado correcto.
- [ ] El consumo por modelo se muestra con tokens y costo.
- [ ] Los veredictos muestran findings con severidad.
- [ ] El diálogo de cambio en curso ofrece "esperar" vs "interrumpir".
- [ ] En modo manual, el gate de aprobación permite probar, aprobar o rechazar.
- [ ] El estado del ticket se actualiza automáticamente (running → needs_you → done/failed).
- [ ] Las preguntas del pipeline muestran input de respuesta.

### Pantalla 5 — Chat

- [ ] Los mensajes del usuario y de la factory se distinguen visualmente.
- [ ] Las propuestas aparecen como cards con acciones.
- [ ] Confirmar una propuesta ejecuta la acción correspondiente.
- [ ] Editar una propuesta abre un formulario inline.
- [ ] Descartar una propuesta la tacha.
- [ ] Enter envía, Shift+Enter agrega línea.
- [ ] El chat vacío muestra ejemplos de uso.
- [ ] Mensajes largos se truncan con "Ver más".

### Pantalla 6 — Editor de pipeline

- [ ] Los 6 tipos de nodo están en la paleta y se pueden arrastrar al canvas.
- [ ] El inspector muestra las propiedades del nodo seleccionado.
- [ ] Las garantías del motor se muestran como bloqueadas y se explica por qué.
- [ ] La validación en tiempo real muestra errores en español claro.
- [ ] Guardar, cargar, default e importar funcionan.
- [ ] Importar muestra un diff de permisos antes de aplicar.
- [ ] Undo/redo funciona con Ctrl+Z / Ctrl+Shift+Z.
- [ ] Los grupos paralelos se forman automáticamente al conectar nodos en paralelo.
- [ ] El canvas es navegable por teclado (flechas, Enter, Escape).

### Pantalla 7 — Agentes

- [ ] Los agentes se muestran como cards con robot ilustrado por rol, nombre, rol y descripción.
- [ ] El icono es un robot original por rol (sin imágenes externas, caras humanas, cuerpos ni iniciales).
- [ ] El editor permite cambiar nombre, descripción, modelo, fallback, escalación, esfuerzo, skills.
- [ ] Los permisos se muestran como badges de solo lectura.
- [ ] Duplicar crea una copia con "(copia)" en el nombre.
- [ ] Importar muestra diff de permisos.
- [ ] La cadena de fallback es reordenable.

### Pantalla 8 — Merge

- [ ] La pipeline de devops muestra sus pasos con estados.
- [ ] Los conflictos resueltos se listan o dice "merge limpio".
- [ ] Los checks que pasaron se listan.
- [ ] El diff final se puede ver en detalle.
- [ ] El botón "Mergear a dev" mueve la rama.
- [ ] Working copy con cambios → se muestra el comando manual para mergear.
- [ ] Rama movida → opciones de rebase o descartar.
- [ ] El merge exitoso muestra confirmación.

### Pantalla 9 — Configuración

- [ ] Proveedores: keys nunca se muestran de vuelta.
- [ ] "Cambiar key" permite reemplazar sin ver la actual.
- [ ] Límites: todos los campos son editables con validación numérica.
- [ ] Sandbox: modo "Apagado" muestra advertencia clara de peligro.
- [ ] Doctor: ejecuta las verificaciones y muestra resultados con ✓/✗.
- [ ] Servicio: muestra estado, uptime, y botones de control.
- [ ] Cambios sin guardar → banner ámbar.

### Accesibilidad global

- [ ] Todos los textos tienen contraste AA en ambos modos.
- [ ] El foco es visible en todos los elementos interactivos.
- [ ] `prefers-reduced-motion: reduce` elimina las animaciones.
- [ ] La pipeline tiene vista de lista alternativa navegable por teclado.
- [ ] Los modales tienen focus trap.
- [ ] Escape cierra modales y dropdowns.
- [ ] Los iconos sin texto tienen `aria-label`.
- [ ] Los estados del pipeline se anuncian con `aria-live`.

### Responsivo

- [ ] La app es usable a 1100×700 (mínimo).
- [ ] A 1440px se muestra el layout completo.
- [ ] A 1920px+ se aprovecha el espacio horizontal.
- [ ] Los paneles redimensionables recuerdan su tamaño.

---

## Apéndice: Decisiones abiertas

| # | Decisión | Opciones | Recomendación |
|---|---|---|---|
| 1 | ¿El chat permite comandos tipo slash? | Sí (como /ticket, /status) vs solo lenguaje natural | Solo lenguaje natural por ahora; los comandos los arma la factory desde las propuestas. |
| 2 | ¿El icono de rol se puede personalizar? | Sí (elegir otro glifo) vs un robot fijo por rol | Un robot ilustrado fijo por rol, con color propio, sin caras humanas ni figuras de personas. |
| 3 | ¿La command palette (Ctrl+K) entra en el alcance de esta versión? | Sí vs no | Sí, pero como segunda iteración. La prioridad son las pantallas principales. |
| 4 | ¿Los logs de herramientas se persisten en la UI o son solo en vivo? | Persistidos (se pueden ver después) vs solo en vivo | Persistidos en el state del servicio; la UI los muestra con paginación. |
| 5 | ¿El diff viewer soporta side-by-side además de unified? | Ambos vs solo unified | Unified por ahora; side-by-side como future enhancement. |

---

*Documento escrito por el rol UX designer del software factory team. Basado en docs/PLAN.md, docs/BRIEF.md, README.md y DESIGN.md. No se modificó código ni se hicieron commits.*
