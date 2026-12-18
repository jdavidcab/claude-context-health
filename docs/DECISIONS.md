# Registro de decisiones técnicas

**D1 — Herramienta propia frente a herramientas existentes.** ccstatusline cuenta compactaciones (`compact_boundary`);
cc-context-stats, Claude HUD y otras muestran uso de contexto e historial de tokens. Ninguna combina historial de
compactaciones, reconciliación de hooks, herencia de forks y recomendaciones explicadas, y todas obligarían a instalar
código de npm/pip de terceros. Se construye una herramienta pequeña y sin dependencias.

**D2 — Python 3 stdlib.** Arranca en ~20 ms con `-I -S` (similar a Node), trae `fcntl`, `json` y `unittest`; no añade
dependencias. Bash+jq se descartó porque la reconciliación sería frágil. El intérprete se fija por una ruta estable
(`/opt/homebrew/bin/python3`), no por la del Cellar, que cambia al actualizar.

**D3 — Hooks oficiales como fuente primaria, transcript como complemento aislado.** Los hooks dicen *qué* pasó
(inicio, fin, trigger). El transcript aporta lo que los hooks no dan (preTokens, huecos de inactividad, historial previo,
herencia), pero es un formato interno: todo su manejo está en `chm/transcript.py`. Si cambia, el monitor sigue
funcionando con hooks y status line (prueba `test_unknown_transcript_format_degrades_to_hooks_only`).

**D4 — Un JSON por sesión con flock y escritura atómica** frente a SQLite (más pesado, mayor riesgo de bloqueo en la
status line) o un log append-only global (mezcla sesiones, crecimiento ilimitado). La clave `session_id` aísla
sesiones simultáneas, proyectos y worktrees.

**D5 — Porcentajes sobre la ventana de autocompactación, no sobre la ventana del modelo.** El momento crítico es la
autocompactación, no el límite del modelo (Opus/Haiku 5.5 reportan 1M de ventana, pero compactan cerca de 400k).
Se muestran ambos.

**D6 — Política inicial sustituida por una calibrada con datos reales.** La evaluación retrospectiva
(`context-health retro`) de 12 transcripts reales (7 compactaciones propias, 4 de sesiones de trabajo reales) mostró:
* residual tras compactar: mediana 16%, máximo 27% → la regla de referencia "post-compactación > 30%" casi nunca se
  activaría con datos reales, así que se mantiene en 30% como señal de anomalía (no de rutina) y se añade 45% para handoff;
* reducción típica 67–78%; la única reducción < 50% fue una sesión diminuta (sistema + herramientas ≈ 33k dominan),
  por eso la regla de baja recuperación solo se aplica si la compactación empezó ≥ 40% de la ventana;
* 3 de las 4 compactaciones de trabajo reales fueron **en reposo** (≈ 55 min sin actividad, ≥ 200k tokens);
* con los umbrales elegidos, EVALUATE COMPACT (65%) se activó ~56 min y CRITICAL (85%) ~18 min antes de la
  autocompactación real (sesión 29a0f3cc).
Los umbrales de contexto se desplazaron (25/40/60/75 → 40/55/65/85) porque se miden sobre la ventana de
autocompactación (75% de 1M sería irrelevante y 25% de 400k es ruido constante en sesiones largas con ~35k fijos de
infraestructura).

**D7 — Muestra demasiado pequeña para reglas de desviación personal.** n = 7 (< 10). `retro` informa la línea base
(medianas) pero ninguna regla depende de ella, para no sobreajustar a pocas sesiones de un único modelo.

**D8 — Tres compactaciones no implican degradación.** Con 3 compactaciones sanas el estado es PREPARE HANDOFF
(preservar estado), y solo pasa a NEW SESSION ADVISED si hay evidencia adicional (contexto ≥ 40%, baja recuperación,
residual creciente, recompactación rápida) o ≥ 5 compactaciones.

**D9 — Compactaciones heredadas cuentan, y se muestran aparte.** Un fork contiene los resúmenes del padre: no es
contexto limpio. Se distinguen `own` / `inherited` en status line e informe.

**D10 — Compactaciones en reposo se cuentan igual pero no alimentan "recompactación rápida".** Pierden detalle igual que
otras, pero no indican presión de contexto. Las manuales tampoco alimentan esa regla (son deliberadas).

**D11 — Sin "fallo" inferido.** No existe hook de fallo. `PreCompact` sin confirmación → "intento no confirmado"
(no se registra como completada ni como fallida); se deshace si el transcript la confirma después.

**D12 — Sin puntuación de salud.** Cada regla aporta (severidad, motivo); se elige la más severa y se listan todas.

**D13 — Histéresis por bandas** (salida 5 puntos por debajo del umbral). Los contadores de compactación son monótonos
dentro de una sesión, así que no oscilan.

**D14 — Integración con handoff reutilizando `session-handoff` (opción A aprobada).** Copia global en
`~/.claude/skills/session-handoff` (la personal gana a la de proyecto), con parche documentado:
`disable-model-invocation: true` (la descripción upstream pide autoactivarse "cuando el contexto se acerque al límite"
y "tras hitos": eso contradice la política de handoff explícito) y rutas absolutas `python3 "${CLAUDE_SKILL_DIR}/…"`
(upstream usa `python`, que no existe en esta máquina). El monitor solo sugiere `/session-handoff`.

**D15 — `/context-health` como skill con inyección `!`** (`disable-model-invocation`, `allowed-tools` limitado al
script) más el modo sin modelo `! context-health report`. Verificado en sesión real: funciona en modo de permisos
por defecto y `${CLAUDE_SESSION_ID}` resuelve la sesión correcta.

**D16 — La status line nunca espera.** Lock no bloqueante; si está ocupado pinta desde una instantánea.

**D17 — Hooks síncronos con timeout 10 s, sin stdout.** La salida de `SessionStart`/`PreCompact` se inyectaría en la
conversación; el monitor no imprime nada y nunca bloquea (siempre exit 0).

**D19 — Estado transitorio tras compactar.** Una lectura anterior a una compactación completada queda *invalidada*:
no alimenta reglas de contexto ni se muestra como actual (`CTX — measuring after compaction (was 88%)`, gris). Si
ninguna regla de historial se dispara, el estado es INSUFFICIENT DATA (no CONTINUE): no se afirma que la sesión esté bien
sin medición. Mientras solo hay `PreCompact` (compactación no confirmada), la lectura sigue siendo válida. Origen:
prueba de integración real del usuario (88% → `/compact` mostró CRITICAL; versión anterior a la corrección de las
12:29) y revisión independiente.

**D20 — Subagentes activos: no se monitorizan (mejora futura).** `SubagentStart`/`SubagentStop` existen (`agent_id`,
`agent_type`), pero la documentación no garantiza que se disparen para subagentes en background ni que `SubagentStop`
llegue si el agente se mata, se hace `/clear` o se sale; `background_tasks` del payload de `Stop` existe pero no está
documentado. Un conjunto de "activos" podría quedar colgado y sesgar recomendaciones. Se añade solo un aviso estático en
las acciones de handoff/nueva sesión. Observado: `/compact` no detuvo un subagente en background.

**D18 — No se escucha `Stop`/`UserPromptSubmit`.** La status line ya se refresca con cada mensaje; más hooks solo
añadirían latencia.

**D21 — Acciones como capa posterior al motor (v1.1).** `chm/actions.py` traduce estado + causa en un comando real;
`engine.evaluate` no cambia (solo expone `fired_states`). CRITICAL elige `/compact` si hay < 2 compactaciones (incluidas
heredadas, como la regla de banda 3 del motor) y ninguna regla de handoff/nueva sesión, y la ruta de handoff si no: compactar otra vez una sesión ya compactada pierde más detalle.
La línea `Action:` aparece solo con algo que hacer; el aviso de agentes en background va antes del "cuándo" para no
truncarse. En terminales estrechas se sacrifica primero el modelo y después el nombre del estado, nunca el comando.

**D22 — `/session-checkpoint` reutiliza `session-handoff` (opción B).** Usa su `create_handoff.py` y
`validate_handoff.py` sin modificarlos; misma carpeta `.claude/handoffs/` (RESUME los encuentra; un handoff posterior
se encadena al checkpoint). Alternativas: A (usar session-handoff tal cual) no permite registrar la finalización ni
distinguir checkpoint de handoff; C (skill independiente) duplicaría plantilla y validador. Nombre de estado
`CONTINUITY SAVED` para no confundirlo con los checkpoints nativos de `/rewind`.

**D23 — Registro verificable y vigencia estricta.** Solo `checkpoint done` registra: el nombre debe contener
`checkpoint-<sid8>` y el archivo ser posterior al inicio de la sesión (sin esto, cualquier handoff antiguo confirmaba
un checkpoint falso: defecto de la revisión independiente); tras `READY` del validador, con
sha256, tamaño y mtime. Un checkpoint deja de contar si el archivo cambia o desaparece, tras una compactación propia
posterior o si el contexto crece ≥ 20 pp. Solo sustituye a PREPARE CHECKPOINT; nunca a estados más severos. Un fork ve
el checkpoint del padre como heredado (informativo; no cuenta). Si se registra con la medición pendiente (justo tras
`/compact`), la primera muestra válida posterior fija la referencia de crecimiento. La existencia de un archivo no
prueba nada. El validador se toma siempre de `~/.claude/skills/session-handoff` (no de un argumento: eso permitiría
ejecutar cualquier script bajo el permiso preaprobado de la skill), así que con `--skills-dir` personalizado
`checkpoint done` no lo encuentra.

**D24 — Los handoffs no se registran.** *Sustituida por D25 (v1.2).* Requeriría parchear más el upstream; NEW SESSION
ADVISED desaparece al empezar la sesión nueva, que es la verificación natural. Error de la premisa (uso real): PREPARE
HANDOFF ofrece "continuar aquí", y entonces la recomendación seguía pidiendo `/session-handoff` tras hacerlo.

**D25 — Los handoffs se reconocen (v1.2).** Causa del defecto: session-handoff no avisa al monitor y `actions.decide`
solo miraba `st["checkpoint"]`. Se generaliza el registro de checkpoints (`checkpoint.register(kind)`): mismo
validador, mismos datos (sesión, hora, compactaciones, contexto, ruta, sha256/tamaño/mtime, puntuación, veredicto) más
`kind` (checkpoint | handoff), `doc_ts` (cuándo se escribió) y `source` (hook | cli). Se guarda en `st["handoff"]`,
separado de `st["checkpoint"]`: un handoff no reemplaza el checkpoint ni viceversa.

**D26 — Detección sin tocar session-handoff: hook `PostToolUse`/`PostToolUseFailure` de Bash con `if`.** La skill
upstream ya ejecuta `validate_handoff.py` sobre el documento (observado en una sesión real). El hook se
registra con `"if": "Bash(*validate_handoff.py*)"` (sintaxis de permisos, documentada para estos eventos): Claude Code
solo lanza el proceso para esos comandos, sin coste en el resto de llamadas a Bash. También en `PostToolUseFailure`
porque un `| grep` sin coincidencias convierte en fallo un validador que sí pasó. El hook no confía en la salida del
modelo: localiza el documento en el comando (ruta absoluta, relativa al cwd o tras `cd`), y lo **valida de nuevo** con
el validador instalado. Pruebas de pertenencia: el transcript de **esta** sesión debe contener un Write/Edit/MultiEdit
de su hilo principal sobre ese archivo exacto, posterior al inicio de la sesión (un Bash que solo lo nombre, como el
propio validador o un `sed -n`, no prueba autoría); el nombre no puede ser de un checkpoint. Solo se leen del
transcript la herramienta, la ruta, la hora y el uso de tokens de esas líneas, nunca se guardan. No imprime nada (no
añade texto a la conversación); el resultado queda en `handoff_last_check` y en `report`. Alternativas descartadas:
parchear el SKILL.md instalado para añadir un paso de registro (más divergencia con upstream y depende de que el
modelo lo ejecute); inferirlo de la existencia de archivos (prohibido); ejecutar el validador desde la status line
(coste en cada refresco). Respaldo manual: `context-health handoff done --session ID --file RUTA`, con las mismas
comprobaciones. Límites aceptados: un documento escrito solo con comandos de shell no tiene evidencia y no se puede
registrar (hay que editarlo con Edit); un Edit que falló o se denegó cuenta como evidencia (no se cruza con su
resultado: exigiría un intento explícito de editar ese archivo exacto, coste/beneficio desfavorable). Verificado en
sesión real (2.1.351): el `if` filtra por subcomando — `ls`, `create_handoff.py`, `list_handoffs.py`,
`check_staleness.py` no lanzan el hook; sí cualquier comando que contenga el nombre (incluido `grep …
validate_handoff.py`, que el hook descarta al no nombrar ningún documento); una validación fallida llega como
`PostToolUseFailure`. Por llamada al validador se procesa un solo documento (acota el trabajo dentro del timeout).

**D27 — Presentación y prioridad.** El motor no cambia; la capa de acciones nunca rebaja su estado:
* PREPARE CHECKPOINT + checkpoint **o handoff** vigente → `CONTINUITY SAVED` (un handoff validado conserva al menos lo
  que conserva un checkpoint; lo inverso no: un checkpoint no satisface PREPARE HANDOFF).
* PREPARE HANDOFF + handoff vigente → `HANDOFF READY` (verde) · `Action: continue here, or /clear → /session-handoff
  resume · wait for background agents to finish first`. Con handoff desactualizado → `UPDATE HANDOFF` ·
  `/session-handoff · update: <motivo>`.
* NEW SESSION ADVISED y CRITICAL conservan su nombre y color; con handoff vigente la línea 2 añade `handoff ready <edad>`
  y la acción pasa a `/clear → /session-handoff resume` (con el aviso de agentes). CRITICAL por causa "sin historial"
  sigue pidiendo `/compact`: el handoff no evita la autocompactación.
* "Preparado" ≠ "transición hecha": `report` muestra `transition: not done yet` mientras la sesión sigue activa y
  `this session ended (clear)` cuando `SessionEnd` lo confirma. La restauración mostrada es la verificada en E2E
  (`/clear` → `/session-handoff resume`); si hay documentos más nuevos en la carpeta, hay que nombrar el archivo.

**D28 — Vigencia del handoff, igual que la del checkpoint.** Deja de contar si: el archivo cambia o desaparece; hay una
compactación propia posterior a cuando se escribió; el contexto crece ≥ `handoff_refresh_growth_pp` (10 pp de la
ventana de autocompactación, configurable; el checkpoint usa 20: con un handoff listo la acción pasa a ser `/clear`, así
que el trabajo no recogido en el documento cuesta más — ajuste adoptado de la revisión independiente) desde la llamada que lo escribió; o la sesión es otra (otra sesión, una
sesión posterior a `/clear` o un fork: este lo ve como *heredado*, informativo). El tiempo por sí solo **no** lo
envejece: una sesión inactiva no cambia de estado; el trabajo nuevo se refleja en crecimiento o compactación. Un
crecimiento pequeño tampoco: 10 pp ≈ 40k tokens con la ventana de 400k. Si la validación falla, no se registra y el
anterior (si existe) sigue valiendo mientras su archivo no cambie. La edad mostrada ("saved 2m ago") es la de la
escritura del documento, no la del registro.

**D29 — v1.2.1: el hook no debe depender de que el mensaje ya esté guardado.** Defecto observado en uso real
(2026-12-18, Claude Code 2.1.352): un handoff 100/100 siguió en PREPARE HANDOFF. Dos causas. (1) Escritura y validador
en el **mismo mensaje**: Claude Code guarda las líneas del mensaje del asistente en el transcript con un retardo
variable; medido en sesiones reales desechables, a veces ya están cuando corre el hook y a veces no aparecen durante
los 12 s que una sonda esperó dentro del hook. Esperar dentro del hook no sirve y además retrasa el resultado de la
herramienta (Claude Code espera al hook). Solución: al empezar, el hook mira si la línea de asistente con la llamada del
propio validador (`tool_use_id` del payload) ya está en el transcript. Si lo está, decide como antes (una escritura del
mismo mensaje se escribe antes que esa línea, así que ya es visible). Si no lo está, anota `pending` y lanza
`chm.py handoff deferred` desacoplado (sesión propia, sin heredar tuberías, errores a `errors.log`), que espera a que
llegue esa línea (sondeo de 0,5 s solo cuando el archivo crece, máximo 120 s) y llama a `register` con las mismas
comprobaciones. La decisión depende solo de si el mensaje está guardado, no de si `register` falla: si la sesión ya
había escrito el handoff antes y lo reescribe y valida en un mismo mensaje (flujo UPDATE HANDOFF), `register` aceptaría
la escritura **anterior** con su contexto y su hora, y la status line seguiría pidiendo actualizarlo (revisión
independiente, hallazgo 1, reproducido). Sin `tool_use_id` en el payload se decide en el acto. Hay que buscar la línea
de asistente, no el id a secas: 2.1.352 escribe antes un registro `call-started` con el mismo id (visto en E2E: con la
búsqueda simple, el hook daba el mensaje por guardado y rechazaba el handoff). (2) **Ruta en una variable**
(`f=.claude/handoffs/x.md && … $f`): el analizador tomaba `f=.claude/…` como ruta. Ahora también prueba sin el prefijo
`NOMBRE=`. Además, si el validador se ejecuta (`python… validate_handoff.py`) y no se identifica ningún documento, se
anota en `handoff_last_check` con el comando de registro manual, en vez de no dejar rastro; leer o buscar en el
script (`grep`, `sed`) sigue sin anotar nada. Alternativas descartadas: reintentar dentro del hook (inútil, ver arriba),
completar el registro desde la status line (más rápido en reaccionar, pero ejecuta el validador en el camino de la
status line), exigir turnos separados en la skill (habría que modificar el upstream).
