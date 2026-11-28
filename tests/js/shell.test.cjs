// Caparazón inmersivo (Etapa 3 del rediseño de interfaz).
//
// Dos cosas se prueban acá:
//   1. Los resúmenes del ecosistema y los motivos de "dato ausente": un panel
//      nunca debe mostrar un número que el servidor no mandó.
//   2. Que el rediseño no se haya comido ningún control. El HTML nuevo tiene que
//      seguir conteniendo TODOS los ids que los scripts de la UI buscan; si falta
//      uno, se perdió una funcionalidad y esta prueba lo dice con nombre propio.
//
// node --test tests/js/shell.test.cjs
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");

const UI = path.join(__dirname, "..", "..", "ui");
const Util = require(path.join(UI, "shell.js"));

// ------------------------------------------------------------ clima y población
test("el clima sale del estado y marca ausente lo que el servidor no manda", () => {
  const lleno = Util.resumenClima({
    fecha: { estacion: "verano", anio: 3, dia_del_anio: 44 },
    temp_media: 21.4, luz: 0.9, tormentas: [], viento: [3, 4],
  });
  const por = {};
  for (const d of lleno) por[d.k] = d;
  assert.equal(por["Año"].v, "3");
  assert.equal(por["Temperatura"].v, "21°");
  assert.equal(por["Luz"].v, "90%");
  assert.equal(por["Luz"].u, "día");
  assert.equal(por["Viento"].v, "5.0");          // hipotenusa de (3,4)
  assert.equal(por["Tormentas"].u, "cielo limpio");
  assert.ok(lleno.every((d) => !d.ausente));

  const vacio = Util.resumenClima({});
  assert.ok(vacio.every((d) => d.ausente), "sin estado todo tiene que marcarse ausente");
  assert.ok(vacio.every((d) => d.v === "sin dato"), "no se inventa un cero");
});

test("luz baja se nombra noche y no se confunde con falta de dato", () => {
  const por = {};
  for (const d of Util.resumenClima({ luz: 0 })) por[d.k] = d;
  assert.equal(por["Luz"].v, "0%");
  assert.equal(por["Luz"].u, "noche");
  assert.equal(por["Luz"].ausente, false, "luz 0 es un dato real, no un faltante");
});

test("la población cuenta vivos y muertos de lo que vino, y declara el resto ausente", () => {
  const datos = Util.resumenPoblacion({
    habitantes: [{ vivo: true }, { vivo: true }, { vivo: false }],
    aldeas: [{}], fogatas: [],
  });
  const por = {};
  for (const d of datos) por[d.k] = d;
  assert.equal(por["Vivos"].v, "2");
  assert.equal(por["Vivos"].u, "de 3 nacidos");
  assert.equal(por["Muertos"].v, "1");
  assert.equal(por["Aldeas"].v, "1");
  assert.equal(por["Fogatas"].v, "0");
  assert.equal(por["Fogatas"].ausente, false, "una lista vacía es cero real");
  assert.equal(por["Construcciones"].ausente, true, "refugios no vino: ausente");
  assert.equal(por["Animales"].ausente, true);
});

// ------------------------------------------------------------ actividad
test("la actividad agrega las acciones de los vivos, ordenada y normalizada", () => {
  const filas = Util.actividad([
    { vivo: true, accion: "caminando" },
    { vivo: true, accion: "caminando" },
    { vivo: true, accion: "durmiendo" },
    { vivo: false, accion: "muerto" },
  ]);
  assert.equal(filas.length, 2, "los muertos no cuentan como actividad");
  assert.equal(filas[0].accion, "caminando");
  assert.equal(filas[0].n, 2);
  assert.ok(Math.abs(filas[0].parte - 2 / 3) < 1e-9);
  assert.equal(filas[1].accion, "durmiendo");
  assert.equal(filas[0].etiqueta, "caminando");
});

test("sin habitantes la actividad es vacía, no una fila falsa", () => {
  assert.deepEqual(Util.actividad(undefined), []);
  assert.deepEqual(Util.actividad([]), []);
  assert.deepEqual(Util.actividad([{ vivo: false, accion: "muerto" }]), []);
});

test("una acción que el motor agregue sin traducción se muestra con su id crudo", () => {
  const filas = Util.actividad([{ vivo: true, accion: "atravesando" }]);
  assert.equal(filas[0].etiqueta, "atravesando");
});

// ------------------------------------------------------------ vacíos honestos
test("con pensamientos no se explica nada", () => {
  assert.equal(Util.motivoSinPensamientos({ llm_activo: true }, 3), null);
});

test("el cerebro remoto explica que no registra, no que no piense", () => {
  const m = Util.motivoSinPensamientos({ nombre: "cognitive engine remoto (CCA servicio, sin DB local)" }, 0);
  assert.match(m, /remoto/i);
  assert.match(m, /no queda registrado/i);
  assert.doesNotMatch(m, /modelo apagado/i, "no se le puede echar la culpa al modelo local");
});

test("modelo apagado y modelo caído se distinguen", () => {
  assert.match(Util.motivoSinPensamientos({ llm_activo: false }, 0), /apagado/i);
  const caido = Util.motivoSinPensamientos({ llm_activo: true, llm_disponible: false, ultimo_error: "timed out" }, 0);
  assert.match(caido, /no respondió/i);
  assert.match(caido, /timed out/, "el error real se muestra, no se oculta");
});

test("sin información del cerebro se dice lo único cierto: no hay registro", () => {
  const m = Util.motivoSinPensamientos(null, 0);
  assert.match(m, /no quedó registrada/i);
});

test("los aprendizajes usan la cadencia real de la reflexión (3 días, no 1)", () => {
  const conModelo = { llm_activo: true, nombre: "hibrido" };
  assert.equal(Util.motivoSinAprendizajes(conModelo, 5, 2), null);
  assert.match(Util.motivoSinAprendizajes(conModelo, 1, 0), /cada 3 días/);
  assert.match(Util.motivoSinAprendizajes(conModelo, 1, 0), /muy chico/i);
  assert.match(Util.motivoSinAprendizajes(conModelo, 40, 0), /cada 3 días/);
});

test("sin modelo no se promete una reflexión que nunca va a pasar", () => {
  // `mente.py` es el único que reflexiona, y sólo con modelo de lenguaje. Con el
  // cerebro remoto o el modelo apagado, prometer "ya va a reflexionar" es mentir.
  for (const cerebro of [
    null,
    { llm_activo: false },
    { llm_activo: true, nombre: "cognitive engine remoto (CCA servicio, sin DB local)" },
  ]) {
    const m = Util.motivoSinAprendizajes(cerebro, 40, 0);
    assert.doesNotMatch(m, /cada 3 días/, "no corresponde prometer reflexión: " + m);
    assert.match(m, /lo que el mundo les enseña/i);
  }
});

// ------------------------------------------------------------ nada perdido
const HTML = fs.readFileSync(path.join(UI, "index.html"), "utf8");

/** Ids que un script de la UI busca por getElementById/$ o por selector #id. */
function idsQueBusca(archivo) {
  const src = fs.readFileSync(path.join(UI, archivo), "utf8");
  const ids = new Set();
  const re = /(?:getElementById\(|\$\()\s*"([A-Za-z0-9_-]+)"\s*\)/g;
  let m;
  while ((m = re.exec(src))) ids.add(m[1]);
  const re2 = /querySelector(?:All)?\(\s*"#([A-Za-z0-9_-]+)/g;
  while ((m = re2.exec(src))) ids.add(m[1]);
  return [...ids];
}

/** Ids declarados en el HTML. */
const declarados = new Set();
{
  const re = /\sid="([A-Za-z0-9_-]+)"/g;
  let m;
  while ((m = re.exec(HTML))) declarados.add(m[1]);
}

// Ids que legítimamente NO están en el HTML, con el motivo. Cualquier otro que
// falte es una funcionalidad perdida.
const NO_EN_HTML = {
  "fc-btn-curar": "lo crea la ficha al pintarse (sólo existe si la persona está viva)",
  "fc-btn-romper": "lo crea la ficha al pintarse",
  "btn-fuego": "botón viejo del dock; el acceso vigente es btn-dock-fuego y el código lo busca con guarda",
  "f-cognicion": "contenedor que la ficha crea al pintarse, para la cognición que vive en CE",
};

for (const archivo of ["mapa.js", "vivo.js", "shell.js", "render/escena.js"]) {
  test("el HTML conserva todos los ids que usa " + archivo, () => {
    const faltan = idsQueBusca(archivo).filter((id) => !declarados.has(id) && !NO_EN_HTML[id]);
    assert.deepEqual(faltan, [], "ids perdidos en el rediseño: " + faltan.join(", "));
  });
}

test("los controles de observador y de mundo siguen existiendo", () => {
  // Inventario explícito: si el rediseño saca uno de estos, se perdió una acción
  // que el usuario tenía. No alcanza con que el id exista en algún script.
  const imprescindibles = [
    "sel-mundo", "btn-nuevo", "btn-borrar", "btn-exportar", "sel-dimension",
    "btn-zoom-in", "btn-zoom-out", "velocidades", "chk-seguir",
    "btn-dock-spawn", "btn-dock-fuego", "btn-dock-curar", "btn-dock-infectar",
    "chk-relieve", "chk-rios", "chk-rasgos", "chk-grilla", "chk-fauna", "chk-senderos", "chk-chunks",
    "in-modelo", "in-modelo-emb", "sel-tope", "sel-paralelo", "modulos",
    "habitantes", "ficha", "ficha-cab", "feed", "info", "leyenda", "aldeas", "arbol",
    "recetas", "fauna-lista", "era-nombre", "era-fill", "era-detalle",
    "link-eventos", "carga", "nuevo-panel", "modal-spawn",
  ];
  const faltan = imprescindibles.filter((id) => !declarados.has(id));
  assert.deepEqual(faltan, [], "controles perdidos: " + faltan.join(", "));
});

test("el caparazón declara el riel, el cajón y el overlay de mundos", () => {
  for (const id of ["riel", "cajon", "cajon-tit", "cajon-cerrar", "ov-mundos", "btn-mundos", "escenario"]) {
    assert.ok(declarados.has(id), "falta " + id);
  }
  // Un panel por cada pestaña del riel, si no el cajón abre en blanco.
  const tabs = [...HTML.matchAll(/data-tab="([a-z]+)"/g)].map((m) => m[1]);
  assert.ok(tabs.length >= 8, "se esperaban al menos 8 pestañas, hay " + tabs.length);
  for (const t of tabs) assert.ok(declarados.has("p-" + t), "pestaña " + t + " sin panel p-" + t);
});

test("ya no queda CSS embebido en index.html", () => {
  assert.ok(!/<style[\s>]/.test(HTML), "el <style> embebido tenía que salir a shell.css");
  assert.match(HTML, /href="\/ui\/shell\.css"/);
  assert.match(HTML, /src="\/ui\/shell\.js"/);
});

// --------------------------------------------------------------- entrada y creación
// Defectos reales: el menú de mundos quedaba con botones muertos cuando no había
// ninguno, el modal preguntaba por cosas que el mundo nuevo ya no usa, y la pantalla
// de carga mostraba un porcentaje aunque el servidor no estuviera informando avance.
const MAPA = fs.readFileSync(path.join(UI, "mapa.js"), "utf8");
const VIVO = fs.readFileSync(path.join(UI, "vivo.js"), "utf8");

test("la bienvenida tiene paisaje propio y una salida clara", () => {
  for (const id of ["vacio", "paisaje", "btn-bienvenida-crear", "btn-bienvenida-mundos"]) {
    assert.ok(declarados.has(id), "falta " + id);
  }
  // El paisaje se dibuja acá, sin archivos ni librerías (igual que los sprites).
  assert.match(HTML, /<svg id="paisaje"/);
  assert.ok(!/<img /.test(HTML), "no se agregan imágenes externas");
});

test("el paisaje y la carga respetan prefers-reduced-motion", () => {
  const css = fs.readFileSync(path.join(UI, "shell.css"), "utf8");
  const bloques = css.match(/@media \(prefers-reduced-motion: reduce\)[^}]*\{[^@]*?\}\s*\}/g) || [];
  assert.ok(bloques.length >= 2, "cada escena animada debe poder quedarse quieta");
});

test("el menú de mundos no deja botones muertos con la lista vacía", () => {
  // Sin mundos no hay qué exportar ni qué borrar: se deshabilitan y se avisa.
  assert.match(MAPA, /btn-exportar", "btn-borrar"\]/);
  assert.match(MAPA, /b\.disabled = vacia/);
  assert.match(MAPA, /classList\.toggle\("sin-mundos", vacia\)/);
  assert.match(HTML, /class="ov-vacio"/);
});

test("crear un mundo se puede desde la bienvenida y desde el menú", () => {
  assert.match(MAPA, /\$\("btn-nuevo"\)\.addEventListener\("click", abrirNuevo\)/);
  assert.match(MAPA, /btn-bienvenida-crear/);
});

test("el modal de creación ya no pregunta por Cognitive Engine ni por el modelo", () => {
  for (const id of ["in-conectar-cca", "in-modelo-nuevo", "lista-modelos"]) {
    assert.ok(!declarados.has(id), id + " tenía que salir del modal");
    assert.ok(!MAPA.includes(id), "mapa.js sigue usando " + id);
  }
  // La conexión pasa a ser automática y explícita en el pedido.
  assert.match(MAPA, /conectar_cca: true/);
  // Lo que sí se conserva porque sigue configurando algo real.
  for (const id of ["in-nombre-nuevo", "in-semilla", "in-tam", "in-poblacion"]) {
    assert.ok(declarados.has(id), "se perdió " + id);
  }
  // El campo de modelo sigue en Ajustes: ahí sí lo lee el cerebro híbrido.
  assert.ok(declarados.has("in-modelo"));
});

test("la pantalla de carga muestra fases reales y no inventa porcentajes", () => {
  assert.match(MAPA, /const FASES = \{/);
  for (const fase of ["preparando", "generando", "poblando", "listo", "error"]) {
    assert.ok(MAPA.includes(fase + ":"), "falta la fase " + fase);
  }
  // Sólo se muestra número cuando el generador informa avance de verdad.
  assert.match(MAPA, /t\.fase === "generando" && typeof t\.frac === "number"/);
  assert.match(MAPA, /classList\.toggle\("indeterminada"/);
  // El error no se autocierra: queda el motivo y un botón para volver.
  assert.ok(declarados.has("carga-reintentar"));
  assert.match(MAPA, /classList\.add\("con-error"\)/);
  assert.ok(!/setTimeout\(\(\) => pantallaCarga\(false\), 6000\)/.test(MAPA),
    "el error ya no se cierra solo a los 6 segundos");
});

// --------------------------------------------------------------- ficha
test("las barras de vitales siguen el estado en vivo, no la última consulta", () => {
  assert.match(VIVO, /function pintarVitales\(\)/);
  // Se repintan en cada mensaje de estado del WebSocket.
  assert.match(VIVO, /pintarVitales\(\);\s*\/\//);
});

test("la cognición remota se pide aparte y distingue vacío de incontactable", () => {
  assert.match(VIVO, /habitantes\/" \+ id \+ "\/cognicion"/);
  assert.match(VIVO, /if \(!c\.remoto\)/, "un mundo con cerebro local no muestra esa sección");
  assert.match(VIVO, /if \(!c\.disponible\)/, "no se puede confundir 'no recuerda' con 'no se pudo preguntar'");
});

test("el panel de cerebro informa la conexión real cuando la cognición es remota", () => {
  assert.match(VIVO, /Cognición en Cognitive Engine/);
  assert.ok(!/Modelo de lenguaje apagado[\s\S]{0,80}remot/i.test(VIVO),
    "con cerebro remoto no se le puede echar la culpa a un modelo local");
});
