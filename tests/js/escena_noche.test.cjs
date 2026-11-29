"use strict";
// Escalón 1 / S3: la capa de noche se dimensiona en PÍXELES DE PANTALLA, no en celdas del mundo.
//
// `vis` está acotado al mapa, no al viewport (`ui/mapa.js`), así que dimensionar el canvas de
// noche en celdas visibles lo hacía crecer con el mapa: en un mundo de 3072² a zoom bajo eran
// 9,4 Mpx (37,7 MB) limpiados y rellenados en cada cuadro, para una escena nocturna estática.
// Acotado al viewport, el techo es el tamaño de la pantalla, pase lo que pase con el mapa.
const test = require("node:test");
const assert = require("node:assert");

function ctxFalso() {
  const registro = { drawImage: [], fillRect: [], clearRect: [] };
  const noop = () => {};
  const obj = {
    registro,
    createRadialGradient: () => ({ addColorStop: noop }),
    createLinearGradient: () => ({ addColorStop: noop }),
    drawImage: (...a) => registro.drawImage.push(a),
    fillRect: (...a) => registro.fillRect.push(a),
    clearRect: (...a) => registro.clearRect.push(a),
    measureText: () => ({ width: 1 }),
  };
  return new Proxy(obj, {
    get(t, k) {
      if (k in t) return t[k];
      return typeof k === "string" ? noop : undefined;
    },
    set(t, k, v) { t[k] = v; return true; },
  });
}

function lienzosFalsos() {
  const creados = [];
  globalThis.document = {
    createElement() {
      const c = { width: 0, height: 0, getContext: () => ctxFalso() };
      creados.push(c);
      return c;
    },
  };
  return creados;
}

// Mundo de 3072² a zoom 0,25: `vis` cubre el mapa entero (7680 celdas de viewport > 3072).
function escenaNocturna({ ancho = 3072, alto = 3072, z = 0.25, vp = { w: 1920, h: 1080 } } = {}) {
  lienzosFalsos();
  delete require.cache[require.resolve("../../ui/render/escena.js")];
  require("../../ui/render/escena.js");
  const V = { estado: {}, habs: {}, efectos: [], luz: 0, meta: { ancho, alto, tam_celda_m: 5 } };
  const vis = { x0: 0, y0: 0, x1: Math.min(ancho, Math.ceil(vp.w / z)), y1: Math.min(alto, Math.ceil(vp.h / z)) };
  const base = () => ({ estado: { vista: { x: 0, y: 0, z }, vis, capas: {}, meta: { ancho, alto } } });
  V.estado = { fuego: [], fogatas: [[10, 10, 1]], refugios: [], ruinas: [], senderos: [], aldeas: [], colonias: [] };
  // `$` devuelve un control de verdad: la escena lee `.checked` sin guarda en varias capas.
  const control = () => ({ checked: true, textContent: "", value: "", style: {} });
  globalThis.Escena.instalar(V, base, {}, [], control, { parentElement: {} });
  const ctx = ctxFalso();
  V.sobreMapa(ctx, z, 1);
  return { V, vis, ctx, vp };
}

test("S3: el canvas de noche no supera el viewport en píxeles de dispositivo", () => {
  const { V, vp } = escenaNocturna();
  assert.ok(V.oscuro, "tiene que haber capa de noche con luz 0");
  assert.ok(V.oscuro.width <= vp.w, "ancho " + V.oscuro.width + " supera el viewport " + vp.w);
  assert.ok(V.oscuro.height <= vp.h, "alto " + V.oscuro.height + " supera el viewport " + vp.h);
});

test("S3: el canvas de noche no crece con el tamaño del mapa", () => {
  const chico = escenaNocturna({ ancho: 512, alto: 512 }).V.oscuro;
  const grande = escenaNocturna({ ancho: 3072, alto: 3072 }).V.oscuro;
  // el mapa chico entra entero en el viewport a z=0,25, así que es MÁS chico; lo que no puede
  // pasar es que el grande escale con las celdas del mapa (3072² = 9,4 Mpx).
  assert.ok(grande.width * grande.height <= 1920 * 1080,
            "el mapa grande pide " + grande.width + "×" + grande.height);
  assert.ok(chico.width <= grande.width);
});

test("S3: a zoom alto la capa de noche gana resolución en vez de perderla", () => {
  // Antes: vis = 48 celdas => canvas de 48 px estirado 40×. Ahora: píxeles de pantalla.
  const cerca = escenaNocturna({ z: 40 }).V.oscuro;
  assert.ok(cerca.width > 100, "a z=40 el canvas era de ~48 px de ancho; ahora es " + cerca.width);
  assert.ok(cerca.width <= 1920);
});
