# Guía rápida: qué hacer ante cada recomendación

La status line muestra una tercera línea `Action: …` **solo cuando hay algo que hacer** (y en `CONTINUITY SAVED` /
`HANDOFF READY`, como confirmación: `Action: continue working` / `Action: continue here, or /clear → …`) (≥ 100 columnas; con 60–99
columnas `→ comando`; con < 60, `→ comando` al final de la única línea). El monitor nunca ejecuta nada: tú decides
cuándo y lo invocas.

| Estado | Significa | Se genera cuando | Haz | Skill / comando | Resultado esperado | Sesión | Cómo verificar |
|---|---|---|---|---|---|---|---|
| CONTINUE (verde) | ninguna regla disparada | contexto < 40% y sin señales de historial | nada | — | — | sigue | — |
| MONITOR (amarillo) | vigilar | contexto ≥ 40%, o ≥ 2 intentos de compactación sin confirmar | nada; termina la tarea en curso | — (`! context-health report` si quieres el detalle) | — | sigue | — |
| INSUFFICIENT DATA (gris) | no hay medición válida | sesión nueva, `/clear` o justo tras compactar | esperar a la siguiente respuesta | — | aparece el % real | sigue | la línea 1 muestra `CTX NN%` |
| PREPARE CHECKPOINT (naranja) | guarda el estado antes de que se pierda detalle | ≥ 2 compactaciones, contexto ≥ 55%, o residual ≥ 30% | en la próxima pausa natural, `/session-checkpoint` | `session-checkpoint` (reutiliza scaffold y validador de `session-handoff`) | documento en `.claude/handoffs/…-checkpoint-<sesión>.md`, validado y registrado | **sigue en la misma sesión** | `registered:` en la respuesta; la status line pasa a `CONTINUITY SAVED` |
| CONTINUITY SAVED (verde) | el checkpoint de **esta** sesión sigue vigente | PREPARE CHECKPOINT + checkpoint válido | seguir trabajando (`Action: continue working`) | — | — | sigue | `context-health report`: `Continuity checkpoint: fresh` |
| EVALUATE COMPACT (naranja) | compacta tú, en un buen momento, antes de que lo haga la autocompactación | contexto ≥ 65% con < 2 compactaciones | `/compact <qué conservar>` al terminar el paso actual | nativo `/compact` | contexto baja; `Compacts +1 (M)` | sigue | `last −NN% → RR%` tras la siguiente respuesta |
| PREPARE HANDOFF (naranja) | la continuidad empieza a depender de resúmenes | ≥ 3 compactaciones, residual ≥ 45%, baja recuperación, residual creciente, recompactación rápida, o ≥ 65% con ≥ 2 compactaciones | `/session-handoff` | `session-handoff` (modo CREATE) | documento en `.claude/handoffs/`, validado por su script | sigue o empieza de cero, a tu elección | su `validate_handoff.py` dice `READY` y la status line pasa a `HANDOFF READY` |
| HANDOFF READY (verde) | el handoff de **esta** sesión está escrito, validado y vigente | PREPARE HANDOFF + handoff vigente | seguir aquí, o empezar limpio: esperar a los agentes en background → `/clear` → `/session-handoff resume` | nativo `/clear` + `session-handoff` (RESUME) | — | sigue o **nueva**, a tu elección | `context-health report`: `Handoff: fresh` |
| UPDATE HANDOFF (naranja) | el handoff de esta sesión ya no refleja el estado actual | PREPARE HANDOFF + handoff desactualizado (ver abajo) | `/session-handoff` otra vez | `session-handoff` (CREATE; se encadena al anterior) | documento nuevo validado | sigue | vuelve `HANDOFF READY` |
| NEW SESSION ADVISED (rojo) | continuar aquí sale más caro que empezar limpio | ≥ 5 compactaciones, o ≥ 3 con contexto ≥ 65% / baja recuperación / residual creciente / recompactación rápida | 1) espera a que terminen los agentes en background · 2) `/session-handoff` y valida · 3) `/clear` · 4) `/session-handoff resume` | `session-handoff` (CREATE y RESUME) + nativo `/clear` | sesión nueva que carga el handoff | **nueva** | tras `/clear`: `Compacts 0`; RESUME cita el handoff cargado |
| NEW SESSION ADVISED · handoff ready | igual, pero el handoff ya está hecho y vigente | NEW SESSION ADVISED + handoff vigente | 1) espera a los agentes en background · 2) `/clear` · 3) `/session-handoff resume` | nativo `/clear` + `session-handoff` (RESUME) | sesión nueva que carga el handoff | **nueva** | igual |
| CRITICAL (rojo) — sin historial | la autocompactación es inminente | contexto ≥ 85% con < 2 compactaciones (incluidas las heredadas) y sin reglas de handoff/nueva sesión | `/compact <qué conservar>` ya | nativo `/compact` | como EVALUATE COMPACT | sigue | igual |
| CRITICAL (rojo) — con historial | inminente, y otra compactación pierde más | contexto ≥ 85% con ≥ 2 compactaciones (incluidas las heredadas) o con reglas de handoff/nueva sesión disparadas | como NEW SESSION ADVISED (con handoff vigente: `/clear → /session-handoff resume`, y la línea 2 muestra `handoff ready`) | `session-handoff` + `/clear` | como NEW SESSION ADVISED | **nueva** | igual |

Nunca se sugiere `/clear` antes de un handoff validado. Un handoff vigente nunca oculta NEW SESSION ADVISED ni
CRITICAL: solo cambia el siguiente paso. Si una skill no está instalada (ni en `~/.claude/skills` ni en
el `.claude/skills` del proyecto), la acción muestra una alternativa manual y `context-health doctor` lo señala.

## Checkpoints: cuándo cuenta uno

`CONTINUITY SAVED` aparece solo si **todo** se cumple; si no, vuelve PREPARE CHECKPOINT con `update: <motivo>`:

* lo registró `context-health checkpoint done` para **esta** sesión (la skill lo llama tras escribir el documento),
  el archivo se llama `…checkpoint-<8 primeros caracteres del id de sesión>…`, se escribió después de que empezara la
  sesión y el validador de session-handoff dio `READY`. Cualquier fallo no registra nada;
* el archivo sigue existiendo con el mismo tamaño y fecha de modificación (el sha256 del informe es solo
  informativo);
* no ha habido compactaciones propias después;
* el contexto no ha crecido ≥ 20 pp de la ventana desde entonces (`checkpoint_refresh_growth_pp`).

Nunca rebaja otros estados: EVALUATE COMPACT, PREPARE HANDOFF, NEW SESSION ADVISED y CRITICAL se muestran igual.
`--resume` conserva el checkpoint (mismo id de sesión). Un fork ve el de su padre como *heredado* y no le cuenta.
Cada `/session-checkpoint` crea un archivo nuevo con fecha (nunca sobrescribe) encadenado al anterior de la misma
sesión; un `/session-handoff` posterior se encadena automáticamente al documento más reciente, así que parte del
checkpoint en lugar de repetir la investigación.

`/session-handoff resume` no es un subcomando formal: la skill elige su modo por intención y "resume" se lo indica.
Sin archivo concreto, RESUME toma el documento más reciente de `.claude/handoffs/`, que puede ser un checkpoint;
si hay varios, nómbralo: `/session-handoff resume <archivo>`.

**Permisos:** Claude Code pide confirmación para escribir en `.claude/` incluso en modo acceptEdits (observado en
2.1.351). `/session-checkpoint` y `/session-handoff` escriben en `.claude/handoffs/`, así que verás ese diálogo:
apruébalo. El monitor no amplía permisos para evitarlo. Si lo rechazas, queda un esqueleto sin completar en
`.claude/handoffs/` (RESUME lo detecta como plantilla vacía) y **no** se registra ningún checkpoint.

## Handoffs: cuándo cuenta uno

`/session-handoff` no se modifica: cuando su paso de validación ejecuta `validate_handoff.py`, un hook del monitor
(`PostToolUse` de Bash, filtrado con `if` para que solo se lance con ese script) vuelve a validar el documento y lo
registra para la sesión. Sin intervención tuya. Cuenta solo si **todo** se cumple:

* el transcript de **esta** sesión muestra que ella escribió ese archivo (Write/Edit), después de empezar;
* está en `.claude/handoffs/`, no es un checkpoint y el validador da `READY`;
* el archivo no ha cambiado ni desaparecido desde la validación;
* no ha habido compactaciones propias desde que se escribió;
* el contexto no ha crecido ≥ 10 pp de la ventana (≈ 40k tokens con 400k) desde la llamada que lo escribió
  (`handoff_refresh_growth_pp`; más estricto que el checkpoint porque, listo el handoff, el siguiente paso es `/clear`).

El tiempo por sí solo no lo invalida. Si no cumple algo, verás `UPDATE HANDOFF · update: <motivo>` (o
`/session-handoff` de nuevo). `context-health report` muestra el handoff, cómo restaurarlo, si la transición ya se
hizo (`SessionEnd` por `/clear`) y el resultado de la última validación que vio el hook
(`last /session-handoff validation seen … NOT registered: <motivo>`).

Dos formas de validar que v1.2.0 no reconocía y v1.2.1 sí: escribir el documento y validarlo **en el mismo mensaje**
(Claude Code puede guardar ese mensaje en el transcript después de que corra el hook; el hook lo deja `pending` y un
proceso en segundo plano termina el registro en cuanto aparece, normalmente en ~1 s; también al reescribir un handoff
anterior en el mismo mensaje que lo valida) y nombrar el documento con una
**variable de shell** asignada en el mismo comando (`f=.claude/handoffs/x.md && … validate_handoff.py $f`). Si el
validador corre pero el hook no puede saber sobre qué documento (comodín, `$(…)`), ya no lo calla: `report` muestra
`(no document identified)` con el comando para registrarlo.

Si escribiste el documento en esta sesión pero el hook no lo vio (p. ej. lo validaste con `!` en el prompt, o el
comando nombraba el archivo con un comodín o `$(…)`), regístralo a mano: `context-health handoff done --session <id>
--file <ruta>` (mismas comprobaciones). Ni el hook ni el registro manual aceptan un documento que esta sesión no haya
escrito con Write/Edit (p. ej. si el modelo lo rellenó solo con comandos de shell): pídele que lo edite con Edit y lo
valide otra vez.

Un handoff vigente también satisface PREPARE CHECKPOINT (`CONTINUITY SAVED · handoff saved …`); un checkpoint no
satisface PREPARE HANDOFF. `--resume` conserva el handoff; un fork ve el del padre como heredado y no le cuenta; una
sesión nueva tras `/clear` no lo hereda (no lo escribió ella): lo carga con `/session-handoff resume`.

## Cuatro mecanismos distintos

| | Qué guarda | Dónde | Quién lo hace | Para qué |
|---|---|---|---|---|
| Checkpoint nativo / `/rewind` (Esc Esc) | estado de los archivos y de la conversación antes de cada edición | interno de Claude Code | automático | deshacer cambios de código o volver a un punto de la conversación |
| Checkpoint de continuidad (`/session-checkpoint`) | objetivo, decisiones, estado, pruebas, próximos pasos | `.claude/handoffs/*-checkpoint-*.md` | tú, de forma explícita | seguir en la misma sesión con un respaldo legible |
| Compactación (`/compact`) | resumen generado por el modelo que sustituye la conversación | la propia sesión | tú o la autocompactación | liberar contexto; se pierde detalle |
| Handoff (`/session-handoff`) | documento completo para otra sesión o agente | `.claude/handoffs/*.md` | tú, de forma explícita | cambiar de sesión sin perder continuidad |
