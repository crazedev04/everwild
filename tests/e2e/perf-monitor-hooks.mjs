/**
 * Verificación de hooks reales del perf-monitor (Playwright).
 *
 * Cada prueba usa su propia página para evitar corrupción de estado entre
 * los wrappers de base.dibujar / vivo.enviar.
 *
 * Prueba, contra el código de producción real (sin duplicar lógica):
 *   1. Preservación de arguments, this y retorno en base.dibujar
 *   2. Propagación de errores en base.dibujar
 *   3. Preservación de arguments, this y retorno en vivo.enviar
 *   4. WebSocket: reconexión sin wrappers duplicados
 *   5. Recolección continua con overlay oculto
 *   6. WS: recolección de mensajes entrantes con overlay oculto
 *
 * Uso: node verificar-hooks.mjs
 */

import { chromium } from "playwright";

const PUERTO = 8767;
const MUNDO = "kut";
const BASE_URL = `http://localhost:${PUERTO}`;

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

// Abre una página, carga el mundo, espera WS conectado, devuelve la página.
async function nuevaPaginaConMundo(context) {
  const page = await context.newPage();
  await page.goto(`${BASE_URL}/?mundo=${MUNDO}`, { waitUntil: "domcontentloaded" });
  await page.waitForSelector("#lienzo", { timeout: 30000 });
  await page.waitForFunction(
    () => window.App && window.App.parte && window.App.parte("vivo") && window.App.parte("vivo").conectado,
    { timeout: 60000 }
  );
  await page.evaluate(() => new Promise((r) => setTimeout(r, 500)));
  return page;
}

async function run() {
  const browser = await chromium.launch({ headless: true });
  const context = await browser.newContext({ viewport: { width: 1280, height: 720 } });

  // =====================================================================
  // 1. base.dibujar: arguments / this / retorno
  // =====================================================================
  console.log("\n=== 1. base.dibujar: arguments / this / retorno ===");
  {
    const page = await nuevaPaginaConMundo(context);
    const r = await page.evaluate(() => {
      const PM = window.PerfMonitor;
      PM._test._reset();
      const base = window.App.parte("terreno");
      const wrapperActual = base.dibujar;

      const capturas = [];
      const metodoPrueba = function (a, b) {
        capturas.push({ this: this, args: [a, b] });
        return "centinela-dibujar";
      };

      base.dibujar = metodoPrueba;
      PM._test.instalarHooks();

      const ctx = { soy: "contexto-de-prueba" };
      const ret = base.dibujar.call(ctx, 11, 22);

      base.dibujar = wrapperActual;
      return {
        retorno: ret,
        thisIgual: capturas[0] && capturas[0].this === ctx,
        arg0: capturas[0] && capturas[0].args[0],
        arg1: capturas[0] && capturas[0].args[1],
        nCapturas: capturas.length,
      };
    });

    test("base.dibujar preserva el valor de retorno", () => igual(r.retorno, "centinela-dibujar", "retorno"));
    test("base.dibujar preserva this", () => igual(r.thisIgual, true, "this"));
    test("base.dibujar preserva argumento 0", () => igual(r.arg0, 11, "arg0"));
    test("base.dibujar preserva argumento 1", () => igual(r.arg1, 22, "arg1"));
    test("base.dibujar invocó la función original una vez", () => igual(r.nCapturas, 1, "nCapturas"));
    await page.close();
  }

  // =====================================================================
  // 2. base.dibujar: propagación de errores
  // =====================================================================
  console.log("\n=== 2. base.dibujar: propagación de errores ===");
  {
    const page = await nuevaPaginaConMundo(context);
    const r = await page.evaluate(() => {
      const PM = window.PerfMonitor;
      PM._test._reset();
      const base = window.App.parte("terreno");
      const wrapperActual = base.dibujar;

      const metodoPrueba = function () {
        throw new Error("error-de-prueba-dibujar");
      };
      base.dibujar = metodoPrueba;
      PM._test.instalarHooks();

      let lanzo = null;
      try { base.dibujar.call({}); } catch (e) { lanzo = e.message; }

      base.dibujar = wrapperActual;
      return { lanzo };
    });

    test("base.dibujar propaga el error de la original", () => igual(r.lanzo, "error-de-prueba-dibujar", "error"));
    await page.close();
  }

  // =====================================================================
  // 3. vivo.enviar: arguments / this / retorno
  // =====================================================================
  console.log("\n=== 3. vivo.enviar: arguments / this / retorno ===");
  {
    const page = await nuevaPaginaConMundo(context);
    const r = await page.evaluate(() => {
      const PM = window.PerfMonitor;
      PM._test._reset();
      const vivo = window.App.parte("vivo");
      const wrapperActual = vivo.enviar;

      const capturas = [];
      const metodoPrueba = function (o) {
        capturas.push({ this: this, args: [o] });
        return "centinela-enviar";
      };

      vivo.enviar = metodoPrueba;
      PM._test.instalarHooks();

      const ctx = { soy: "vivo-ctx" };
      const msg = { cmd: "test", x: 1 };
      const ret = vivo.enviar.call(ctx, msg);

      vivo.enviar = wrapperActual;
      return {
        retorno: ret,
        thisIgual: capturas[0] && capturas[0].this === ctx,
        argIgual: capturas[0] && JSON.stringify(capturas[0].args[0]) === JSON.stringify(msg),
        nCapturas: capturas.length,
      };
    });

    test("vivo.enviar preserva el valor de retorno", () => igual(r.retorno, "centinela-enviar", "retorno"));
    test("vivo.enviar preserva this", () => igual(r.thisIgual, true, "this"));
    test("vivo.enviar preserva argumento", () => igual(r.argIgual, true, "arg"));
    test("vivo.enviar invocó la función original una vez", () => igual(r.nCapturas, 1, "nCapturas"));
    await page.close();
  }

  // =====================================================================
  // 4. WS: reconexión sin wrappers duplicados
  // =====================================================================
  console.log("\n=== 4. WS: reconexión sin wrappers duplicados ===");
  {
    const page = await nuevaPaginaConMundo(context);
    const r = await page.evaluate(() => {
      const PM = window.PerfMonitor;
      PM._test._reset();
      const vivo = window.App.parte("vivo");
      const wsOriginal = vivo.ws;

      const ok1 = PM._test.instalarWsHook();
      const onmsg1 = wsOriginal.onmessage;

      const ok2 = PM._test.instalarWsHook();
      const onmsg2 = wsOriginal.onmessage;

      const mismoWrapper = onmsg1 === onmsg2;

      const wsNuevo = { onmessage: null, readyState: 1 };
      vivo.ws = wsNuevo;
      const ok3 = PM._test.instalarWsHook();
      const onmsgNuevo = wsNuevo.onmessage;

      return {
        ok1, ok2, ok3,
        mismoWrapper,
        onmsgEsFuncion: typeof onmsg1 === "function",
        wsNuevoEnvuelto: typeof onmsgNuevo === "function",
      };
    });

    test("WS: primera instalación envolvió onmessage", () => igual(r.onmsgEsFuncion, true, "onmessage es función"));
    test("WS: misma identidad no re-envuelve", () => igual(r.mismoWrapper, true, "mismo wrapper"));
    test("WS: nueva conexión se envuelve", () => igual(r.wsNuevoEnvuelto, true, "nuevo ws envuelto"));
    await page.close();
  }

  // =====================================================================
  // 5. Recolección con overlay oculto
  // =====================================================================
  console.log("\n=== 5. Recolección con overlay oculto ===");
  {
    const page = await nuevaPaginaConMundo(context);
    const r = await page.evaluate(() => {
      const PM = window.PerfMonitor;
      const base = window.App.parte("terreno");

      // Crear panel y ocultarlo: activoUI=false, midiendo=true
      PM.toggle();
      PM.ocultar();

      // (Re)instalar hooks para asegurar que _dibujarOrig es válido
      PM._test.instalarHooks();

      const estadoAntes = PM._test._estado();
      const framesAntes = estadoAntes.frames;

      base.dibujar.call(base);
      base.dibujar.call(base);
      base.dibujar.call(base);

      const estadoDespues = PM._test._estado();
      return {
        activoUI: estadoDespues.activoUI,
        midiendo: estadoDespues.midiendo,
        framesAntes,
        framesDespues: estadoDespues.frames,
        incremento: estadoDespues.frames - estadoAntes.frames,
      };
    });

    test("Overlay: activoUI=false (oculto)", () => igual(r.activoUI, false, "activoUI"));
    test("Overlay: midiendo=true (sigue midiendo)", () => igual(r.midiendo, true, "midiendo"));
    test("Overlay: frames incrementó (recolección activa)", () => igual(r.incremento, 3, "incremento frames"));
    await page.close();
  }

  // =====================================================================
  // 6. WS: recolección de mensajes entrantes con overlay oculto
  // =====================================================================
  console.log("\n=== 6. WS: recolección de mensajes con overlay oculto ===");
  {
    const page = await nuevaPaginaConMundo(context);
    const r = await page.evaluate(() => {
      const PM = window.PerfMonitor;
      const vivo = window.App.parte("vivo");
      const ws = vivo.ws;

      // Crear panel y ocultarlo
      PM.toggle();
      PM.ocultar();

      PM._test.instalarWsHook();

      const wsInAntes = PM._test._estado().wsIn;

      // Simular mensaje de estado entrante (con habitantes vacío para no romper aplicarEstado)
      const msgEstado = JSON.stringify({ tipo: "estado", habitantes: [], t_min: 100 });
      ws.onmessage(new MessageEvent("message", { data: msgEstado }));

      const wsInDespues = PM._test._estado().wsIn;
      return { wsInAntes, wsInDespues, incremento: wsInDespues - wsInAntes };
    });

    test("WS oculto: wsIn incrementó al recibir mensaje", () => igual(r.incremento, 1, "incremento wsIn"));
    await page.close();
  }

  await context.close();
  await browser.close();

  console.log(`\nResultado: ${pasadas} pasadas, ${fallas} fallas`);
  process.exit(fallas > 0 ? 1 : 0);
}

run().catch((e) => {
  console.error("Error:", e);
  process.exit(1);
});
