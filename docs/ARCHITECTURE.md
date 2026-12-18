# Arquitectura

## Flujo

```
Claude Code ──stdin JSON──► chm.py statusline ──► collector.on_statusline ─┐
            ──stdin JSON──► chm.py hook <Event> ─► collector.HOOKS[...]  ──┼─► store (state/sessions/<id>.json, flock + atomic)
transcript JSONL (interno) ──► transcript.scan (incremental, offset) ──────┘          │
                                                                                     ▼
                                                     engine.evaluate (reglas puras) ──► actions.decide ──► render / report
                                                                                              ▲
/session-checkpoint (skill, explícita) ──► chm.py checkpoint done ──(validador de session-handoff)──► store
/session-handoff (upstream, sin cambios) ─ ejecuta validate_handoff.py ─► hook PostToolUse[Failure](Bash, if=…validate_handoff.py…)
            ──► chm.py hook PostToolUse ─► checkpoint.on_tool_use: ¿Write/Edit de esta sesión? + validador ──► store
                 └─ si el mensaje del validador aún no está en el transcript ─► chm.py handoff deferred (proceso
                    desacoplado, ≤ 120 s): espera a que llegue y registra igual que el hook (v1.2.1)
```

| Componente | Archivo | Responsabilidad |
|---|---|---|
| Entrada / robustez | `chm/cli.py` | despacho; siempre exit 0; hooks sin stdout; errores a `state/errors.log` (acotado a 64 KB) |
| Configuración | `chm/config.py` | defaults + `config.json` validado clave a clave |
| Persistencia | `chm/store.py` | un JSON por sesión, `fcntl.flock`, escritura atómica (tmp+fsync+rename), cuarentena si corrupto, poda diaria (> 90 días) |
| Adaptador interno | `chm/transcript.py` | único módulo que conoce el formato JSONL; lectura incremental por offset; solo metadatos numéricos |
| Recolección y reconciliación | `chm/collector.py` | hooks, muestras de status line, fusión hook↔transcript, herencia, ventana de autocompactación |
| Motor | `chm/engine.py` | reglas deterministas con histéresis; motivos legibles |
| Acciones (v1.1) | `chm/actions.py` | estado + causa → comando/skill; vigencia del checkpoint de continuidad; disponibilidad de skills (stat) |
| Documentos de continuidad (v1.1–v1.2) | `chm/checkpoint.py` | `checkpoint info` / `checkpoint done` / `handoff done` y el hook de handoff: `register(kind)` valida con `validate_handoff.py` y registra solo si `READY` (handoff: además, prueba en el transcript de que esta sesión lo escribió) |
| Presentación | `chm/render.py`, `chm/report.py` | status line adaptable; informe, doctor, retro |
| Instalación | `chm/install.py` | merge idempotente de settings, skills, backups, manifiesto, desinstalación |

## Fuentes de datos y calidad

| Métrica | Fuente | Calidad |
|---|---|---|
| Modelo, ventana del modelo | status line `model.*`, `context_window.context_window_size` | Measured |
| Contexto actual (tokens) | status line `total_input_tokens` (verificado: = input + cache_read + cache_creation de la última llamada; NO es acumulado) | Measured |
| % de ventana de autocompactación | status line `used_percentage` (relativo a la ventana de autocompactación desde 2.1.336) | Measured (entero) |
| Tamaño de la ventana de autocompactación | intersección de intervalos `tokens / (pct ± 0.5)` entre muestras; caché por modelo en `models.json` | Estimated |
| % de la ventana del modelo | `tokens / context_window_size` | Measured |
| Tokens disponibles | ventana estimada − tokens | Estimated |
| Desglose mensajes / infraestructura | solo lo da `/context` (no hay interfaz) | Unavailable |
| Tokens de salida, acumulados, coste | `total_output_tokens`, `cost.*` existen pero no se usan (no son ocupación) | — |
| Compactación iniciada / completada, trigger | hooks `PreCompact` / `PostCompact` (+ `SessionStart` source=compact) | Measured |
| Tokens antes de compactar | transcript `compactMetadata.preTokens` (medido por Claude Code); si falta, última muestra de status line (cota inferior) | Measured (interno) / Estimated |
| Contexto tras compactar (residual) | primera muestra válida tras compactar (status line) o primera `usage` tras el boundary (transcript) | Measured, Stale hasta la siguiente llamada |
| Compactación en reposo (*idle*) | `trigger=auto` precedido de ≥ 20 min sin llamadas al API | Estimated |
| Compactación fallida | no hay hook de fallo; un `PreCompact` sin confirmación en 10 min se cuenta como "intento no confirmado" (no como fallo) | Estimated |
| Herencia por bifurcación | `SessionStart(fork)` + timestamp del boundary (Measured); para sesiones previas a la instalación, mismo uuid de boundary en un transcript hermano más antiguo (Estimated) | — |
| Historial previo a la instalación | reconstruido del transcript (`history: reconstructed`) | Measured (interno) |

`postTokens` del transcript **no** es el contexto residual: excluye sistema y herramientas (real: 49k vs 108.6k
medidos en la siguiente llamada). Se guarda solo como dato informativo.

## Ciclo de vida verificado (Claude Code 2.1.351, sesiones reales desechables)

| Evento | Observado |
|---|---|
| Inicio | la status line se ejecuta **antes** de `SessionStart(startup)` y antes de que exista el transcript |
| `/compact` | `PreCompact(manual)` → boundary en transcript → `SessionStart(compact)` → `PostCompact(manual)` → status line con 0/null → siguiente llamada con el valor real |
| Autocompactación | igual con `auto`; además un `PreCompact(auto)` sin completar al inicio; la status line **sí** se refresca tras autocompactar (no lo dice la doc) y llega `used_percentage: 0` |
| `/clear` | `SessionEnd(clear)` + nuevo `session_id` con `SessionStart(clear)`; transcript nuevo con registro `derived-from via=clear` |
| `--resume` | mismo `session_id`, `SessionStart(resume)` con `context_tokens`; antes de la primera llamada `used_percentage` viene relativo a la ventana del modelo (p. ej. 3% en lugar de 9%) |
| `--fork-session` | nuevo `session_id`, `SessionStart(fork)`; el transcript copia los boundaries del padre con el **mismo uuid** |
| Compactación en reposo | 3 de 5 compactaciones reales: `auto`, ~55 min sin actividad, ≥ 200k tokens (umbral documentado de `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS`) |

## Reconciliación determinista

1. `PreCompact` crea `pending_compact` (nunca cuenta). Un segundo `PreCompact` convierte el anterior en intento no confirmado.
2. `PostCompact` completa: crea el registro, o se fusiona con uno que el transcript ya registró (±180 s, mismo trigger).
3. Un boundary del transcript sin registro de hook: se fusiona con el hook en ±180 s; si no hay, crea registro `sources=[transcript]` y, si correspondía a un intento ya marcado como no confirmado, lo deshace.
4. Deduplicación por `uuid` del boundary; `PostCompact` repetido en < 10 s sin `PreCompact` se ignora.
5. Muestras con tokens 0/null o sin `current_usage` no son mediciones: se conserva la última y se marca *stale*.
6. Muestras relativas a la ventana del modelo antes de la primera llamada (resume/fork) se re-basan con la ventana conocida o se marcan provisionales.

## Concurrencia, integridad y privacidad

* Un archivo y un lock por sesión: sesiones simultáneas, proyectos y worktrees no se mezclan (la clave es `session_id`).
* Hooks esperan el lock (máx. 5 s); la status line **no espera**: si el lock está ocupado, pinta desde una instantánea de solo lectura.
* Escritura atómica: un lector nunca ve un archivo a medias; un apagado deja el estado anterior o el nuevo.
* Estado corrupto → cuarentena `*.corrupt-<ts>` y estado nuevo marcado `partial`.
* Crecimiento acotado: ≤ 200 compactaciones y 30 muestras por sesión; poda de sesiones > 90 días; `errors.log` rota a 64 KB.
* Directorios 0700, archivos 0600. No se guardan prompts, respuestas, `compact_summary`, `custom_instructions` ni texto del transcript.
* Sin red. Sin llamadas al modelo. El único proceso externo es el `passthrough_command` opcional (status line previa del usuario).

## Rendimiento (medido, MacBook Air M2)

* Lógica de la status line (sin arranque del intérprete): ≈ 7 ms.
* Status line completa (spawn de Python incluido), transcript de 8 MB y 40 compactaciones: p50 ≈ 33–55 ms y p95 ≈ 37–80 ms
  con el equipo en reposo; con carga media 30 (VMs, `npm pack`) el arranque de Python sube a ~110 ms y el total a p95 ≈ 140–200 ms.
* Primer escaneo de un transcript de 40 MB (sesión vista por primera vez): ≈ 110–145 ms, una sola vez; después es incremental.
* Hooks en sesión real: 81–97 ms (`SessionStart`), en paralelo con los de Moshi/Herdr.

## Verificación

* `tests/test_scenarios.py`, `tests/test_install_render_perf.py`: **simuladas** (60 pruebas), procesos reales de la CLI,
  reloj inyectado (`CHM_NOW`), estado y config aislados, transcripts sintéticos con la forma de los reales.
* `tests/e2e/`: **reales**. `drive.py` controla un `claude` interactivo por pty en un directorio desechable con
  `--model haiku`. `capture-settings.json` registra los payloads oficiales (estudio de fase 1);
  `real-session.json` ejecuta el monitor instalado con la configuración real del usuario (Moshi/Herdr incluidos) y `--debug-file`.
