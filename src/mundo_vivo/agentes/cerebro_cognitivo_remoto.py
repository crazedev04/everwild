"""Cerebro cognitivo REMOTO: delega la cognición en un servicio CCA vía HTTP.

Reutiliza TODA la traducción de dominio de `CerebroCognitivo` (necesidades,
personalidad, creencias, catálogo y traductores de capacidades → acciones del motor)
sin instanciar el motor embebido ni abrir la base cognitiva local. La cognición y su
persistencia viven del otro lado (servicio CCA); Mundo Vivo sólo propone percepciones,
recibe propuestas y las valida/ejecuta.

El tick NO espera a CCA: `decidir` encola la observación (no bloqueante) y devuelve la
propuesta cacheada que haya, o "esperar". `registrar_resultado` correlaciona y envía el
resultado (accepted/rejected) y confirma (ACK).
"""

from __future__ import annotations

import os
from typing import Any, Optional

from mundo_vivo.motor.simulacion import SED_DESPIERTA, CerebroDemo, HabitanteSim, Simulacion

from .cerebro_cognitivo import (
    COMPANIA,
    HAMBRE,
    METROS_VISTA_SOCIAL,
    SED,
    CALOR,
    CURIOSIDAD,
    FAMILIA,
    HERRAMIENTAS,
    UMBRAL_SED,
    UMBRAL_HAMBRE,
    UMBRAL_ENERGIA,
    CerebroCognitivo,
)
from .remote import MundoVivoRemoteAdapter


class _PropuestaRemota:
    """Envuelve el dict de propuesta del servicio con la interfaz que usa `_traducir`.

    El contrato real de CE anida el contenido en `proposal["payload"]`
    (`action_type`, `parameters`, `goal_id`, `tick`); el `proposal_id` y el `cca_seq`
    vienen a nivel superior. Se lee del payload con respaldo a nivel superior por
    compatibilidad, sin inventar campos.
    """

    __slots__ = ("action_type", "goal_id", "proposal_id", "tick", "parameters",
                 "confidence", "justification")

    def __init__(self, d: dict[str, Any]) -> None:
        payload = d.get("payload") if isinstance(d.get("payload"), dict) else {}
        self.action_type = (
            payload.get("action_type") or d.get("action_type") or payload.get("tipo") or "esperar"
        )
        self.goal_id = payload.get("goal_id", d.get("goal_id"))
        self.proposal_id = d.get("proposal_id", payload.get("proposal_id"))
        self.tick = payload.get("tick", d.get("tick"))
        self.parameters = payload.get("parameters") or d.get("parameters") or {}
        # El razonamiento viene en la propuesta y hasta ahora se tiraba: es lo único
        # que CE cuenta de por qué eligió esto, y es lo que la ficha muestra.
        self.confidence = payload.get("confidence", d.get("confidence"))
        self.justification = payload.get("justification") or d.get("justification") or ""


class CerebroCognitivoRemoto(CerebroCognitivo):
    """Igual interfaz que `CerebroCognitivo`, pero la cognición es remota (CCA servicio)."""

    nombre = "cognitive engine remoto (CCA servicio, sin DB local)"

    def __init__(self, con=None, *, base_url: str, token: Optional[str] = None,
                 token_admin: Optional[str] = None) -> None:
        # NO se llama a super().__init__: eso abriría el Service/Repository local.
        self.cliente = None
        self.con = con
        self._demo = CerebroDemo()
        # `token` (restringido) para el ciclo por cerebro; `token_admin` (acceso total `*`)
        # sólo para crear/listar cerebros. Si no hay admin, el adapter reutiliza el restringido.
        import os

        token_admin = token_admin if token_admin is not None else os.environ.get("CCA_TOKEN_ADMIN")
        self._adapter = MundoVivoRemoteAdapter(
            base_url, token=token, token_admin=token_admin, client_id=self._client_id(con)
        )
        self._adapter.start()
        self._cerebros: dict[int, Any] = {}          # no se usa cerebro local; se mantiene la firma
        self._ultima_propuesta: dict[int, dict[str, Any]] = {}
        self._decisiones = 0
        self._sin_traducir: dict[str, int] = {}
        self._ultimo_tick: dict[int, float] = {}
        self._world_uid = self._resolver_world_uid(con)
        self._rechazos_obsoletos = 0
        # Lo que `_anotar_decision` del padre necesita y este cerebro no heredaba por
        # no llamar a `super().__init__` (abriría la base cognitiva local).
        self._anotaciones_fallidas = 0
        self._ultimo_error_anotando = ""
        self._creencias_vigentes: dict[int, tuple[float, dict[str, Any]]] = {}
        # La compañía se satisface interactuando, no por cercanía (igual que el cerebro
        # embebido): `_compania_de` lee este registro y `registrar_resultado` lo actualiza
        # tras una interacción social exitosa. Sin esto, la necesidad de compañía del remoto
        # no sabría cuándo fue la última charla.
        self._ultima_charla: dict[int, float] = {}
        self._charlas = 0

    # ---------------------------------------------------------- identidad
    @staticmethod
    def _client_id(con) -> str:
        """Id estable del mundo para CCA (no cambia entre reinicios si hay world_uid)."""
        uid = CerebroCognitivoRemoto._resolver_world_uid(con)
        return f"mundo-vivo:{uid or 'anon'}"

    @staticmethod
    def _resolver_world_uid(con) -> Optional[str]:
        if con is None:
            return None
        try:
            db_path = con.execute("PRAGMA database_list").fetchone()[2]
            if db_path and db_path != ":memory:":
                from ..persistencia import mundo_io as _mundo_io

                return _mundo_io.world_uid(con)
        except Exception:  # noqa: BLE001 - mundo sintético sin meta
            return None
        return None

    def _brain_id(self, sim: Simulacion, h: HabitanteSim) -> str:
        return f"{self._world_uid or sim.ident}:d{sim.dimension}:h{h.id}"

    # ---------------------------------------------------------- registro en CE
    @staticmethod
    def _personalidad_dict(h: HabitanteSim) -> dict[str, float]:
        """Rasgos del genoma → contrato de personalidad de CE (0..1).

        Misma derivación que el cerebro embebido (cautela→cautiousness,
        sociabilidad, curiosidad, resiliencia→persistence), sin instanciar el motor.
        """
        def _r(nombre: str) -> float:
            try:
                return max(0.0, min(1.0, float(h.rasgo(nombre))))
            except Exception:  # noqa: BLE001 - genoma sin el rasgo: default 0.5
                return 0.5

        return {
            "cautiousness": _r("cautela"),
            "sociability": _r("sociabilidad"),
            "curiosity": _r("curiosidad"),
            "persistence": _r("resiliencia"),
        }

    def registrar_habitante(self, sim: Simulacion, h: HabitanteSim) -> str:
        """Registra (idempotente) el cerebro de un habitante en CE y persiste el estado.

        Devuelve el estado: registrado|ya_existia|pendiente|error. No crea cerebro
        local. Si CE no responde, marca y sigue (la simulación no se detiene).
        """
        brain_id = self._brain_id(sim, h)
        self._adapter.registrar(brain_id)  # el consumidor le buscará propuestas
        estado = self._adapter.registrar_cerebro(
            brain_id, h.nombre, self._personalidad_dict(h)
        )
        detalle = ""
        if estado == "error":
            detalle = "No se completó el registro y la autorización del cerebro."
        if self.con is not None:
            try:
                from ..persistencia import mundo_io as _mundo_io

                _mundo_io.guardar_estado_cerebro(
                    self.con, brain_id, nombre=h.nombre, dimension=sim.dimension,
                    habitante_id=h.id, estado=estado, detalle=detalle,
                )
            except Exception:  # noqa: BLE001 - persistencia de estado es best-effort
                pass
        # Catálogo dinámico: MV es la fuente de verdad de las capacidades ejecutables.
        # Se registra una vez por cerebro, en el alta (no por tick), tras autorizar el
        # token restringido. Idempotente y verificado por GET dentro del adapter.
        if estado in ("registrado", "ya_existia"):
            self._adapter.registrar_capacidades(brain_id, self._catalogo_capacidades())
        return estado

    def inicializar(self, mundo) -> dict:
        """Alta inicial de todos los cerebros del mundo en CE (modo remoto).

        Recorre todas las dimensiones y habitantes, registra cada cerebro y persiste
        el estado. Devuelve el resumen del registro (total/registrados/ya_existia/
        pendientes/errores). Idempotente: se puede reintentar sin duplicar (409=ya).
        """
        resumen = {"total": 0, "registrados": 0, "ya_existia": 0, "pendientes": 0, "errores": 0}
        sims = getattr(mundo, "sims", None)
        if sims is None:
            sims = {0: mundo}
        for sim in sims.values():
            for h in list(sim.habitantes.values()):
                if not getattr(h, "vivo", True):
                    continue
                estado = self.registrar_habitante(sim, h)
                resumen["total"] += 1
                if estado in ("registrado", "registrados"):
                    resumen["registrados"] += 1
                elif estado == "ya_existia":
                    resumen["ya_existia"] += 1
                elif estado == "error":
                    resumen["errores"] += 1
                else:
                    resumen["pendientes"] += 1
        return resumen

    # ---------------------------------------------------------- percepción
    def _hechos(self, sim: Simulacion, h: HabitanteSim, brain_id: str) -> list[dict[str, Any]]:
        hechos: list[dict[str, Any]] = [
            {"subject": brain_id, "predicate": "position", "value": [float(h.x), float(h.y)],
             "confidence": 1.0, "source": "mundo_vivo", "metadata": {}}
        ]
        agua = self._agua_alcanzable(sim, h)
        if agua is not None:
            hechos.append({"subject": "agua", "predicate": "fuente", "value": "agua", "confidence": 1.0,
                           "source": "mundo_vivo",
                           "metadata": {"satisfies": [SED], "position": [float(agua[0]), float(agua[1])]}})
        fogata = sim.fogata_cerca(h, sim.celdas(400.0))
        if fogata is not None:
            hechos.append({"subject": "fuego", "predicate": "fuente", "value": "fuego", "confidence": 1.0,
                           "source": "mundo_vivo",
                           "metadata": {"satisfies": [CALOR], "position": [float(fogata["x"]), float(fogata["y"])]}})
        comida = self._comida_en_mano(sim, h)
        en_mano = comida is not None
        if comida is None:
            comida = self._comida_juntable(sim, h)
        if comida is not None:
            # Recurso comestible REAL y accesible: o lo lleva encima (comer directo) o
            # se junta acá mismo (juntar y luego comer). No se declara comida si no la
            # hay; la posición es la del habitante (acción ejecutable en el lugar).
            hechos.append({"subject": "comida", "predicate": "fuente", "value": comida, "confidence": 1.0,
                           "source": "mundo_vivo",
                           "metadata": {"satisfies": [HAMBRE], "position": [float(h.x), float(h.y)],
                                        "entity_type": "food", "en_mano": en_mano}})
        for otro in sim.habitantes.values():
            if otro.id == h.id or not otro.vivo:
                continue
            if math_hypot(otro.x - h.x, otro.y - h.y) <= sim.celdas(METROS_VISTA_SOCIAL):
                hechos.append({"subject": f"persona_{otro.id}", "predicate": "presencia", "value": otro.nombre,
                               "confidence": 1.0, "source": "mundo_vivo",
                               "metadata": {"satisfies": [COMPANIA], "channel": "social", "entity_type": "agent",
                                            "position": [float(otro.x), float(otro.y)]}})
        return hechos

    def _necesidades_del_cuerpo(self, sim: Simulacion, h: HabitanteSim) -> dict[str, float]:
        """El cuerpo que MV conserva, en la escala del contrato de CE (100=saciada, 0=crítica).

        MV es la autoridad física; CE refleja estos valores y los marca `host_driven`,
        así que deja de decaerlos por su cuenta. Se INVIERTE la escala de `sed` y
        `hambre`, que en MV son "cuánto falta" (0=ok, 100=muerte); `energia` y `salud`
        ya van en el mismo sentido que CE.

        Nombres: el canónico del contrato es el de CE. `energia` se manda como `energy`;
        MV la conserva con su nombre interno y la traducción vive sólo acá.

        **`rest`**: CE trae `rest` entre sus necesidades por defecto y, mientras el host
        no la informe, la decae sola (0,5 por tick) sin que MV pueda satisfacerla nunca.
        Medido en el mundo `das`: `satisfy_rest` se llevó 2.555 de 4.937 propuestas (52%),
        y Fausto murió de sed con `sed` en 0 pidiendo `rest` veinte veces seguidas. El
        cansancio en MV no es una barra aparte: es `energia` —lo único que lo repone es
        dormir (`+0,15/min`, `simulacion.py`) y `mente.py` llama literalmente «cansancio»
        a `100 - energia`—. Así que `rest` informa esa misma medida del cuerpo. No se
        fusionan del lado de CE: siguen siendo dos necesidades con sus propios umbrales
        (energy 35, rest 20); lo que se corrige es que ninguna de las dos quede inventando
        un valor que este mundo no tiene.
        """
        def claro(v: float) -> float:
            return max(0.0, min(100.0, float(v)))

        cansancio = claro(h.energia)
        frio = float(getattr(h, "frio", 0.0)) if sim.modulo("frio") else 0.0

        # Necesidades secundarias (compañía, familia, herramientas, curiosidad): el
        # cerebro embebido las declara con umbral NUNCA_CRITICA para que nunca le ganen
        # a la sed. El contrato remoto sólo transporta VALORES (CE fija el umbral en 30
        # para toda necesidad nueva del host: `NeedsSystem.sync_from_host`), así que la
        # no-criticidad se expresa por el canal del valor: se saturan a 100 mientras la
        # sed manda, y por encima del umbral crítico (31) el resto del tiempo. Así se
        # respeta la prioridad «lo que mata más rápido va primero» sin tocar CE.
        sed_manda = float(h.sed) >= SED_DESPIERTA

        def secundaria(valor: float) -> float:
            if sed_manda:
                return 100.0
            return max(31.0, claro(valor))

        # La curiosidad sólo empuja (y puede volverse apremiante) cuando el cuerpo está
        # cubierto y hay algo concreto que probar; si no, se satura (no compite).
        curiosidad_urgente = (
            float(h.sed) < UMBRAL_SED
            and float(h.hambre) < UMBRAL_HAMBRE
            and float(h.energia) > UMBRAL_ENERGIA
            and self._idea_para_probar(sim, h) is not None
        )
        curiosidad_valor = (
            claro(self._curiosidad_de(sim, h))
            if curiosidad_urgente and not sed_manda
            else secundaria(self._curiosidad_de(sim, h))
        )

        tiene_herramienta = any(sim.tiene(h, a) for a in sorted(sim.armas)) if sim.armas else False
        ganas_familia = self._ganas_de_familia(sim, h)

        return {
            "sed": claro(100.0 - float(h.sed)),
            "hambre": claro(100.0 - float(h.hambre)),
            "energy": cansancio,
            "rest": cansancio,
            "salud": claro(h.salud),
            # `calor`: el frío es una necesidad real del cuerpo (misma fórmula que el
            # cerebro embebido: 100 - 100*frio). Se comunica para que `warm` (calentarse
            # al fuego) sea un objetivo planificable; sin este dato, CE no podía formar
            # `satisfy_calor` y la capacidad de calentarse quedaba inalcanzable.
            "calor": claro(100.0 - 100.0 * frio),
            # Secundarias que habilitan los objetivos sociales, de familia, de herramientas
            # y de invención. Sin ellas, CE no forma esos objetivos aunque el catálogo las
            # sirva (goal_selection sólo crea metas para necesidades presentes).
            COMPANIA: secundaria(self._compania_de(sim, h)),
            HERRAMIENTAS: secundaria(100.0 if tiene_herramienta else 35.0),
            FAMILIA: secundaria(max(0.0, 100.0 - 50.0 * ganas_familia)),
            CURIOSIDAD: curiosidad_valor,
        }

    def _observacion_remota(self, sim: Simulacion, h: HabitanteSim, brain_id: str) -> dict[str, Any]:
        t_sim = float(sim.t)
        ultimo = self._ultimo_tick.get(h.id, t_sim - 1.0)
        dt = max(1.0, t_sim - ultimo)
        self._ultimo_tick[h.id] = t_sim
        return {
            "brain_id": brain_id,
            "tick": int(sim.t),
            "facts": self._hechos(sim, h, brain_id),
            "simulation_time": t_sim,
            "delta_simulation_time": dt,
            "needs": self._necesidades_del_cuerpo(sim, h),
        }

    # ---------------------------------------------------------- decisión
    def decidir(self, sim: Simulacion, h: HabitanteSim) -> dict:
        if h.sed < SED_DESPIERTA and sim.fuego_cerca(h, sim.r_huir_fuego):
            return self._demo.decidir(sim, h)
        if h.propuesta and sim.t - h.propuesta.get("t", 0.0) <= 360:
            return {"tipo": "responder_propuesta", "acepta": sim.rng_cerebro.random() < 0.85,
                    "motivo": "responder familia"}

        brain_id = self._brain_id(sim, h)
        self._adapter.registrar(brain_id)
        creencias = self._creencias(sim, h)
        # Se guardan las de ESTE minuto: `_anotar_decision` corre después de ejecutar y,
        # si las recalcula, anota el mundo de después en vez del de antes (y las paga dos veces).
        self._creencias_vigentes[h.id] = (float(sim.t), creencias)

        # Encolar percepción (no bloquea el tick). El contenido viaja en la observación.
        # Las creencias de dominio (lo que el planificador necesita y CE no puede deducir
        # de la percepción) viajan en el canal oficial `world_state` del contrato CE, que
        # el runtime HTTP inyecta como `extra_state` en `brain.tick`. NO van en
        # `facts[*].metadata`: `facts` queda exclusivamente para percepciones y hechos
        # observados. Cada observación transporta sólo las creencias de ESTE cerebro
        # (aislamiento entre habitantes); `_creencias` ya se calcula por habitante.
        obs = self._observacion_remota(sim, h, brain_id)
        obs["world_state"] = creencias
        self._adapter.enviar_observacion(brain_id, obs)

        # Entregar la propuesta más NUEVA; las rancias (tick viejo) se marcan EXPIRED
        # en CE y se descartan acá. No se rechaza la vieja para ejecutar la fresca:
        # eso corrige la obsolescencia sistemática sin tocar el umbral de 30.
        propuesta, expirados = self._adapter.propuesta_fresca(brain_id, float(sim.t) - 30.0)
        self._rechazos_obsoletos += len(expirados)
        if propuesta is None:
            self._ultima_propuesta.pop(h.id, None)
            return {"tipo": "esperar", "min": 10, "motivo": "pensando"}

        self._ultima_propuesta[h.id] = propuesta
        self._decisiones += 1
        return self._traducir(sim, h, _PropuestaRemota(propuesta))

    # ---------------------------------------------------------- traducción abstracto→físico
    # CE propone acciones ABSTRACTAS (explore/move_to/gather/drink/eat/rest) con
    # parámetros (target, position, need). MV las traduce a sus capacidades físicas
    # reales, preservando parámetros/destinos. No se duplica lógica cognitiva: sólo
    # se mapea "qué hacer" (CE) a "cómo ejecutarlo" (MV).
    _ACCIONES_ABSTRACTAS = frozenset(
        {"explore", "move_to", "gather", "drink", "eat", "rest", "warm"}
    )

    # Activa el catálogo local completo (30 capacidades) sólo cuando el contrato CE
    # `world_state` está disponible y se pide explícitamente. Por defecto se mantiene el
    # catálogo abstracto histórico (8 capacidades) para NO cambiar producción: el
    # reemplazo de 30 capacidades no se activa automáticamente.
    _ENV_CATALOGO_LOCAL = "MUNDO_VIVO_CATALOGO_REMOTO"

    @staticmethod
    def _catalogo_capacidades() -> list[dict[str, Any]]:
        """Catálogo de capacidades que MV publica en CE (fuente de verdad del host).

        Por defecto devuelve el catálogo abstracto histórico (8 capacidades: drink, eat,
        rest, warm, gather, move_to, explore, wait), que es el que la producción conoce y
        el adaptador traduce con `_traducir_abstracta`. No cambia el comportamiento en
        producción.

        Con `MUNDO_VIVO_CATALOGO_REMOTO=local30` devuelve EXACTAMENTE el catálogo del
        cerebro embebido (`CerebroCognitivo._catalogo`, 30 capacidades con nombres
        locales), serializado al formato JSON de `POST /brains/{id}/capabilities`. No se
        duplica ni reimplementa: se reutiliza la misma fuente, así las cadenas
        (cazar→cocinar→comer, juntar_material→fabricar, juntar_para_inventar→inventar) y
        sus precondiciones/efectos viajan idénticas y los traductores físicos heredados
        (`_t_*`) las ejecutan. Ese reemplazo NO se activa hasta confirmar que el contrato
        CE `world_state` está corregido y disponible (las precondiciones de dominio
        viajan por `world_state`, ver `decidir`).
        """
        if os.environ.get(CerebroCognitivoRemoto._ENV_CATALOGO_LOCAL, "").strip().lower() == "local30":
            catalogo = CerebroCognitivo._catalogo()
            return [cap.to_dict() for cap in catalogo.capabilities.values()]
        return CerebroCognitivoRemoto._catalogo_abstracto_legacy()

    @staticmethod
    def _catalogo_abstracto_legacy() -> list[dict[str, Any]]:
        """Catálogo abstracto histórico (8 capacidades) — comportamiento de producción.

        Cada entrada es una acción abstracta que `_traducir_abstracta` mapea a una
        operación física real del motor. Es el catálogo que la producción conoce; se
        conserva como opción por defecto mientras el reemplazo de 30 capacidades no se
        active (ver `_catalogo_capacidades`).
        """
        RV, RK, NS = "resource_visible", "resource_known", "need_satisfied"
        return [
            {"name": "drink", "preconditions": {RV: True}, "effects": {NS: True},
             "cost": 1.0, "needs": ["sed"], "excludes": []},
            {"name": "eat", "preconditions": {RV: True}, "effects": {NS: True},
             "cost": 1.0, "needs": ["hambre"], "excludes": []},
            {"name": "rest", "preconditions": {}, "effects": {NS: True},
             "cost": 1.0, "needs": ["rest", "energy"], "excludes": []},
            {"name": "warm", "preconditions": {RV: True}, "effects": {NS: True},
             "cost": 0.5, "needs": ["calor"], "excludes": []},
            # `gather` es la acción genérica de "ir a buscar algo". Su traducción física
            # real (`_traducir_abstracta`) sólo sabe conseguir AGUA (sed) o COMIDA
            # (hambre): no fabrica, no socializa, no cría. Por eso declara `needs` de
            # sed/hambre y NO queda como universal (needs vacío = "sirve para cualquier
            # necesidad" en CE, `Capability.applies_to`). Con needs vacío y efecto
            # `need_satisfied`, CE la ofrecía para CUALQUIER `satisfy_*` (compañía,
            # familia, herramientas) y el traductor la caía a `comer`: p. ej.
            # `satisfy_compania → gather(persona_1) → comer`. Acotada a su semántica real,
            # una necesidad sin capacidad honesta (compañía/familia/herramientas) ya no
            # genera un plan accionable: CE espera y replanifica en vez de "comer".
            {"name": "gather", "preconditions": {RV: True}, "effects": {NS: True},
             "cost": 2.0, "needs": ["sed", "hambre"], "excludes": []},
            {"name": "move_to", "preconditions": {RK: True}, "effects": {RV: True},
             "cost": 2.0, "needs": [], "excludes": []},
            {"name": "explore", "preconditions": {}, "effects": {RK: True, "novelty": True},
             "cost": 3.0, "needs": [], "excludes": []},
            {"name": "wait", "preconditions": {}, "effects": {"idle": True},
             "cost": 0.5, "needs": [], "excludes": []},
        ]

    def _traducir(self, sim: Simulacion, h: HabitanteSim, propuesta: Any) -> dict:
        tipo = propuesta.action_type
        params = getattr(propuesta, "parameters", {}) or {}
        if tipo in self._ACCIONES_ABSTRACTAS:
            accion = self._traducir_abstracta(sim, h, tipo, params, propuesta.goal_id)
            if accion is not None:
                return accion
            # La acción abstracta no pudo concretarse (p. ej. sin destino): esperar
            # poco y replanificar. No es un error: CE replanificará con nueva percepción.
            return {"tipo": "esperar", "min": 10, "motivo": (propuesta.goal_id or tipo)[:40]}
        # Vocabulario físico del cerebro embebido (beber, ir_al_agua, comer, ...) y
        # `wait`/`esperar`. Si tampoco se conoce, error explícito (no espera silenciosa).
        if tipo not in self._TRADUCTORES:
            self._sin_traducir[tipo] = self._sin_traducir.get(tipo, 0) + 1
            return {"tipo": "accion_invalida", "accion": tipo,
                    "motivo": (propuesta.goal_id or "sin objetivo")[:40]}
        return super()._traducir(sim, h, propuesta)

    def _traducir_abstracta(self, sim, h, tipo: str, params: dict, goal_id):
        """Mapea una acción abstracta de CE a una capacidad física de MV."""
        need = params.get("need") or params.get("target_need")
        if tipo == "explore":
            destino = self._destino_de_exploracion(sim, h)
            return None if destino is None else {"tipo": "ir", "destino": destino,
                                                 "motivo": "explora"}
        if tipo == "move_to":
            destino = self._destino_de_parametros(params)
            if destino is None:
                return None
            luego = "beber" if need == SED else ("comer" if need in ("energy", "hambre") else None)
            return {"tipo": "ir", "destino": destino, "luego": luego,
                    "motivo": goal_id or "desplazar"}
        if tipo == "gather":
            # `gather` sólo concreta lo que su acción real sabe hacer: conseguir agua
            # (sed) o comida (hambre). Cualquier otra necesidad (compañía, familia,
            # herramientas, curiosidad) NO tiene traducción física honesta: devolver
            # None hace que CE replanifique/espere en vez de caer a `comer` por defecto.
            if need == SED:
                return self._traducir_beber(sim, h)
            if need == "hambre":
                return self._traducir_comer(sim, h)
            return None
        if tipo == "drink":
            return self._traducir_beber(sim, h)
        if tipo == "eat":
            return self._traducir_comer(sim, h)
        if tipo == "rest":
            return {"tipo": "dormir", "min": sim.rng_cerebro.randint(240, 420)}
        if tipo == "warm":
            return self._calentarse(sim, h)
        return None

    def _calentarse(self, sim, h) -> Optional[dict]:
        """Ejecuta `warm`: si ya está en zona térmica efectiva se queda; si no, va a una celda
        calentada por una fogata encendida (ortogonal preferida, esquina si no), respetando
        caminabilidad, obstáculos y sin pisar la celda del fuego ni la de otro habitante.

        Devuelve None (⇒ CE replanifica, sin falso éxito) si no hay fogata encendida, ninguna
        celda alcanzable, o la mejor celda es la que ya ocupa.
        """
        from mundo_vivo.motor.fabricacion import FUEGO_3X3_COMODO  # fracción de "zona efectiva"

        tope = float((sim.estructuras.get("fogata") or {}).get("provee", {}).get("calor_C", 600)) or 600.0
        comodo = FUEGO_3X3_COMODO * tope
        if sim._grados_en(h.x, h.y, trabajo=False) >= comodo:
            # Ya se está calentando (centro u ortogonal): quedarse quieto al fuego.
            return {"tipo": "esperar", "min": 30, "motivo": "calentarse"}

        destino = self._celda_calida_alcance(sim, h, comodo)
        if destino is None:
            return None
        if int(round(destino[0])) == int(round(h.x)) and int(round(destino[1])) == int(round(h.y)):
            return None   # ya está en esa celda pero no calienta: no fingir éxito
        return {"tipo": "ir", "destino": destino, "motivo": "va al fuego"}

    def _celda_calida_alcance(self, sim, h, comodo: float):
        """Mejor celda de la zona 3×3 de una fogata encendida a la que valga la pena ir.

        Prioriza ortogonales (aporte alto, ≥ `comodo`) sobre esquinas (aporte medio); evita
        la celda del fuego, celdas no caminables, y celdas ocupadas o ya elegidas por otro
        habitante. Devuelve (x,y) o None.
        """
        encendidas = [f for f in sim.fogatas if f.get("hasta", 0.0) > sim.t]
        if not encendidas:
            return None
        encendidas.sort(key=lambda f: math_hypot(f["x"] - h.x, f["y"] - h.y))

        def ocupada(tx, ty):
            for o in sim.habitantes.values():
                if o.id == h.id or not getattr(o, "vivo", True):
                    continue
                if math_hypot(o.x - tx, o.y - ty) < 1.0:
                    return True
                camino = getattr(o, "camino", None)
                if camino and int(camino[-1][0]) == tx and int(camino[-1][1]) == ty:
                    return True
            return False

        # Offset por prioridad: 4 ortogonales, luego 4 esquinas. Nunca el centro (el fuego).
        offsets = [(0, -1), (0, 1), (-1, 0), (1, 0),
                   (-1, -1), (-1, 1), (1, -1), (1, 1)]
        for f in encendidas:
            cx, cy = int(round(f["x"])), int(round(f["y"]))
            for ox, oy in offsets:
                tx, ty = cx + ox, cy + oy
                if not sim.terreno.caminable(tx, ty) or ocupada(tx, ty):
                    continue
                # Rechaza celdas sin camino real (respeta obstáculos y navegación).
                if sim.terreno.buscar_camino((int(h.x), int(h.y)), (tx, ty), sim.nodos_camino) is None:
                    continue
                return (float(tx), float(ty))
        return None

    def _destino_de_parametros(self, params: dict):
        """Extrae el destino físico de los parámetros de CE (position/target)."""
        pos = params.get("position")
        if isinstance(pos, (list, tuple)) and len(pos) >= 2:
            return (int(pos[0]), int(pos[1]))
        return None

    def _traducir_beber(self, sim, h):
        if sim.terreno.agua_adyacente(int(h.x), int(h.y)):
            return {"tipo": "beber"}
        destino = self._agua_alcanzable(sim, h)
        return None if destino is None else {"tipo": "ir", "destino": destino, "luego": "beber",
                                             "motivo": "va al agua"}

    def _traducir_comer(self, sim, h):
        objeto = self._comida_en_mano(sim, h)
        if objeto is not None:
            return {"tipo": "comer", "objeto": objeto}
        material = self._comida_juntable(sim, h)
        return None if material is None else {"tipo": "juntar", "material": material}

    def _rechazar(self, sim, h, brain_id: str, propuesta: dict[str, Any], motivo: str) -> None:
        pid = propuesta.get("proposal_id")
        self._adapter.enviar_resultado(
            brain_id,
            {"proposal_id": pid, "brain_id": brain_id, "tick": int(sim.t),
             "status": "rejected", "rejection_reason": motivo, "observable_changes": []},
            proposal_id=pid,
        )

    # ---------------------------------------------------------- resultados
    def registrar_resultado(self, sim: Simulacion, h: HabitanteSim, ok: bool, texto: str) -> None:
        propuesta = self._ultima_propuesta.pop(h.id, None)
        if propuesta is None:
            return
        brain_id = self._brain_id(sim, h)
        pid = propuesta.get("proposal_id")
        self._adapter.enviar_resultado(
            brain_id,
            {"proposal_id": pid, "brain_id": brain_id, "tick": int(sim.t),
             "status": "accepted" if ok else "rejected",
             "rejection_reason": None if ok else (texto or "rejected_by_world")[:200],
             "observable_changes": []},
            proposal_id=pid,
        )
        # El motor confirmó la aplicación de la propuesta: transición "entregada" -> "ejecutada".
        if pid is not None:
            self._adapter.marcar_propuesta_ejecutada(pid)
        # Dejar anotado QUÉ decidió y por qué. El padre lo hacía y este override lo
        # había perdido: en el mundo `das` quedaron 875 decisiones tomadas con la tabla
        # `decisiones` vacía, que es de donde la ficha saca «lo que pensó». No se
        # inventa nada: se guarda la propuesta que CE mandó, con su justificación.
        self._anotar_decision(sim, h, _PropuestaRemota(propuesta), ok, texto)
        # La compañía se satisface habiendo interactuado, no por estar cerca (igual que
        # el cerebro embebido en su `registrar_resultado`): se registra el tick de la
        # última charla tras una interacción social exitosa, para que `_compania_de`
        # (heredado) la lea y la necesidad de compañía baje de verdad.
        if ok and propuesta.get("action_type") in (
            "hablar",
            "ensenar",
            "proponer_hijo",
            "responder_propuesta",
        ):
            self._ultima_charla[h.id] = float(sim.t)
            self._charlas += 1

    # ---------------------------------------------------------- ciclo de vida / estado
    def guardar_cerebros(self) -> None:
        """No-op: la persistencia cognitiva es del servicio CCA (no se escribe DB local)."""
        return None

    def recuperar_cerebros(self) -> list[str]:
        return []

    def olvidar(self, h_id: int) -> None:
        self._ultima_propuesta.pop(h_id, None)
        self._ultimo_tick.pop(h_id, None)
        # Si no, queda una entrada por cada muerto, para siempre (igual que el embebido).
        self._ultima_charla.pop(h_id, None)

    def pendientes(self) -> int:
        return self._adapter.pendientes()

    def estado(self, sim: Simulacion) -> dict:
        dist = self._adapter.distribucion_estados_propuesta()
        anomalias = self._adapter.detectar_anomalias_integridad()
        return {
            "cerebro": self.nombre,
            "decisiones": self._decisiones,
            "rechazos_obsoletos": self._rechazos_obsoletos,
            "errores_transporte": self._adapter.errores,
            "propuestas_pendientes": self._adapter.pendientes(),
            "estados_propuesta": dist,
            "anomalias_integridad": len(anomalias),
        }

    def snapshot(self) -> dict:
        """Estado operativo del cerebro remoto para el heartbeat (sin secretos)."""
        snap = self._adapter.snapshot()
        snap.update(
            {
                "cerebro": self.nombre,
                "decisiones": self._decisiones,
                "rechazos_obsoletos": self._rechazos_obsoletos,
                "habitantes_con_propuesta": len(self._ultima_propuesta),
            }
        )
        return snap

    def recuperar_comunicacion(self) -> None:
        """Intenta recuperar la comunicación con CE.

        Es llamado por el heartbeat cuando detecta `comunicacion_obsoleta`:
        acelera el circuit breaker a medio abierto para que el emisor probe
        si CE volvió a estar disponible.
        """
        self._adapter.recuperar_comunicacion()

    def cerrar(self) -> None:
        self._adapter.cerrar()


def math_hypot(dx: float, dy: float) -> float:
    import math

    return math.hypot(dx, dy)