"use strict";
// Regresión del renderizado bajo demanda (Etapa 1): criterio de "hace falta animar"
// y el planificador que evita bucles rAF duplicados y suspende cuando no hay cambios.
const test = require("node:test");
const assert = require("node:assert");
const { necesitaAnimacion, crearPlanificador } = require("../../ui/render-util.js");

const quieto = (x, y) => ({ x, y, d: { x, y, vivo: true } });

test("escena inactiva no necesita animación continua", () => {
  assert.strictEqual(necesitaAnimacion({ fuego: [], fogatas: [] }, {}, [], false), false);
});

test("fuego, fogatas, antorchas, efectos y movimiento fuerzan animación", () => {
  assert.strictEqual(necesitaAnimacion({ fuego: [[1, 2, 3]] }, {}, [], false), true);
  assert.strictEqual(necesitaAnimacion({ fogatas: [[1, 2, 1]] }, {}, [], false), true);
  assert.strictEqual(necesitaAnimacion({}, { 1: { x: 0, y: 0, d: { x: 0, y: 0, vivo: true, antorcha: true } } }, [], false), true);
  assert.strictEqual(necesitaAnimacion({}, {}, [{ tipo: "rayo" }], false), true);
  // habitante en movimiento (suavizado sin asentar)
  assert.strictEqual(necesitaAnimacion({}, { 1: quieto(0, 0) , 2: { x: 0, y: 0, d: { x: 3, y: 0, vivo: true } } }, [], false), true);
});

test("seguir activo fuerza animación (cámara en movimiento)", () => {
  assert.strictEqual(necesitaAnimacion({}, {}, [], true), true);
});

test("necesitaAnimacion es conservador ante estado ausente", () => {
  assert.strictEqual(necesitaAnimacion(null, {}, [], false), false);
});

// --- Escalón 1 / S2: el predicado se acota a lo que está a la vista -----------------
// Antes bastaba UNA fogata en cualquier rincón del mundo para encadenar 60 cuadros por
// segundo para siempre, con la cámara quieta y nada vivo en pantalla. El rectángulo visible
// lo manda el llamador ya expandido (conoce `s` y `tam_celda_m`); acá sólo hay geometría.

const VISTA = { x0: 0, y0: 0, x1: 100, y1: 100, s: 1 };

test("S2: fuego y fogatas fuera de la vista no piden animación", () => {
  assert.strictEqual(necesitaAnimacion({ fogatas: [[500, 500, 1]] }, {}, [], false, VISTA), false);
  assert.strictEqual(necesitaAnimacion({ fuego: [[500, 500, 200]] }, {}, [], false, VISTA), false);
});

test("S2: fuego y fogatas dentro de la vista siguen pidiendo animación", () => {
  assert.strictEqual(necesitaAnimacion({ fogatas: [[50, 50, 1]] }, {}, [], false, VISTA), true);
  assert.strictEqual(necesitaAnimacion({ fuego: [[50, 50, 200]] }, {}, [], false, VISTA), true);
});

test("S2: antorchas y efectos también se acotan a la vista", () => {
  const lejos = { 1: { x: 500, y: 500, d: { x: 500, y: 500, vivo: true, antorcha: true } } };
  const cerca = { 1: { x: 50, y: 50, d: { x: 50, y: 50, vivo: true, antorcha: true } } };
  assert.strictEqual(necesitaAnimacion({}, lejos, [], false, VISTA), false);
  assert.strictEqual(necesitaAnimacion({}, cerca, [], false, VISTA), true);
  assert.strictEqual(necesitaAnimacion({}, {}, [{ tipo: "rayo", x: 500, y: 500 }], false, VISTA), false);
  assert.strictEqual(necesitaAnimacion({}, {}, [{ tipo: "rayo", x: 50, y: 50 }], false, VISTA), true);
});

test("S2: un efecto sin posición no se descarta (no se adivina)", () => {
  assert.strictEqual(necesitaAnimacion({}, {}, [{ tipo: "habla" }], false, VISTA), true);
});

test("S2: movimiento por debajo de medio píxel de pantalla no pide cuadro", () => {
  // s = 1 px por celda: 0,2 celdas son 0,2 px, invisibles. 3 celdas sí se ven.
  const microFuera = { 1: { x: 500, y: 500, d: { x: 500.2, y: 500, vivo: true } } };  // fuera de vista
  const real = { 1: { x: 50, y: 50, d: { x: 53, y: 50, vivo: true } } };  // dentro de vista
  assert.strictEqual(necesitaAnimacion({}, microFuera, [], false, VISTA), false);
  assert.strictEqual(necesitaAnimacion({}, real, [], false, VISTA), true);
  // con mucho zoom el mismo movimiento micro SÍ se ve (s = 40 px por celda)
  const cerca = { x0: 0, y0: 0, x1: 100, y1: 100, s: 40 };
  const microDentro = { 1: { x: 50, y: 50, d: { x: 50.2, y: 50, vivo: true } } };
  assert.strictEqual(necesitaAnimacion({}, microDentro, [], false, cerca), true);
});

test("S2: seguir a alguien manda por encima de la vista", () => {
  assert.strictEqual(necesitaAnimacion({ fogatas: [] }, {}, [], true, VISTA), true);
});

test("S2: sin dato de vista el comportamiento no cambia (compatibilidad)", () => {
  assert.strictEqual(necesitaAnimacion({ fogatas: [[500, 500, 1]] }, {}, [], false), true);
  const micro = { 1: { x: 50, y: 50, d: { x: 50.2, y: 50, vivo: true } } };
  assert.strictEqual(necesitaAnimacion({}, micro, [], false), true);
});

test("planificador: no agenda dos frames por pedido (sin bucles duplicados)", () => {
  let raf = 0, pedido = 0;
  const plan = crearPlanificador((cb) => { pedido++; raf = cb; return pedido; }, () => {}, () => false);
  plan.pedir();
  plan.pedir();
  plan.pedir();
  assert.strictEqual(pedido, 1);
});

test("planificador: suspende cuando no hay más animación", () => {
  let pedido = 0;
  const plan = crearPlanificador((cb) => { pedido++; return pedido; }, () => {}, () => false);
  plan.pedir();
  plan._paso(); // ejecuta el frame: draw + decide
  assert.strictEqual(pedido, 1); // no re-agenda
});

test("planificador: continúa mientras haya animación", () => {
  let pedido = 0, animar = true;
  const plan = crearPlanificador((cb) => { pedido++; return pedido; }, () => {}, () => animar);
  plan.pedir();
  plan._paso();
  assert.strictEqual(pedido, 2); // re-agendó
  animar = false;
  plan._paso();
  assert.strictEqual(pedido, 2); // ya no
});

test("planificador: suspende con la pestaña oculta y reactiva al volver", () => {
  let pedido = 0;
  const plan = crearPlanificador((cb) => { pedido++; return pedido; }, () => {}, () => false);
  plan.setVisible(false);
  plan.pedir();
  assert.strictEqual(pedido, 0); // oculto: no agenda
  plan.setVisible(true);
  assert.strictEqual(pedido, 1); // reactiva
});

test("planificador: pending refleja si hay un frame agendado", () => {
  const plan = crearPlanificador((cb) => 1, () => {}, () => false);
  assert.strictEqual(plan.pending, false);
  plan.pedir();
  assert.strictEqual(plan.pending, true);
  plan._paso();
  assert.strictEqual(plan.pending, false);
});
test("planificador: cancelar limpia el frame pendiente y suspende", () => {
  let pedido = 0;
  const plan = crearPlanificador((cb) => { pedido++; return pedido; }, () => {}, () => false);
  plan.pedir();
  assert.strictEqual(plan.pending, true);
  plan.cancelar();
  assert.strictEqual(plan.pending, false);
  plan.pedir();
  assert.strictEqual(pedido, 1); // suspendido: no vuelve a agendar
});
