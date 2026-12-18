# v1.2 — Ciclo de vida del handoff (diseño)

## Problema observado (uso real, 2026-12-17)

Sesión real de trabajo: PREPARE HANDOFF · `ctx 72% + 2 compacts`. A las 17:20 el usuario
ejecutó `/session-handoff`; la skill creó `2026-12-17-172018-<tarea>-delivery.md`, lo escribió (Write 17:20:52,
contexto 279k) y lo validó (`validate_handoff.py … | grep … | head`: 80/100, READY). La status line siguió pidiendo
`Action: /session-handoff`.

## Causa raíz (verificada)

1. session-handoff (upstream, sin cambios) no comunica nada al monitor: su flujo termina en `validate_handoff.py`.
2. v1.1 decidió no registrar handoffs (D24), con la premisa de que tras un handoff siempre se cambia de sesión. Pero
   PREPARE HANDOFF ofrece "continuar aquí": la sesión sigue y la recomendación no tiene forma de saber que se atendió.
3. `actions.decide` solo consultaba `st["checkpoint"]`; el estado de la sesión no tenía ningún registro de handoff
   (`handoff: None`).

No había un fallo de ejecución: era integración inexistente por diseño.

## Enfoques considerados

| | Cómo | Pros | Contras |
|---|---|---|---|
| A (elegido) | hook `PostToolUse`/`PostToolUseFailure` (Bash) con `if: Bash(*validate_handoff.py*)`; el monitor revalida y comprueba en el transcript que esta sesión escribió el archivo | cero cambios en session-handoff; sin coste en otras llamadas Bash; automático; determinista | depende de que la skill siga ejecutando su validador (lo hace hoy y es su paso documentado); si se valida fuera de la conversación, registro manual |
| B | parchear el SKILL.md instalado de session-handoff con un paso final `handoff done` | explícito | más divergencia con upstream; depende de que el modelo ejecute el paso; se rompe con actualizaciones |
| C | descubrir documentos nuevos en `.claude/handoffs/` desde la status line | sin hooks | prohibido (la existencia de un archivo no prueba nada); validar en cada refresco es caro; no hay vínculo con la sesión |

## Reutilización

`checkpoint.register(kind)` generaliza el `checkpoint done` de v1.1 (mismas comprobaciones de ruta, tamaño, lock y
validador; registro con el mismo formato + `kind`, `doc_ts`, `source`); `actions.continuity(kind)` generaliza la
vigencia; `_inherit_checkpoint` copia también el handoff del padre como heredado en un fork; `report` muestra ambos.

Decisiones: D25–D28 en [DECISIONS.md](DECISIONS.md). Uso: [GUIA-ACCIONES.md](GUIA-ACCIONES.md).
