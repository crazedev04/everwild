# Plan de resiliencia CE–Mundo Vivo — Diseño E1, E2, E3

**Estado:** diseño técnico (solo lectura, sin implementar).
**Contexto:** incidente de referencia mundo `kut` (CE dejó de responder, `comunicacion_obsoleta`, muertes de sed de Gael/Leo/Vera tras la quiebra; Lucía murió antes por cocodrilo).
**Base:** `docs/AUDITORIA_RESILIENCIA_CE_MUNDO_VIVO.md` (riesgos R1–R7, ocho propuestas, escenarios F1–F8).
**Restricción prioritaria:** preservar la arquitectura existente. Mundo Vivo dueño de la simulación y estados físicos; CE dueño de los procesos cognitivos. No nueva lógica cognitiva en Mundo Vivo. No nuevas capas/servicios/abstracciones/protocolos/persistencia sin necesidad demostrada. Cualquier modificación de decisión arquitectónica establecida requiere autorización previa.

---

## 1. Hechos comprobados (base del diseño)

Estos se verificaron contra el código fuente y las pruebas existentes; no son suposiciones.

| Hecho | Evidencia |
|---|---|
| `MundoVivoRemoteAdapter._emitir` reintenta 3 veces con backoff `0.2*(n+1)` s y timeout del cliente (5 s). Si agota, descarta el item y cuenta el error. El tick nunca espera. | `cca_adapter.py:419-442` |
| `registrar_cerebro` reintenta solo ante status 0, 409, 429, >=500. Status 401/403/404 son errores permanentes (sin reintento). | `cca_adapter.py:147-188` |
| Cola de emisión acotada (`cola_max=256`). Si está llena, descarta la observación más vieja y cuenta error; no bloquea el tick. | `cca_adapter.py:384-395` |
| Consumidor consulta `pending_proposals(brain_id)` cada `poll_interval=0.1 s` por cerebro registrado. Cache en memoria (`_propuestas`, `_vistas`, `_ejecutadas`). | `cca_adapter.py:445-568` |
| No hay circuit breaker. No hay persistencia de propuestas ni observaciones pendientes. | `cca_adapter.py` (estructuras en memoria) |
| `propuesta_fresca(brain_id, sim.t - 30.0)` entrega la propuesta más nueva (LIFO) y expira en CE las rancias (`tick < sim.t - 30`). | `cca_adapter.py:509-568`, `cerebro_cognitivo_remoto.py:367` |
| `RemoteHeartbeat` detecta `comunicacion_obsoleta` a los 60 s sin exito, pero solo detecta: no dispara recuperación. | `heartbeat.py:83-92`, `vivo.py:131-142` |
| `decidir` devuelve `esperar` si no hay propuesta cacheada. Bucle principal de `simulacion.py` llama `_tick_cerebro` + `_aplicar` + `registrar_resultado` sin bloquear a CE. | `simulacion.py:783-787`, `cerebro_cognitivo_remoto.py:339-375` |
| No hay reconciliación de `decisiones` tras caída de CE. En mundo `das` quedaron 875 decisiones con tabla vacía. | auditoría, `cerebro_cognitivo_remoto.py:613-617` |
| `registrar_habitante`/`inicializar` corren solo al abrir el mundo. Si CE cae después, no hay reintento automático de registro. | `cerebro_cognitivo_remoto.py:149-205`, `vivo.py:109-116` |

---

## 2. Diseño E1 — Fiabilidad de comunicación

### 2.1 Objetivo
Mejorar la fiabilidad del transporte Mundo Vivo → CE sin reintentos indiscriminados ni duplicación de solicitudes que puedan haber sido procesadas (idempotencia por `client_seq` ya existe y debe preservarse).

### 2.2 Circuit breaker (nuevo en `MundoVivoRemoteAdapter`)

**Decisión propuesta:** añadir un circuit breaker de tres estados al adapter: `CERRADO` / `ABIERTO` / `MEDIO_ABIERTO`.

- **CERRADO (normal):** los envíos fluyen. Se cuentan errores consecutivos por tipo (conexión, 5xx, 429). Al superar un umbral configurable (ej. 5 errores consecutivos), se abre el circuito.
- **ABIERTO:** los envíos se rechazan rápidamente (fallo rápido) sin intentar red, durante una ventana de espera (ej. 30 s). Se cuenta como error de circuito, no se agota la cola con reintentos vanos.
- **MEDIO_ABIERTO (tras ventana):** se permite un envío de prueba. Si tiene éxito, vuelve a CERRADO. Si falla, vuelve a ABIERTO con nueva ventana.

**Por qué no basta con corregir lo existente:** los reintentos actuales (3 por item) son suficientes para fallos transitorios breves, pero cuando CE está caído durante minutos (mundo `kut`), cada item agota sus 3 reintentos (~1.2 s de espera cada uno) y la cola se llena descartando observaciones. El circuit breaker evita ese desgaste y el descarte masivo.

**Contrato preservado:** el tick sigue sin bloquear. El circuit breaker actúa dentro del hilo emisor; `enviar_observacion`/`enviar_resultado` siguen encolando y retornando inmediatamente.

### 2.3 Política de reintentos y backoff (ajuste en `cca_adapter.py`)

**Decisión propuesta:** diferenciar reintentos por clase de error:

| Clase de error | Reintento | Backoff | Razón |
|---|---|---|---|
| Conexión caída (status 0) | Sí (3x) | 0.2/0.4/0.6 s | Transitorio, CE puede estar arrancando |
| 429 / >=500 | Sí (3x) | 0.2/0.4/0.6 s | Transitorio del servidor |
| 409 (registro) | Sí (idempotente) | 0.2/0.4/0.6 s | Ya existe, éxito |
| **401 / 403** | **No** | — | Permanente: credenciales incorrectas o token no autorizado |
| **404 (cerebro/token)** | **No** | — | Permanente: recurso no existe |

**Por qué:** la auditoría (R7) señala que 401/403 deja cerebros sin autorizar sin reintento, pero el comportamiento actual ya es "no reintentar". El cambio es hacerlo explícito y documentado, con un mensaje de error claro que indique revisar `CCA_TOKEN`/`CCA_TOKEN_ADMIN`. No se introduce reintento indiscriminado.

**Idempotencia:** preservar el mismo `client_seq` / `msg_id` en reintentos (ya implementado en `_emitir`). No se duplica lógica de deduplicación en CE.

### 2.4 Tratamiento de colas llenas (ajuste en `cca_adapter.py`)

**Decisión propuesta:** cuando la cola de emisión está llena (`queue.Full`), en lugar de descartar silenciosamente la observación más vieja:

1. Contar como error de contrapresión (`errores_cola_llena`).
2. Seguir sin bloquear el tick (descartar la más vieja, como hoy, pero con registro explícito en `_ultimo_error` y contador).
3. Exponer en `snapshot()` un nuevo campo `cola_llena_descartes` y `ultimo_descarte_cola_llena_ts`.

**Por qué:** hoy el descarte es silencioso (solo `errores += 1`, sin distinción). No se puede detectar contrapresión de CE. El cambio es observabilidad, no cambio de comportamiento del tick.

### 2.5 Recuperación automática de comunicación (ajuste en `heartbeat.py` + `cca_adapter.py`)

**Decisión propuesta:** cuando el heartbeat detecta `comunicacion_obsoleta` (últimos 60 s sin comunicación exitosa), disparar un intento de recuperación:

- Reintentar `registrar_cerebro` para cerebros cuyo estado sea `error` o que no estén autorizados.
- Reiniciar el consumo de `pending_proposals` (el consumidor ya lo hace cada 0.1 s; el cambio es forzar un ciclo inmediato tras la detección).

**Por qué:** hoy el heartbeat solo detecta y loguea. No hay recuperación automática tras una caída prolongada. El cambio es mínimo: el heartbeat ya tiene acceso al `brain` (adapter) y puede llamar a métodos de recuperación.

**Contrato preservado:** el heartbeat sigue siendo un observador ligero; no asume decisiones cognitivas.

### 2.6 Tratamiento explícito de errores 401/403 (ajuste en `cca_adapter.py`)

**Decisión proposta:** ya no reintentar 401/403 (el código actual ya no lo hace), pero registrar explícitamente en `_ultimo_error` con motivo `credenciales_rechazadas` y no mezclar con errores transitorios. Loguear con instrucción de revisar tokens.

---

## 3. Diseño E2 — Integridad de información cognitiva (implementado)

### 3.1 Objetivo
Garantizar que una propuesta recibida de CE no se confunda con una acción ejecutada. Definir estados claros, prevención de duplicados y reconciliación tras interrupciones.

### 3.2 Estados de proposición (implementado en `cca_adapter.py` y `cerebro_cognitivo_remoto.py`)

**Decisión implementada:** estados explícitos para cada proposición asociada a un habitante, en `MundoVivoRemoteAdapter._propuesta_estado`:

| Estado | Significado | Quién lo establece |
|---|---|---|
| `recibida` | CE entregó propuesta, cacheada en MV por el consumidor | Consumidor (`_cachear`) |
| `entregada` | Propuesta entregada al motor para ejecución | `propuesta_disponible` / `propuesta_fresca` |
| `ejecutada` | Acción física aplicada por `_aplicar` y confirmada por `registrar_resultado` | `registrar_resultado` → `marcar_propuesta_ejecutada` |
| `resultado_enviada` | Resultado (accepted/rejected) enviado a CE por el emisor | `_emitir` → `marcar_resultado_enviada` |
| `reconciliada` | ACK enviado tras el resultado; CE confirmó recepción | `_emitir` → `reconciliar_propuesta` |

**Garantía clave:** `recibida` ≠ `ejecutada`. Una propuesta cacheada no implica que se haya actuado. Solo `ejecutada` + `resultado_enviada` + `reconciliada` cierra el ciclo con trazabilidad completa.

### 3.3 Prevención de duplicados (mejora de lo existente, implementado)

**Decisión implementada:** preservar y hacer explícito el mecanismo actual:

- `_vistas` evita cachear dos veces el mismo `proposal_id`.
- `_ejecutadas` evita ejecutar dos veces la misma propuesta (reentrega de CE).
- `client_seq` idempotente en reintentos de envío (CE descarta duplicados por `msg_id` estable).

No se añade nueva lógica de deduplicación; se documenta y se testa que el comportamiento actual se mantiene.

### 3.4 Persistencia y recuperación tras reinicios (NO implementado — pendiente de autorización)

**Estado:** no implementado. Esta sección del diseño original queda pendiente.

**Qué se pierde al reiniciar Mundo Vivo (sin persistencia):**

| Información | Pérdida al reiniciar | Impacto |
|---|---|---|
| Caché de propuestas por cerebro (`_propuestas`) | Se pierde por completo | CE puede tener propuestas pendientes que MV ya no conoce |
| Estados de proposición (`_propuesta_estado`) | Se pierde por completo | No se sabe si una propuesta fue entregada, ejecutada o reconciliada |
| Marcas de tiempo por transición (`_propuesta_tiempo_estado`) | Se pierde por completo | No se puede detectar propuestas atascadas tras reinicio |
| Conteo de anomalías de integridad | Se reinicia a cero | Historial de integridad se pierde |
| `_vistas` (propuestas ya vistas) | Se pierde por completo | CE podría reentregar propuestas ya vistas (mitigado por `_ejecutadas` en memoria, que también se pierde) |
| Conadores de transporte (`errores`, `cola_llena_descartes`, etc.) | Se reinician a cero | Métricas de operación se pierden |

**Nota:** `_ejecutadas` también vive solo en memoria, así que al reiniciar MV, CE puede reenviar propuestas que ya fueron ejecutadas. La deduplicación por `client_seq` en CE (idempotencia por `msg_id`) mitiga el riesgo de duplicación real, pero MV no tiene memoria de qué ya ejecutó.

**Decisión pendiente:** añadir tabla ligera de persistencia para estados de proposiciones (ej. `proposiciones_pendientes`) que sobreviva al reinicio. Requiere autorización por ser cambio de esquema de DB. Mientras tanto, la fuente de verdad de entrega sigue siendo CE (`pending_proposals`); al reiniciar, el consumidor reconstruye la caché desde CE.

### 3.5 Reconciliación después de interrupción (implementado parcialmente)

**Decisión implementada:** las transiciones terminales (`resultado_enviada` → `reconciliada`) ocurren en `_emitir` tras envío exitoso de resultado + ACK. `detectar_anomalias_integridad()` identifica propuestas atascadas en estados intermedios.

**No implementado:** consulta a `pending_proposals` tras recuperación para reconstruir caché y reconciliar tabla `decisiones` con lo que CE reportó como ejecutado. Requiere mecanismo de consulta en CE que aún no está disponible.

---

## 4. Riesgo pendiente: desbordamiento de cola de emisión (decisión independiente)

**Estado:** riesgo identificado, no resuelto en E1 ni E2. Requiere decisión independiente.

### 4.1 El riesgo

La cola de emisión de `MundoVivoRemoteAdapter` tiene capacidad acotada (`cola_max=256`). Cuando está llena:

1. `enviar_resultado` (o `enviar_observacion`) intenta `put_nowait`.
2. Si la cola está llena, descarta el ítem más viejo (`get_nowait` + `put_nowait` del nuevo).
3. Se incrementa `errores` y `cola_llena_descartes`, y se registra `_ultimo_descarte_cola_llena`.
4. El tick **no se bloquea** (comportamiento intencional).

**Consecuencia:** si CE está caído o lento durante un período prolongado, la cola se llena y se descartan resultados y observaciones. Un resultado de una propuesta ejecutada puede descartarse antes de que el emisor lo procese, dejando la propuesta en estado `ejecutada` sin llegar a `resultado_enviada` ni `reconciliada`. Esto genera una anomalía de integridad (`ejecutada_sin_resultado`) que `detectar_anomalias_integridad()` puede detectar, pero no prevenir.

### 4.2 Por qué es independiente de E1/E2

- **E1 (circuit breaker)** actúa antes del envío: si el circuito está abierto, el ítem se reencola y se espera. No resuelve el desbordamiento cuando el circuito está cerrado pero CE no consume.
- **E2 (estados de proposición)** detecta el problema después del hecho (anomalía `ejecutada_sin_resultado`), pero no evita el descarte.
- **E3 (modo degradado)** no toca la cola; solo expone el estado de degradación.

### 4.3 Decisión requerida

Se requiere una decisión explícita sobre cómo manejar el desbordamiento de cola:

| Opción | Descripción | Trade-off |
|---|---|---|
| **A) Mantener comportamiento actual** | Descartar el más viejo, contar error, no bloquear tick. | Simple, no bloquea, pero pierde resultados/observaciones. |
| **B) Descartar solo observaciones, preservar resultados** | Cuando la cola está llena, descartar ítems tipo `obs` antes que `res`. | Presulta resultados (críticos para integridad), pero puede perder observaciones (menos crítico). |
| **C) Bloquear el tick hasta que haya espacio** | `put` bloqueante en lugar de `put_nowait`. | No pierde nada, pero puede congelar la simulación si CE no consume. |
| **D) Cola ilimitada** | Sin límite de cola. | No pierde nada, pero puede crecer sin límite consumiendo memoria. |

**Esta decisión NO está resuelta en E1 ni E2.** Requiere autorización del usuario antes de implementar cualquier cambio en `_encolar`.

---

## 5. Diseño E3 — Continuidad de la simulación (diseño, no implementado)

### 4.1 Alternativas evaluadas

#### A) Continuar la simulación con necesidades avanzando (estado actual)
- **Qué sucede:** el motor de Mundo Vivo sigue avanzando (sed, hambre, energía, frío). `decidir` devuelve `esperar` sin CE. Los habitantes no toman decisiones cognitivas. Solo reflejos locales existentes (fuego con sed mortal vía `CerebroDemo`) actúan.
- **Ventajas:** cero cambios de código; simulación nunca se detiene; respeta separación de responsabilidades.
- **Riesgos:** muertes por inacción cuando CE está caído (mundo `kut` lo demostró: Gael, Leo, Vera murieron de sed).
- **Veredicto:** insuficiente como única estrategia.

#### B) Pausar temporalmente el mundo o procesos cuando CE indisponible
- **Qué sucede:** congelar la simulación (velocidad 0) mientras CE no esté disponible.
- **Ventajas:** evita muertes por inacción; estado físico no degrada sin decisiones.
- **Riesgos:** mundo detenido indefinidamente si CE no vuelve; experiencia de usuario rota (mundo "congelado"); necesidad de mecanismo de reanudación automática o manual; no hay señal clara de por qué está pausado.
- **Veredicto:** descartado como estrategia principal. Pausar sin límite de tiempo es peor que seguir con degradación.

#### C) Modo degradado explícito (recomendado)
- **Qué sucede:** cuando CE es detectado como no disponible (heartbeat `comunicacion_obsoleta` o `sin_comunicacion_exitosa` por tiempo prolongado), Mundo Vivo entra en `modo_degradado = true`. La simulación continúa; las necesidades físicas avanzan; `decidir` devuelve `esperar` (como hoy). Se expone el estado en heartbeat y en la API. No se inventa lógica cognitiva ni decisiones de supervivencia. Solo reflejos locales existentes actúan.
- **Ventajas:** simulación sigue viva (no hay mundo congelado); transparente para el usuario (estado explícito); respeta que CE es dueño de la cognición; cero lógica cognitiva nueva en MV.
- **Riesgos:** habitantes pueden morir de necesidades si CE no vuelve (mismo que hoy, pero con visibilidad); requiere definir umbral de entrada/salida del modo degradado.
- **Veredicto:** **recomendado.** Es el cambio mínimo compatible con la arquitectura.

### 5.2 Recomendación para E3

Implementar **modo degradado explícito (C)**:

- Bandera `cerebro.degradado` (o en el adapter) activada cuando `comm_healthy=false` por más de un umbral (ej. 2 ciclos de heartbeat = 30 s).
- Desactivada cuando vuelve `comm_healthy=true`.
- En modo degradado, `decidir` sigue devolviendo `esperar` (comportamiento actual, sin cambios lógicos). El cambio es solo **observabilidad y estado**: heartbeat reporta `modo_degradado`, y la API lo expone.
- No se pausa la simulación. No se añade lógica de supervivencia. No se inventa cognición.

---

## 5. Archivos y módulos afectados (estado de implementación)

| Módulo | E1 (implementado) | E2 (implementado) | E3 (diseño) | Riesgo cola (pendiente) |
|---|---|---|---|---|
| `src/mundo_vivo/agentes/remote/cca_adapter.py` | Circuit breaker, retry diferenciado, 401/403 explícito, cola llena con métrica, recuperación | Estados de proposición, `marcar_propuesta_ejecutada`, `marcar_resultado_enviada`, `reconciliar_propuesta`, `detectar_anomalias_integridad` | — | `_encolar` (descarta al llenarse; sin decisión de política) |
| `src/mundo_vivo/agentes/remote/heartbeat.py` | Dispara recuperación ante `comunicacion_obsoleta` | — | Reportar `modo_degradado` | — |
| `src/mundo_vivo/agentes/cerebro_cognitivo_remoto.py` | — | `marcar_propuesta_ejecutada` en `registrar_resultado`, `estado()` con `anomalias_integridad` | Bandera `degradado`, `decidir` respeta estado | — |
| `src/mundo_vivo/api/vivo.py` | — | — | Exponer modo degradado en API/estado del mundo | — |
| `src/mundo_vivo/motor/simulacion.py` | — | — | No cambios (tick ya no bloquea; respetar `esperar`) | — |
| Posible nueva tabla DB (migración) | — | `proposiciones_pendientes` (requiere autorización) | — | — |

---

## 6. Contratos que deben preservarse o evolucionar

### 6.1 Preservar (sin cambios)
1. **El tick nunca bloquea a CE.** `enviar_observacion`/`enviar_resultado` encolan y retornan. `decidir` nunca espera a CE.
2. **Idempotencia por `client_seq` / `msg_id`.** Reintentos usan la misma secuencia; CE descarta duplicados.
3. **`propuesta_fresca` LIFO con expiración de rancias.** Entrega la propuesta más nueva; expira las de `tick < sim.t - 30`.
4. **Separación de responsabilidades.** MV dueño de simulación/físico; CE dueño de cognitivo.
5. **No nueva lógica cognitiva en MV.** No se añaden decisiones de supervivencia ni cognición ficticia.
6. **Heartbeat no registra secretos.** Tokens/credenciales nunca aparecen en logs ni snapshots.

### 6.2 Evolucionar (con justificación técnica)
1. **Estados de proposición:** añadir estados intermedios (`PENDIENTE_OBS`, `PROPUESTA_ENTREGADA`, `EJECUTADA`, `RESULTADO_ENVIADO`, `RECONCILIADA`, `EXPIRADA`, `FALLIDA`). Justificación: evitar confusión entre "recibido" y "ejecutado" (E2).
2. **Observabilidad del adapter:** nuevos campos en `snapshot()` (`cola_llena_descartes`, `circuit_breaker_estado`, `ultimo_error_clasificado`). Justificación: detectar contrapresión y estado de comunicación (E1).
3. **Heartbeat pasa de solo detectar a disparar recuperación.** Justificación: hoy no hay recuperación automática tras caída (E1).
4. **Modo degradado explícito.** Justificación: visibilidad del estado de degradación sin pausar el mundo (E3).
5. **Posible nueva tabla `proposiciones_pendientes`.** Justificación: persistencia de estados tras reinicio (E2). Requiere autorización por ser cambio de persistencia.

---

## 7. Pruebas necesarias

Una prueba reproducible por cada escenario F1–F8 de la auditoría, usando `ClienteFalso` (sin red) y, donde aplique, `CcaHttpServer` real:

| Escenario | Prueba | Qué verifica |
|---|---|---|
| F1 | CE no disponible al abrir | `inicializar` devuelve `error`; mundo sigue; heartbeat `sin_comunicacion_exitosa` |
| F2 | CE cae durante simulación | Circuit breaker abre; modo degradado; `decidir` devuelve `esperar`; recupera al volver |
| F3 | CE vuelve tras caída | Reintento de registro; reconstrucción de caché desde `pending_proposals`; no duplicados |
| F4 | Cola llena (256) | Métrica de contrapresión; descarte registrado; tick no bloquea |
| F5 | 401/403 | Error permanente, no reintento, log claro con motivo `credenciales_rechazadas` |
| F6 | Red inestable intermitente | Reintentos acotados; tick no cuelga; `client_seq` estable |
| F7 | Reentrega de propuestas | `_ejecutadas` evita doble ejecución; `propuesta_disponible` devuelve None para duplicado |
| F8 | Propuesta obsoleta | `propuesta_fresca` expira rancias; entrega la más nueva |

Pruebas de unidad para:
- Estados de proposición (transiciones válidas).
- Circuit breaker (CERRADO → ABIERTO → MEDIO_ABIERTO → CERRADO).
- Retry policy por clase de error.
- Modo degradado (activación/desactivación por heartbeat).

Pruebas de integración real (se saltean si `cognitive_engine` no instalado):
- Circuito completo: observación → propuesta → ejecución → resultado → ACK contra `CcaHttpServer` real.
- Recuperación tras caída del servidor real.

---

## 8. Orden recomendado de implementación

1. **E1 — Circuit breaker** en `cca_adapter.py` (estados, umbral, ventana, medio abierto).
2. **E1 — Retry policy diferenciada** y 401/403 explícito en `cca_adapter.py`.
3. **E1 — Cola llena con métrica de contrapresión** en `cca_adapter.py`.
4. **E1 — Recuperación automática** disparada por heartbeat en `heartbeat.py` + `cca_adapter.py`.
5. **E2 — Estados de proposición** en `cerebro_cognitivo_remoto.py` / `cca_adapter.py` (documentar y código).
6. **E2 — Prevención de duplicados** (reforzar tests existentes; no nuevo código si el actual ya cubre).
7. **E2 — Persistencia y reconciliación** (nueva tabla solo si se autoriza; lógica en `vivo.py` / `cerebro_cognitivo_remoto.py`).
8. **E3 — Modo degradado explícito** en `vivo.py`, `heartbeat.py`, `cerebro_cognitivo_remoto.py`.
9. **Pruebas** para cada escenario F1–F8, unitarias y de integración.

Orden justificado: E1 sienta la base de comunicación fiable; E2 añade integridad sobre esa base; E3 define el comportamiento del mundo cuando E1/E2 no alcanzan.

---
## 8. Riesgos y decisiones que requieren autorización

| Ítem | Riesgo | Por qué requiere autorización |
|---|---|---|
| Nueva tabla `proposiciones_pendientes` (E2.4) | Cambio de persistencia / migración de DB | Modifica esquema de datos existente; requiere aprobación |
| Modo degradado explícito (E3) | Altera comportamiento visible de habitantes (aunque solo observabilidad) | Cambia contrato de estado del mundo expuesto por API |
| Heartbeat dispara recuperación (E1.5) | El heartbeat pasa de observador puro a actor | Cambio de responsabilidad del componente; puede tener efectos secundarios en red |
| Umbrales de circuit breaker (ventana, errores consecutivos) | Valores por defecto pueden no ajustarse a producción | Decisión operativa que afecta disponibilidad percibida |
| **Desbordamiento de cola de emisión** (riesgo independiente) | Resultados y observaciones descartados cuando la cola está llena; genera anomalías `ejecutada_sin_resultado` no prevenibles por E1/E2 | Cambia política de pérdida de datos en transporte; afecta integridad cognitiva |

**Decisiones abiertas (sin resolver aún):**

- Valor exacto del umbral de circuit breaker (errores consecutivos y ventana de espera).
- Valor exacto del umbral de activación del modo degradado (cuántos ciclos de heartbeat).
- Si se implementa la nueva tabla de persistencia o se deja para una fase posterior.
- Si la reconciliación de `decisiones` consulta a CE o solo registra lo que MV conoce.
- **Política de desbordamiento de cola (Opción A/B/C/D en §4):** ninguna seleccionada; requiere decisión explícita del usuario antes de modificar `_encolar`.

---

## 10. Conclusión del diseño

El plan corrige los riesgos R1–R7 de la auditoría mediante cambios incrementales y compatibles:

- **E1** hace la comunicación fiable (circuit breaker, reintentos diferenciados, colas llenas visibles, recuperación automática, 401/403 claros).
- **E2** da integridad a la información cognitiva (estados explícitos, no confundir recibido con ejecutado, prevención de duplicados, persistencia opcional, reconciliación).
- **E3** mantiene la simulación viva bajo modo degradado explícito, sin pausar ni inventar cognición.

Ningún cambio altera la separación de responsabilidades ni los contratos existentes sin justificación. Todo cambio de persistencia o comportamiento arquitectónico queda pendiente de autorización explícita.

*Este documento es solo diseño. No se ha modificado código, base de datos, servicio ni configuración.*
