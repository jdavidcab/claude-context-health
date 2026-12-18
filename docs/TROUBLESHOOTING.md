# Troubleshooting

| Síntoma | Causa probable | Qué hacer |
|---|---|---|
| La status line no aparece | `statusLine` sobrescrito por otra herramienta, `disableAllHooks`, o política administrada | `context-health doctor`; reinstalar con `context-health install` |
| `context-health: error (run: context-health doctor)` | excepción interna (registrada) | `tail ~/.claude/context-health/state/errors.log` |
| `CTX — (no measurement yet)` | sesión nueva, `/clear` o justo tras compactar: aún no hay llamada al API | normal; se actualiza con la siguiente respuesta |
| `~NN% updating` en gris | compactación iniciada, aún sin confirmar | normal; el valor mostrado sigue siendo válido |
| `CTX — measuring after compaction` + INSUFFICIENT DATA | compactación completada; Claude Code envía 0/null hasta la siguiente respuesta (más largo si un subagente en background sigue trabajando) | normal; se actualiza con la siguiente respuesta |
| Sigue PREPARE CHECKPOINT tras `/session-checkpoint` | el registro falló (`NOT registered` en la respuesta) o el checkpoint dejó de valer (`update: <motivo>` en `Action:`) | repetir `/session-checkpoint`; `context-health report` muestra el estado del checkpoint |
| Sigue PREPARE HANDOFF tras `/session-handoff` | el hook no vio la validación (se validó fuera de la conversación, p. ej. con `!`), la validación falló, el documento no lo escribió esta sesión, o `doctor` no muestra los hooks `PostToolUse` | `context-health report` → `last /session-handoff validation seen … NOT registered: <motivo>`; corregir y volver a validar, o `context-health handoff done --session <id> --file <ruta>`; si el documento se escribió solo con comandos de shell (sin Write/Edit), ninguna vía lo acepta: que el modelo lo edite con Edit y lo valide |
| `report` → `last /session-handoff validation seen … pending: waiting for this message …` | el documento se escribió y validó en el mismo mensaje; Claude Code aún no había guardado ese mensaje cuando corrió el hook (v1.2.1) | normal: un proceso en segundo plano lo registra en cuanto el mensaje llega al transcript (≈ 1 s; máximo 120 s) |
| `report` → `(no document identified) — NOT registered: no handoff document identified …` | el validador se ejecutó sobre algo que el hook no puede resolver (p. ej. `"$DOC"` con `DOC=$(ls …)`) | `context-health handoff done --session <id> --file <ruta>` (el mensaje trae el id de la sesión) |
| `UPDATE HANDOFF` | el handoff cambió/desapareció, hubo una compactación posterior o el contexto creció ≥ 10 pp | `/session-handoff` de nuevo (se encadena al anterior) |
| `Action: … (… not installed)` | la skill sugerida no está en `~/.claude/skills` ni en el proyecto | `context-health install`; `context-health doctor` |
| `~` en el porcentaje tras `--resume`/fork | Claude Code reporta el % relativo a la ventana del modelo antes de la primera llamada; se re-basa con la ventana conocida | normal; desaparece tras la primera respuesta |
| Ventana `~410k` en lugar de `~400k` | estimación por intervalos a partir de un `used_percentage` entero; se afina con cada muestra | normal; error típico < 3% tras unas pocas muestras |
| `history: reconstructed` | la sesión empezó antes de instalar el monitor; historial leído del transcript | normal |
| `history: partial` | estado corrupto puesto en cuarentena, o transcript ilegible | ver `state/sessions/*.corrupt-*` y `errors.log` |
| Compactación con `sources: transcript` solamente | el hook `PostCompact` no se entregó (timeout, hooks desactivados) | `context-health doctor`; revisar `claude --debug-file` |
| `unconfirmed attempts` > 0 | `PreCompact` sin compactación confirmada (abortada o reemplazada); no implica fallo | informativo |
| El conteo de compactaciones de un fork parece alto | incluye las heredadas del padre (mostradas como `N inherited`) | intencional: el contexto bifurcado contiene esos resúmenes |
| `transcript unavailable` / formato desconocido | el archivo se movió o Anthropic cambió el formato interno | el monitor sigue con hooks y status line; revisar `chm/transcript.py` |
| `/session-handoff` no se activa solo | parche local `disable-model-invocation: true` | intencional: invócalo explícitamente |
| `/session-handoff` falla con `python: not found` | copia de proyecto upstream sin parche en uso | la copia personal debería ganar; `context-health doctor` |
| Colores raros o ninguno | `NO_COLOR` definido, `"color": false`, o terminal sin 256 colores | ajustar `config.json` |

## Comprobar los hooks en una sesión real

```sh
claude --debug-file /tmp/cc-debug.log      # trabaja un poco, luego:
grep 'chm.py' /tmp/cc-debug.log            # cada hook: "finished/completed with status 0"
```

## Volver a la configuración anterior

1. `context-health uninstall` — quita solo las entradas del monitor y restaura la status line previa.
2. Si algo más cambió: `ls ~/.claude/context-health/backups/` y `context-health restore-backup <settings.json.YYYYMMDD-HHMMSS>`
   (guarda antes una copia `settings.json.pre-restore.*`).
3. Copia exacta previa a la primera instalación: `backups/settings.json.20261217-121458`.
