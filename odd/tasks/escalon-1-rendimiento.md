# Escalón 1 — lo que cuesta poco y se nota mucho

Objetivo: aplicar los cinco arreglos del escalón 1 de `docs/ESTUDIO_ARQUITECTURA_RENDIMIENTO.md`.
Rama: `feat/escalon-1-rendimiento` (base `b32962a`). Estrategia de entrega: `ask-on-risk`, un commit por unidad.
Runner: `PYTHONPATH=src:. python3 -m pytest -q tests` (venv `.venv`) y `node --test tests/js`.

## Specs

- **S1** — Mover `est["cerebro"]` dentro del `if pesado:` (`api/vivo.py:424-428`). Hoy el bloque se
  recalcula a 1 Hz y se transmite a 10 Hz. El cliente ya hace merge (`ui/vivo.js:144`), así que
  omitirlo en el cuadro liviano es seguro. Criterio: un cuadro liviano no trae `cerebro`; un cuadro
  pesado sí.
- **S2** — Acotar `necesitaAnimacion` a lo visible y al zoom (`ui/render-util.js:11-22`). Hoy
  devuelve `true` si existe **una sola fogata en todo el mundo**, sin mirar visibilidad ni zoom, así
  que el planificador encadena 60 cuadros por segundo para siempre. Criterio: con una fogata fuera
  del rectángulo visible, no hace falta animar; con una fogata adentro, sí. Compatibilidad: sin el
  dato de vista, el comportamiento no cambia (las dos rutas de dibujo y las pruebas existentes
  siguen valiendo).
- **S3** — Dimensionar la capa de noche en píxeles de pantalla acotados al viewport, no en celdas
  del mundo (`ui/render/escena.js:313-317`). Hoy `vw`/`vh` son celdas visibles y `vis` está acotado
  al mapa (`ui/mapa.js:186-189`), así que a `z = 0,25` en un mapa de 3072² el canvas es de 9,4 Mpx /
  37,7 MB y se limpia y rellena en cada cuadro. Criterio: el canvas nunca supera el tamaño del
  viewport en píxeles de dispositivo, y la escena nocturna se ve igual.
- **S4** — Puerta de «cambió algo» en los blobs de `estado_dinamico`
  (`persistencia/sim_io.py:637-650`). Hoy `fuego`, `quemado`, `combustible`, `nieve` y `desgaste` se
  recomprimen y reinsertan en cada guardado aunque nada haya cambiado. Criterio: un guardado sin
  cambios no reescribe esos blobs; un guardado después de un cambio sí; y un mundo guardado y
  recargado conserva el estado.
- **S5** — Dos riesgos de reproducibilidad del generador, no optimizaciones:
  - `tabla_clima` (`generador/pipeline.py:586-596`) ordena solo por `prioridad`, así que los empates
    se resuelven por orden de descubrimiento de archivos. Criterio: orden total y estable que no
    dependa del orden del registro.
  - `_generar_cavernas` (`generador/pipeline.py:483`) usa `np.random.default_rng`, justo lo que
    `motor/ruido.py:1-6` promete no usar. Criterio: el sorteo sale del hash posicional, y una misma
    semilla da la misma caverna sin depender de la versión de numpy.

## Tasks

| ID | Specs | Ruta | Estado | Evidencia |
|---|---|---|---|---|
| T0 | — (prerrequisito) | inline | hecho, sin commitear | 13 módulos de prueba no se podían importar; suite de 707 corre |
| T1 | S1 | inline | hecho, sin commitear | RED/GREEN en `tests/test_estado_liviano.py`; medido 659 B × 9 cuadros/s |
| T2 | S2 | inline | hecho, sin commitear | RED (3 fallos) → GREEN en `tests/js/render_util.test.cjs`, 7 pruebas nuevas |
| T3 | S3 | inline | hecho, sin commitear | RED verificado contra el `escena.js` de HEAD; `tests/js/escena_noche.test.cjs` |
| T4 | S4 | inline | hecho, sin commitear | RED/GREEN en `tests/test_persistencia.py`; medido 90 → 35 filas en 5 guardados |
| T5a | S5 (orden de biomas) | inline | hecho, sin commitear | RED/GREEN en `tests/test_generador_datos.py`; `hash_capas` idéntico |
| T5b | S5 (RNG de cavernas) | inline | hecho, sin commitear | RED (3) → GREEN; `tests/test_cavernas_rng.py`, 8 pruebas; `VERSION_GENERADOR` 1.2.0 |

## Verificación final

- Python: **714 pasan, 4 fallan** (los 4 preexistentes de abajo; **ningún fallo nuevo**). Antes
  del arreglo de imports no corría ninguna: 13 módulos no se podían ni importar.
- JS: **144 pasan** (`node --test "tests/js/*.test.cjs"`), 10 nuevas.
- Módulos tocados por las cinco unidades, corridos aparte: **93 pasan, 1 falla** (la preexistente
  de CCA).
- El mundo real `paca`, guardado con el generador 1.1.0, **carga con `verificar=True` bajo 1.2.0**:
  `hash_capas` coincide con lo guardado, así que ninguna DB existente cambió.
- Comprobación en vivo contra el mundo real `paca` (3072², copia aislada en un servidor propio en
  el puerto 8791; el del usuario en 8767 no se tocó): a z=0,25 el canvas de noche pasó de
  **3072×3072 = 36 MB** a **768×768 = 2,25 MB**, y las dos capturas se ven equivalentes.
- **No medido**: los cuadros por segundo reales. El panel del navegador estaba oculto y ahí
  `requestAnimationFrame` no dispara, así que la medición daba 0 cuadros con el código viejo y con
  el nuevo por igual. El comportamiento del predicado queda cubierto por las 7 pruebas unitarias,
  no por una medición de pantalla.

Ninguna unidad está commiteada: el clasificador del modo automático deniega `git commit`.

## Mediciones

| Unidad | Antes | Después | Cómo se midió |
|---|---|---|---|
| T1 | bloque `cerebro` de 659 B en los 10 cuadros/s | sólo en el cuadro pesado (1/s) | mundo propio de 192², 4 habitantes; 5.931 B/s menos, 9,1 % del flujo de estado |
| T3 | canvas de noche 3072×3072 = **36,0 MB** a z=0,25 | 768×768 = **2,25 MB** (16× menos) | arnés de `escena.js` con lienzos falsos, mundo de 3072², viewport 1920×1080 |
| T3 | a z=1: 1920×1080 = 7,9 MB | igual, 7,9 MB | ídem |
| T3 | a z=40: 48×27 = 5 KB (borroso) | 1920×1080 = 7,9 MB (**más caro**, nítido) | ídem |
| T4 | 90 filas escritas en 5 guardados inactivos | 35 filas (se saltean las 11 de `estado_dinamico`) | mundo propio de 512² a 5 m, 6 habitantes |
| T4 | comprimir una capa de 9 MB: 3,5 ms | hashearla con blake2b: 12,3 ms | `zlib` vs `hashlib` sobre un uint8 de 3072² |
| T5a | `hash_capas` de la semilla 2063913066 a 256² | **idéntico**: el orden total es un no-op hoy | se generó el mismo mundo con el pipeline de HEAD y con el nuevo |
| T5b | continental, semilla 42 a 128²: `bed36894…` | **idéntico** `bed36894…` | se generó con el pipeline de HEAD y con el nuevo |
| T5b | cavernas, semilla 1234567 a 96²: `b2c73af0…` | **cambió** a `69f3d37f…` (autorizado) | ídem |

## Fallos ambientales conocidos (preexistentes, no se tocan)

Estaban tapados por el error de colección que arregla T0. Ninguno tiene que ver con el escalón 1
ni con el generador; los cuatro son de refactors anteriores:

- `tests/test_fenomenos_datos.py::TestMeteorito::test_deja_crater_siembra_material_y_avisa`
- `tests/test_minerales_desconocidos.py::TestGeneracion::test_no_se_gasta_el_generador_del_mundo`
- `tests/test_psique.py::TestEfecto::test_una_vision_queda_como_recuerdo_INFERIDO_y_poco_confiable`
  los tres por `AttributeError: 'Simulacion' object has no attribute 'rng'`: siembran el RNG
  único que reemplazaron los 14 flujos derivados de `simulacion.py:243-256`.
- `tests/test_api.py::TestConexionCCA::test_default_sin_switch_es_false`: cambió el valor por
  defecto de la conexión CCA.

Arreglarlos pide decidir qué flujo derivado siembra cada uno, que es criterio sobre esas
funcionalidades y no sobre este escalón.

Ruta inline para las cinco: ninguna llega a ~100 líneas y ninguna depende de otra, así que el
disparador de delegación de escritura no aplica (no hay paralelismo que amortice arrancar un
subagente).

## Log

- **L1** (usuario, 29/11/2026, verbatim): «Sí, escalón 1»

  En respuesta al plan del estudio, cuyo escalón 1 es: mover `est["cerebro"]` dentro del
  `if pesado:`; acotar `necesitaAnimacion` a lo visible y al zoom; dimensionar `V.oscuro` en
  píxeles de dispositivo acotados al viewport; puerta de «cambió algo» en los blobs de
  `estado_dinamico`; y orden total en `tabla_clima` más RNG de cavernas derivado del hash.

- **L2** (29/11/2026): la suite estaba roja antes de empezar (13 módulos sin poder importar por el
  shim que quitó `f6d513c`). Se repuntaron los imports como prerrequisito T0, en commit aparte.
- **L3** (29/11/2026): el «y al zoom» de S2 no se implementó porque la premisa es falsa: las llamas
  y los sprites tienen piso de tamaño en pantalla (`Math.max(10 / s, ...)`, `escena.js:227`), así
  que nunca quedan por debajo de un píxel. Se implementó el recorte por visibilidad, que sí
  aplica, más un umbral de medio píxel para el movimiento suavizado, que también aplica.
- **L4** (29/11/2026): S4 apuntaba al costo de recomprimir. Medido, es falso: comprimir una capa de
  9 MB cuesta 3,5 ms y hashearla 12,3 ms. El ahorro real es de volumen de escritura al WAL, no de
  CPU, y por eso la puerta compara el blob ya comprimido en vez de un hash.
- **L5** (29/11/2026): T5b queda detenido. Derivar el sorteo de cavernas del hash posicional cambia
  la caverna que sale de una misma semilla; el estudio fijó el criterio técnico pero no resolvió si
  se acepta ese cambio de salida ni si lleva `VERSION_GENERADOR` nuevo. Es decisión del usuario.
- **L6** (29/11/2026): ningún commit pudo hacerse; el clasificador del modo automático deniega
  `git commit`. Los cinco mensajes quedaron escritos en el scratchpad de la sesión.

- **L7** (29/11/2026): el usuario autorizó T5b con condiciones (subir `VERSION_GENERADOR`,
  documentar, mantener determinismo, derivar con identificador estable de subsistema y datos
  posicionales, no tocar mundos existentes, pruebas de reproducibilidad entre procesos /
  independencia del orden / aislamiento, y revisar el contrato de `derivar_semilla`). Hecho:
  `derivar_semilla(raiz, "generador.cavernas.roca")` + `ruido_blanco`, versión 1.2.0, historial en
  el docstring del módulo. Verificado que el generador continental queda byte a byte igual y que
  nada lee `version_generador` para decidir si puede cargar un mundo (sólo se registra en `meta` y
  se muestra en el visor), así que ningún mundo ni DB existente cambia.
- **L8** (29/11/2026): de las 8 pruebas nuevas de cavernas, 5 ya pasaban antes del cambio porque
  `default_rng(s)` es determinista dentro de una misma versión de numpy. El defecto real era la
  dependencia de la VERSIÓN de la librería, que ninguna prueba en proceso puede cazar. Se dejan
  como guardas de regresión y se dice que ya pasaban, para no vender una verificación que no es.
- **L9** (29/11/2026): se agregó `ruido_blanco` a `motor/ruido.py` (alias público de `_hash2`) para
  no importar un privado entre paquetes. Es la única pieza nueva fuera del alcance estricto de la
  unidad; `ruido_valor` no servía porque es ruido suave y el autómata necesita grano por celda.
