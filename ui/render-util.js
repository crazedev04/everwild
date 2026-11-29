// Utilidades puras del renderizado bajo demanda (Etapa 1). Sin DOM ni dependencias.
// Dos piezas:
//  - necesitaAnimacion(...): decide si hace falta encadenar frames (animación continua).
//  - crearPlanificador(...): un único rAF que se agenda solo cuando se pide, evita
//    solicitudes redundantes y suspende cuando no hay cambios ni animación.
(function (root) {
  "use strict";

  // ¿Hay algo que se anime frame a frame? Fuego, fogatas, antorchas, efectos
  // (rayo/derrumbe/diálogo), movimiento suavizado sin asentar, o cámara siguiendo.
  //
  // `vista` es opcional: { x0, y0, x1, y1, s }, el rectángulo visible en celdas YA EXPANDIDO
  // por el llamador (que es el único que conoce `tam_celda_m` y los radios en metros), más
  // `s` = píxeles de dispositivo por celda. Cuando viene:
  //   - sólo cuenta lo que cae dentro de ese rectángulo. Antes bastaba UNA fogata en cualquier
  //     rincón del mundo para encadenar cuadros a 60 Hz para siempre: un mundo con aldea
  //     siempre tiene fogata, así que el bucle no se detenía nunca.
  //   - el movimiento suavizado se mide en píxeles de pantalla, no en celdas: por debajo de
  //     medio píxel no hay nada que mostrar. Sin `vista` se usa el umbral histórico en celdas.
  // Sin `vista` el comportamiento es exactamente el de antes.
  //
  // Lo que NO se filtra por zoom: las llamas y los sprites tienen piso de tamaño en pantalla
  // (`Math.max(10 / s, ...)` en escena.js), así que nunca quedan por debajo de un píxel y un
  // recorte por zoom los apagaría estando visibles.
  function necesitaAnimacion(estado, habs, efectos, seguirActivo, vista) {
    if (!estado) return false;
    if (seguirActivo) return true;                          // la cámara se mueve: hay que dibujar
    var dentro = vista
      ? function (x, y) {
          if (typeof x !== "number" || typeof y !== "number") return true;   // sin posición: no se adivina
          return x >= vista.x0 && x <= vista.x1 && y >= vista.y0 && y <= vista.y1;
        }
      : function () { return true; };
    // medio píxel de pantalla, en celdas. Sin vista, el umbral histórico.
    var umbral = vista && vista.s > 0 ? 0.5 / vista.s : 1e-2;
    if (_algunoVisible(estado.fuego, dentro)) return true;
    if (_algunoVisible(estado.fogatas, dentro)) return true;
    if (efectos) {
      for (var i = 0; i < efectos.length; i++) {
        var e = efectos[i];
        if (e && dentro(e.x, e.y)) return true;
      }
    }
    for (var k in habs) {
      var o = habs[k];
      if (!o || !o.d) continue;
      if (!dentro(o.x, o.y)) continue;
      if (o.d.vivo && o.d.antorcha) return true;            // llama de la antorcha titila
      if (Math.abs(o.x - o.d.x) > umbral || Math.abs(o.y - o.d.y) > umbral) return true; // aún moviéndose
    }
    return false;
  }

  // Celdas publicadas como [x, y, ...]: ¿hay alguna dentro del rectángulo?
  function _algunoVisible(lista, dentro) {
    if (!lista) return false;
    for (var i = 0; i < lista.length; i++) {
      var c = lista[i];
      if (c && dentro(c[0], c[1])) return true;
    }
    return false;
  }

  // Planificador de un solo hilo de rAF.
  //  requestFrame: fn(cb) -> id   (en navegador, requestAnimationFrame)
  //  draw: fn()                   (dibuja un cuadro)
  //  necesitaMas: fn() -> bool    (¿encadenar otro frame?)
  function crearPlanificador(requestFrame, draw, necesitaMas) {
    var raf = 0;
    var visible = true;
    function paso() {
      raf = 0;
      if (!visible) return;
      draw();
      if (necesitaMas()) pedir();
    }
    function pedir() {
      if (raf || !visible) return;   // ya hay uno agendado, o la pestaña está oculta
      raf = requestFrame(paso);
    }
    function setVisible(v) {
      visible = !!v;
      if (visible) pedir();          // al reactivar, retoma el dibujo
    }
    // Cancela un frame agendado y suspende (usado por destroy del renderer).
    function cancelar() {
      raf = 0;
      visible = false;
    }
    return {
      pedir: pedir,
      setVisible: setVisible,
      cancelar: cancelar,
      _paso: paso,                   // expuesto para pruebas deterministas
      get pending() { return !!raf; },
    };
  }

  var api = { necesitaAnimacion: necesitaAnimacion, crearPlanificador: crearPlanificador };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  root.RaceRender = api;
})(typeof globalThis !== "undefined" ? globalThis : this);