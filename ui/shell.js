// Caparazón inmersivo del visor (Etapa 3 del rediseño de interfaz).
//
// Qué hace: el riel de paneles, el cajón contextual, el overlay de mundos, la
// barra contextual que se esconde sola y los resúmenes del ecosistema. Lo que
// NO hace: dibujar. El mapa y el renderer (E1–E8) quedan intactos; este archivo
// sólo mueve chrome y arma texto a partir del estado que ya manda el servidor.
//
// Regla del proyecto que manda acá: si un dato no está, se dice que no está y
// por qué. No se completa un panel con números inventados.
(function (global) {
  "use strict";

  // ------------------------------------------------------------ helpers puros
  // Separados del DOM a propósito: son los que tienen pruebas (tests/js/shell.test.cjs).
  const Util = {};

  const ESTACION_ICONO = { primavera: "🌱", verano: "☀️", otoño: "🍂", invierno: "❄️" };

  /** Un dato de panel. `ausente` significa "el servidor no lo manda", no "vale cero". */
  function dato(k, v, u, ausente) {
    return { k: k, v: v, u: u || "", ausente: !!ausente };
  }
  const SIN_DATO = "sin dato";

  /** Clima y tiempo a partir del `estado` del WebSocket. Nada derivado de la nada. */
  Util.resumenClima = function (estado) {
    const e = estado || {}, f = e.fecha || {};
    const out = [];
    out.push(f.estacion
      ? dato("Estación", (ESTACION_ICONO[f.estacion] || "") + " " + f.estacion)
      : dato("Estación", SIN_DATO, "", true));
    out.push(f.anio != null
      ? dato("Año", String(f.anio), f.dia_del_anio != null ? "día " + f.dia_del_anio + " de 120" : "")
      : dato("Año", SIN_DATO, "", true));
    out.push(e.temp_media != null
      ? dato("Temperatura", Math.round(e.temp_media) + "°", "media del mundo")
      : dato("Temperatura", SIN_DATO, "", true));
    out.push(e.luz != null
      ? dato("Luz", Math.round(e.luz * 100) + "%", e.luz > 0.6 ? "día" : e.luz > 0.15 ? "crepúsculo" : "noche")
      : dato("Luz", SIN_DATO, "", true));
    const tormentas = e.tormentas;
    out.push(Array.isArray(tormentas)
      ? dato("Tormentas", String(tormentas.length), tormentas.length ? "activas" : "cielo limpio")
      : dato("Tormentas", SIN_DATO, "", true));
    const viento = e.viento;
    out.push(Array.isArray(viento) && viento.length >= 2
      ? dato("Viento", Math.hypot(viento[0], viento[1]).toFixed(1), "intensidad")
      : dato("Viento", SIN_DATO, "", true));
    return out;
  };

  /** Población y asentamientos. Se cuentan los habitantes que el servidor manda. */
  Util.resumenPoblacion = function (estado) {
    const e = estado || {};
    const habs = Array.isArray(e.habitantes) ? e.habitantes : null;
    const out = [];
    if (habs) {
      const vivos = habs.filter((h) => h.vivo).length;
      out.push(dato("Vivos", String(vivos), "de " + habs.length + " nacidos"));
      out.push(dato("Muertos", String(habs.length - vivos), "en la crónica"));
    } else {
      out.push(dato("Vivos", SIN_DATO, "", true));
      out.push(dato("Muertos", SIN_DATO, "", true));
    }
    out.push(Array.isArray(e.aldeas) ? dato("Aldeas", String(e.aldeas.length), "con dos casas o más")
      : dato("Aldeas", SIN_DATO, "", true));
    out.push(Array.isArray(e.refugios) ? dato("Construcciones", String(e.refugios.length), "en pie")
      : dato("Construcciones", SIN_DATO, "", true));
    out.push(Array.isArray(e.fogatas) ? dato("Fogatas", String(e.fogatas.length), "encendidas")
      : dato("Fogatas", SIN_DATO, "", true));
    out.push(Array.isArray(e.fauna) ? dato("Animales", String(e.fauna.length), "a la vista")
      : dato("Animales", SIN_DATO, "", true));
    return out;
  };

  const NOM_ACCION = {
    libre: "sin hacer nada", caminando: "caminando", durmiendo: "durmiendo",
    bebiendo: "bebiendo", esperando: "esperando", juntando: "juntando",
    fabricando: "fabricando", construyendo: "construyendo", comiendo: "comiendo",
    cocinando: "cocinando", curando: "curando", cazando: "cazando",
    hablando: "hablando", muerto: "muerto",
  };

  /**
   * Agregado de `accion` de los vivos: es el único dato de "actividad del mundo"
   * que existe sin tocar el backend (la tabla `decisiones` no se expone por API).
   * Devuelve [] si el servidor no mandó habitantes, para que el panel lo diga.
   */
  Util.actividad = function (habitantes) {
    if (!Array.isArray(habitantes)) return [];
    const cuenta = new Map();
    let total = 0;
    for (const h of habitantes) {
      if (!h || !h.vivo) continue;
      const clave = h.accion || "desconocido";
      cuenta.set(clave, (cuenta.get(clave) || 0) + 1);
      total += 1;
    }
    const filas = [];
    for (const [clave, n] of cuenta) {
      filas.push({ accion: clave, etiqueta: NOM_ACCION[clave] || clave, n: n, parte: total ? n / total : 0 });
    }
    filas.sort((a, b) => b.n - a.n || (a.etiqueta < b.etiqueta ? -1 : 1));
    return filas;
  };

  /**
   * Por qué la ficha no tiene pensamientos. La API los saca de la tabla
   * `decisiones`, que la llena el cerebro local; el cerebro remoto (Cognitive
   * Engine) hoy no la escribe, así que vacío NO significa "no pensó".
   * Devuelve null si sí hay pensamientos que mostrar.
   */
  Util.motivoSinPensamientos = function (cerebro, cantidad) {
    if (cantidad > 0) return null;
    const c = cerebro || null;
    if (c && /remot/i.test(String(c.nombre || c.modelo || ""))) {
      return "Este mundo delega la cognición en un servicio remoto, que no deja el texto de cada decisión en la base de este mundo. No es que no piense: no queda registrado acá.";
    }
    if (c && c.llm_activo === false) {
      return "El modelo de lenguaje está apagado: deciden con reglas y no hay texto para mostrar.";
    }
    if (c && c.llm_activo && c.llm_disponible === false) {
      return "El modelo no respondió" + (c.ultimo_error ? " (" + c.ultimo_error + ")" : "") + ": siguen con reglas simples mientras reintenta.";
    }
    return "Todavía no quedó registrada ninguna deliberación de esta persona.";
  };

  /**
   * Motivo de que no haya aprendizajes. La lista son las memorias de tipo
   * creencia/resumen, y tienen dos orígenes distintos: la reflexión del cerebro
   * con modelo de lenguaje (cada 3 días del mundo) y lo que el propio mundo les
   * enseña (por ejemplo que la comida se echa a perder). Con el cerebro remoto o
   * con el modelo apagado la primera NO ocurre, así que no se puede prometer.
   */
  Util.motivoSinAprendizajes = function (cerebro, edadDias, cantidad) {
    if (cantidad > 0) return null;
    const c = cerebro || null;
    const reflexiona = !!(c && c.llm_activo && !/remot/i.test(String(c.nombre || "")));
    if (!reflexiona) {
      return "Este mundo no reflexiona con un modelo de lenguaje, así que acá sólo aparece lo que el mundo les enseña de primera mano. Todavía no les enseñó nada.";
    }
    if (edadDias != null && edadDias < 3) return "Es muy chico: la reflexión ocurre cada 3 días del mundo.";
    return "Todavía no reflexionó. El cerebro con modelo lo hace cada 3 días del mundo.";
  };

  global.ShellUtil = Util;
  if (typeof module !== "undefined" && module.exports) module.exports = Util;

  // ------------------------------------------------------------ DOM
  if (typeof document === "undefined") return;   // cargado en node para las pruebas

  const $ = (id) => document.getElementById(id);
  const PESTANAS = {
    eco: "Ecosistema", gente: "Gente", habitante: "Habitante",
    familias: "Familias y aldeas", recetas: "Saberes", animales: "Fauna",
    mundo: "Terreno", ajustes: "Ajustes",
  };
  const Shell = { util: Util, pestana: null, abierto: false, alCambiarPestana: null };

  function recordar(clave, valor) { try { localStorage.setItem(clave, valor); } catch (e) {} }
  function recordado(clave, pordefecto) {
    try { return localStorage.getItem(clave) || pordefecto; } catch (e) { return pordefecto; }
  }

  /** Abre el cajón en una pestaña. `abrir=false` sólo cambia la pestaña activa. */
  Shell.ir = function (tab, abrir) {
    if (!PESTANAS[tab]) tab = "eco";
    Shell.pestana = tab;
    const cajon = $("cajon");
    document.querySelectorAll("#riel button").forEach((b) =>
      b.setAttribute("aria-selected", b.dataset.tab === tab ? "true" : "false"));
    document.querySelectorAll(".panel").forEach((p) => p.classList.toggle("visible", p.id === "p-" + tab));
    $("cajon-tit").textContent = PESTANAS[tab];
    if (abrir !== false) {
      Shell.abierto = true;
      cajon.classList.add("abierto");
      document.body.classList.add("cajon-abierto");
    }
    recordar("mv_tab", tab);
    if (Shell.alCambiarPestana) Shell.alCambiarPestana(tab);
  };

  Shell.cerrar = function () {
    Shell.abierto = false;
    $("cajon").classList.remove("abierto");
    document.body.classList.remove("cajon-abierto");
  };

  Shell.alternar = function (tab) {
    if (Shell.abierto && Shell.pestana === tab) Shell.cerrar();
    else Shell.ir(tab, true);
  };

  /** El nombre del mundo vive en el chip del HUD, no en una barra de aplicación. */
  Shell.ponerMundo = function (nombre) {
    const el = $("chip-mundo-nombre");
    if (el) el.textContent = nombre || "—";
  };

  // ---------------------------------------------------- barra contextual
  // Aparece al tocar o mover sobre el mundo y se va a los 4 segundos de quietud.
  let ocultarT = null;
  function despertarHud() {
    const barra = $("hud-abajo");
    if (!barra) return;
    barra.classList.add("visible");
    if (ocultarT) clearTimeout(ocultarT);
    ocultarT = setTimeout(() => {
      // Con un poder armado la barra no se esconde: el usuario está por usarla.
      const vivo = global.App && global.App.parte ? global.App.parte("vivo") : null;
      if (vivo && (vivo.herramientaPoder || vivo.herramientaFuego)) return despertarHud();
      barra.classList.remove("visible");
    }, 4000);
  }
  Shell.despertarHud = despertarHud;

  // ---------------------------------------------------- paneles del ecosistema
  function pintarDatos(cont, datos) {
    if (!cont) return;
    const html = datos.map((d) =>
      "<div class='eco-dato" + (d.ausente ? " ausente" : "") + (d.k === "Vivos" ? " ancho" : "") + "'>" +
      "<span class='k'>" + d.k + "</span><span class='v'>" + d.v + "</span>" +
      (d.u ? "<span class='u'>" + d.u + "</span>" : "") + "</div>").join("");
    if (cont._html !== html) { cont.innerHTML = html; cont._html = html; }
  }

  Shell.pintarEcosistema = function (estado) {
    pintarDatos($("eco-clima"), Util.resumenClima(estado));
    pintarDatos($("eco-poblacion"), Util.resumenPoblacion(estado));
    const cont = $("eco-actividad");
    if (!cont) return;
    const filas = Util.actividad(estado && estado.habitantes);
    const html = filas.length
      ? filas.map((f) =>
        "<div class='act-fila'><span class='et'>" + f.etiqueta + "</span>" +
        "<span class='riel'><i style='width:" + Math.round(f.parte * 100) + "%'></i></span>" +
        "<span class='c'>" + f.n + "</span></div>").join("")
      : "<p class='nota'>Nadie vivo para observar.</p>";
    if (cont._html !== html) { cont.innerHTML = html; cont._html = html; }
  };

  // ---------------------------------------------------- cableado
  function instalar() {
    document.querySelectorAll("#riel button").forEach((b) =>
      b.addEventListener("click", () => Shell.alternar(b.dataset.tab)));
    const cerrar = $("cajon-cerrar");
    if (cerrar) cerrar.addEventListener("click", Shell.cerrar);

    const chipReloj = $("chip-reloj");
    if (chipReloj) {
      chipReloj.addEventListener("click", () => Shell.alternar("eco"));
      chipReloj.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); Shell.alternar("eco"); }
      });
    }

    // overlay de mundos
    const ov = $("ov-mundos");
    const abrirOv = () => {
      const meta = $("meta-txt");
      const dest = $("ov-meta");
      if (dest && meta) dest.textContent = meta.textContent;
      ov.classList.add("visible");
    };
    const cerrarOv = () => ov.classList.remove("visible");
    const btnMundos = $("btn-mundos");
    if (btnMundos) btnMundos.addEventListener("click", abrirOv);
    const btnOvCerrar = $("ov-mundos-cerrar");
    if (btnOvCerrar) btnOvCerrar.addEventListener("click", cerrarOv);
    if (ov) ov.addEventListener("click", (ev) => { if (ev.target === ov) cerrarOv(); });
    // Elegir un mundo o crear uno cierra el overlay: la acción ya se disparó.
    const selMundo = $("sel-mundo");
    if (selMundo) selMundo.addEventListener("change", cerrarOv);
    const btnNuevo = $("btn-nuevo");
    if (btnNuevo) btnNuevo.addEventListener("click", cerrarOv);
    Shell.abrirMundos = abrirOv;
    Shell.cerrarMundos = cerrarOv;

    document.addEventListener("keydown", (ev) => {
      if (ev.key !== "Escape") return;
      if (ov && ov.classList.contains("visible")) return cerrarOv();
      if (Shell.abierto) Shell.cerrar();
    });

    const lienzo = $("lienzo");
    if (lienzo) {
      ["pointermove", "pointerdown", "wheel"].forEach((n) =>
        lienzo.addEventListener(n, despertarHud, { passive: true }));
    }
    despertarHud();

    Shell.ir(recordado("mv_tab", "eco"), false);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", instalar);
  else instalar();

  global.Shell = Shell;
})(typeof window !== "undefined" ? window : globalThis);
