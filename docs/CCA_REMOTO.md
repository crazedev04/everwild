# Integración remota de Cognitive Engine (CCA)

Primera vía de ejecución **remota** de la cognición. Mundo Vivo sigue siendo dueño
exclusivo del mundo físico (valida y ejecuta acciones); CCA es dueño de la cognición y
su persistencia. El tick de simulación **nunca espera** una respuesta cognitiva.

## Dependencia (instalación reproducible)

Se consume la **distribución** de Cognitive Engine (rama `feat/distribution`), no una
copia local. Instalación editable para desarrollo:

```bash
# desde el repo hermano, en la rama feat/distribution
cd "../Cognitive Engine" && git switch feat/distribution
# desde mundo-vivo, en su venv:
.venv/bin/pip install -e "../Cognitive Engine"
```

No hay paquete publicado en PyPI; no se declara una versión inexistente. La cognición
vive del otro lado del servicio: **no** se copian `CcaClient`, Runtime ni módulos
internos de CCA dentro de Mundo Vivo.

## Configuración

```bash
export MUNDO_VIVO_CEREBRO=remoto         # override global (sólo para mundos viejos sin la clave)
export CCA_URL=http://127.0.0.1:8000     # servicio CCA
export CCA_TOKEN=...                     # token restringido (ciclo por cerebro)
export CCA_TOKEN_ADMIN=...               # token admin `*` (crear/autorizar cerebros)
```

`MUNDO_VIVO_CEREBRO=cognitivo` (por defecto) sigue usando el modo embebido; `remoto`
usa el servicio. El modo remoto **no** abre ni escribe la base cognitiva local.

> **Arranque rápido (desarrollo local).** El servicio CE arrancado sin `--token` ni
> `CCA_TOKEN` expone el token determinista `local-8000` con acceso total. Mundo Vivo
> debe apuntar a él y presentar ese token, o CE rechazará el alta de cerebros con
> **HTTP 401** (antes silencioso; hoy queda registrado con la causa raíz en el log):
>
> ```bash
> CCA_URL=http://127.0.0.1:8000 CCA_TOKEN=local-8000 \
>   .venv/bin/python -m mundo_vivo --datos datos servir --puerto 8767
> ```
>
> Sin `CCA_TOKEN`, el mundo remoto abre pero **no registra cerebros** (401) y la
> simulación sigue sin cognición. Revisá `datos/logs/mundo.log` ante un
> `registro cerebros CE: {..., "errores": N}` con N > 0.

### Modalidad por mundo (switch del modal)

El modal de creación tiene el switch **Conectar con Cognitive Engine**. La preferencia
queda en `meta.cerebro_remoto` del propio mundo y **prevalece sobre el entorno**:

1. `cerebro_remoto = true` → usa CCA (remoto).
2. `cerebro_remoto = false` → usa el sistema de cerebros actual, sin importar
   `MUNDO_VIVO_CEREBRO`.
3. Mundo viejo sin la clave → comportamiento anterior (`MUNDO_VIVO_CEREBRO`).

Así conviven mundos locales y remotos. La conexión (tokens, URL) se toma del entorno;
el frontend no expone credenciales. Si CCA no responde al abrir el mundo, el alta de
cerebros queda `error`/pendiente en `cerebros_ce` y la simulación continúa (no hay
fallback silencioso a cerebros locales: el mundo sigue en modo remoto).

## Arquitectura y flujo

- `MundoVivoRemoteAdapter` (`agentes/remote/cca_adapter.py`): usa sólo la API pública
  `cognitive_engine.api.client.CcaClient`. Inicia un **hilo emisor** (cola acotada) y un
  **hilo consumidor** (`pending_proposals` por cerebro, contrato real de entrega
  retry-until-ACK) con caché por habitante. `client_seq` monótono por cerebro; el reintento
  reutiliza el mismo `client_seq` (mismo `msg_id` ⇒ idempotente). `ack` tras entregar.
- `CerebroCognitivoRemoto` (`agentes/cerebro_cognitivo_remoto.py`): subclase de
  `CerebroCognitivo` que **reutiliza toda la traducción de dominio** (necesidades,
  creencias, catálogo, traductores capacidad→acción) sin instanciar Service/Repository/
  scheduler. `decidir` encola la observación y devuelve la propuesta cacheada o
  `esperar`. Propuesta obsoleta (tick viejo) ⇒ rechazo local + resultado `rejected`.
  `registrar_resultado` correlaciona por `proposal_id` y envía accepted/rejected.
- Ciclo de vida: `crear_cerebro` en `api/vivo.py` añade `remoto`; `Ejecutor.cerrar`
  llama `cerebro.cerrar()` (une hilos y cierra el cliente).

## Adaptación del entorno físico a CE

Mundo Vivo es la **fuente de verdad del estado físico**; CE es dueño de la cognición.
El adaptador remoto traduce ambas direcciones sin duplicar lógica cognitiva:

### Necesidades fisiológicas (MV → CE)

`_observacion_remota` incluye `needs: dict[str, float]` en la observación. CE
(`Observation.needs`, `sync_from_host`) refleja el estado pero **no lo persiste como
autoridad** ni lo decae mientras el host lo reporte. Escala invertida para sed/hambre
(MV 0=ok, 100=muerte → CE 100=ok, 0=crítico); energia/salud ya son 100=ok en MV. Se
mandan `sed`, `hambre`, `energy`, `rest`, `salud`. El nombre canónico del contrato es
`energy` (el de CE): MV conserva `energia` internamente y el adaptador lo traduce al
mandarlo, así no queda una necesidad fantasma en cero del otro lado ni se duplica el
estado. CE crea las que no existan con decaimiento local 0 (host-driven). MV nunca
permite que CE sobrescriba los valores físicos. El armado vive en
`CerebroCognitivoRemoto._necesidades_del_cuerpo`, única fuente del mapeo.

#### `rest`: por qué también se manda

`rest` es una de las necesidades que CE trae de fábrica
(`NeedsSystem.create_humanoid_defaults`: decaimiento 0,5 por tick, umbral crítico 20).
Mientras el host no la informe no queda `host_driven`, CE la baja por su cuenta y
`satisfy_rest` domina la deliberación **con una necesidad que Mundo Vivo no puede
satisfacer nunca**, porque de este lado no existe.

Medido en el mundo `das` (75.277 minutos simulados, 4.937 propuestas de CE): `rest` fue
la acción propuesta 2.611 veces y `satisfy_rest` el objetivo de 2.555, el **52%** de
todas las decisiones. Fausto murió de sed con `sed` en 0 pidiendo `rest` veinte veces
seguidas entre los ticks 5.404 y 5.583.

El cansancio en Mundo Vivo **no es una barra aparte**: es `energia`. Lo único que lo
repone es dormir (`+0,15/min` en `_actualizar`, por el factor de la cama) y `mente.py`
llama literalmente «cansancio» a `100 - energia`. Así que `rest` informa esa misma
medida del cuerpo. Del lado de CE las dos necesidades **siguen separadas**, con sus
propios umbrales (`energy` 35, `rest` 20); lo que cambia es que ninguna de las dos
inventa un valor que este mundo no tiene.

### Percepción de comida (MV → CE)

`_hechos` emite un hecho de comida (`subject="comida"`, `predicate="fuente"`) sólo
cuando hay alimento **real y accesible**: el habitante lo lleva en el inventario
(`en_mano=True`, se come directo) o se junta en el mismo lugar (`en_mano=False`, se
junta y luego se come). El hecho declara `metadata.satisfies=["hambre"]`, la posición
del habitante y `entity_type="food"`, de modo que CE puede seleccionar el objetivo
`eat` sin que MV declare comida inexistente. No altera los hechos de agua, fuego ni
compañía.

### Traducción de acciones abstractas (CE → MV)

CE emite capacidades genéricas (`ActionCatalog.humanoid_defaults`): `explore`,
`move_to`, `gather`, `drink`, `eat`, `rest`, `wait`. `_traducir` del remoto las mapea
a las capacidades físicas reales de MV, preservando parámetros/destinos:

| CE (abstracta) | MV (física) |
|---|---|
| `explore` | `ir` a destino de exploración |
| `move_to` (position) | `ir` al destino; `luego: beber/comer` según `need` |
| `gather` (need=sed) | `beber` / `ir` al agua |
| `gather` (otra) | `comer` / `juntar` |
| `drink` | `beber` / `ir` al agua |
| `eat` | `comer` / `juntar` |
| `rest` | `dormir` |
| `wait`/`esperar` | `esperar` |
| desconocida | `accion_invalida` (error explícito, no espera silenciosa) |

Una acción abstracta que no puede concretarse (sin destino, sin comida) devuelve
`esperar` corto para que CE replanifique; una acción **desconocida** produce
`accion_invalida` (resultado `rejected` a CE), nunca `esperar` silencioso.

### Obsolescencia de propuestas

`propuesta_fresca` entrega la propuesta más **nueva** (LIFO) y marca EXPIRED en CE
las de tick viejo (`expire` del cliente), en vez de rechazar la vieja y dejar la
fresca atascada. Corrige la obsolescencia sistemática sin subir el umbral de 30 min.
La correlación observación→propuesta→resultado se mantiene por `proposal_id` y `client_seq`.

## Pruebas

`tests/test_cerebro_remoto.py`: unitarios del adaptador (no bloqueo, secuencia,
reintento sin duplicar, caché de propuestas, ACK, cierre) e **integración real** contra
`CcaHttpServer` de la distribución (observación → propuesta → resultado correlacionado).
Cubre además: `needs` en la observación (energía viaja como `energy`, sin `energia`
fantasma; `rest` viaja con el cansancio real y CE lo marca `host_driven` y deja de
decaerlo), traducción de abstractas (`drink`/`eat`/`rest`/`explore`/`move_to`/`gather`),
`accion_invalida` para desconocidas, `propuesta_fresca` (expira rancias, entrega fresca),
el hecho de comida (sólo si hay alimento real accesible, sin fantasma), y el circuito de
supervivencia (CE propone drink → MV ejecuta beber → sed baja → resultado accepted a CE;
CE propone eat → MV ejecuta comer → hambre baja → resultado accepted; comer sin comida se
rechaza sin recuperación ficticia) con motor real y con CE real.

## Limitaciones / pendientes

- **Migración de cerebros**: los cerebros actuales viven en la DB cognitiva local del
  modo embebido. En remoto deben existir en el repositorio del servicio CCA. El alta se
  hace por la API pública `POST /brains` (idempotente: 201 crea, 409 si ya existe), que
  el adaptador invoca al abrir el mundo. La migración de identidad/memoria (no sólo el
  alta) sigue **explícitamente pendiente**; no se improvisa conversión. Mundo Vivo y CCA
  no deben escribir la misma persistencia cognitiva a la vez.
- **Imports internos que aún permanecen** (a retirar en una etapa posterior): el modo
  embebido `cerebro_cognitivo.py` sigue importando `cognitive_engine.*` (Service,
  SQLiteBrainRepository, scheduler, componentes). El modo remoto no los usa.
- Para activar el modo remoto de forma segura falta: servicio CCA corriendo con los
  cerebros ya migrados, y `CCA_URL`/`CCA_TOKEN` configurados.
### Lectura de la cognición (CE → MV → visor)

La cognición vive del otro lado y su base es otra: `cognitive_engine.db` no es la base
del mundo. Para que la ficha del habitante pueda mostrar lo que el cerebro recuerda sin
duplicar ese estado, Mundo Vivo expone
`GET /api/mundos/{mundo}/habitantes/{id}/cognicion`, que consulta las rutas de **lectura
que el servicio CE ya publica** y devuelve lo que contestan, tal cual:

| sección | ruta de CE |
|---|---|
| `episodic` | `GET /brains/{bid}/memory/episodic?limit=N` |
| `semantic` | `GET /brains/{bid}/memory/semantic?limit=N` |
| `spatial`  | `GET /brains/{bid}/memory/spatial?limit=N` |
| `skills`   | `GET /brains/{bid}/skills?limit=N` |
| `goal`     | `GET /brains/{bid}/goal` |

No hace falta ningún cambio en CE para esto: las rutas ya existían (lo único que falta
del lado de CE es un método en `CcaClient` que las envuelva; mientras tanto el adaptador
reutiliza el mismo transporte del cliente, con su token y su timeout).

`disponible: false` significa **no se pudo preguntar**, no "no recuerda nada", y la ficha
lo dice con esas palabras. Las secciones que fallan vuelven `null`, nunca `[]`: una lista
vacía diría que el habitante no tiene recuerdos, que es otra cosa.

### Decisiones anotadas en modo remoto

`registrar_resultado` del cerebro remoto llama a `_anotar_decision` igual que el
embebido. Antes no lo hacía y la tabla `decisiones` quedaba vacía: en el mundo `das`
hubo 875 decisiones tomadas y cero filas, que es de donde la ficha saca «lo que pensó».
Se anota la propuesta que CE mandó (acción, objetivo, parámetros y confianza), no una
reconstrucción. `_PropuestaRemota` conserva además `justification`, el razonamiento que
CE adjunta y que hasta ahora se descartaba.

## Catálogo dinámico de capacidades (MV manda, CE propone)

El motor **no** tiene un catálogo de capacidades por defecto que CE asuma: lo publica el
host. Al dar de alta un habitante, `registrar_habitante` autoriza el cerebro y, si quedó
`registrado`/`ya_existia`, llama a `registrar_capacidades` con el catálogo real
(`_catalogo_capacidades`). Ese catálogo declara **sólo** acciones que el motor ejecuta de
verdad; cada una se mapea en `_traducir_abstracta` a una operación física:

| capacidad | efecto en MV | `needs` (cuerpo) |
|---|---|---|
| `drink`   | `beber`            | `sed` |
| `eat`     | `comer` / `juntar` | `hambre` |
| `rest`    | `dormir`           | `rest`, `energy` |
| `warm`    | `calentarse` (esperar al fuego) | `calor` |
| `gather`  | `beber`/`comer`/`juntar` | — |
| `move_to` | `ir`               | — |
| `explore` | `ir` explorando    | — |
| `wait`    | `esperar`          | — |

Las claves de `preconditions`/`effects` son las simbólicas del contrato de CE
(`resource_visible`, `resource_known`, `need_satisfied`, `idle`, `novelty`), **nunca** ids
de ítems de MV. `needs`/`excludes` son las necesidades del cuerpo que MV comunica en la
observación (`sed`, `hambre`, `energy`/`rest`).

Transporte (en `MundoVivoRemoteAdapter`):
- `enviar_capacidades(brain_id, caps)` → `POST /brains/{id}/capabilities` (reemplazo atómico).
- `capabilidades(brain_id)` → `GET /brains/{id}/capabilities` (catálogo vigente).
- `registrar_capacidades(brain_id, caps)` → envía y **verifica por GET**; devuelve
  `registrado` | `ya_estaba` | `error`. Idempotente: no reenvía por tick (set
  `_catalogos_ok`); un adapter nuevo vuelve a registrar en el próximo alta.

**El id del cerebro viaja literal en la ruta** (con sus `:`): el servidor de CE no
decodifica segmentos de ruta, así que codificar los `:` da `404 brain_not_found` contra un
cerebro que existe. Igual que el resto del cliente CCA.

CE sólo **propone**; MV valida y ejecuta. `ACCEPTED` en CE no significa ejecutado: la
fuente de verdad del efecto es el `estado` del habitante en MV.

### Catálogo ampliado: `warm` (calor) y por qué el resto queda incompleto

El catálogo embebido (`CerebroCognitivo._catalogo`) declara ~30 capacidades GOAP. No
todas son ejecutables por la vía remota: CE sólo planifica sobre las claves genéricas del
contrato (`resource_visible`, `resource_known`, `need_satisfied`, `idle`, `novelty`) y sólo
forma un objetivo para una necesidad que el host comunica por debajo de su umbral. Una
capacidad registrada con `resource_visible` genérico pero cuya ejecución necesita un hecho
más específico se volvería un **fantasma** (CE la propone, el motor no puede concretarla y
cae en `esperar`). Por eso no se registra nada que no se ejecute de verdad.

- **`warm` → `calentarse`**: ejecutable. El frío es una necesidad real (`calor = 100 -
  100*frio`, misma fórmula que el embebido) y el hecho `fuego` ya viaja en la observación.
  Con `calor` crítico y fuego a la vista, CE forma `satisfy_calor` y propone `warm`; el
  motor lo ejecuta quedándose quieto en el radio de la fogata.
- **Incompletas (no registradas)**: `cazar`, `cocinar`, `curar_carne`, `encender`,
  `tomar_fuego`, `ir_al_fuego`, `ensenar`, `proponer_hijo`, `ir_hacia_pareja`,
  `buscar_pareja`, `responder_propuesta`, `fabricar`, `juntar_material`,
  `juntar_para_inventar`, `inventar`, `usar`, `montar`, `desmontar`, `atravesar`. Motivos:
  (a) requieren hechos que la observación remota no manda (presa, crudo, receta, material,
  objeto usable, animal, pareja, propuesta pendiente); (b) su necesidad es `NUNCA_CRITICA`
  por diseño (compañía, familia, herramientas, curiosidad), así que nunca es objetivo de
  planificación —la interacción social y la familia se disparan por reflejo, no por urgencia—.
  Registrarlas generaría fantasmas; completarlas exige enriquecer la percepción (más hechos
  y necesidades), que es trabajo aparte.
