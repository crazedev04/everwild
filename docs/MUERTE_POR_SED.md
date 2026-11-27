# Por qué se morían de sed al lado del agua

Hallazgo de campo del 24 de noviembre de 2026, sacado de mirar el mundo real `gaia` (1024×1024,
celdas de 5 m, cerebro cognitivo, 152.000 minutos simulados). No salió de ningún test: los 453 tests
pasaban mientras esto ocurría.

## Lo que se veía

De 27 muertes del mundo, **23 fueron de sed**. El latido del registro nuevo
(`src/mundo_vivo/diagnostico.py`) mostraba la población cayendo de 21 habitantes a 3, a 2 y a 1 en
tres minutos reales, con **0 fogatas** construidas.

## Lo que no era

Antes de acusar al terreno o a la búsqueda de caminos, se midió. Para cada habitante muerto se
reconstruyó su posición al morir y se le volvió a preguntar al motor si podía llegar al agua:

| muertos de sed | situación medida |
|---|---|
| 13 | estaban **pegados al agua**: `agua_adyacente` daba verdadero, cero pasos de distancia |
| 9 | tenían camino de 1 a 38 celdas, encontrado por el A* en menos de 0,1 s |
| 1 | a 140 m del agua, con la BFS `agua_cercana` sin encontrarla (eso sigue abierto, ver abajo) |

O sea: el agua estaba ahí y el motor sabía decirlo. **El problema era la decisión, no el mundo.**

Conviene anotar también un error que se cometió en el camino, porque es una trampa del proyecto: las
columnas `x`, `y` de la tabla `habitantes` guardan **metros**, no celdas (`sim_io` escribe `h.x * tam`
y al cargar divide). Leerlas en crudo daba coordenadas de 2.788 en un mapa de 1024, y por un rato
pareció que la gente se moría fuera del mapa. No era así.

## Lo que era: un bloqueo de precondiciones en el puente

La cadena completa, medida sobre la tabla `entrenamiento_cerebro` (60.989 decisiones):

1. La sed sube y pasa `UMBRAL_SED` (55). `satisfy_sed` entra en crítica.
2. La sed le baja la salud. La salud pasa `UMBRAL_SALUD` (45). `satisfy_salud` **también** entra en
   crítica.
3. El árbitro elige `satisfy_salud`. Medido con sed ≥ 80: eligió `satisfy_salud` el **48%** de las
   veces contra `satisfy_sed` el **41%**.
4. Las únicas dos capacidades que satisfacen la salud son:
   - `dormir`, cuya precondición es `PUEDE_DORMIR`, que el motor define como `h.sed < SED_DESPIERTA`
     (80). Con sed mortal es **falsa a propósito**: existe para que nadie se duerma y se muera de
     sed (ver «Prioridad de necesidades» en `CLAUDE.md`).
   - `usar`, que pide `OBJETO_USABLE`, o sea llevar un remedio encima.
5. Sin ninguna de las dos, el planificador no puede armar plan. Medido: el **73%** de las decisiones
   con sed ≥ 80 salieron con `plan: None`.
6. Cognitive Engine devuelve entonces su propio respaldo, `WAIT_ACTION` (`"wait"`).
7. **`"wait"` no estaba en `_TRADUCTORES`**, así que el puente caía en el camino de «capacidad
   desconocida»: esperar 15 minutos y sumar uno a `_sin_traducir`. En `gaia` pasó **790 veces**, 279
   de ellas con sed por encima de 80. Medido con sed ≥ 80, `wait` fue el **57,6%** de las decisiones.
8. La sed sigue subiendo durante esos 15 minutos. Volver al paso 3. Se muere.

El motor cognitivo hizo lo correcto con lo que le dijimos. Los dos errores son de este lado del
puente (`src/mundo_vivo/agentes/cerebro_cognitivo.py`).

## Lo que se arregló

**1. La salud no se declara crítica cuando no hay nada que hacer con ella.** En `_necesidades`, el
umbral de `SALUD` pasa a `NUNCA_CRITICA` si la sed ya pasó `SED_DESPIERTA` y no hay remedio encima.
No es un parche al árbitro: es que la salud no es una necesidad que se atienda sola, se arregla
arreglando lo que la está bajando. Con un remedio encima sí es crítica, porque ahí sí hay algo que
hacer.

**2. `"wait"` se traduce.** Es lo mismo que `esperar`, pero ahora queda dicho y deja de contarse como
capacidad desconocida. El contador `_sin_traducir` vuelve a significar lo que tiene que significar:
que el motor cognitivo propuso algo que el puente no sabe traducir.

El test `test_con_sed_mortal_la_salud_no_le_gana_la_puja_a_la_sed` falla si vuelve el bloqueo, y
`test_toda_capacidad_declarada_se_puede_traducir` ahora exige que el respaldo propio del motor
cognitivo esté traducido.

Medido después del arreglo, con el mismo mundo `gaia`: de las decisiones con sed ≥ 80, la que
apareció eligió `satisfy_sed` y la acción `beber`. Antes, de 484 decisiones con sed ≥ 80, **ninguna**
había sido `beber`.

## Segunda vuelta: la BFS sí estaba rota, y el agua se volvía invisible

Hallazgo de campo del 27 de noviembre de 2026, mundo `ssa` (1024×1024, celdas de 5 m, cerebro
cognitivo **remoto**, 12.535 minutos simulados). Los cuatro habitantes murieron de sed. Tres de
ellos habían bebido 15 y 20 veces antes, así que el circuito de beber funcionaba: se rompió
después. Esto cierra el punto «la BFS `agua_cercana` falla a 28 celdas» que quedaba abierto abajo.

### Lo que se midió

Cargando el mundo y preguntándole al motor desde la posición exacta de cada muerte:

| | ruta real del A* | `_costo_ruta` decía | tiempo real con tope | sobreestima | el agua desaparecía con sed ≥ |
|---|---|---|---|---|---|
| Elena | 12 celdas (60 m) | 2.531 s | 132 s | 19× | 82,3 |
| Leo | 17 celdas (85 m) | 4.004 s | 175 s | 23× | 77,8 |
| Rafa | 17 celdas (85 m) | 3.766 s | 175 s | 22× | 78,5 |
| Rita | 48 celdas (240 m) | 2.769 s | 543 s | 5× | 81,5 |

Los cuatro murieron entre 60 y 240 metros de agua **con ruta válida**, encontrada por el A* en
milisegundos. Y con `sed = 0` esa misma orilla aparecía en las cuatro posiciones.

### Las dos cuentas que lo causaban

**1. `_costo_ruta` sumaba el costo crudo.** `Terreno.costo` está en segundos por celda, pero sin
tope: la tabla de pendiente puede dar 211 segundos para cruzar 5 metros. El movimiento real nunca
tarda eso, porque `velocidad_en` le aplica un tope de 4× el costo base. Una cuenta estimaba el
viaje en un mundo y la otra lo caminaba en otro.

**2. `_t_marcha_agua` valía 0 con sed crítica.** Medía `(SED_CRITICO - sed) / SED_SUBE_MIN` y nada
más, así que con la sed en 90 o más el presupuesto era exactamente cero. Con presupuesto cero
ninguna orilla pasa el filtro `_costo_ruta(ruta) <= t_marcha` de `agua_cercana`, y la función
devuelve `None` en los dos radios. El único camino que seguía funcionando era el atajo de
`agua_adyacente` al principio: estar ya pegado a la orilla.

Las dos juntas corrían el umbral de 90 a entre **77,8 y 82,3**, o sea por debajo de
`SED_DESPIERTA`. Y es un **estado absorbente**: lo único que baja la sed es beber, así que una vez
cruzado el umbral la muerte está garantizada (~333 minutos). Encima `simulacion.py:756` corta el
camino de exploración en cada tick con sed ≥ 55, así que tampoco podían salir a buscarla. Doble
cerradura.

### Lo que se arregló

- `Terreno.tope_segundos_celda` y `Terreno.segundos_celda`: el tope del movimiento real tiene una
  sola fuente, y `velocidad_en` y `_costo_ruta` leen los mismos segundos por celda.
- `_t_marcha_agua` suma los dos tramos reales de `_actualizar`: tiempo hasta `SED_CRITICO` más
  `salud / SALUD_BAJA_SED`, que es cuando `_morir` de verdad. Con sed crítica y salud entera quedan
  12.000 segundos de presupuesto; con la salud casi agotada quedan 3,6 y el agua lejana se sigue
  descartando, que es lo correcto.
- `SALUD_BAJA_SED` deja de estar inline en `_actualizar` y alimenta las dos cuentas.

`tests/test_agua_sed_critica.py` falla si vuelve cualquiera de las dos.

### Lo que esta vuelta NO tocó (a propósito)

- El puente descarta `parameters.position` en `drink`/`eat` (`cerebro_cognitivo_remoto.py:319`): si
  CE recuerda dónde está el agua y la manda, MV la tira y recalcula.
- `simulacion.py:756` sigue cortando la exploración por sed aunque no se conozca agua.
- `simulacion.py:727-730` borra el camino en cada tick con fuego a 500 m **sin** la excepción por
  sed mortal que sí tiene `:753-755`.
- En modo remoto `registrar_resultado` no llama a `_anotar_decision`: la tabla `decisiones` de
  `ssa` quedó **vacía** con 508 decisiones tomadas. No hay rastro de qué decidió nadie.
- Los diagnósticos `AGUA-CERCANA-NONE` y `SED-SIN-CAMINO` van a stderr sin captura: 0 apariciones
  en `datos/logs/`. Lo que gritaba esto en vivo se tiraba a la nada.

## Lo que queda abierto

- **El test de supervivencia de 20 días falla hoy, por `agotamiento`.**
  `test_nadie_se_muere_de_sed_ni_de_hambre_en_veinte_dias` llega al final sin una sola muerte de sed
  ni de hambre, pero no queda nadie vivo: los cuatro mueren con la energía en el piso y la sed en 30.
  Es el mismo molde de bug que la sed, en otra necesidad, y falla igual antes y después de este
  arreglo.
- **Siguen muriéndose por otras causas.** Quitar el bloqueo de la sed no deja un mundo estable: hay
  que repetir esta misma medición para el hambre, el frío y la salud. La forma del bug —una
  necesidad crítica cuyas capacidades están todas bloqueadas por otra necesidad crítica— puede
  repetirse en cualquier par.
- **Un test de supervivencia largo y en escala real.** El de 20 días corre a 50 m por celda en un
  mapa de 128². Las dos cuentas de esta segunda vuelta se disparaban por la pendiente a 5 m por
  celda, que es la escala de los mundos nuevos y la que ningún test recorre todavía.
