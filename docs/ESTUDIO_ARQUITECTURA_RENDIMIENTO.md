# Estudio de arquitectura, rendimiento y evolución tecnológica

> Estudio de **solo lectura**. No se modificó código. Cada afirmación se apoya en el archivo y
> la línea que la respalda, o en una medición hecha durante el estudio y marcada como tal.
> Lo que no se midió se declara como no medido.
>
> Fecha: 29/11/2026. Rama inspeccionada: `feat/e2-cola-prioridad-resultados` @ `2da41ff`.

---

## 0. Resumen ejecutivo

La arquitectura está mejor preparada de lo que el enunciado del estudio supone. Hay tres
hallazgos que importan más que todo el resto:

1. **El visor dibuja 60 cuadros por segundo para siempre, aunque nada visible cambie.**
   `necesitaAnimacion` (`ui/render-util.js:11-22`) devuelve `true` si existe **una sola fogata
   en todo el mundo**, sin mirar si está a la vista. Un mundo poblado siempre tiene fogatas, así
   que el planificador bajo demanda encadena cuadros indefinidamente. Esto explica el salto de
   GPU de 50 % a 80–90 %: el costo no es *abrir* la vista, es que la vista no se detiene nunca.
2. **El bloque `cerebro` del estado se recalcula a 1 Hz y se transmite a 10 Hz.**
   `api/vivo.py:428` (`est["cerebro"] = cerebro_estado`) quedó **fuera** del `if pesado:` de
   `api/vivo.py:424`. Es desperdicio puro de serialización y ancho de banda, y el cliente ya hace
   merge en vez de reemplazo (`ui/vivo.js:144`), así que omitirlo es seguro hoy.
3. **Las capas del mapa son inmutables después de la generación.**
   `mundo_io.guardar_capas` corre exactamente dos veces: al crear el mundo
   (`persistencia/mundo_io.py:157`) y al crear una dimensión (`persistencia/mundo_io.py:261`).
   `Terreno.cambiar_bioma` nunca llega al disco ni a la API, y la fase 5 ya pagó ese precio: los
   senderos se reconstruyen al cargar desde `desgaste`, que es lo único que sobrevive
   (`motor/senderos.py:155-170`). Esto es la restricción estructural más importante del proyecto
   para cualquier mundo que cambie de verdad, y para cualquier renderizador futuro que quiera
   terreno vivo.

Sobre el objetivo visual a largo plazo: la separación datos/representación **ya está diseñada y
en parte construida**. `docs/RENDERER_ARCHITECTURE.md` define el contrato `WorldView`, y
`ui/render/` tiene el adaptador, el núcleo del renderizador y ocho capas (E1 a E7 en el historial
de git). Lo que falta no es arquitectura: falta cerrar la migración y corregir el modelo de
empuje del backend, porque hoy el contrato es *provisional* por una razón real: el backend no
publica una revisión global del mundo (`docs/RENDERER_ARCHITECTURE.md:336-338`).

---

## 1. Verificación del contexto técnico declarado

| Dato declarado | Verificado |
|---|---|
| Python 3.14 | Sí: 3.14.6 (`.venv`). `CLAUDE.md` dice 3.13: está desactualizado |
| FastAPI / Starlette / Uvicorn | Sí: 0.165.0 / 1.10.0 / 0.55.0. `requirements.txt:2-3` pide `>=0.110` / `>=0.27` |
| numpy | 2.5.5 (`requirements.txt:1` pide `>=1.24`) |
| Motor modular por mixins | Sí: 14 mixins en `motor/simulacion.py:221` |
| Multidimensional | Sí: una `Simulacion` por dimensión, contenedor en `motor/mundo.py:24` |
| Mundo definido por JSON | Sí: `registro.py`, `condiciones.py`, `datos_base/` |
| Interfaz JS + WebSocket | Sí: JS nativo sin framework ni bundler, Canvas 2D |
| Cognitive Engine como servicio aparte | Sí: puente en `agentes/cerebro_cognitivo.py`, variante remota en `agentes/cerebro_cognitivo_remoto.py` y `agentes/remote/cca_adapter.py` |

Un dato del enunciado que conviene corregir: los mundos reales no son de 2048². El mundo `paca`
en disco es de **3072 × 3072 celdas de 5 m** (medido: `meta` en `datos/mundos/paca.db`), o sea
9.437.184 celdas y 15,4 km de lado. Todas las cuentas de este documento usan esa cifra.

---

## 2. Motor y simulación

### 2.1 Cómo está armado

`Simulacion` se compone de 14 mixins (`motor/simulacion.py:221`), uno por sistema. Las tablas
declarativas se compilan una sola vez en `__init__` (`motor/simulacion.py:280-307`), nunca en el
bucle: la regla de `CLAUDE.md` sobre el evaluador declarativo se respeta, y el perfilado previo
lo confirma (`docs/OPTIMIZACION.md:94-97`).

El ciclo tiene tres niveles:

1. Bucle de reloj real en `api/vivo.py:390-409`, con presupuesto de CPU por vuelta que **recorta**
   tiempo simulado pendiente en vez de acumular atraso (`api/vivo.py:409`).
2. `Mundo.avanzar` (`motor/mundo.py:57-62`), que recorre las dimensiones en orden determinista.
3. `Simulacion.avanzar` (`motor/simulacion.py:640-644`), que parte en subpasos de `PASO_MAX = 1.0`
   minuto simulado y llama a `_paso` (`motor/simulacion.py:688-693`).

`_paso` se divide en física rápida por tick (`_tick_rapido_fisica`, `motor/simulacion.py:646-655`)
y sistemas amortizados (`_tick_amortizado_sistemas`, `motor/simulacion.py:657-686`). Los sistemas
amortizados se autolimitan con acumuladores: fauna cada 5 min con tandas de hasta 30
(`motor/fauna.py:23-24`), atención cada 120 min (`motor/atencion.py:66`), nieve cada 30
(`motor/frio.py:24`), conservación cada 60 (`motor/conservacion.py:12`), tecnología cada 10
(`motor/estructuras.py:279-281`), senderos cada 30 (`motor/senderos.py:34`), colonias y ruinas
una vez por día.

Esto está bien hecho. La parte amortizada es la que el perfilado ya dejó limpia.

### 2.2 Lo que queda caro: dos términos cuadráticos sin índice espacial

El motor tiene índice espacial para fauna (`Fauna._grid`, `motor/fauna.py:27,73,246-258`) y
tres cachés para el A* —rutas, fracasos e incompletos— (`motor/navegacion.py:119-125`). **No
tiene ninguno para habitantes ni para estructuras.** De ahí salen los dos costos que crecen con
el mundo:

- **`percibir` es O(n) y se llama muchas veces por tick.** `motor/vida.py:65-75` recorre
  `self.habitantes.values()` entero. Lo llaman `motor/atencion.py:45` y `:60`,
  `motor/objetivos.py:67`, cuatro sitios de `agentes/mente.py` y
  `agentes/cerebro_cognitivo.py:1246`. `repartir_atencion` lo invoca por cada adulto
  (`motor/atencion.py:69`), así que una sola repartición de atención ya es O(n²), y nada
  memoriza el resultado dentro del mismo `self.t`.
- **El barrido de encuentros de `_vida` es O(n²) cada 5 minutos simulados**
  (`motor/vida.py:115-124`), y calcula `_dist(h, o)` **dos veces por pareja** (`:116` y `:118`)
  para comparar contra dos radios distintos.
- **`refugio_cerca` y `fogata_cerca` son barridos lineales** (`motor/estructuras.py:39-43`,
  `:50-59`) y se alcanzan por tick y por habitante a través de
  `severidad_frio` → `calor_de_estructuras` → `refugio_cerca` (`motor/frio.py:55`,
  `motor/estructuras.py:78`). Peor: `abrigo_efectivo` (`motor/estructuras.py:62-69`) vuelve a
  consultar el calor de la posición del refugio, así que el término real es
  O(habitantes × refugios × fogatas).
  **Matiz honesto:** `severidad_frio` sale temprano con 0 si no hace frío
  (`motor/frio.py:51-52`), así que este costo aparece **en invierno y en clima frío**, no todo el
  año. Y es el único término que empeora a medida que la aldea crece, porque `refugios` y
  `fogatas` solo crecen.

El patrón de solución ya existe en la casa: `Fauna._armar_grid` (`motor/fauna.py:246-250`). Un
índice por zona para habitantes y otro para estructuras, construidos una vez por `_paso`,
convierten los tres puntos en consultas casi constantes. El tamaño de celda del índice de
habitantes debe derivarse de `self.r_vista` (`motor/simulacion.py:361`), no de una constante como
`CELDA_GRID`, porque los radios sociales están en metros.

### 2.3 Dimensiones

Toda dimensión avanza en todos los ticks, sin excepción (`motor/mundo.py:57-62`). No hay puerta
por ocupación. Una caverna vacía paga clima, nieve, fuego, fauna, senderos y colonias sobre sus
propios arrays. La señal para evitarlo ya está calculada en otro lado
(`motor/mundo.py:46`), y `docs/OPTIMIZACION.md:118-121` ya anotó el riesgo. La restricción a
respetar es la del propio docstring de `avanzar`: el reloj tiene que ser idéntico entre
dimensiones, así que la salida es **avanzar por tandas de `dt` más grandes**, no desincronizar.

### 2.4 Paralelización: por qué hoy no, y qué habría que resolver antes

No hay concurrencia en el motor: cero coincidencias de `threading`, `asyncio` o
`multiprocessing` en `motor/`. En `agentes/` solo hay plomería de E/S (`agentes/ollama.py:11,22`,
`agentes/semantica.py:19,66`). El `"paralelo": 1` de `agentes/ajustes.py:43` es concurrencia de
pedidos a Ollama, no del tick.

El bloqueo real no es el GIL, es el **determinismo de los flujos aleatorios**. Hay 14 flujos
derivados de la semilla raíz (`motor/simulacion.py:243-256`), y cada flujo lo consumen todos los
habitantes **en orden de iteración** (`motor/simulacion.py:756`, `motor/vida.py:101`,
`motor/psique.py:99-101`). Paralelizar el bucle de habitantes reordena los sorteos y cambia la
historia del mundo. El proyecto ya trata esto como invariante de corrección, no como detalle de
rendimiento: `motor/atributos.py:96-98` documenta que se quitó un `rng.random()` por tick
precisamente por eso.

Suman además escrituras cruzadas dentro del paso por habitante (`_morir` toca a la pareja y a
los cercanos, `motor/simulacion.py:622-637`; `_vida` escribe `o.visto` de otros,
`motor/vida.py:116-123`) y estado compartido por referencia entre dimensiones
(`compartir_con`, `motor/simulacion.py:337-344`).

**Conclusión:** los puntos de 2.2 son la misma cantidad de trabajo con mejores estructuras de
datos, y no tocan el determinismo. Eso primero. La única costura razonable para asincronía real
es la que ya está construida: `_propuestas_cerebro` (`motor/simulacion.py:326-328`), que permite
decidir afuera sin mover la física.

---

## 3. Generación procedural

### 3.1 Qué hace hoy

`generar_mundo` (`generador/pipeline.py:426`) despacha por algoritmo de dimensión y corre cuatro
etapas en el camino continental:

1. `etapa_relieve` (`:332`): fBm de ruido de valor con *domain warping*, hash por coordenada
   (`motor/ruido.py`), nivel del mar por cuantil (`:335`), volcanes por `argmax` global (`:143`).
2. `etapa_clima` (`:343`): curva de temperatura por latitud, gradiente de −6,5 °C/km, y
   precipitación por un barrido orográfico de viento de una sola dirección (`:181-206`).
3. `etapa_hidrologia_y_erosion` (`:353`): priority-flood estilo Barnes, D8, acumulación de
   caudal, lagos por profundidad de relleno, ríos por cuantil de acumulación, erosión hidráulica
   (3 iteraciones) y térmica (2 iteraciones).
4. `etapa_biomas_y_capas` (`:382`): humedad, distancia al agua, y clasificación **por datos**
   (`tabla_clima`, `:576`; `_mascara`, `:605`) con máscaras numpy por prioridad.

No hay etapa de vegetación en el generador: la vegetación se deriva del bioma, en el motor y en
el visor.

La reproducibilidad está bien pensada: el ruido es posicional y no usa el generador aleatorio de
numpy a propósito (`motor/ruido.py:1-6`), los desempates son explícitos y estables (`:257`,
`:107`), y el mundo guarda **el resultado, no la receta** (`generador/pipeline.py:4-6`), con
`hash_capas` verificable (`persistencia/mundo_io.py:39`).

### 3.2 Dos riesgos de reproducibilidad que hoy no están cubiertos

- `tabla_clima` ordena solo por `prioridad` (`generador/pipeline.py:586-596`) y las filas vienen
  de `reg.de_tipo("bioma").items()`. Como el orden de Python es estable, **los empates de
  prioridad se resuelven por orden de descubrimiento de archivos**. Agregar o renombrar un JSON
  de bioma puede cambiar la clasificación en silencio, sin que `VERSION_GENERADOR` se mueva.
  Arreglo: hacer el orden total con `key=(prioridad, id)`.
- `_generar_cavernas` usa `np.random.default_rng(s)` (`generador/pipeline.py:483`), que es
  exactamente lo que `motor/ruido.py:1-6` promete no usar. Una dimensión de caverna depende hoy
  del generador de bits de numpy.

### 3.3 Dónde se va el tiempo

Vectorizado en numpy: relieve, clima, las dos erosiones, distancia al agua, clasificación.
En Python celda por celda: hidrología, selección de lagos, cascadas.

El candidato dominante es `_hidrologia` (`generador/pipeline.py:212-262`): convierte el mapa
entero a listas de Python (`:216-222`), corre un `heapq` sobre cada celda con un bucle de 8
vecinos por celda, y después hace una **segunda** pasada de acumulación celda por celda
(`:258-261`). A 3072² son ~9,4 millones de operaciones de heap más ~75 millones de iteraciones
de vecinos en Python puro. **No lo perfilé**: `docs/OPTIMIZACION.md` no tiene desglose por etapa
de generación —sus mediciones son todas del bucle vivo—, y el número de ~90 s viene de
`CLAUDE.md:38`. Medir por etapa es el primer paso obligado antes de tocar nada acá.

Segundos candidatos: `_seleccionar_lagos` (BFS en Python, `:88-109`) y `_dist_agua` con
`maxd = 60` a 5 m/celda (`:385`), o sea 60 iteraciones de dilatación × 4 desplazamientos de un
booleano de 9,4 M celdas.

### 3.4 Generación por regiones bajo demanda: qué la bloquea

El ruido es direccionable por coordenada y se trocearía sin esfuerzo. Todo lo que viene después
es global:

- **Cuantiles globales**: nivel del mar (`:335`), referencia de precipitación (`:348`), umbral de
  ríos (`:364`), referencia de erosión (`:279`).
- **La hidrología necesita el mapa entero**: siembra desde las celdas vecinas al océano y desde
  el borde (`:224-230`) y llena hacia adentro. El caudal de un río en el borde de un trozo
  depende de toda su cuenca, que puede estar muchos trozos más allá.
- **Volcanes** por `argmax` global con radio de exclusión `w/4` (`:161-166`).
- **Lagos** por componentes conexos completos, con tope atado a `ancho*alto//400` (`:362`).
- `_dist_agua` y `_dilatar` necesitan un halo de ≥60 celdas.

La única forma viable es un esquema de **dos niveles**: una pasada global a resolución reducida
que fije nivel del mar, cuencas, D8, acumulación y umbrales, persistida una vez; y refinamiento
por región bajo demanda del detalle de ruido, humedad, distancia al agua (con halo) y
clasificación de biomas. `generar_mundo` tal como está no tiene costura para eso: todas las
etapas reciben y devuelven arrays completos.

---

## 4. Persistencia y gestión de mundos

### 4.1 Qué hay

Un archivo SQLite por mundo (`datos/mundos/<nombre>.db`), WAL y `synchronous=NORMAL` en un solo
lugar (`persistencia/db.py:66-68`), migraciones versionadas con respaldo previo y rotación de 10
(`persistencia/db.py:80-104`), `integrity_check` y verificación de hash al importar
(`persistencia/mundo_io.py:380-382`), y la regla de no sobrescribir mundos
(`persistencia/mundo_io.py:287-290`). Las capas se guardan en trozos de 64×64 comprimidos con
zlib, con clave primaria `(dimension, capa, cx, cy)` y `WITHOUT ROWID`.

Todo eso está bien. Lo que sigue son las mediciones y los huecos.

### 4.2 Medición del mundo `paca` (29/11/2026)

Mundo de 3072 × 3072 celdas de 5 m. Archivo de 19,4 MB más 5,8 MB de WAL.

| Tabla | Filas | Bytes de contenido |
|---|---|---|
| `capas` | 16.128 | 7.798.049 |
| `entrenamiento_cerebro` | 2.626 | 2.322.199 |
| `estado_dinamico` | 11 | 1.683.361 |
| `decisiones` | 1.704 | 420.654 |
| `eventos` | 649 | 101.798 |
| `memorias` | 463 | 58.754 |
| `dialogos` | 463 | 33.682 |
| `habitantes` | — | 16.820 |

Desglose de `capas` (2.304 trozos por capa, 7 capas):

| Capa | Bytes comprimidos | Proporción |
|---|---|---|
| `elevacion` | 5.896.764 | 76 % |
| `humedad` | 957.676 | 12 % |
| `temperatura` | 253.582 | 3 % |
| `bioma` | 167.294 | 2 % |
| `caudal` | 154.236 | 2 % |
| `agua` | 124.005 | 2 % |
| `rasgos` | 59.980 | 1 % |

Desglose de `estado_dinamico`: `combustible` **1.610.659 bytes**, el 96 % del total; después
`fauna` 29.848, `nieve` 12.764, `quemado` 12.287, `fuego` 9.192, `estructuras` 6.573.

Dos lecturas de esto:

- **La elevación es el 76 % del almacenamiento del mapa.** Es `int16` y comprime solo 3,2×
  (18,9 MB en bruto a 5,9 MB) porque es ruido de alta entropía. Si alguna vez el tamaño del
  mundo molesta, acá está el 76 %, y la vía es la cuantización o un predictor lineal antes de
  zlib, no un compresor distinto.
- **`combustible` es el 96 % del estado dinámico y se reescribe en cada guardado.**

### 4.3 El guardado reescribe estado completo

`guardar_simulacion` (`persistencia/sim_io.py:596`) hace un `UPDATE habitantes` por habitante con
todo el blob JSON de estado (`:601-619`) y después **reescribe todos los blobs de
`estado_dinamico`** (`:637-650`): `fuego`, `quemado`, `combustible`, `nieve`, `desgaste`, cada
uno un uint8 del tamaño del mapa, recomprimido e reinsertado **aunque nada haya cambiado**. A
3072² son 5 arrays de 9,4 MB en bruto cada 10 segundos de reloj real
(`GUARDAR_CADA_S = 10.0`, `api/vivo.py:39`).

El motor ya tiene la señal para evitarlo: `motor/fuego.py:284` rastrea si hubo fuego, y nieve y
desgaste tienen la misma propiedad. Es el arreglo de mejor relación costo/beneficio de toda la
persistencia.

### 4.4 Las capas del mapa son de escritura única

Ya está en el resumen ejecutivo, pero vale repetir el alcance: `guardar_capas` corre solo al
crear el mundo y al crear una dimensión. El mapa, por diseño actual, es un artefacto congelado en
la generación. Las consecuencias:

- `Terreno.cambiar_bioma` no persiste ni se publica. La fase 5 ya pagó: 33 celdas de sendero
  pintadas, 0 después de recargar (`motor/senderos.py:160-166`); la salida fue reconstruir los
  senderos al cargar desde `desgaste`.
- Cualquier sistema futuro que cambie el terreno de verdad —excavar el cráter de la fase E, que
  sigue pendiente; minería; cultivos; un río nuevo— necesita **primero** este seam, o va a
  repetir el mismo bug.
- La clave primaria `(dimension, capa, cx, cy)` ya permite escribir y leer por trozo
  (`migraciones/0009_dimensiones.sql:27`). Falta la función: no hay `guardar_region` ni
  `cargar_region`. `cargar_capas` (`persistencia/mundo_io.py:187-209`) materializa los 7 planos
  completos, y la API lo llama por su cuenta (`api/servidor.py:119`).

Ese par de funciones por región es la pieza que desbloquea tres cosas a la vez: terreno vivo,
mundos más grandes sin tenerlos enteros en memoria, y un renderizador que pida solo lo que mira.

### 4.5 Retención

Existe: poda diaria de eventos de importancia baja (`persistencia/sim_io.py:626-629`), tope por
habitante para `decisiones` (400) y `entrenamiento_cerebro` (2.000) por índice y una vez por día
del mundo (`:60-82`, `:630-636`), olvido de memorias con tope duro de 400
(`persistencia/memoria.py:26,157-170`), rotación de respaldos (`persistencia/db.py:22`).

No existe para: `dialogos` (una fila por cosa dicha, para siempre), `relaciones` (O(n²) en
habitantes), `habitantes`, `conocimientos`, `conoce`, y eventos de importancia ≥ 3. La poda
diaria de `sim_io.py:626-636` es el lugar natural para el tope de `dialogos`.

Nota de esquema: `cerebros_ce` (`persistencia/mundo_io.py:63`) y `entrenamiento_cerebro`
(`agentes/cerebro_cognitivo.py:1558`) se crean con `CREATE TABLE IF NOT EXISTS` en tiempo de
ejecución, fuera de las migraciones. `schema_migraciones` no describe el esquema real, y la poda
tiene que tragarse un `sqlite3.Error` por si la tabla no está (`persistencia/sim_io.py:79-82`).

---

## 5. Comunicación motor → interfaz

### 5.1 Protocolo

Un solo endpoint: `/ws/{nombre}` (`api/servidor.py:329-359`). El servidor empuja, el cliente
nunca sondea por WebSocket; solo manda comandos (`velocidad`, `fuego`, `spawn`, `curar`,
`infectar`, `romper_lazo`, `dimension`, `ajustes`, `api/vivo.py:232-358`). Las fichas y catálogos
van por HTTP.

Frecuencias (`api/vivo.py:36-40`): bucle 20 Hz, estado 10 Hz, un superconjunto «pesado» 1 Hz,
volcado de eventos cada 2 s, guardado cada 10 s. El terreno **no** se reenvía: va una vez por
HTTP, comprimido con zlib y con `Cache-Control: max-age=86400` (`api/servidor.py:311-317`). Eso
está bien resuelto.

La serialización es JSON de texto, y `json.dumps` corre **una vez por difusión**, no por cliente
(`api/vivo.py:221-222`). La contrapresión es cola acotada con descarte del más viejo
(`api/vivo.py:201,223-229`), y la escritura al socket vive en una tarea aparte
(`api/servidor.py:339-341`), así que un cliente lento nunca puede frenar el bucle de simulación.
También bien resuelto.

### 5.2 Lo que se reenvía sin haber cambiado

- **`cerebro`, 10 veces por segundo**, recalculado a 1 Hz (`api/vivo.py:424-428`). Es el único de
  esta lista que califica como error, no como decisión de diseño.
- `nombre`, `color`, `sexo`, `nac` por habitante, 10 veces por segundo
  (`motor/simulacion.py:151-152`): campos estáticos en el cuadro caliente.
- `dimensiones` y `cielo` en cada cuadro (`api/vivo.py:176-178`): pertenecen al `hola`.
- `fauna` completa en cada cuadro: `[[sp_idx, x, y], ...]` para todos los animales
  (`motor/fauna.py:207-209`).
- A 1 Hz y siempre completos, sin diferencia: `fuego` (hasta 8.000 celdas, `motor/fuego.py:78-85`),
  `senderos` (toda celda de sendero abierta, `motor/senderos.py:130-138`), `colonias` (hasta
  `MAX_CELDAS = 4000` celdas **por colonia**, `motor/propagacion.py:27,137-139`), `refugios`,
  `ruinas`, `fogatas`, `aldeas` con su padrón de gente completo
  (`motor/estructuras.py:202-207,320-326`).

Estimación de tamaño para 25 habitantes y 450 animales, hecha desde los campos del código
(**estimación, no medición**): cuadro liviano ≈ 17–20 KB, o sea ~190 KB/s por cliente; cuadro
pesado ≈ 195 KB en calma y ~310 KB con incendio. En régimen, ~390 KB/s por cliente sin comprimir,
con los bloques de 1 Hz dominando a pesar de ser la décima parte de la frecuencia. El navegador
negocia `permessage-deflate` y eso es lo único que hoy salva al protocolo; conviene fijarlo
explícito en `uvicorn.run` (`__main__.py:220`) en vez de dejarlo a la negociación.

### 5.3 Lo que no existe

No hay sincronización incremental para habitantes, fauna, fuego, colonias ni senderos; no hay
números de secuencia; y **el cliente nunca le dice al servidor qué región está mirando** (no hay
tal comando en `api/vivo.py:232-358`). `chunks_activos` es actividad de *simulación*, no de
visibilidad.

Sí existen tres piezas del mecanismo, y eso importa porque significa que el patrón ya está
probado en casa: el delta de vitales con `_vitales_prev` (`api/vivo.py:183-198`), el escalonado
liviano/pesado con merge en el cliente (`ui/vivo.js:142-146`), y los contadores de versión
`nieve_v`/`ceniza_v` (`api/presentador.py:15,17`) que le permiten al cliente no volver a bajar
un raster.

Un riesgo que conviene anotar: descartar el más viejo, combinado con merge en el cliente,
significa que **un cuadro pesado perdido deja fuego, colonias y estructuras viejos en pantalla
sin nada que dispare una resincronización**. Y bajo lentitud sostenida, el cuadro pesado (1 de
cada 10) es el candidato más probable a caer. No hay contador de descartes en ninguna parte
(`api/vivo.py:226-228`).

### 5.4 La revisión global que falta

`docs/RENDERER_ARCHITECTURE.md:319-351` ya identificó esto y lo dejó como requisito pendiente con
el backend: no hay `authoritativeRev` monótona por `(mundo, dimensión)`. `t_min` es monótono pero
puede repetirse o saltar, y `version` es por capa, no global. Sin eso, el adaptador del
renderizador solo puede armar una vista **provisional** y reemplazarla completa, y toda la cola
autoritativa y `applyDelta` quedan deshabilitadas (`ui/render/renderer.js:103-106` lanza a
propósito).

Esto es la pieza que falta para que la comunicación sea incremental de verdad. Y es una decisión
de contrato, no una optimización: hay que aprobarla antes de implementarla.

---

## 6. Renderizado: por qué la GPU pasa de 50 % a 80–90 %

### 6.1 La tecnología real

Canvas 2D, JS nativo, sin framework ni bundler, sin archivos de assets: los sprites se generan en
código y se cachean (`ui/sprites.js`). No hay WebGL, ni Three.js, ni PixiJS, ni tileset.

Hay **dos** rutas de dibujo en el repositorio:

- La vieja y activa: `ui/mapa.js` (bitmap de terreno) + `ui/render/escena.js` (toda la capa
  dinámica), con un único planificador en `ui/vivo.js:755-757`.
- La nueva y opt-in: `ui/render/` con adaptador, núcleo y ocho capas, activada con
  `?renderer=nuevo` (`ui/render/integracion.js:27-32`). Dibuja en **su propio canvas
  superpuesto**, así que con el flag encendido corren **las dos** rutas, cada una con su propio
  `requestAnimationFrame` y su propio dibujo de pantalla completa. Es coexistencia deliberada
  para comparar salida, pero duplica el costo mientras está encendida.

### 6.2 La causa: el bucle no se detiene nunca

El planificador bajo demanda está bien construido (`ui/render-util.js:36-55`): un solo `rAF`,
sin pedidos redundantes, se suspende con la pestaña oculta. El problema está en el predicado que
decide si encadenar otro cuadro:

```js
// ui/render-util.js:11-22
function necesitaAnimacion(estado, habs, efectos, seguirActivo) {
  if (!estado) return false;
  if ((estado.fuego && estado.fuego.length) || (estado.fogatas && estado.fogatas.length)) return true;
  ...
}
```

`estado.fogatas` es la lista de **todas** las fogatas del mundo, sin filtro de visibilidad. Un
mundo con aldea siempre tiene al menos una fogata encendida, así que el predicado devuelve `true`
para siempre y el bucle encadena 60 cuadros por segundo indefinidamente: con la cámara quieta,
de día, mirando una esquina del mapa sin nada vivo a la vista, el visor rerasteriza la escena
completa 60 veces por segundo.

El renderizador nuevo hereda el mismo predicado (`ui/render/renderer.js:53-55`), así que migrar
no arregla esto.

**Arreglo:** el predicado tiene que mirar solo lo que está dentro de `vis`, y además separar
«hay animación» de «hay animación *perceptible al zoom actual*»: una fogata que a `z = 1` ocupa
menos de un píxel no justifica un cuadro. El dato para filtrar ya está ahí: `base().estado.vis`
y `z`.

### 6.3 El amplificador: la capa de noche se dimensiona en celdas del mundo

`ui/render/escena.js:310-370` construye la capa oscura con «agujeros» de luz. El canvas se
dimensiona con `vw`/`vh`, que son **celdas visibles del mundo** (`ui/render/escena.js:93-94`),
no píxeles de pantalla, y `vis` está acotado al mapa, no al viewport
(`ui/mapa.js:186-189`).

Las consecuencias, con `3072²` y el zoom acotado a `[0.25, 260]` (`ui/mapa.js:232`):

| Zoom | `V.oscuro` | Bytes del canvas | Escritura por cuadro | A 60 fps |
|---|---|---|---|---|
| `z = 1`, viewport 1920×1080 | 1920×1080 = 2,1 Mpx | 8,3 MB | 16,6 MB | ~1,0 GB/s |
| `z = 0,25` (mapa entero) | 3072×3072 = 9,4 Mpx | 37,7 MB | 75,5 MB | **~4,5 GB/s** |

Cada cuadro hace `clearRect` + `fillRect` sobre todo ese canvas (`:319-320`), después N
`drawImage` de luz, y al final un `drawImage` con `imageSmoothingEnabled = true` que lo reescala
a pantalla (`:365`), o sea otra lectura de 37,7 MB. Sumado: del orden de **6,8 GB/s de tráfico de
memoria de GPU para una escena nocturna estática**. Eso es el 80–90 %.

Y el costo está **invertido**: es más barato cuando el usuario está cerca y necesita detalle, y
más caro cuando está lejos y la luz apenas se distingue.

Este es el único cálculo cuantitativo de esta sección; es aritmética sobre los tamaños del
código, **no una medición de GPU**. Medirlo es trivial y conviene hacerlo antes de tocar:
registrar `ow`/`oh` y el intervalo entre cuadros en consola durante un minuto de noche.

### 6.4 Costos secundarios, todos por cuadro

- `createRadialGradient` dentro de bucles por entidad, en cada cuadro: una por aldea
  (`ui/render/escena.js:178`), una por antorcha (`:304`), una por tormenta (`:270`), una por brasa
  (`:237`). Son objetos nuevos y configuración de shader en cada cuadro, por entidad.
- El detalle de suelo por celda a `z ≥ 10` (`ui/render/escena.js:111-151`): está acotado por
  `vis` y por `paso`, pero son miles de operaciones de trazado por cuadro, con `beginPath` por
  mata, árbol o piedra.
- `senderos` se dibuja con un `fillRect` de 1×1 **por celda** (`:154-159`).
- El brillo cálido del fuego con `globalCompositeOperation = "lighter"` (`:367-369`), celda por
  celda.

Ninguno de estos justifica tocarse antes de 6.2 y 6.3, porque todos se pagan 60 veces por segundo
por la misma causa raíz.

### 6.5 Lo que ya está bien y no hay que tocar

- El bitmap de terreno se rasteriza **una sola vez** por modo de capa (`prepararImagen`,
  `ui/mapa.js:100-166`, llamado solo en `:91,317,320`) y después se blitea por región visible.
- Miniatura a media resolución para `z < 1` (`ui/mapa.js:192-196`).
- Nieve y ceniza continuas están **fuera** del bucle activo a propósito (`ui/vivo.js:166`).
- Sprites pre-renderizados y cacheados (`ui/sprites.js`), incluidos el sprite de luz y la sombra
  de habitante del `escena.js` (`:322-331`, `:352-360`).
- Culling por `vis` en todas las capas con sprites.
- Suspensión con la pestaña oculta (`ui/vivo.js:759`).
- La capa de luz del renderizador nuevo (`ui/render/capa_luz.js:21-28`) es un solo `fillRect`: no
  arrastra el problema de 6.3. Pero tampoco tiene todavía los agujeros de luz, así que cuando se
  implementen hay que hacerlo con un canvas de **píxeles de dispositivo acotado al viewport**, no
  de celdas del mundo.

### 6.6 Un costo del renderizador nuevo que conviene mirar antes de activarlo

`ui/render/integracion.js:138` ata `alEstado(estado)` a `reconstruir()`, y `reconstruir`
(`:111-131`) rearma la `WorldView` completa y llama `setWorldView` a las ocho capas. Como el
estado llega a 10 Hz, eso son 10 reconstrucciones completas por segundo. El bitmap de terreno
está cacheado por identidad (commit `85c0fd4`), así que lo caro no se repite, pero la
normalización de habitantes, fauna, estructuras y efectos sí. Con el contrato incremental de 5.4
esto se vuelve un `applyDelta`; sin él, conviene al menos no reconstruir las secciones cuya
identidad no cambió.

---

## 7. Independencia tecnológica de la representación visual

### 7.1 Estado real: mejor de lo que el enunciado supone

El contrato ya está diseñado (`docs/RENDERER_ARCHITECTURE.md`, 848 líneas) y en parte construido:

| Pieza | Archivo | Estado |
|---|---|---|
| Modelo/normalización `WorldView` | `ui/render/worldview.js` | hecho (E1) |
| Adaptador con generación de ciclo y descarte de respuestas viejas | `ui/render/adaptador.js` | hecho (E1) |
| Núcleo con la API pública de §6.1 | `ui/render/renderer.js` | hecho (E1) |
| Puente opt-in | `ui/render/integracion.js` | hecho (E1) |
| Capas: terreno, agua, volcanes, caminos, ambiente, entidades, fuego, luz | `ui/render/capa_*.js` | hechas (E2–E7) |
| `applyDelta` + cola autoritativa | — | **bloqueado** por la falta de `authoritativeRev` |
| Retiro de `escena.js` | — | pendiente (E5) |

El contrato cumple lo que el objetivo pide: el renderizador no conoce REST ni WebSocket ni
`presentador.py` (`docs/RENDERER_ARCHITECTURE.md:313-318`), recibe el canvas por parámetro, la
cámara es propiedad de la UI, y la interpolación visual vive del lado del renderizador y nunca
toca la posición lógica (`§4.6`).

Y lo más importante para el objetivo a largo plazo: **la simulación tampoco conoce al visor**. El
acoplamiento está concentrado en un solo archivo, `api/presentador.py`, que es el que traduce
estado de motor a estado publicado. Eso es exactamente la forma correcta.

### 7.2 Lo que falta para que 2D, 3D u otro motor gráfico sean intercambiables

No falta arquitectura. Faltan cuatro cosas concretas:

1. **`authoritativeRev` y garantías de orden y completitud en WebSocket y REST** (§5.4). Sin eso
   el contrato queda provisional por siempre y ningún renderizador —2D o 3D— puede sincronizar
   de forma incremental. Es la decisión que bloquea todo lo demás, y requiere aprobación porque
   es contrato nuevo del backend.
2. **Elevación en el `WorldView`.** Hoy está marcada como opcional y sin confirmar
   (`docs/RENDERER_ARCHITECTURE.md:243`). Un renderizador 3D la necesita de entrada, y además
   necesita normales o pendiente —que el motor ya tiene calculada
   (`motor/navegacion.py:78`)— para no recalcularlas en el cliente. Es el único campo que el
   contrato actual no cubre y que un 3D vuelve obligatorio.
3. **Lectura por región** (§4.4). Un mundo de 3072² no se sirve entero a un renderizador 3D, y
   el almacenamiento por trozos ya lo permite: falta `cargar_region` y un endpoint que lo exponga.
4. **Identidad compuesta en vivo.** Los habitantes se publican solo con `id`
   (`docs/RENDERER_ARCHITECTURE.md:218-222`), sin instancia ni generación, así que el
   renderizador no puede distinguir una recreación con reuso de `id` de la continuidad. Para 2D
   es una limitación documentada; para 3D, donde hay estado visual persistente por entidad
   (esqueletos, animaciones, LOD cargado), se vuelve un problema real.

Lo que **no** hace falta: migrar a WebGL o a Three.js ahora, definir un tileset, ni rehacer la
simulación o la generación procedural. El contrato `WorldView` es agnóstico de técnica gráfica
por diseño, y las cuatro piezas de arriba son aditivas.

---

## 8. Plan propuesto, en orden

El orden importa: cada escalón hace más fácil o más medible al siguiente. Nada de esto está
implementado; es la recomendación del estudio.

### Escalón 1 — Lo que cuesta poco y se nota mucho

1. Mover `est["cerebro"]` dentro del `if pesado:` (`api/vivo.py:424-428`). Una línea.
2. Acotar `necesitaAnimacion` a lo visible y al zoom (`ui/render-util.js:11-22`). Es el arreglo
   de GPU de mayor efecto y toca un archivo sin estado.
3. Dimensionar `V.oscuro` en píxeles de dispositivo acotados al viewport, no en celdas del mundo
   (`ui/render/escena.js:313-317`).
4. Puerta de «cambió algo» en los blobs de `estado_dinamico` (`persistencia/sim_io.py:637-650`),
   usando las señales que ya existen.
5. Orden total en `tabla_clima` (`generador/pipeline.py:586-596`) y derivar el aleatorio de
   cavernas del hash en vez de numpy (`:483`). Son dos riesgos de reproducibilidad, no
   optimizaciones.

### Escalón 2 — Perfilar antes de seguir

6. Perfil por etapa de generación. Hoy no existe: `docs/OPTIMIZACION.md` solo tiene el bucle
   vivo. Sin ese número, atacar `_hidrologia` es una apuesta.
7. Medir el canvas de la capa de noche (`ow`, `oh`, intervalo entre cuadros) para confirmar o
   refutar la aritmética de §6.3 con datos.
8. Medir el término de frío con una aldea madura en invierno, que es el único costo del motor que
   empeora con el tiempo (§2.2).

### Escalón 3 — Estructuras de datos del motor

9. Índice espacial por zona para habitantes, usado por `percibir` y por el barrido de encuentros
   (§2.2), con tamaño de celda derivado de `r_vista`.
10. Índice espacial para `refugios` y `fogatas`.
11. Puerta de ocupación o tandas de `dt` más grandes para dimensiones sin nadie vivo (§2.3).

### Escalón 4 — Decisiones de contrato, con aprobación

12. **Decidir `authoritativeRev`.** Bloquea la sincronización incremental, el retiro de
    `escena.js` y cualquier renderizador 3D futuro (§5.4, §7.2).
13. `guardar_region` / `cargar_region` sobre la clave primaria que ya existe (§4.4). Desbloquea
    terreno vivo, mundos grandes y renderizado por región, las tres de una.
14. Viewport del cliente al servidor, y recorte de fauna y fuego por región (§5.3). Hay que
    pensarlo junto con 12, porque rompe el atajo de «serializar una vez para todos».

### Escalón 5 — Generación

15. Reescribir `_hidrologia` sin listas de Python ni `heapq` (§3.3), **después** de 6.
16. float32 y coordenadas por difusión en lugar de `meshgrid` en el ruido.
17. Si alguna vez hace falta generación bajo demanda: esquema de dos niveles (§3.4). Es un
    rediseño del pipeline, no un ajuste.

### No recomendado

- **Paralelizar el bucle de habitantes.** El orden de consumo de los flujos aleatorios es un
  invariante de corrección (§2.4), y los escalones 3 son la misma ganancia sin ese riesgo.
- **Migrar a WebGL, Three.js o PixiJS ahora.** El contrato ya permite hacerlo después; el
  problema de GPU de hoy es un bucle que no se detiene, y cambiar de motor gráfico lo arrastraría
  igual.
- **Cachear la temperatura del mapa.** Ya se probó y un test lo cazó
  (`docs/OPTIMIZACION.md:87-91`).
- **Usar la grilla de fauna desde fuera del tick de fauna.** Ya está analizado y descartado por
  ahora, con la razón escrita (`docs/OPTIMIZACION.md:98-103`).

---

## 9. Qué quedó sin verificar

- No se perfiló nada: no se corrió el generador, ni el bucle de simulación, ni se midió la GPU.
  Las cifras de §6.3 son aritmética sobre tamaños del código; las de §5.2 son estimación sobre
  los campos del payload. Las únicas mediciones propias son las del archivo SQLite de §4.2 y las
  versiones de §1.
- No se revisó `agentes/mente.py` ni `agentes/cerebro_cognitivo.py` más allá de los sitios que
  llaman a `percibir`. El costo del cerebro —que `docs/OPTIMIZACION.md:115` deja anotado como
  pendiente de medir con 25 habitantes— queda fuera de este estudio.
- No se revisó la ruta remota de Cognitive Engine (`agentes/remote/`), que tiene cambios sin
  commitear en el árbol de trabajo.
- No se validó visualmente ninguna de las dos rutas de renderizado: eso requiere un operador
  humano, como ya anota `docs/RENDERER_ARCHITECTURE.md:792`.
