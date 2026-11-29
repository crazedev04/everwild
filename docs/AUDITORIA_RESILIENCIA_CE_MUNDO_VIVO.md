# Auditoria de resiliencia: integracion Mundo Vivo <-> Cognitive Engine (CCA)

**Estado:** borrador de auditoria (solo lectura, sin implementacion).
**Alcance:** `src/mundo_vivo/agentes/remote/cca_adapter.py`, `src/mundo_vivo/agentes/remote/heartbeat.py`, `src/mundo_vivo/agentes/cerebro_cognitivo_remoto.py`, `src/mundo_vivo/api/vivo.py` (Executor + crear_cerebro), `src/mundo_vivo/motor/simulacion.py` (_tick_cerebro / _aplicar), `tests/test_cerebro_remoto.py`, `tests/test_heartbeat_remoto.py`.
**Modalidad evaluada:** `cerebro_remoto = true` (Cognitive Engine remoto por HTTP, sin DB cognitiva local).

---

## 1. Arquitectura real (como esta hoy)

Mundo Vivo no ejecuta cognicion local cuando esta en modo remoto. Delegia en un servicio Cognitive Engine (CCA) externo expuesto por HTTP (`CCA_URL`, default `http://127.0.0.1:8000`, token `CCA_TOKEN`). Mundo Vivo solo propone percepciones, recibe propuestas, valida y ejecuta acciones fisicas.

### 1.1 MundoVivoRemoteAdapter (cca_adapter.py)

Transporte de capa de red con dos hilos daemon:

- **Hilo emisor (`_bucle_emisor`)**: drena una cola acotada (`cola_max=256`) de observaciones y resultados. `enviar_observacion` / `enviar_resultado` encolan y retornan inmediatamente (no bloquean el tick). Cada item se envia con el **mismo** `client_seq` (idempotente del lado de CE). Reintenta hasta 3 veces con backoff `0.2 * (intento + 1)` ante `CcaError`; si agota, descarta el item y cuenta el error.
- **Hilo consumidor (`_bucle_consumidor`)**: consulta `pending_proposals(brain_id)` por cada cerebro registrado cada `poll_interval=0.1s`, y cachea las propuestas recibidas por habitante. `propuesta_disponible(brain_id)` saca de la cache sin bloquear.
- **Registro**: `registrar_cerebro` reintenta hasta 3 veces ante fallo de conexion (status 0) o transitorio (409/429/5xx). Status 401/403/404 son errores permanentes (sin reintento). Devuelve `registrado` | `ya_existia` | `error`.
- **Catalogos**: `registrar_capacidades` envia POST `/brains/{id}/capabilities` y verifica por GET. Idempotente por cerebro (`_catalogos_ok`), no reenvia por tick.
- **Cierre**: `cerrar(timeout=2.0)` detiene hilos, drena la cola (mejor esfuerzo: intenta enviar resultados pendientes), cierra clientes HTTP.
- **Observabilidad**: `snapshot()` expone contadores (`obs_enviadas`, `resultados_enviados`, `acks_enviados`, `propuestas_recibidas`, `propuestas_ejecutadas`, `propuestas_pendientes`, `errores_transporte`) y edades de la ultima comunicacion exitosa (`ultimo_envio_ok_age_s`, `ultimo_consume_ok_age_s`).

### 1.2 CerebroCognitivoRemoto (cerebro_cognitivo_remoto.py)

Hereda de `CerebroCognitivo` pero **no llama a `super().__init__()`** (evita abrir la DB cognitiva local / Service / Repository). Toda la persistencia cognitiva vive en CE.

- **`decidir(sim, h)`**: nunca bloquea el tick. Encola la observacion (no bloqueante) y retorna la propuesta cacheada si hay una, o `{"tipo": "esperar", "min": 10, "motivo": "pensando"}`. Excepcion: si hay sed mortal y fuego cerca, delega en `CerebroDemo` (reflejo local de escape al agua, bypass total de CE).
- **`propuesta_fresca(brain_id, tick_minimo=sim.t - 30.0)`**: entrega la propuesta mas NUEVA (LIFO). Las propuestas con `tick < sim.t - 30` se marcan `EXPIRED` en CE y se descartan. Corrige obsolescencia sistematica sin subir el umbral de 30s.
- **`registrar_resultado(sim, h, ok, texto)`**: envia `accepted`/`rejected` + `proposal_id` al adapter (que envia ACK tras confirmar envio del resultado). Anota la decision localmente (`_anotar_decision`). Registra `ultima_charla` para acciones sociales.
- **`registrar_habitante` / `inicializar`**: registra cerebros en CE de forma idempotente al abrir el mundo (y por habitante nuevo). Persiste `estado_cerebro` en la DB de Mundo Vivo (`estado`: `registrado` | `ya_existia` | `pendiente` | `error`). Si CE no responde, queda `error` y la simulacion sigue.
- **No hay persistencia local de cerebros**: `guardar_cerebros()` y `recuperar_cerebros()` son no-ops. `pendientes()` y `estado()` delegan al adapter.
- **Catalogos**: por defecto usa el catalogo abstracto legacy (8 capacidades: drink, eat, rest, warm, gather, move_to, explore, wait). El catalogo local de 30 (`MUNDO_VIVO_CATALOGO_REMOTO=local30`) no se activa automaticamente.

### 1.3 RemoteHeartbeat (heartbeat.py)

Hilo daemon cada `interval_s=15s` (configurable por `MUNDO_VIVO_HEARTBEAT_INTERVAL`). `stale_comm_after_s=60.0`.

- `comm_healthy = False` si nunca hubo comunicacion exitosa (`sin_comunicacion_exitosa`).
- `comm_healthy = False` si la ultima comunicacion exitosa tiene mas de 60s de antigüedad (`comunicacion_obsoleta`).
- `comm_healthy = True` en caso contrario.
- Informa: `minuto_sim`, `velocidad`, `habitantes`, `pensando` (habitantes con propuesta cacheada sin ejecutar y su tick), `comm_healthy`, `comm_reason`, contadores del adapter.
- **Nunca registra tokens ni credenciales.**

### 1.4 Ejecutor (vivo.py) y ciclo principal

- `crear_cerebro(con)`: si `cerebro_remoto=true`, instancia `CerebroCognitivoRemoto(con, base_url=CCA_URL, token=CCA_TOKEN)`. Si no, cerebro embebido o hibrido.
- Al abrir el mundo (`__init__`): llama `inicializar(self.mundo)` para registrar todos los cerebros en CE. Excepciones se capturan; el mundo se abre igual. Loguea el resumen del registro.
- El heartbeat arranca si `self._es_remoto()`.
- Bucle principal: `HZ_BUCLE=20`, `HZ_ESTADO=10`, `GUARDAR_CADA_S=10.0`. Cada paso llama `_tick_cerebro(h)` (propuesta cacheada o `decidir`) y `_applicar(h, propuesta)`, luego `registrar_resultado` si hay texto.
- `cerrar()`: guarda, apaga el cliente del cerebro, detiene el heartbeat, cierra el cerebro (adapter `cerrar()`), cierra DB.

---

## 2. Comportamiento real bajo indisponibilidad de CE

| Momento | Qué pasa en Mundo Vivo | Impacto en habitantes |
|---|---|---|
| **CE caído al abrir el mundo** | `inicializar` falla para cada cerebro (`error`). No hay reintento despues de abrir. Heartbeat: `sin_comunicacion_exitosa`. | Los habitantes siguen vivos: hambre/sed/energia/frío avanzan modulos locales. No reciben propuestas de CE → bucle `esperar` (pensando). |
| **CE muere durante la simulacion** | Emisor reintenta 3x por item, luego descarta. Consumidor recibe errores al consultar `pending_proposals`. Cola puede llenarse (256) → descarta la observacion mas vieja. Heartbeat: `comunicacion_obsoleta` tras 60s sin exito. | `decidir` devuelve `esperar` continuamente. Las necesidades del cuerpo siguen decayendo localmente. Solo el reflejo de fuego (sed mortal + fuego cerca) usa `CerebroDemo` sin CE. |
| **CE vuelve despues de caída** | Emisor drena la cola pendiente. Consumidor reanuda polling. Las propuestas que CE haya generado durante la caída se entregan si aun están pendientes en CE. | Las propuestas acumuladas en CE durante la caída pueden llegar con ticks viejos; `propuesta_fresca` expira las rancias (`tick < sim.t - 30`) y solo entrega la mas nueva. |
| **Cola llena (256 items)** | `_encolar` descarta la observacion mas vieja (FIFO dentro de la cola llena) y cuenta error. No bloquea el tick. | CE trabaja con percepciones desactualizadas o incompletas. No hay senal de retroceso a la simulacion. |
| **Fallo de autenticacion (401/403)** | `registrar_cerebro` devuelve `error` sin reintento (no transitorio). Cerebro nunca autorizado en CE. | Los cerebros quedan sin registrar; CE no tiene ni acepta propuestas para ellos. Bucle `esperar` permanente. |
| **Red inestable** | Reintentos acotados (3x, backoff 0.2s, 0.4s, 0.6s). Items eventualmente enviados o descartados. | Retraso acotado por item; sin colgar el tick. |

### 2.2 Continuidad de necesidades y simulacion

El motor de Mundo Vivo avanza con o sin CE:
- Sed, hambre, energia, salud, frío se deciden en los modulos locales (`vida`, `ecologia`, `frio`, `conservacion`, `alimentacion`, `atributos`).
- `_tick_cerebro` consume propuesta cacheada o llama `decidir` (no bloqueante). Si no hay propuesta, `esperar`.
- `_aplicar` ejecuta la acción física (beber, comer, dormir, ir, juntar, etc.). Si falla (p. ej. comer sin comida), `ok=False` y se reporta.
- `registrar_resultado` se llama tras `_aplicar` solo si hay `texto` (no ensucia con `esperar/pensando`).

**Conclusión:** la simulación y las barras de necesidades son **independientes** de CE. CE solo aporta decisiones de orden superior (qué hacer, adónde ir). Sin CE, los habitantes "esperan" y las necesidades siguen cayendo hasta morir si no hay accion local refleja (fuego/sed).

---

## 3. Timeouts, reintentos y backoff

| Punto | Timeout | Reintentos | Backoff | Tratamiento de error permanente |
|---|---|---|---|---|
| `CcaClient` (transport HTTP) | `timeout=5.0` (default, construido en adapter) | — | — | `CcaError` propaga al adapter |
| Emisor (`_emitir`) | heredado del cliente (5s) | 3 por item | `0.2*(n+1)` s | Descarta item, cuenta error, continua |
| `registrar_cerebro` | 5s | 3 (conexión/transitorio) | `0.2*(n+1)` s | 401/403/404 sin reintento → `error` |
| `registrar_capacidades` / `enviar_capacidades` | 5s | 3 (transitorio) | `0.2*(n+1)` s | Permanente → `error` |
| Consumidor (`pending_proposals`) | 5s | ninguno (sigue al siguiente ciclo) | — | Cuenta error, continúa |
| Heartbeat detección de stale | — | — | — | `comm_healthy=False` a los 60s |

**Nota:** el tick de la simulación **nunca espera** a CE. El único bloqueo acotado es interno al hilo emisor (máximo ~1.2s por item si fallan los 3 reintentos).

---

## 4. Propuestas pendientes

- El consumidor consulta `pending_proposals(brain_id)` cada 0.1s por cerebro registrado (`_conocidos`).
- Las propuestas se cachean en `_propuestas: dict[brain_id, list]`, dedup por `proposal_id` (`_vistas`).
- `propuesta_disponible` marca como ejecutada (`_ejecutadas`) al entregar, evitando doble ejecución por reentrega.
- `propuesta_fresca` (LIFO) entrega la mas nueva y expira las rancias (`tick < sim.t - 30`) en CE (`expire`).
- **Todas las propuestas pendientes están solo en memoria.** No hay persistencia. Al reiniciar el adapter (o el mundo), `_propuestas`, `_vistas`, `_ejecutadas` se vacían. Las propuestas que CE tuviera pendientes se re-consultan desde CE en el próximo ciclo del consumidor.

---

## 5. Recuperación y resincronización

| Situación | Recuperación automática | Qué no se recupera automáticamente |
|---|---|---|
| CE caído y vuelve | Emisor drena cola; consumidor reanuda polling; propuestas CE pendientes se re-consultan | Propuestas en memoria perdidas (no había nada que persistir); decisiones anotadas en CE durante la caída no se reconcian con `decisiones` de MV |
| Cerebro ya registrado (409) | Idempotente: `ya_existia`, no se duplica | — |
| Resultado en cola al cerrar | `cerrar()` drena y envía resultados pendientes (mejor esfuerzo) | Si el proceso muere sin `cerrar()`, esos resultados se pierden |
| Registro fallido al abrir | Queda `error`; no se reintenta despues de abrir | Ningún reintento programado; el mundo sigue sin cerebro en CE |

No hay un mecanismo de **circuit breaker** ni de **auto-recuperación del registro** tras una caída prolongada de CE. El heartbeat solo *detecta* (no actúa).

---

## 6. Ocho escenarios de fallo

### F1 — CE no disponible al abrir el mundo
**Qué pasa:** `inicializar` devuelve `error` para cada cerebro. No hay reintento posterior. Heartbeat reporta `sin_comunicacion_exitosa`.
**Consecuencia:** Los habitantes no tienen cerebro en CE. `decidir` devuelve `esperar` siempre. Las necesidades avanzan localmente; sin reflejo local (fuego/sed), mueren de necesidades.
**Detección:** Heartbeat `comm_healthy=false`, `comm_reason=sin_comunicacion_exitosa`, `errores_transporte>0`.

### F2 — CE cae durante la simulación (mundo `kut`, evidencia real)
**Qué pasa:** Evidenciado en el mundo `kut`: a las ~20:03:59 local deja de haber comunicación exitosa con CE; a las 20:05:14 (sim 53941.6) `comm_healthy=false` por `comunicacion_obsoleta` (60s sin exito). De la quiebra en adelante: cero propuestas recibidas, cero decisiones nuevas, contadores congelados en 9427/1378/1378. Gael, Leo y Vera mueren de sed despues de la quiebra.
**Consecuencia:** Bucle `esperar` permanente. Los habitantes no beben ni comen por decisión de CE. Muerte por sed (o hambre) si no hay agua/comida accesible por reflejo local.
**Detección:** Heartbeat `comunicacion_obsoleta`, `propuestas_recibidas` congelado, `pensando_total` estable (sin nuevas propuestas).

### F3 — CE vuelve despues de una caída prolongada
**Qué pasa:** El emisor drena la cola de observaciones/resultados acumulados. El consumidor reanuda `pending_proposals`. Las propuestas que CE generó durante la caída se entregan si aun están en CE.
**Consecuencia:** Posible ráfaga de propuestas con ticks antiguos; `propuesta_fresca` expira las rancias (`tick < sim.t - 30`) y solo ejecuta la mas nueva. Los resultados enviados durante la caída (si llegaron a la cola) se entregan al cerrar/drenar.
**Riesgo:** Desfase entre lo que CE cree que el habitante hizo y lo que MV realmente ejecutó.

### F4 — Cola de emisión saturada (256 items) bajo contrapresión de CE
**Qué pasa:** `_encolar` descarta la observación más vieja (`queue.Full`) y cuenta error. El tick nunca se bloquea.
**Consecuencia:** CE recibe percepciones desactualizadas o incompletas. Puede tomar decisiones con estado del mundo atrasado.
**Detección:** `errores_transporte` incrementa; no hay alerta ni retroceso de velocidad de simulación.

### F5 — Error de autenticación (401/403) en registro
**Qué pasa:** `registrar_cerebro` no reintenta 401/403 (no transitorio). Devuelve `error`. Cerebro nunca autorizado.
**Consecuencia:** Los cerebros existen en CE (create pudo haber funcionado con 201) pero el token restringido no está autorizado para ellos. CE no acepta observaciones ni entrega propuestas. Bucle `esperar` permanente.
**Detección:** `_ultimo_error` con "401"/"403"; `estado_cerebro` devuelve None o sin autorización.

### F6 — Red inestable / pérdidas de paquetes intermitentes
**Qué pasa:** Reintentos acotados (3x, backoff 0.2/0.4/0.6s). Los items eventualmente se envían o se descartan.
**Consecuencia:** Retraso acotado por item (~1.2s máximo). Sin colgar el tick. Posible duplicación lógica manejada por idempotencia de `client_seq` en CE.
**Detección:** `errores_transporte` incrementa de forma intermitente; `ultimo_error` cambia.

### F7 — Reentrega de propuestas (at-least-once de CE)
**Qué pasa:** CE puede reentregar la misma `proposal_id`. `_vistas` / `_ejecutadas` impiden doble ejecución. `propuesta_disponible` saltea las ya ejecutadas.
**Consecuencia:** Sin efectos secundarios duplicados (no se bebe dos veces, no se come dos veces).
**Detección:** `propuestas_ejecutadas` no supera `propuestas_recibidas` en ejecución efectiva.

### F8 — Propuesta obsoleta (tick viejo) entregada por CE
**Qué pasa:** `propuesta_fresca(brain_id, sim.t - 30.0)` expira en CE (`expire`) y descarta las propuestas con `tick < sim.t - 30`. Entrega la mas nueva (LIFO).
**Consecuencia:** El habitante ejecuta la decisión mas reciente, no una acumulada durante un pico de CE.
**Detección:** `rechazos_obsoletos` en `cerebro.estado()`.

---

## 7. Cobertura de pruebas

### 7.1 `tests/test_cerebro_remoto.py`

**Unitarias con cliente fake (sin red):**
- `test_envio_no_bloquea_el_tick`: `enviar_observacion` retorna en <50ms aunque el envío real tarde 0.3s.
- `test_secuencia_monotona_por_cerebro`: `client_seq` monotónico por cerebro.
- `test_reintento_no_duplica_secuencia`: reintento con el mismo `client_seq` (idempotente), un solo envío efectivo.
- `test_consumidor_cachea_propuestas_y_ack`: consumidor cachea propuestas; ACK tras entrega.
- `test_cierre_limpio_hilando`: hilos emisor/consumidor terminan en `cerrar()`.
- `test_resultado_correlacionado_por_proposal_id`: resultado enviado con `proposal_id` correcto.
- `test_ack_solo_tras_enviar_resultado`: ACK solo después de enviar el resultado (no al recibir).
- `test_no_ack_en_recepcion`: recibir/entregar no confirma; ACK solo tras resultado.
- `test_varias_propuestas_sin_sobrescritura`: múltiples propuestas sin sobrescribir.
- `test_recepcion_duplicada_no_duplica_cache`: reentrega misma `proposal_id` no duplica.
- `test_no_doble_ejecucion_por_reentrega`: no se ejecuta dos veces.
- `test_cierre_vacia_resultado_pendiente`: `cerrar()` drena resultados pendientes.
- `test_modo_remoto_no_abre_db_cognitiva_local`: modo remoto no crea DB cognitiva local.
- `test_registrar_cerebro_idempotente`: 409 = `ya_existia`, éxito idempotente.
- `test_registrar_cerebro_autoriza_despues_de_crear`: autorización tras create.
- `test_registrar_cerebro_autoriza_despues_de_verificar_409`: autorización tras 409.
- `test_reapertura_autoriza_idempotente_sin_recrear`: autorización local idempotente.
- `test_fallo_autorizacion_es_error_reintentable`: fallo de autorización = error, retry posterior funciona.
- `test_token_restringido_ausente_da_error_claro_sin_token`: error claro si token no existe en CE.
- `test_registrar_cerebro_reintenta_conexion`: reintento ante conexión fallida (status 0).
- `test_registrar_cerebro_desconectado_no_bloquea`: CE siempre fallando → `error` rápido (<2s), sin colgar.
- `test_listar_y_estado_cerebro`: `listar_cerebros` / `estado_cerebro`.
- `test_propuesta_lee_action_type_del_payload`: `_PropuestaRemota` lee del payload con respaldo.
- `test_inmigrante_usa_mismo_flujo_de_autorizacion`: habitante nuevo usa mismo flujo.
- `test_fallo_autorizacion_habitante_persiste_error`: error persistido en `estados_cerebros_ce`.
- `test_inicializar_registra_todos_los_habitantes`: registro multi-dimension.
- `test_inicializar_con_desconexion_no_reporta_todo_registrado`: no reporta todo registrado si hay fallo.
- `test_observacion_no_bloquea_si_ce_caido`: encolar percepción no espera a CE.
- `test_409_mismo_cerebro_es_exito_idempotente` / `test_409_cerebro_distinto_es_error_no_sobrescribe`: identidad de cerebro.
- `test_cliente_admin_distinto_del_restringido` / `test_sin_token_admin_reutiliza_cliente_restringido`: clientes admin vs restringido.
- `test_crear_cerebro_mundo_remoto_usa_cca` / `local_ignora_entorno_remoto` / `remoto_ignora_entorno_local` / `viejo_respeta_entorno` / `coexistencia_remoto_y_local`: precedencia de modalidad.
- Circuitos de supervivencia: beber, comer, rest (traducción y ejecución real con `Simulacion`).
- Traducción: drink→beber, eat→comer/juntar, rest→dormir, explore→ir, move_to→destino, desconocido→`accion_invalida`.
- `propuesta_fresca`: entrega la mas nueva, expira rancias.
- Necesidades en observación: sed/hambre invertidas, energy/salud directas, rest=cansancio real.

**Integración contra CcaHttpServer real (se saltea si `cognitive_engine` no está instalado):**
- `test_integracion_servicio_cca_real`: observación → propuesta → resultado + ACK contra servicio real.
- `test_integracion_real_ce_abstracta_mv_traduce`: CE real emite acción abstracta, MV la traduce a capacidad física (nunca `accion_invalida`).
- `test_circuito_supervivencia_ce_drink_real_mv_ejecuta_y_recupera_sed`: integración completa: CE propone drink, MV ejecuta beber, sed baja.

### 7.2 `tests/test_heartbeat_remoto.py`

- `test_comunicacion_reciente_es_saludable`: `comm_healthy=true` con comunicación reciente.
- `test_sin_comunicacion_exitosa_no_saludable`: `sin_comunicacion_exitosa`.
- `test_comunicacion_obsoleta_no_saludable`: `comunicacion_obsoleta` a los 60s.
- `test_pensando_informa_habitante_y_tick`: informa habitantes con propuesta pendiente y tick.
- `test_heartbeat_no_registra_secretos`: no filtra tokens/secretos/passwords.
- `test_heartbeat_emite_log_estructurado`: log estructurado.

### 7.3 Huecos de cobertura (no hay pruebas para)

1. **CE caído durante la ejecución** (después de registro exitoso): solo se testa registro con CE caído (`always_fail_create`), no caída en caliente.
2. **Desbordamiento de cola (256 items):** no hay prueba que fuerce `queue.Full`.
3. **Detección de `comunicacion_obsoleta` en integración:** solo unitario con fake brain.
4. **Recuperación/resincronización tras vuelta de CE:** no hay prueba de que las propuestas pendientes en CE se recuperen tras una caída.
5. **Persistencia de propuestas pendientes:** no hay prueba de que sobrevivan un reinicio del adapter (no persisten, es por diseño, pero no está probado/documentado como comportamiento esperado).
6. **Heartbeat desencadenando acción:** el heartbeat solo detecta, no se prueba que ninguna acción de recuperación se dispare.
7. **Comportamiento con `MUNDO_VIVO_CATALOGO_REMOTO=local30` bajo CE caído:** probado solo con fake client.

---

## 8. Problemas y riesgos confirmados

| ID | Problema | Severidad | Evidencia |
|---|---|---|---|
| R1 | Sin circuit breaker ni retroceso de velocidad cuando CE está caído por período prolongado | Medio | Emisor reintenta 3x por item indefinidamente mientras el mundo corre; cola puede llenarse y descartar observaciones. |
| R2 | Las propuestas pendientes viven solo en memoria; se pierden al reiniciar adapter/mundo | Bajo | `_propuestas`, `_vistas`, `_ejecutadas` son estructuras en memoria sin persistencia. |
| R3 | No hay reintento automático de registro de cerebros tras caída de CE | Medio | `inicializar` corre solo al abrir el mundo. Si CE cae y vuelve, los cerebros ya registrados no se vuelven a registrar (no es necesario si ya existen, pero si CE se reinició y perdió cerebros, no se recrean). |
| R4 | Cola llena (256) descarta la observación más vieja sin señal a la simulación | Bajo | `_encolar` hace `get_nowait()` + `put_nowait`, cuenta error, no hay retroceso ni alerta. |
| R5 | Heartbeat solo detecta, no actúa | Bajo | `comm_healthy=false` no dispara ninguna acción de recuperación. |
| R6 | Sin reconciliación de `decisiones` tras caída de CE | Bajo | Las decisiones tomadas por CE durante una caída pueden no reflejarse en la tabla `decisiones` de MV (visto en mundo `das`: 875 decisiones con tabla vacía). |
| R7 | 401/403 de registro deja cerebros sin autorizar sin reintento | Medio | Error permanente; el mundo sigue sin cerebro funcional en CE hasta intervención manual (token/credenciales). |

---

## 9. Propuestas de mejora (ordenadas por prioridad)

1. **Circuit breaker / retroceso de simulación** cuando CE está inaccesible por período prolongado (p. ej. `ultimo_envio_ok_age_s` > umbral): reducir velocidad o marcar mundo en "cognición degradada" para evitar desgaste de reintentos y observaciones descartadas.
2. **Persistencia de propuestas pendientes** (SQLite en la DB de Mundo Vivo) para sobrevivir reinicios del adapter y del mundo.
3. **Reintento programado de registro de cerebros** tras caída de CE (no solo al abrir el mundo), para recrear cerebros si CE los perdió.
4. **Telemetría y alerta de desbordamiento de cola** (256 items) para detectar contrapresión de CE.
5. **Acciones disparadas por heartbeat** (no solo detección): p. ej. reintento automático de registro cuando `comm_healthy` vuelve a `true`.
6. **Reconciliación de `decisiones` tras caída de CE** para evitar huecos en la tabla de decisiones.
7. **Pruebas de integración para escenarios F1, F2, F3, F4, F6, F7, F8** (actualmente sin cobertura real contra servicio).
8. **Prueba de desbordamiento de cola** (`queue.Full` con 256+ observaciones).

---

## 10. Conclusión

La integración Mundo Vivo ↔ Cognitive Engine es **resiliente en el plano del motor de simulación**: la simulación, las necesidades y las acciones físicas avanzan con o sin CE. El tick nunca bloquea. Sin embargo, la **cognición remota es un punto único de fallo para la toma de decisiones**: sin CE, los habitantes entran en bucle `esperar` y solo reflejos locales (fuego con sed mortal) actúan. El heartbeat detecta la pérdida de comunicación a los 60s pero no desencadena recuperación. Las propuestas pendientes son solo en memoria. No hay circuit breaker ni retroceso bajo contrapresión. Estos son los hallazgos de la auditoría; ninguna implementación se ha realizado aún (entregable de solo lectura).

---

*Esta auditoría se basa en lectura de código fuente y pruebas existentes. No se modificó ningún archivo, base de datos ni servicio.*
