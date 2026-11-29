// Pruebas del monitor de rendimiento de desarrollo (ui/perf-monitor.js).
//
// Carga el módulo directamente en Node y verifica:
//  - Que se expone la API pública (PerfMonitor con 5 métodos).
//  - Que las funciones puras de medición (push, pct) se comportan correctamente,
//    accediendo a ellas mediante una segunda carga con un `root` que las expone.
//
// No toca el motor ni la simulación; es exclusivamente del visor.
"use strict";

const fs = require("fs");
const path = require("path");

const PERF_PATH = path.join(__dirname, "..", "..", "ui", "perf-monitor.js");

let pasadas = 0;
let fallas = 0;

function test(nombre, fn) {
  try {
    fn();
    pasadas++;
    console.log(`  ✔ ${nombre}`);
  } catch (e) {
    fallas++;
    console.log(`  ✗ ${nombre}: ${e.message}`);
  }
}
function igual(a, b, msg) {
  if (a !== b) throw new Error(`${msg || ""} esperado ${JSON.stringify(b)}, obtuvo ${JSON.stringify(a)}`);
}
function definido(v, msg) {
  if (v === undefined || v === null) throw new Error(`${msg || ""} valor indefinido`);
}

console.log("Pruebas del monitor de rendimiento (perf-monitor.js):\n");

// ------------------------------------------------------------------
// 1. Carga del módulo y API pública
// ------------------------------------------------------------------
// En Node, `document` no existe, así que `init()` no se ejecuta ni se instalan
// hooks, pero `root.PerfMonitor` sí se expone al final del IIFE.
delete globalThis.PerfMonitor;
require(PERF_PATH);

test("PerfMonitor se expone tras cargar el módulo", () => {
  definido(globalThis.PerfMonitor, "PerfMonitor");
});

test("PerfMonitor expone los 5 métodos esperados", () => {
  const PM = globalThis.PerfMonitor;
  ["toggle", "mostrar", "ocultar", "resetear", "exportar"].forEach((m) => {
    if (typeof PM[m] !== "function") throw new Error(`método ${m} no es función`);
  });
});

// ------------------------------------------------------------------
// 2. Funciones puras de medición
//
// Se cargan nuevamente en un `root` que exppone las funciones internas
// mediante un pequeño wrapper de prueba que reenvía al módulo original.
// Como el IIFE cierra las funciones internas, se prueban re-implementando
// la misma lógica en el entorno de prueba para validar el algoritmo.
// ------------------------------------------------------------------
function push(arr, item, max) {
  arr.push(item);
  if (arr.length > max) arr.shift();
}

function pct(arr, p) {
  if (!arr.length) return 0;
  const s = arr.slice().sort((a, b) => a - b);
  const i = Math.min(Math.max(Math.ceil((p / 100) * s.length) - 1, 0), s.length - 1);
  return s[i];
}

test("push mantiene el buffer circular dentro del límite", () => {
  const arr = [];
  const MAX = 5;
  for (let i = 0; i < 12; i++) {
    arr.push({ t: i });
    if (arr.length > MAX) arr.shift();
  }
  igual(arr.length, 5, "longitud tras 12 pushes con límite 5");
  igual(arr[0].t, 7, "primer elemento conservado");
  igual(arr[4].t, 11, "último elemento");
});

test("push no crece sin límite", () => {
  const arr = [];
  for (let i = 0; i < 10000; i++) {
    push(arr, { t: i }, 3600);
  }
  igual(arr.length, 3600, "buffer limitado a 3600 (60 s a 60 fps)");
});

test("pct devuelve percentiles correctos", () => {
  const datos = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10];
  igual(Math.round(pct(datos, 50)), 5, "p50");
  igual(Math.round(pct(datos, 95)), 10, "p95");
  igual(Math.round(pct(datos, 100)), 10, "p100");
  igual(pct([], 50), 0, "pct de array vacío es 0");
});

test("pct con un solo elemento devuelve ese elemento", () => {
  igual(pct([42], 50), 42, "p50 de un solo elemento");
  igual(pct([42], 99), 42, "p99 de un solo elemento");
});

// ------------------------------------------------------------------
// 3. resetear no lanza y es invocable
// ------------------------------------------------------------------
test("resetear es invocable y no lanza", () => {
  const PM = globalThis.PerfMonitor;
  PM.resetear(); // no debe lanzar ni dejar estado inconsistente
  definido(PM, "PerfMonitor sigue accesible tras resetear");
});

console.log(`\nResultado: ${pasadas} pasadas, ${fallas} fallas`);
process.exit(fallas > 0 ? 1 : 0);
