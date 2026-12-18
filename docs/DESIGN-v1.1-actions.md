# v1.1 — Acciones operativas y checkpoint de continuidad (diseño)

Mejora incremental sobre v1.0.0. No cambia umbrales, reglas del motor ni la arquitectura (D1–D20).

## Intención

Cuando la status line recomienda intervenir, debe decir **qué hacer y con qué comando o skill**. Cuando el usuario ya
hizo la acción preventiva (checkpoint), el monitor debe reconocerlo con un registro verificable y dejar de pedirla,
sin suprimir nunca alertas de mayor severidad.

## Enfoques considerados (checkpoint)

| Opción | Qué es | Veredicto |
|---|---|---|
| A. `session-handoff` tal cual | su CREATE ya escribe un documento sin cerrar la sesión | no registra la finalización en el monitor, su descripción habla de "transferir sesión" y no puede distinguir checkpoint de handoff |
| **B. skill ligera `/session-checkpoint` que reutiliza los scripts de `session-handoff`** | scaffold `create_handoff.py` + validador `validate_handoff.py` sin modificarlos; añade el registro determinista | **elegida**: cero duplicación de plantillas/validación, upstream intacto |
| C. skill independiente | plantilla y validador propios | duplica session-handoff sin beneficio |

## Decisiones

1. **Nombre**: `/session-checkpoint` (skill global, `disable-model-invocation: true`). Estado mostrado tras registrarlo:
   `CONTINUITY SAVED`, para no confundirlo con los checkpoints nativos de `/rewind`.
2. **Ubicación**: `<proyecto>/.claude/handoffs/YYYY-MM-DD-HHMMSS-checkpoint-<sid8>.md` (misma carpeta y formato que
   session-handoff → su RESUME lo encuentra; por worktree; nombres con timestamp → nunca sobrescribe). Cada
   `/session-checkpoint` crea un archivo nuevo encadenado (`--continues-from`) al checkpoint anterior **de la misma
   sesión**. Un `/session-handoff` posterior se encadena automáticamente al documento más reciente (comportamiento
   upstream), así que el handoff parte del checkpoint en lugar de repetir la investigación.
3. **Registro**: `context-health checkpoint done --session <id> --file <ruta>` exige que el nombre contenga
   `checkpoint-<sid8>` y que el archivo sea posterior al inicio de la sesión (revisión independiente, defecto 1),
   ejecuta localmente el validador de session-handoff y **solo si devuelve READY** guarda en el estado de la sesión: ts, ruta, sha256, tamaño, mtime,
   compactaciones y contexto en ese momento, puntuación. Cualquier fallo (archivo ausente, fuera de
   `.claude/handoffs/`, validación, bloqueo) → código ≠ 0, `NOT registered`, nada se guarda.
4. **Vigencia** (determinista, en cada refresco): un checkpoint cuenta solo si es de esta sesión, el archivo existe con
   el mismo tamaño y mtime registrados, no hubo compactaciones propias posteriores y el contexto no creció
   ≥ `checkpoint_refresh_growth_pp` (20 pp de la ventana de autocompactación) desde entonces.
   Estados: `none` (pendiente) · `fresh` (atendido) · `stale` (actualizar, con motivo) · `inherited` (de la sesión
   padre en un fork: no cuenta).
5. **Efecto en la recomendación**: solo cuando el motor da PREPARE CHECKPOINT y el checkpoint está `fresh` se muestra
   `CONTINUITY SAVED` (verde) con el motivo original. Cualquier estado más severo (EVALUATE COMPACT, PREPARE HANDOFF,
   NEW SESSION ADVISED, CRITICAL) no se altera. El motor (`engine.evaluate`) no cambia: es una capa posterior
   (`chm/actions.py`).
6. **Acción por estado y causa** (`chm/actions.py`), mostrada en una tercera línea solo si hay algo que hacer:
   CONTINUE/MONITOR/INSUFFICIENT DATA sin acción; PREPARE CHECKPOINT → `/session-checkpoint`; EVALUATE COMPACT →
   `/compact <qué conservar>`; PREPARE HANDOFF → `/session-handoff`; NEW SESSION ADVISED →
   `/session-handoff → /clear → /session-handoff resume` + esperar agentes en background; CRITICAL → `/compact` si hay
   < 2 compactaciones (incluidas heredadas) y ninguna regla de handoff/nueva sesión disparada, si no la ruta de handoff.
   `CONTINUITY SAVED` muestra `Action: continue working` como confirmación.
   Si una skill no está instalada (ni global ni en el proyecto) se muestra una alternativa manual.
7. **Status line**: ≥ 100 col: `Action: <comando> · <cuándo>`; 60–99: `→ <comando>`; < 60: una línea con `→ <comando>`.
   El `→ cmd` de la línea 2 se elimina (no duplicar).
8. **Handoffs no se registran** en el monitor (requeriría parchear más el upstream); NEW SESSION ADVISED desaparece
   al iniciar la sesión nueva.

## No objetivos

Ejecutar comandos o skills automáticamente; seguimiento de subagentes (D20); cambiar umbrales; registrar handoffs.

## Plan

1. `chm/actions.py` (mapeo + vigencia) y `chm/checkpoint.py` (`info`, `done`) → pruebas simuladas.
2. render (línea de acción), report (acción + checkpoint), doctor (skills), config (`checkpoint_refresh_growth_pp`),
   fork heredado (id del padre en `derived-from`).
3. Skill `skill/session-checkpoint/SKILL.md` + instalador.
4. Suite completa, E2E real en sesión desechable (checkpoint → handoff → `/clear` → resume), revisión independiente,
   documentación, v1.1.0.
