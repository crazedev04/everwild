// Monitor de rendimiento de desarrollo (F3). Mide FPS, frame time p95/p99,
// tiempo de render, ticks, comunicación WebSocket, zoom/resolución/DPR y
// elementos visibles. Gráfico temporal de 60 s, reinicio y exportación de métricas.
// Independiente de la simulación: solo observa desde el visor. Overhead mínimo
// (performance.now + push a buffer circular por frame); mide continuamente y la
// UI solo se muestra/oculta con F3.
(function (root) {
  "use strict";

  const MAX_MUESTRAS = 3600;      // 60 s a 60 fps
  const GRAPH_SEGUNDOS = 60;

  var contenedor = null;
  var graphCtx = null;
  var activoUI = false;           // ¿overlay visible?
  var midiendo = true;            // ¿mide continuamente?

  // Buffers circulares
  var frames = [];                // {t} timestamps de frames renderizados
  var renderTimes = [];           // {t, dt} duración de dibujar()
  var wsIn = 0, wsOut = 0;
  var wsBytesIn = 0, wsBytesOut = 0;
  var tickTimes = [];             // timestamps de mensajes "estado"
  var tickIntervals = [];         // intervalos reales entre estados

  var _dibujarOrig, _enviarOrig, _onmessageOrig;
  var _dibujarOriginal, _enviarOriginal;  // originales antes del primer envoltorio (para _reset)
  var _ultimoWs = null;           // último objeto ws envelopado (detecta reconexión)

  function ahora() { return performance.now(); }

  function push(arr, item, max) {
    arr.push(item);
    if (arr.length > max) arr.shift();
  }

  function pct(arr, p) {
    if (!arr.length) return 0;
    var s = arr.slice().sort(function (a, b) { return a - b; });
    var i = Math.min(Math.max(Math.ceil((p / 100) * s.length) - 1, 0), s.length - 1);
    return s[i];
  }

  function fps() {
    var t = ahora(), v = t - 1000, n = 0;
    for (var i = frames.length - 1; i >= 0 && frames[i].t >= v; i--) n++;
    return n;
  }

  // ---------- hooks ----------
  function instalarHooks() {
    var base = root.App && root.App.parte ? root.App.parte("terreno") : null;
    if (base && base.dibujar && !_dibujarOrig) {
      if (_dibujarOriginal === undefined) _dibujarOriginal = base.dibujar;
      _dibujarOrig = base.dibujar;
      base.dibujar = function () {
        var t0 = ahora();
        var r = _dibujarOrig.apply(this, arguments);
        var t1 = ahora();
        if (midiendo) {
          push(frames, { t: t0 }, MAX_MUESTRAS);
          push(renderTimes, { t: t0, dt: t1 - t0 }, MAX_MUESTRAS);
        }
        return r;
      };
    }

    var vivo = root.App && root.App.parte ? root.App.parte("vivo") : null;
    if (vivo && vivo.enviar && !_enviarOrig) {
      if (_enviarOriginal === undefined) _enviarOriginal = vivo.enviar;
      _enviarOrig = vivo.enviar;
      vivo.enviar = function (o) {
        var s = JSON.stringify(o);
        if (midiendo) { wsOut++; wsBytesOut += s.length; }
        return _enviarOrig.call(this, o);
      };
    }
  }

  // WS hook con reintento: la WS se crea al abrir un mundo (vivo.ws es null al cargar).
  // También re-envelopa si vivo reconecta (nuevo objeto ws).
  function instalarWsHook() {
    var vivo = root.App && root.App.parte ? root.App.parte("vivo") : null;
    if (!vivo || !vivo.ws) return false;
    if (vivo.ws === _ultimoWs) return true;   // ya envelopado
    var ws = vivo.ws;
    _onmessageOrig = ws.onmessage;
    ws.onmessage = function (ev) {
      if (midiendo) {
        wsIn++; wsBytesIn += (ev.data && ev.data.byteLength) || 0;
        var m;
        try { m = JSON.parse(ev.data); } catch (e) {}
        if (m && m.tipo === "estado") {
          var t = ahora();
          push(tickTimes, t, MAX_MUESTRAS);
          if (tickTimes.length >= 2) push(tickIntervals, t - tickTimes[tickTimes.length - 2], MAX_MUESTRAS);
        }
      }
      return _onmessageOrig ? _onmessageOrig.call(ws, ev) : null;
    };
    _ultimoWs = ws;
    return true;
  }

  // ---------- UI ----------
  function crearPanel() {
    if (contenedor) return contenedor;
    var c = document.createElement("div");
    c.id = "perf-monitor";
    c.style.cssText =
      "position:fixed;top:10px;right:10px;width:340px;max-width:42vw;" +
      "background:#0b1220;border:1px solid #2a3e56;border-radius:8px;padding:10px;" +
      "color:#e8eef5;font:12px system-ui,sans-serif;z-index:10000;" +
      "box-shadow:0 4px 16px rgba(0,0,0,.6);";
    c.innerHTML =
      '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">' +
      '<div style="font-weight:700;letter-spacing:.06em;text-transform:uppercase;font-size:11px;">perf monitor</div>' +
      '<button id="pm-cerrar" title="Ocultar (F3)">✕</button>' +
      '</div>' +
      '<div id="pm-metricas" style="font-size:11px;line-height:1.7;margin-bottom:10px;"></div>' +
      '<canvas id="pm-graph" width="320" height="110" style="width:100%;height:110px;background:#060a14;border:1px solid #1f2a3a;border-radius:4px;display:block;margin:0 auto 8px auto;"></canvas>' +
      '<div style="display:flex;gap:6px;">' +
      '<button id="pm-reset" style="flex:1;padding:6px 8px;background:#161e2c;border:1px solid #3a4a5f;color:#e8eef5;border-radius:4px;cursor:pointer;">Reiniciar</button>' +
      '<button id="pm-exportar" style="flex:1;padding:6px 8px;background:#161e2c;border:1px solid #3a4a5f;color:#e8eef5;border-radius:4px;cursor:pointer;">Exportar JSON</button>' +
      '</div>';
    document.getElementById("escenario").appendChild(c);
    contenedor = c;
    graphCtx = c.querySelector("#pm-graph").getContext("2d");

    c.querySelector("#pm-cerrar").onclick = ocultar;
    c.querySelector("#pm-reset").onclick = resetear;
    c.querySelector("#pm-exportar").onclick = exportar;
    return c;
  }

  function mostrar() {
    activoUI = true;
    contenedor.style.display = "";
    requestAnimationFrame(actualizar);
  }

  function ocultar() {
    activoUI = false;
    contenedor.style.display = "none";
  }

  function toggle() {
    if (!contenedor) crearPanel();
    if (activoUI) ocultar(); else mostrar();
  }

  function resetear() {
    frames = []; renderTimes = [];
    wsIn = 0; wsOut = 0; wsBytesIn = 0; wsBytesOut = 0;
    tickTimes = []; tickIntervals = [];
  }

  function exportar() {
    var rts = renderTimes.map(function (r) { return r.dt; });
    var datos = {
      generado: new Date().toISOString(),
      muestras: frames.length,
      fps: fps(),
      frameTime: {
        actual: rts.length ? Number(rts[rts.length - 1].toFixed(2)) : null,
        p95: Number(pct(rts, 95).toFixed(2)),
        p99: Number(pct(rts, 99).toFixed(2)),
        medio: rts.length ? Number((rts.reduce(function (a, b) { return a + b; }, 0) / rts.length).toFixed(2)) : null,
      },
      websocket: {
        mensajesEntrantes: wsIn,
        mensajesSalientes: wsOut,
        bytesEntrantes: wsBytesIn,
        bytesSalientes: wsBytesOut,
      },
      ticks: {
        intervaloMedio: tickIntervals.length ? Number((tickIntervals.reduce(function (a, b) { return a + b; }, 0) / tickIntervals.length).toFixed(2)) : null,
        intervaloP95: Number(pct(tickIntervals, 95).toFixed(2)),
      },
    };
    var blob = new Blob([JSON.stringify(datos, null, 2)], { type: "application/json" });
    var url = URL.createObjectURL(blob);
    var a = document.createElement("a");
    a.href = url;
    a.download = "perf-monitor-" + new Date().toISOString().slice(0, 13).replace(/:/g, "-") + ".json";
    a.click();
    URL.revokeObjectURL(url);
  }

  function actualizar() {
    if (!activoUI) return;

    var m = document.getElementById("pm-metricas");
    var base = root.App && root.App.parte ? root.App.parte("terreno") : null;
    var vivo = root.App && root.App.parte ? root.App.parte("vivo") : null;
    var vista = base && base.estado && base.estado.vista ? base.estado.vista : { x: 0, y: 0, z: 1 };
    var lienzo = document.getElementById("lienzo");
    var dpr = root.devicePixelRatio || 1;

    // elementos visibles dentro del viewport
    var visibles = 0;
    if (vivo && vivo.habs && vista.z) {
      var vx = vista.x, vy = vista.y, vz = vista.z;
      var W = lienzo ? lienzo.clientWidth : 0, H = lienzo ? lienzo.clientHeight : 0;
      var wx0 = vx, wy0 = vy, wx1 = vx + W / vz, wy1 = vy + H / vz;
      for (var id in vivo.habs) {
        var h = vivo.habs[id];
        if (h && typeof h.x === "number" && typeof h.y === "number" &&
            h.x >= wx0 && h.x <= wx1 && h.y >= wy0 && h.y <= wy1) visibles++;
      }
    }

    var rts = renderTimes.map(function (r) { return r.dt; });
    var html =
      "<div><b>FPS:</b> " + fps() + "</div>" +
      "<div><b>Frame (último):</b> " + (rts.length ? rts[rts.length - 1].toFixed(1) : "-") + " ms</div>" +
      "<div><b>p95 / p99:</b> " + pct(rts, 95).toFixed(1) + " / " + pct(rts, 99).toFixed(1) + " ms</div>" +
      "<div><b>WS in/out:</b> " + wsIn + "/" + wsOut + " <span style='opacity:.7'>(" + wsBytesIn + "/" + wsBytesOut + " B)</span></div>" +
      "<div><b>Tick Δ:</b> " + (tickIntervals.length ? tickIntervals[tickIntervals.length - 1].toFixed(1) : "-") + " ms</div>" +
      "<div><b>Zoom:</b> " + (vista.z || 1).toFixed(2) + "× &nbsp;<b>DPR:</b> " + dpr.toFixed(2) + "</div>" +
      "<div><b>Resolución:</b> " + (lienzo ? lienzo.width : 0) + "×" + (lienzo ? lienzo.height : 0) + " px</div>" +
      "<div><b>Elementos visibles:</b> " + visibles + "</div>";
    m.innerHTML = html;

    dibujarGrafico();
    requestAnimationFrame(actualizar);
  }

  function dibujarGrafico() {
    if (!graphCtx) return;
    var c = graphCtx.canvas;
    var w = c.width, h = c.height;
    graphCtx.clearRect(0, 0, w, h);

    var t = ahora();
    var ventana = t - GRAPH_SEGUNDOS * 1000;

    // buckets de medio segundo -> fps aprox (x2)
    var buckets = {};
    for (var i = 0; i < frames.length; i++) {
      if (frames[i].t < ventana) continue;
      var b = Math.floor((frames[i].t - ventana) / 500);
      buckets[b] = (buckets[b] || 0) + 1;
    }

    var keys = Object.keys(buckets).map(Number).sort(function (a, b) { return a - b; });
    if (keys.length < 2) return;

    graphCtx.strokeStyle = "#4ecba5";
    graphCtx.lineWidth = 1.5;
    graphCtx.beginPath();
    var maxBuckets = (GRAPH_SEGUNDOS * 1000) / 500;
    for (var i = 0; i < keys.length; i++) {
      var x = (keys[i] / maxBuckets) * w;
      var y = h - Math.min(buckets[keys[i]] * 2 / 60, 1) * h;
      if (i === 0) graphCtx.moveTo(x, y); else graphCtx.lineTo(x, y);
    }
    graphCtx.stroke();

    // línea de referencia 60 fps
    graphCtx.strokeStyle = "rgba(78,203,165,.25)";
    graphCtx.lineWidth = 1;
    graphCtx.beginPath();
    graphCtx.moveTo(0, h - 2); graphCtx.lineTo(w, h - 2);
    graphCtx.stroke();
  }

  // ---------- init ----------
  function init() {
    instalarHooks();
    var wsInterval = setInterval(instalarWsHook, 100);
    setTimeout(function () { clearInterval(wsInterval); }, 30000);
    root.addEventListener("keydown", function (ev) {
      if (ev.key === "F3") { ev.preventDefault(); toggle(); }
    });
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
    else init();
  }

  // ---------- acceso para pruebas (no cambia el comportamiento de producción) ----------
  function _estadoInterno() {
    return {
      midiendo,
      activoUI,
      wsIn,
      wsOut,
      wsBytesIn,
      wsBytesOut,
      frames: frames.length,
      renderTimes: renderTimes.length,
      tickTimes: tickTimes.length,
      tickIntervals: tickIntervals.length,
    };
  }

  function _resetInternos() {
    // Restaurar funciones originales si fueron envueltas, para no dejar wrappers rotos
    if (_dibujarOriginal !== undefined) {
      var base = root.App && root.App.parte ? root.App.parte("terreno") : null;
      if (base && base.dibujar) base.dibujar = _dibujarOriginal;
      _dibujarOriginal = undefined;
    }
    if (_enviarOriginal !== undefined) {
      var vivo = root.App && root.App.parte ? root.App.parte("vivo") : null;
      if (vivo && vivo.enviar) vivo.enviar = _enviarOriginal;
      _enviarOriginal = undefined;
    }
    _dibujarOrig = null;
    _enviarOrig = null;
    _onmessageOrig = null;
    _ultimoWs = null;
    frames = [];
    renderTimes = [];
    wsIn = 0;
    wsOut = 0;
    wsBytesIn = 0;
    wsBytesOut = 0;
    tickTimes = [];
    tickIntervals = [];
    activoUI = false;
  }

  root.PerfMonitor = {
    toggle: toggle,
    mostrar: mostrar,
    ocultar: ocultar,
    resetear: resetear,
    exportar: exportar,
    _test: {
      instalarHooks,
      instalarWsHook,
      _estado: _estadoInterno,
      _reset: _resetInternos,
    },
  };
})(typeof window !== "undefined" ? window : globalThis);
