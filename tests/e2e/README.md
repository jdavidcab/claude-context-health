# Pruebas reales (end-to-end)

Sesiones interactivas desechables de Claude Code dirigidas por pty (`drive.py`), modelo `haiku`, directorio temporal
nuevo, `--strict-mcp-config`. Coste: unas pocas llamadas de Haiku por ejecución. Ninguna toca sesiones de trabajo.

* `capture-settings.json` + `logger.py`: estudio de payloads oficiales (status line y hooks) con
  `--setting-sources project --settings capture-settings.json` (sin hooks del usuario). Usado en la fase 1 para
  `/compact`, `/clear`, `--resume`, `--fork-session` y autocompactación forzada con
  `CLAUDE_CODE_AUTO_COMPACT_WINDOW=100000 CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=45`.
* `real-session.json`: monitor instalado + configuración real del usuario (Moshi, Herdr, plugins) + `--debug-file`;
  prompt → `/context-health` → `/compact` → prompt → `/exit`.

Rutas: sustituye `$CHM_E2E` / `$CHM_E2E_WORK` por rutas absolutas antes de usar (`drive.py` no expande variables).
Ejecución: `EXP_LOG=<log> EXP_SCREEN=<screen.log> python3 drive.py real-session.json`.
La primera vez en un directorio nuevo aparece el diálogo de confianza; el guion lo acepta (flecha abajo + Enter).

## Resultados registrados (2026-12-17, Claude Code 2.1.351)

| Prueba real | Resultado |
|---|---|
| Payloads de status line/hook antes, durante y tras `/compact` manual | capturados; `total_input_tokens` = contexto actual; 0/null tras compactar |
| `/clear` | nuevo `session_id`, `SessionEnd(clear)` + `SessionStart(clear)` |
| `--resume` | mismo `session_id`; % relativo a ventana del modelo antes de la 1.ª llamada |
| `--fork-session` | nuevo id, `SessionStart(fork)`, boundaries copiados con mismo uuid |
| Autocompactación forzada | 2 autocompactaciones en 14 s + 1 `PreCompact` sin completar |
| Prueba de integración del usuario en una sesión de trabajo (12:26): 88% → `/compact` con subagente en background | `PreCompact`/`PostCompact` OK, `Compacts 1 (M1)`, subagente siguió; tras la 1.ª respuesta `26% … last −72% → 25% CONTINUE`. Defecto observado (CRITICAL con lectura invalidada) ya corregido a las 12:29 (revisión) y estado transitorio corregido después (D19) |
| v1.1 (13:46–13:53, Haiku, `acceptEdits` + `Bash(python3:*)` solo en la sesión desechable) | `/session-checkpoint`: scaffold → documento → 1.er `checkpoint done` **rechazado** (encabezados `###`, `NOT registered`) → corregido → `registered … 83/100`; `report`: `Continuity checkpoint: fresh`. `/session-handoff` se encadenó con `--continues-from` al checkpoint (READY 88/100). `/clear` → `/session-handoff resume` cargó el handoff y verificó el estado. Primer intento (13:38) sin responder al diálogo de permiso de `.claude/`: nada registrado |
| v1.2 (17:44–17:52, Haiku, `--settings` desechable que apunta status line y hooks a la copia de desarrollo; umbrales bajados solo en esa copia para llegar a PREPARE HANDOFF con 2 `/compact`) | Filtro `if: Bash(*validate_handoff.py*)` real: `ls`, `create_handoff.py`, `list_handoffs.py`, `check_staleness.py`, `cat` no lanzan el hook; sí cada comando con el nombre. `/session-handoff`: 1.ª validación falló (`###`) → `PostToolUseFailure`, nada registrado; el modelo editó y revalidó → `PostToolUse` → registrado por el hook (88/100, 2 compactaciones, contexto 51.1k de la llamada que lo escribió). Status line: `PREPARE HANDOFF · ctx 13% + 2 compacts` / `Action: /session-handoff …` → `HANDOFF READY · ctx 13% + 2 compacts · saved 31s ago` / `continue here, or /clear → /session-handoff resume · wait for background agents to finish first`. `/clear` → `report`: `transition: this session ended (clear)`; la sesión nueva no hereda el handoff y `/session-handoff resume` lo cargó (list_handoffs + check_staleness) |
| Monitor instalado, sesión real con hooks del usuario | todos los hooks status 0 (monitor, Herdr; Moshi en segundo plano); 1 compactación manual registrada (hook+transcript, pre 42.1k medido, post 44.4k medido); `/context-health` mostró el informe sin pedir permiso |
| v1.2.1 (2026-12-18 14:15–14:46, Claude Code 2.1.352, Haiku, `--settings` desechable → copia de desarrollo, `bypassPermissions` en un directorio temporal) | Sonda: con escritura + validador en el mismo mensaje, la línea del Write no apareció en los 12 s que el hook esperó → esperar dentro del hook no sirve. Mismo mensaje, 11 ejecuciones: unas veces el mensaje ya estaba guardado (registro directo por el hook), otras no (v1.2.0: `no Write/Edit`). Dos fallos del primer diseño encontrados aquí: el mensaje llegaba mientras corría el validador (se comprobaba demasiado tarde) y el registro `call-started` contiene el mismo `tool_use_id` antes que el mensaje. Con la versión final: ejecución 10 → `pending` → `hook (deferred)` registrado 100/100 a 0,5 s del resultado, contexto de la llamada que lo escribió; sin procesos residuales. Variable (`f=… && … $f`) → registrado por el hook 100/100. `DOC=$(ls …) && … "$DOC"` → `(no document identified)` con el comando de registro manual. Payload real de `PostToolUse` incluye `tool_use_id` | Tras adoptar la revisión independiente (la decisión depende solo de si el mensaje del validador ya está guardado; 14:56–15:00, 2 sesiones): mismo mensaje → `hook (deferred)`; **reescritura con Edit + validador en el mismo mensaje** → `hook (deferred)` con el contexto de la nueva escritura (44.7k frente a 42.4k de la primera); variable → registrado (por el hook o diferido según si el mensaje ya estaba guardado); sin procesos residuales ni `errors.log` |
