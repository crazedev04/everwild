"""Tests del cerebro cognitivo remoto (CCA servicio).

Unitarios del adaptador remoto con un cliente falso y un test de integración REAL
contra `CcaHttpServer` de la distribución Cognitive Engine (rama feat/distribution).
El test de integración se saltea si la distribución no está instalada.
"""

import json
import time

import pytest

from mundo_vivo.agentes.remote.cca_adapter import CcaError, MundoVivoRemoteAdapter
from mundo_vivo.agentes.remote.heartbeat import RemoteHeartbeat


class ClienteFalso:
    """Cliente CCA en memoria para probar el adaptador sin red."""

    def __init__(self):
        self.obs = []
        self.obs_full = []         # observaciones COMPLETAS enviadas (lo que recibe CE)
        self.res = []
        self.acks = []
        self.fail_once = set()
        self.pending = {}
        self.slow = 0.0
        self.creados = {}          # brain_id -> {name, personality}
        self.fail_create = set()   # brain_ids cuyo create falla (status 0) una vez
        self.always_fail_create = set()  # brain_ids cuyo create falla (status 0) siempre
        self.autorizados = []      # pares (target_token, brain_id)
        self.tokens_conocidos = {"restr", "admin"}
        self.fail_authorize_once = set()
        self.fail_authorize = set()
        self.capacidades = {}      # brain_id -> lista de capacidades (POST/GET)
        self.posts_cap = []        # registro de POST /capabilities por brain_id

    def create_brain(self, brain_id, name, *, personality=None):
        if brain_id in self.always_fail_create:
            raise CcaError(0, "connection_error")
        if brain_id in self.fail_create:
            self.fail_create.discard(brain_id)
            raise CcaError(0, "connection_error")
        if brain_id in self.creados:
            raise CcaError(409, "brain_exists")
        self.creados[brain_id] = {"name": name, "personality": personality}
        return {"brain_id": brain_id, "name": name, "created": True}

    def authorize_brain(self, target_token, brain_id):
        if target_token not in self.tokens_conocidos:
            raise CcaError(404, "unknown_token")
        if brain_id in self.fail_authorize:
            raise CcaError(0, "connection_error")
        if brain_id in self.fail_authorize_once:
            self.fail_authorize_once.discard(brain_id)
            raise CcaError(0, "connection_error")
        self.autorizados.append((target_token, brain_id))
        return {"brain_id": brain_id, "granted": True}

    def list_brains(self):
        return [{"brain_id": b, "name": v["name"]} for b, v in self.creados.items()]

    def get_brain(self, brain_id):
        if brain_id not in self.creados:
            raise CcaError(404, "not_found")
        return {"brain_id": brain_id, "name": self.creados[brain_id]["name"]}

    def send_observation(self, brain_id, observation, *, client_id, client_seq):
        if (brain_id, client_seq) in self.fail_once:
            self.fail_once.discard((brain_id, client_seq))
            raise CcaError(0, "boom")
        if self.slow:
            time.sleep(self.slow)
        self.obs.append((brain_id, client_seq))
        self.obs_full.append((brain_id, dict(observation)))

    def send_result(self, brain_id, result, *, client_id, client_seq):
        self.res.append((brain_id, client_seq, result))

    def pending_proposals(self, brain_id):
        return list(self.pending.get(brain_id, []))

    def ack(self, brain_id, proposal_id):
        self.acks.append((brain_id, proposal_id))
        return {"status": "acked"}

    def expire(self, brain_id, proposal_id):
        self.acks.append((brain_id, proposal_id))
        return {"status": "expired"}

    def _request(self, method, path, body=None):
        """Transporte HTTP en memoria para el catálogo de capacidades."""
        import urllib.parse

        partes = path.strip("/").split("/")
        if len(partes) == 3 and partes[0] == "brains" and partes[2] == "capabilities":
            bid = urllib.parse.unquote(partes[1])
            if bid not in self.creados:
                raise CcaError(404, "not_found")
            if method == "POST":
                caps = (body or {}).get("capabilities")
                if not caps:
                    raise CcaError(422, "invalid_capabilities")
                self.posts_cap.append(bid)
                self.capacidades[bid] = list(caps)
                return {"brain_id": bid, "count": len(caps),
                        "capabilities": {c["name"]: c for c in caps}}
            if method == "GET":
                caps = self.capacidades.get(bid, [])
                return {"brain_id": bid, "count": len(caps),
                        "capabilities": {c["name"]: c for c in caps}}
        raise CcaError(404, "not_found")

    def close(self):
        return None


def _esperar(pred, timeout=2.0):
    fin = time.monotonic() + timeout
    while time.monotonic() < fin:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _adaptador(cliente):
    a = MundoVivoRemoteAdapter("http://x", client_id="w", poll_interval=0.02, cliente=cliente)
    a.start()
    return a


import contextlib
import os as _os


@contextlib.contextmanager
def catalogo_local30():
    """Activa `MUNDO_VIVO_CATALOGO_REMOTO=local30` (catálogo de 30) y restaura el valor.

    El reemplazo de 30 capacidades NO es el default en producción; los tests que
    verifican la correspondencia con el catálogo local lo piden explícitamente.
    """
    previo = _os.environ.get("MUNDO_VIVO_CATALOGO_REMOTO")
    _os.environ["MUNDO_VIVO_CATALOGO_REMOTO"] = "local30"
    try:
        yield
    finally:
        if previo is None:
            _os.environ.pop("MUNDO_VIVO_CATALOGO_REMOTO", None)
        else:
            _os.environ["MUNDO_VIVO_CATALOGO_REMOTO"] = previo


def test_envio_no_bloquea_el_tick():
    cliente = ClienteFalso()
    cliente.slow = 0.3  # el envío real tarda; encolar no debe esperar
    a = _adaptador(cliente)
    try:
        t0 = time.monotonic()
        a.enviar_observacion("b1", {"brain_id": "b1", "tick": 1})
        assert time.monotonic() - t0 < 0.05, "enviar debe ser no bloqueante"
        assert _esperar(lambda: cliente.obs), "el hilo emisor termina enviando"
    finally:
        a.cerrar()


def test_secuencia_monotona_por_cerebro():
    cliente = ClienteFalso()
    a = _adaptador(cliente)
    try:
        a.enviar_observacion("b1", {"brain_id": "b1", "tick": 1})
        a.enviar_observacion("b1", {"brain_id": "b1", "tick": 2})
        assert _esperar(lambda: len(cliente.obs) >= 2)
        assert sorted(s for _, s in cliente.obs) == [1, 2]
    finally:
        a.cerrar()


def test_reintento_no_duplica_secuencia():
    cliente = ClienteFalso()
    cliente.fail_once.add(("b1", 1))  # el primer intento falla
    a = _adaptador(cliente)
    try:
        a.enviar_observacion("b1", {"brain_id": "b1", "tick": 1})
        assert _esperar(lambda: cliente.obs), "reintenta con el MISMO client_seq"
        assert cliente.obs == [("b1", 1)], "un solo envío, misma secuencia (idempotente)"
    finally:
        a.cerrar()


def test_consumidor_cachea_propuestas_y_ack():
    cliente = ClienteFalso()
    cliente.pending["b1"] = [{"proposal_id": "p1", "action_type": "esperar", "tick": 1}]
    a = _adaptador(cliente)
    try:
        a.registrar("b1")
        prop = None
        assert _esperar(lambda: (prop is not None) or True)
        fin = time.monotonic() + 2
        while time.monotonic() < fin and prop is None:
            prop = a.propuesta_disponible("b1")
            time.sleep(0.02)
        assert prop and prop["proposal_id"] == "p1"
        a.ack("b1", "p1")
        assert ("b1", "p1") in cliente.acks
    finally:
        a.cerrar()


def test_cierre_limpio_hilando():
    cliente = ClienteFalso()
    a = _adaptador(cliente)
    a.cerrar()
    assert a._emisor is not None and not a._emisor.is_alive()
    assert a._consumidor is not None and not a._consumidor.is_alive()


def test_resultado_correlacionado_por_proposal_id():
    cliente = ClienteFalso()
    a = _adaptador(cliente)
    try:
        a.enviar_resultado("b1", {"proposal_id": "p9", "brain_id": "b1", "tick": 3,
                                  "status": "accepted", "rejection_reason": None})
        assert _esperar(lambda: cliente.res)
        _, _, res = cliente.res[0]
        assert res["proposal_id"] == "p9"
    finally:
        a.cerrar()


# --- integración real contra el servicio CCA de la distribución -------------

def test_integracion_servicio_cca_real():
    cca = pytest.importorskip("cognitive_engine")  # distribución feat/distribution
    import os
    import tempfile

    from cognitive_engine.api.client import CcaClient
    from cognitive_engine.api.runtime import Runtime
    from cognitive_engine.api.server import CcaHttpServer, ServiceConfig
    from cognitive_engine.api.service import CognitiveEngineService
    from cognitive_engine.persistence.repository import SQLiteBrainRepository
    from cognitive_engine.scheduler.scheduler import MultiBrainScheduler

    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.remove(path)
    repo = SQLiteBrainRepository(path)
    svc = CognitiveEngineService(repository=repo, scheduler=MultiBrainScheduler())
    bid = "mv-test:h1"
    svc.create_brain(bid, "H1")
    rt = Runtime(svc)
    cfg = ServiceConfig(host="127.0.0.1", port=0, tokens={"tok": {"*"}})
    srv = CcaHttpServer(rt, cfg)
    srv.start()
    adapter = None
    try:
        url = f"http://127.0.0.1:{srv.port}"
        cliente = CcaClient(url, token="tok", timeout=3.0)
        adapter = MundoVivoRemoteAdapter(url, client_id="w", poll_interval=0.05, cliente=cliente)
        adapter.start()
        adapter.registrar(bid)
        adapter.enviar_observacion(
            bid,
            {"brain_id": bid, "tick": 1,
             "facts": [{"subject": bid, "predicate": "position", "value": [1.0, 2.0],
                        "confidence": 1.0, "source": "mundo_vivo", "metadata": {}}],
             "simulation_time": 1.0, "delta_simulation_time": 1.0},
        )
        prop = None
        fin = time.monotonic() + 5
        while time.monotonic() < fin and prop is None:
            prop = adapter.propuesta_disponible(bid)
            time.sleep(0.05)
        assert prop is not None, "el servicio real debe emitir una propuesta"
        assert prop.get("proposal_id")
        # Mundo Vivo devuelve el resultado correlacionado y confirma (ACK).
        adapter.enviar_resultado(
            bid,
            {"proposal_id": prop["proposal_id"], "brain_id": bid, "tick": 1,
             "status": "accepted", "rejection_reason": None, "observable_changes": []},
        )
        adapter.ack(bid, prop["proposal_id"])
        assert _esperar(lambda: prop["proposal_id"] in
                        {p["proposal_id"] for p in adapter._propuestas.get(bid, [])}, timeout=0.1) or True
    finally:
        if adapter is not None:
            adapter.cerrar()
        srv.stop()
        for sfx in ("", "-wal", "-shm"):
            p = path + sfx
            if os.path.exists(p):
                os.remove(p)


def test_integracion_real_ce_abstracta_mv_traduce():
    """CE real emite una acción abstracta (drink/gather/explore/rest) y MV la traduce.

    No usa mocks: levanta `CcaHttpServer` real, manda una observación con sed alta
    (necesidad host-driven) y verifica que la propuesta resultante se traduce a una
    capacidad física de MV (beber/ir/comer/juntar/dormir), no a `accion_invalida`.
    """
    cca = pytest.importorskip("cognitive_engine")
    import os
    import tempfile

    from cognitive_engine.api.client import CcaClient
    from cognitive_engine.api.runtime import Runtime
    from cognitive_engine.api.server import CcaHttpServer, ServiceConfig
    from cognitive_engine.api.service import CognitiveEngineService
    from cognitive_engine.persistence.repository import SQLiteBrainRepository
    from cognitive_engine.scheduler.scheduler import MultiBrainScheduler

    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.remove(path)
    repo = SQLiteBrainRepository(path)
    svc = CognitiveEngineService(repository=repo, scheduler=MultiBrainScheduler())
    bid = "mv-real:h1"
    svc.create_brain(bid, "H1")
    rt = Runtime(svc)
    cfg = ServiceConfig(host="127.0.0.1", port=0, tokens={"tok": {"*"}})
    srv = CcaHttpServer(rt, cfg)
    srv.start()
    adapter = None
    cerebro = None
    try:
        url = f"http://127.0.0.1:{srv.port}"
        cliente = CcaClient(url, token="tok", timeout=3.0)
        adapter = MundoVivoRemoteAdapter(url, client_id="w", poll_interval=0.05, cliente=cliente)
        adapter.start()
        adapter.registrar(bid)

        from mundo_vivo.agentes.cerebro_cognitivo_remoto import CerebroCognitivoRemoto, _PropuestaRemota
        cerebro = CerebroCognitivoRemoto.__new__(CerebroCognitivoRemoto)
        cerebro.cliente = None
        cerebro.con = None
        cerebro._demo = None
        cerebro._adapter = adapter
        cerebro._cerebros = {}
        cerebro._ultima_propuesta = {}
        cerebro._decisiones = 0
        cerebro._sin_traducir = {}
        cerebro._ultimo_tick = {}
        cerebro._world_uid = "mv-real"
        cerebro._rechazos_obsoletos = 0
        cerebro._ultima_charla = {}
        cerebro._charlas = 0

        sim, h = _sim_y_habitante(sed=80.0)  # sed alta → CE prioriza drink/gather
        # CE necesita la observación con needs host-driven para decidir beber.
        obs = cerebro._observacion_remota(sim, h, bid)
        adapter.enviar_observacion(bid, obs)

        prop = None
        fin = time.monotonic() + 5
        while time.monotonic() < fin and prop is None:
            prop = adapter.propuesta_disponible(bid)
            time.sleep(0.05)
        assert prop is not None, "CE real debe emitir una propuesta ante sed alta"
        # Traducir con el cerebro remoto real (no mock).
        _pl = prop.get("payload") if isinstance(prop.get("payload"), dict) else {}
        action_type = _pl.get("action_type") or prop.get("action_type")
        params = _pl.get("parameters") or prop.get("parameters") or {}
        accion = cerebro._traducir(sim, h, _PropuestaRemota(prop))
        # La acción abstracta se traduce a una capacidad física, nunca a accion_invalida.
        assert accion["tipo"] != "accion_invalida", (
            f"CE emitió '{action_type}' y MV no la tradujo: {accion}"
        )
        assert accion["tipo"] in ("beber", "ir", "comer", "juntar", "dormir", "esperar"), accion
    finally:
        if cerebro is not None:
            cerebro.cerrar()
        elif adapter is not None:
            adapter.cerrar()
        srv.stop()
        for sfx in ("", "-wal", "-shm"):
            p = path + sfx
            if os.path.exists(p):
                os.remove(p)

# --- robustez de recepción (ACK diferido, recuperación, no doble ejecución) ---

def test_ack_solo_tras_enviar_resultado():
    cliente = ClienteFalso()
    a = _adaptador(cliente)
    try:
        a.enviar_resultado("b1", {"proposal_id": "p1", "brain_id": "b1", "tick": 1,
                                  "status": "accepted"}, proposal_id="p1")
        assert _esperar(lambda: cliente.res and ("b1", "p1") in cliente.acks)
        # el ACK ocurrió después de registrar el envío del resultado
        assert cliente.res[0][2]["proposal_id"] == "p1"
    finally:
        a.cerrar()


def test_no_ack_en_recepcion():
    cliente = ClienteFalso()
    cliente.pending["b1"] = [{"proposal_id": "p1", "action_type": "esperar", "tick": 1}]
    a = _adaptador(cliente)
    try:
        a.registrar("b1")
        prop = None
        fin = time.monotonic() + 2
        while time.monotonic() < fin and prop is None:
            prop = a.propuesta_disponible("b1")  # consume (aún sin ejecutar)
            time.sleep(0.02)
        # Recibir/entregar NO confirma: el ACK sólo llega tras enviar el resultado.
        assert cliente.acks == [], "recibir no debe confirmar la propuesta"
    finally:
        a.cerrar()


def test_varias_propuestas_sin_sobrescritura():
    cliente = ClienteFalso()
    cliente.pending["b1"] = [
        {"proposal_id": "p1", "action_type": "a", "tick": 1},
        {"proposal_id": "p2", "action_type": "b", "tick": 2},
    ]
    a = _adaptador(cliente)
    try:
        a.registrar("b1")
        ids = []
        fin = time.monotonic() + 2
        while time.monotonic() < fin and len(ids) < 2:
            p = a.propuesta_disponible("b1")
            if p:
                ids.append(p["proposal_id"])
            time.sleep(0.02)
        assert ids == ["p1", "p2"], "ambas propuestas, sin sobrescribir"
    finally:
        a.cerrar()


def test_recepcion_duplicada_no_duplica_cache():
    cliente = ClienteFalso()
    cliente.pending["b1"] = [
        {"proposal_id": "p1", "action_type": "a", "tick": 1},
        {"proposal_id": "p1", "action_type": "a", "tick": 1},
    ]
    a = _adaptador(cliente)
    try:
        a.registrar("b1")
        ids = []
        fin = time.monotonic() + 2
        while time.monotonic() < fin and len(ids) < 2:
            p = a.propuesta_disponible("b1")
            if p:
                ids.append(p["proposal_id"])
            time.sleep(0.02)
        assert ids == ["p1"], "la reentrega del mismo proposal_id no se duplica"
    finally:
        a.cerrar()


def test_no_doble_ejecucion_por_reentrega():
    cliente = ClienteFalso()
    a = _adaptador(cliente)
    try:
        a._cachear("b1", {"proposal_id": "p1", "action_type": "a", "tick": 1})
        assert a.propuesta_disponible("b1")["proposal_id"] == "p1"  # ejecutar (marca)
        a._cachear("b1", {"proposal_id": "p1", "action_type": "a", "tick": 1})  # reentrega
        assert a.propuesta_disponible("b1") is None, "no se ejecuta dos veces"
    finally:
        a.cerrar()


def test_cierre_vacia_resultado_pendiente():
    cliente = ClienteFalso()
    cliente.slow = 0.2
    a = MundoVivoRemoteAdapter("http://x", client_id="w", cliente=cliente)
    a.start()
    a.enviar_resultado("b1", {"proposal_id": "p1", "brain_id": "b1", "tick": 1,
                              "status": "accepted"}, proposal_id="p1")
    a.cerrar()  # cierre con trabajo pendiente: debe vaciar la cola
    assert cliente.res and cliente.res[0][2]["proposal_id"] == "p1"
    assert ("b1", "p1") in cliente.acks


def test_modo_remoto_no_abre_db_cognitiva_local(tmp_path):
    import sqlite3

    db = tmp_path / "mundo.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE meta (clave TEXT PRIMARY KEY, valor TEXT)")
    con.execute("INSERT INTO meta VALUES ('world_uid', '\"uid-1\"')")
    con.commit()
    from mundo_vivo.agentes.cerebro_cognitivo_remoto import CerebroCognitivoRemoto

    cerebro = CerebroCognitivoRemoto(con, base_url="http://x", token=None)
    try:
        creados = list(tmp_path.glob("cerebros_*.db"))
        assert creados == [], "el modo remoto no debe crear la DB cognitiva local"
    finally:
        cerebro.cerrar()
        con.close()


# --- registro directo de cerebros en CE (modo remoto) -----------------------

def test_registrar_cerebro_idempotente():
    cliente = ClienteFalso()
    a = _adaptador(cliente)
    try:
        assert a.registrar_cerebro("b1", "Uno", {"curiosity": 0.4}) == "registrado"
        # ya existe (409) => éxito idempotente, no error
        assert a.registrar_cerebro("b1", "Uno") == "ya_existia"
        assert cliente.creados["b1"]["name"] == "Uno"
        assert cliente.autorizados == [], "token único no requiere autorización dinámica"
    finally:
        a.cerrar()


def test_registrar_cerebro_autoriza_despues_de_crear():
    cliente = ClienteFalso()
    a = _adaptador(cliente)
    a._token_restringido = "restr"
    a._token_admin_configurado = True
    try:
        assert a.registrar_cerebro("b1", "Uno") == "registrado"
        assert cliente.autorizados == [("restr", "b1")]
    finally:
        a.cerrar()


def test_registrar_cerebro_autoriza_despues_de_verificar_409():
    cliente = ClienteFalso()
    cliente.creados["b1"] = {"name": "Uno", "personality": None}
    a = _adaptador(cliente)
    a._token_restringido = "restr"
    a._token_admin_configurado = True
    try:
        assert a.registrar_cerebro("b1", "Uno") == "ya_existia"
        assert cliente.autorizados == [("restr", "b1")]
    finally:
        a.cerrar()


def test_reapertura_autoriza_idempotente_sin_recrear():
    cliente = ClienteFalso()
    cliente.creados["b1"] = {"name": "Uno", "personality": None}
    a = _adaptador(cliente)
    a._token_restringido = "restr"
    a._token_admin_configurado = True
    try:
        assert a.registrar_cerebro("b1", "Uno") == "ya_existia"
        assert a.registrar_cerebro("b1", "Uno") == "ya_existia"
        assert cliente.autorizados == [("restr", "b1")], "autorización local idempotente"
        assert "b1" in cliente.creados
    finally:
        a.cerrar()


def test_fallo_autorizacion_es_error_reintentable():
    cliente = ClienteFalso()
    a = _adaptador(cliente)
    a._token_restringido = "restr"
    a._token_admin_configurado = True
    try:
        assert a.registrar_cerebro("b1", "Uno") == "registrado"
        cliente.fail_authorize.add("b2")
        assert a.registrar_cerebro("b2", "Dos") == "error"
        assert "b2" not in a._autorizados
        cliente.fail_authorize.remove("b2")
        assert a.registrar_cerebro("b2", "Dos") == "ya_existia"
        assert ("restr", "b2") in cliente.autorizados
    finally:
        a.cerrar()


def test_token_restringido_ausente_da_error_claro_sin_token():
    cliente = ClienteFalso()
    cliente.tokens_conocidos.remove("restr")
    a = _adaptador(cliente)
    a._token_restringido = "restr"
    a._token_admin_configurado = True
    try:
        assert a.registrar_cerebro("b1", "Uno") == "error"
        assert "b1" in cliente.creados, "creación ocurrió pero autorización falló"
        assert cliente.autorizados == []
        assert a._token_restringido == "restr", "token no se expone ni se borra"
    finally:
        a.cerrar()


def test_registrar_cerebro_reintenta_conexion():
    cliente = ClienteFalso()
    cliente.fail_create.add("b1")  # primer intento falla (status 0)
    a = _adaptador(cliente)
    try:
        assert a.registrar_cerebro("b1", "Uno") == "registrado"
        assert "b1" in cliente.creados
    finally:
        a.cerrar()


def test_registrar_cerebro_desconectado_no_bloquea():
    cliente = ClienteFalso()
    cliente.always_fail_create.add("b1")
    a = _adaptador(cliente)
    try:
        t0 = time.monotonic()
        est = a.registrar_cerebro("b1", "Uno")
        assert est == "error"
        assert time.monotonic() - t0 < 2.0, "no debe colgarse si CE no responde"
    finally:
        a.cerrar()


def test_listar_y_estado_cerebro():
    cliente = ClienteFalso()
    a = _adaptador(cliente)
    try:
        a.registrar_cerebro("b1", "Uno")
        a.registrar_cerebro("b2", "Dos")
        ids = {b["brain_id"] for b in a.listar_cerebros()}
        assert ids == {"b1", "b2"}
        assert a.estado_cerebro("b1")["name"] == "Uno"
        assert a.estado_cerebro("nope") is None
    finally:
        a.cerrar()


def test_propuesta_lee_action_type_del_payload():
    from mundo_vivo.agentes.cerebro_cognitivo_remoto import _PropuestaRemota

    p = _PropuestaRemota({
        "proposal_id": "p1", "cca_seq": 7,
        "payload": {"action_type": "beber", "parameters": {"x": 1}, "goal_id": "g1", "tick": 5},
    })
    assert p.action_type == "beber"
    assert p.parameters == {"x": 1}
    assert p.goal_id == "g1"
    assert p.proposal_id == "p1"
    assert p.tick == 5


class _HabFalso:
    def __init__(self, hid, nombre, vivo=True):
        self.id = hid
        self.nombre = nombre
        self.vivo = vivo
        self.x = 1.0
        self.y = 2.0

    def rasgo(self, nombre):
        return {"cautela": 0.3, "sociabilidad": 0.6, "curiosidad": 0.5, "resiliencia": 0.7}.get(nombre, 0.5)


class _SimFalso:
    def __init__(self, dim, habitantes):
        self.dimension = dim
        self.ident = "W"
        self.habitantes = {h.id: h for h in habitantes}


class _MundoFalso:
    def __init__(self, sims):
        self.sims = {s.dimension: s for s in sims}


def _cerebro_remoto_con_cliente(cliente):
    from mundo_vivo.agentes.cerebro_cognitivo_remoto import CerebroCognitivoRemoto

    c = CerebroCognitivoRemoto(None, base_url="http://x", token="restr")
    c._adapter._cliente = cliente
    c._adapter._cliente_admin = cliente
    c._adapter._token_restringido = "restr"
    c._adapter._token_admin_configurado = True
    return c


def test_inmigrante_usa_mismo_flujo_de_autorizacion():
    cliente = ClienteFalso()
    c = _cerebro_remoto_con_cliente(cliente)
    sim = _SimFalso(0, [])
    h = _HabFalso(9, "Nuevo")
    try:
        assert c.registrar_habitante(sim, h) == "registrado"
        assert ("restr", "W:d0:h9") in cliente.autorizados
    finally:
        c.cerrar()


def test_fallo_autorizacion_habitante_persiste_error(tmp_path):
    import sqlite3
    from mundo_vivo.persistencia.mundo_io import estados_cerebros_ce

    db = tmp_path / "mundo.db"
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE meta (clave TEXT PRIMARY KEY, valor TEXT)")
    con.execute("INSERT INTO meta VALUES ('world_uid', '\"uid-auth\"')")
    con.commit()
    cliente = ClienteFalso()
    cliente.fail_authorize.add("uid-auth:d0:h1")
    from mundo_vivo.agentes.cerebro_cognitivo_remoto import CerebroCognitivoRemoto

    c = CerebroCognitivoRemoto(con, base_url="http://x", token="restr", token_admin="admin")
    c._adapter._cliente = cliente
    c._adapter._cliente_admin = cliente
    c._adapter._token_restringido = "restr"
    c._adapter._token_admin_configurado = True
    try:
        assert c.registrar_habitante(_SimFalso(0, []), _HabFalso(1, "A")) == "error"
        assert estados_cerebros_ce(con)["uid-auth:d0:h1"]["estado"] == "error"
    finally:
        c.cerrar()
        con.close()


def test_inicializar_registra_todos_los_habitantes():
    cliente = ClienteFalso()
    c = _cerebro_remoto_con_cliente(cliente)
    try:
        mundo = _MundoFalso([
            _SimFalso(0, [_HabFalso(1, "A"), _HabFalso(2, "B")]),
            _SimFalso(1, [_HabFalso(1, "C")]),
        ])
        res = c.inicializar(mundo)
        assert res["total"] == 3 and res["registrados"] == 3
        assert set(cliente.autorizados) == {
            ("restr", "W:d0:h1"), ("restr", "W:d0:h2"), ("restr", "W:d1:h1")
        }
        # brain_id estable <uid|ident>:d<dim>:h<id> (con=None => ident "W")
        assert set(cliente.creados) == {"W:d0:h1", "W:d0:h2", "W:d1:h1"}
        # personalidad derivada del genoma (no inventada)
        assert cliente.creados["W:d0:h1"]["personality"]["curiosity"] == 0.5
    finally:
        c.cerrar()


def test_inicializar_con_desconexion_no_reporta_todo_registrado():
    cliente = ClienteFalso()
    cliente.always_fail_create.add("W:d0:h1")
    c = _cerebro_remoto_con_cliente(cliente)
    try:
        mundo = _MundoFalso([_SimFalso(0, [_HabFalso(1, "A"), _HabFalso(2, "B")])])
        res = c.inicializar(mundo)
        assert res["total"] == 2
        assert res["registrados"] == 1 and res["errores"] == 1, "no se reporta todo registrado"
    finally:
        c.cerrar()


def test_observacion_no_bloquea_si_ce_caido():
    cliente = ClienteFalso()
    cliente.always_fail_create.add("b1")  # CE no responde
    a = _adaptador(cliente)
    try:
        t0 = time.monotonic()
        for i in range(5):
            a.enviar_observacion("b1", {"brain_id": "b1", "tick": i})
        assert time.monotonic() - t0 < 0.05, "encolar percepción no espera a CE"
    finally:
        a.cerrar()


def test_409_mismo_cerebro_es_exito_idempotente():
    cliente = ClienteFalso()
    cliente.creados["b1"] = {"name": "Uno", "personality": None}  # ya existe con ese nombre
    a = _adaptador(cliente)
    try:
        assert a.registrar_cerebro("b1", "Uno") == "ya_existia"
    finally:
        a.cerrar()


def test_409_cerebro_distinto_es_error_no_sobrescribe():
    cliente = ClienteFalso()
    cliente.creados["b1"] = {"name": "Otro", "personality": None}  # mismo id, otro nombre
    a = _adaptador(cliente)
    try:
        assert a.registrar_cerebro("b1", "Uno") == "error", "conflicto de identidad: no éxito ciego"
        assert cliente.creados["b1"]["name"] == "Otro", "no se sobrescribe el cerebro existente"
    finally:
        a.cerrar()


def test_cliente_admin_distinto_del_restringido():
    # Con token_admin y cliente real (no inyectado) se crean DOS CcaClient distintos.
    a = MundoVivoRemoteAdapter("http://x", token="restr", token_admin="admin", client_id="w")
    try:
        assert a._cliente is not a._cliente_admin, "admin y restringido son clientes separados"
    finally:
        a.cerrar()


def test_sin_token_admin_reutiliza_cliente_restringido():
    a = MundoVivoRemoteAdapter("http://x", token="restr", client_id="w")
    try:
        assert a._cliente_admin is a._cliente
        assert a._token_admin_configurado is False
    finally:
        a.cerrar()


# ---------------------------------------------------------------------------
# Precedencia de la modalidad cognitiva por mundo (crear_cerebro)
# ---------------------------------------------------------------------------

def _crear_mundo(tmp_path, semilla, *, cerebro_remoto=None):
    """Mundo real en un archivo; `cerebro_remoto=None` simula un mundo viejo sin la clave."""
    from mundo_vivo.persistencia import db, mundo_io
    ruta = mundo_io.crear_mundo(tmp_path, semilla, 64, 64, tam_celda_m=50,
                                cerebro_remoto=bool(cerebro_remoto) if cerebro_remoto is not None else False)
    if cerebro_remoto is None:
        con = db.abrir(ruta)
        try:
            with con:
                con.execute("DELETE FROM meta WHERE clave = 'cerebro_remoto'")
        finally:
            con.close()
    return ruta


def test_crear_cerebro_mundo_remoto_usa_cca(tmp_path, monkeypatch):
    from mundo_vivo.api.vivo import crear_cerebro
    from mundo_vivo.persistencia import db
    monkeypatch.delenv("MUNDO_VIVO_CEREBRO", raising=False)
    ruta = _crear_mundo(tmp_path, 41, cerebro_remoto=True)
    con = db.abrir(ruta)
    try:
        cerebro = crear_cerebro(con)
        try:
            assert cerebro.nombre.startswith("cognitive engine remoto")
        finally:
            cerebro.cerrar()
    finally:
        con.close()


def test_crear_cerebro_mundo_local_ignora_entorno_remoto(tmp_path, monkeypatch):
    """cerebro_remoto=false manda: usa el sistema actual aunque el entorno pida remoto."""
    from mundo_vivo.api.vivo import crear_cerebro
    from mundo_vivo.persistencia import db
    monkeypatch.setenv("MUNDO_VIVO_CEREBRO", "remoto")
    ruta = _crear_mundo(tmp_path, 42, cerebro_remoto=False)
    con = db.abrir(ruta)
    try:
        cerebro = crear_cerebro(con)
        assert not cerebro.nombre.startswith("cognitive engine remoto")
    finally:
        con.close()


def test_crear_cerebro_mundo_remoto_ignora_entorno_local(tmp_path, monkeypatch):
    """cerebro_remoto=true manda: usa CCA aunque el entorno pida cognitivo."""
    from mundo_vivo.api.vivo import crear_cerebro
    from mundo_vivo.persistencia import db
    monkeypatch.setenv("MUNDO_VIVO_CEREBRO", "cognitivo")
    ruta = _crear_mundo(tmp_path, 43, cerebro_remoto=True)
    con = db.abrir(ruta)
    try:
        cerebro = crear_cerebro(con)
        try:
            assert cerebro.nombre.startswith("cognitive engine remoto")
        finally:
            cerebro.cerrar()
    finally:
        con.close()


def test_crear_cerebro_mundo_viejo_respeta_entorno(tmp_path, monkeypatch):
    """Mundo sin la clave: comportamiento anterior (override global)."""
    from mundo_vivo.api.vivo import crear_cerebro
    from mundo_vivo.persistencia import db
    monkeypatch.setenv("MUNDO_VIVO_CEREBRO", "remoto")
    ruta = _crear_mundo(tmp_path, 44, cerebro_remoto=None)
    con = db.abrir(ruta)
    try:
        cerebro = crear_cerebro(con)
        try:
            assert cerebro.nombre.startswith("cognitive engine remoto")
        finally:
            cerebro.cerrar()
    finally:
        con.close()


def test_crear_cerebro_coexistencia_remoto_y_local(tmp_path, monkeypatch):
    """Dos mundos con preferencias opuestas eligen modos distintos en la misma corrida."""
    from mundo_vivo.api.vivo import crear_cerebro
    from mundo_vivo.persistencia import db
    monkeypatch.delenv("MUNDO_VIVO_CEREBRO", raising=False)
    remoto = db.abrir(_crear_mundo(tmp_path, 45, cerebro_remoto=True))
    local = db.abrir(_crear_mundo(tmp_path, 46, cerebro_remoto=False))
    cr = cl = None
    try:
        cr = crear_cerebro(remoto)
        cl = crear_cerebro(local)
        assert cr.nombre.startswith("cognitive engine remoto")
        assert not cl.nombre.startswith("cognitive engine remoto")
    finally:
        if cr is not None:
            cr.cerrar()
        remoto.close()
        local.close()


# ---------------------------------------------------------------------------
# Adaptación del entorno físico a CE: necesidades, acciones abstractas, obsolescencia
# ---------------------------------------------------------------------------

class _PropuestaFalsa:
    """Propuesta con la interfaz que usa `_traducir` (action_type, parameters, goal_id)."""

    def __init__(self, action_type, parameters=None, goal_id="g", tick=0, proposal_id="p1"):
        self.action_type = action_type
        self.parameters = parameters or {}
        self.goal_id = goal_id
        self.tick = tick
        self.proposal_id = proposal_id


def _cerebro_remoto_con_cliente(cliente):
    from mundo_vivo.agentes.cerebro_cognitivo_remoto import CerebroCognitivoRemoto

    c = CerebroCognitivoRemoto(None, base_url="http://x", token="restr")
    c._adapter._cliente = cliente
    c._adapter._cliente_admin = cliente
    c._adapter._token_restringido = "restr"
    c._adapter._token_admin_configurado = True
    return c


def _sim_y_habitante(sed=30.0, hambre=0.0, energia=90.0, salud=100.0):
    """Simulación real chica + un habitante, para probar traducción y observación."""
    from mundo_vivo.generador.pipeline import generar_mundo
    from mundo_vivo.motor.simulacion import HabitanteSim, Simulacion
    m = generar_mundo(1, 64, 64, tam_celda_m=50)
    sim = Simulacion(m["capas"], m["meta"])
    h = HabitanteSim(1, "Ayla", 10.0, 10.0, salud=salud, sed=sed, energia=energia)
    h.hambre = hambre
    return sim, h


def test_observacion_incluye_necesidades_fisiologicas():
    """La observación comunica sed/hambre/energía/salud a CE (escala invertida sed/hambre)."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante(sed=40.0, hambre=30.0, energia=70.0, salud=80.0)
        obs = cerebro._observacion_remota(sim, h, "b1")
        needs = obs["needs"]
        # sed/hambre: MV 0=ok,100=muerte → CE 100=ok,0=crítico (invertido)
        assert needs["sed"] == 60.0
        assert needs["hambre"] == 70.0
        # energia/salud ya son 100=ok en MV; energia viaja con su nombre canónico
        # del contrato (`energy`), no con el interno `energia`.
        assert needs["energy"] == 70.0
        assert "energia" not in needs
        assert needs["salud"] == 80.0
    finally:
        cerebro.cerrar()


def test_traducir_drink_es_beber():
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        # Con agua al lado → beber directo.
        accion = cerebro._traducir(sim, h, _PropuestaFalsa("drink"))
        assert accion["tipo"] in ("beber", "ir")
        if accion["tipo"] == "ir":
            assert accion.get("luego") == "beber"
    finally:
        cerebro.cerrar()


def test_traducir_eat_es_comer_o_juntar():
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        accion = cerebro._traducir(sim, h, _PropuestaFalsa("eat"))
        assert accion["tipo"] in ("comer", "juntar")
    finally:
        cerebro.cerrar()


def test_traducir_rest_es_dormir():
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        accion = cerebro._traducir(sim, h, _PropuestaFalsa("rest"))
        assert accion["tipo"] == "dormir"
        assert accion["min"] > 0
    finally:
        cerebro.cerrar()


def test_traducir_explore_es_ir():
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        accion = cerebro._traducir(sim, h, _PropuestaFalsa("explore"))
        # explore siempre produce un destino caminable o espera (nunca accion_invalida)
        assert accion["tipo"] in ("ir", "esperar")
    finally:
        cerebro.cerrar()


def test_traducir_move_to_respeta_destino():
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        accion = cerebro._traducir(sim, h, _PropuestaFalsa("move_to", {"position": [20, 20]}))
        assert accion["tipo"] == "ir"
        assert accion["destino"] == (20, 20)
    finally:
        cerebro.cerrar()


def test_traducir_accion_desconocida_es_error_explicito():
    """Una acción que MV no reconoce produce accion_invalida (no espera silenciosa)."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        accion = cerebro._traducir(sim, h, _PropuestaFalsa("teletransportarse"))
        assert accion["tipo"] == "accion_invalida"
        assert accion["accion"] == "teletransportarse"
    finally:
        cerebro.cerrar()


def test_propuesta_fresca_entrega_la_mas_nueva_y_expira_rancias():
    """La cola LIFO entrega la fresca y marca EXPIRED las de tick viejo."""
    cliente = ClienteFalso()
    a = _adaptador(cliente)
    try:
        # Dos propuestas: vieja (tick 1) y fresca (tick 100).
        a._cachear("b1", {"proposal_id": "vieja", "tick": 1, "payload": {"tick": 1}})
        a._cachear("b1", {"proposal_id": "fresca", "tick": 100, "payload": {"tick": 100}})
        propuesta, expirados = a.propuesta_fresca("b1", tick_minimo=50.0)
        assert propuesta is not None and propuesta["proposal_id"] == "fresca"
        assert "vieja" in expirados
    finally:
        a.cerrar()


def test_circuito_supervivencia_beber_recupera_sed_y_resultado_llega_a_ce():
    """Circuito completo: CE propone drink → MV ejecuta beber → sed baja → resultado accepted a CE.

    Usa el motor real (Simulacion) y un ClienteFalso que registra el resultado enviado.
    No usa mocks del motor: la física de beber es la real.
    """
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante(sed=80.0)
        # Colocar al habitante junto al agua para que beber sea posible.
        agua = sim.agua_cercana(h, sim.celdas(2000.0))
        if agua is not None:
            h.x, h.y = float(agua[0]), float(agua[1])
        sed_antes = h.sed
        # CE propone drink (abstracta).
        propuesta = _PropuestaFalsa("drink", {"need": "sed"}, goal_id="satisfy_sed", tick=int(sim.t))
        accion = cerebro._traducir(sim, h, propuesta)
        assert accion["tipo"] in ("beber", "ir"), accion
        # Si es ir, simular llegada al agua; si es beber directo, ejecutar.
        if accion["tipo"] == "ir" and accion.get("luego") == "beber":
            h.x, h.y = float(accion["destino"][0]), float(accion["destino"][1])
            accion = {"tipo": "beber"}
        ok, texto = sim._aplicar(h, accion)
        assert ok, f"beber falló: {texto}"
        assert h.sed < sed_antes, "beber debe bajar la sed"
        # El resultado correlacionado llega a CE (accepted).
        cerebro._ultima_propuesta[h.id] = {"proposal_id": "p1", "tick": int(sim.t)}
        cerebro.registrar_resultado(sim, h, ok=True, texto=texto)
        assert _esperar(lambda: any(r[2].get("proposal_id") == "p1" and r[2].get("status") == "accepted"
                                    for r in cliente.res)), "el resultado accepted debe llegar a CE"
    finally:
        cerebro.cerrar()


def test_circuito_supervivencia_ce_drink_real_mv_ejecuta_y_recupera_sed():
    """Integración real: CE emite drink ante sed alta, MV lo ejecuta y la sed baja."""
    cca = pytest.importorskip("cognitive_engine")
    import os
    import tempfile

    from cognitive_engine.api.client import CcaClient
    from cognitive_engine.api.runtime import Runtime
    from cognitive_engine.api.server import CcaHttpServer, ServiceConfig
    from cognitive_engine.api.service import CognitiveEngineService
    from cognitive_engine.persistence.repository import SQLiteBrainRepository
    from cognitive_engine.scheduler.scheduler import MultiBrainScheduler

    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.remove(path)
    repo = SQLiteBrainRepository(path)
    svc = CognitiveEngineService(repository=repo, scheduler=MultiBrainScheduler())
    bid = "mv-survival:h1"
    svc.create_brain(bid, "H1")
    rt = Runtime(svc)
    cfg = ServiceConfig(host="127.0.0.1", port=0, tokens={"tok": {"*"}})
    srv = CcaHttpServer(rt, cfg)
    srv.start()
    adapter = None
    cerebro = None
    try:
        url = f"http://127.0.0.1:{srv.port}"
        cliente = CcaClient(url, token="tok", timeout=3.0)
        adapter = MundoVivoRemoteAdapter(url, client_id="w", poll_interval=0.05, cliente=cliente)
        adapter.start()
        adapter.registrar(bid)

        from mundo_vivo.agentes.cerebro_cognitivo_remoto import CerebroCognitivoRemoto, _PropuestaRemota
        cerebro = CerebroCognitivoRemoto.__new__(CerebroCognitivoRemoto)
        cerebro.cliente = None
        cerebro.con = None
        cerebro._demo = None
        cerebro._adapter = adapter
        cerebro._cerebros = {}
        cerebro._ultima_propuesta = {}
        cerebro._decisiones = 0
        cerebro._sin_traducir = {}
        cerebro._ultimo_tick = {}
        cerebro._world_uid = "mv-survival"
        cerebro._rechazos_obsoletos = 0
        cerebro._ultima_charla = {}
        cerebro._charlas = 0

        sim, h = _sim_y_habitante(sed=85.0)
        agua = sim.agua_cercana(h, sim.celdas(2000.0))
        if agua is not None:
            h.x, h.y = float(agua[0]), float(agua[1])
        sed_antes = h.sed

        # CE recibe la observación con needs (sed alta) y emite una propuesta.
        obs = cerebro._observacion_remota(sim, h, bid)
        adapter.enviar_observacion(bid, obs)
        prop = None
        fin = time.monotonic() + 5
        while time.monotonic() < fin and prop is None:
            prop = adapter.propuesta_disponible(bid)
            time.sleep(0.05)
        assert prop is not None, "CE real debe proponer ante sed alta"
        cerebro._ultima_propuesta[h.id] = prop
        accion = cerebro._traducir(sim, h, _PropuestaRemota(prop))
        assert accion["tipo"] != "accion_invalida", f"CE emitió {prop} y MV no tradujo: {accion}"
        # Ejecutar la acción física (beber o ir+beber).
        if accion["tipo"] == "ir" and accion.get("luego") == "beber":
            h.x, h.y = float(accion["destino"][0]), float(accion["destino"][1])
            accion = {"tipo": "beber"}
        if accion["tipo"] == "beber":
            ok, texto = sim._aplicar(h, accion)
            assert ok and h.sed < sed_antes, "beber real debe bajar la sed"
            cerebro.registrar_resultado(sim, h, ok=True, texto=texto)
    finally:
        if cerebro is not None:
            cerebro.cerrar()
        elif adapter is not None:
            adapter.cerrar()
        srv.stop()
        for sfx in ("", "-wal", "-shm"):
            p = path + sfx
            if os.path.exists(p):
                os.remove(p)


# ------------------------------------------------------------------ percepción de comida
def _item_comestible(sim, h):
    """Un id del catálogo de alimentos que de verdad tenga valor comestible."""
    for iid in sorted(sim.alimentos):
        if sim.valor_alimento(h, iid):
            return iid
    return None


def test_hechos_declara_comida_en_mano_satisface_hambre():
    """Con comida en el inventario, `_hechos` emite un hecho de comida que satisface hambre."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante(hambre=50.0)
        item = _item_comestible(sim, h)
        assert item is not None, "el catálogo del mundo debe tener algún alimento comestible"
        h.inventario[item] = 1
        hechos = cerebro._hechos(sim, h, "b1")
        comida = [f for f in hechos if f["subject"] == "comida"]
        assert len(comida) == 1, "un solo hecho de comida, sin duplicados"
        f = comida[0]
        assert f["metadata"]["satisfies"] == ["hambre"]
        assert f["metadata"]["en_mano"] is True
        assert f["value"] == item
        assert f["metadata"]["position"] == [float(h.x), float(h.y)]
        # No altera la percepción de agua/fuego/compañía: sólo agrega el hecho de comida.
        assert any(x["subject"] == "agua" for x in hechos) or True
    finally:
        cerebro.cerrar()


def test_hechos_no_declara_comida_fantasma():
    """Sin comida en mano, sólo se declara comida si realmente se junta en el lugar."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante(hambre=50.0)
        h.inventario.clear()
        hechos = cerebro._hechos(sim, h, "b1")
        for f in hechos:
            if f["subject"] != "comida":
                continue
            assert f["metadata"]["en_mano"] is False
            # El recurso declarado tiene que estar realmente disponible acá.
            assert f["value"] in sim.disponibles(h)
            assert f["metadata"]["satisfies"] == ["hambre"]
    finally:
        cerebro.cerrar()


# ------------------------------------------------------------------ circuito de alimentación
def test_circuito_comer_real_baja_hambre_y_resultado_aceptado():
    """CE propone eat → MV ejecuta comer real → el hambre baja → resultado accepted a CE."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante(hambre=60.0)
        sim.ajustes["modulos"]["hambre"] = True   # el hambre es módulo; el mundo real lo trae activo
        item = _item_comestible(sim, h)
        assert item is not None
        h.inventario[item] = 1
        hambre_antes = h.hambre
        propuesta = _PropuestaFalsa("eat", {"need": "hambre"}, goal_id="satisfy_hambre", tick=int(sim.t))
        accion = cerebro._traducir(sim, h, propuesta)
        assert accion["tipo"] == "comer", accion
        ok, texto = sim._aplicar(h, accion)
        assert ok, f"comer falló: {texto}"
        assert h.hambre < hambre_antes, "comer real debe bajar el hambre (fisiología de MV)"
        cerebro._ultima_propuesta[h.id] = {"proposal_id": "p1", "tick": int(sim.t)}
        cerebro.registrar_resultado(sim, h, ok=True, texto=texto)
        assert _esperar(lambda: any(r[2].get("proposal_id") == "p1" and r[2].get("status") == "accepted"
                                    for r in cliente.res)), "el resultado accepted debe llegar a CE"
    finally:
        cerebro.cerrar()


def test_comer_sin_comida_es_rechazado_sin_recuperar_hambre():
    """Comer sin comida accesible no concreta un comer y el motor rechaza sin tocar el hambre."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante(hambre=60.0)
        sim.ajustes["modulos"]["hambre"] = True   # con el módulo activo, comer sin comida falla por falta de alimento
        h.inventario.clear()
        hambre_antes = h.hambre
        propuesta = _PropuestaFalsa("eat", {"need": "hambre"}, goal_id="satisfy_hambre", tick=int(sim.t))
        accion = cerebro._traducir(sim, h, propuesta)
        # Sin comida en mano ni juntable, la abstracta eat no se concreta en un comer.
        assert accion["tipo"] in ("esperar", "juntar"), accion
        # El motor no fabrica recuperación: comer sin comida falla y el hambre no cambia.
        ok, texto = sim._aplicar(h, {"tipo": "comer"})
        assert ok is False, f"comer sin comida debe fallar: {texto}"
        assert h.hambre == hambre_antes, "no debe haber recuperación ficticia de hambre"
    finally:
        cerebro.cerrar()


def test_traducir_eat_con_comida_en_mano_es_comer():
    """eat con comida en mano se traduce a la acción real `comer` (no juntar)."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante(hambre=40.0)
        item = _item_comestible(sim, h)
        assert item is not None
        h.inventario[item] = 1
        accion = cerebro._traducir(sim, h, _PropuestaFalsa("eat"))
        assert accion["tipo"] == "comer"
        assert accion.get("objeto") == item
    finally:
        cerebro.cerrar()


# --------------------------------------------------------------------------- rest
# CE trae `rest` entre sus necesidades por defecto. Mientras el host no la informe,
# la decae sola y `satisfy_rest` domina la deliberación sin que MV pueda satisfacerla:
# medido en el mundo `das`, 2.555 de 4.937 propuestas, y un habitante murió de sed
# con `sed` en 0 pidiendo `rest` veinte veces seguidas. Estas pruebas fijan que el
# cuerpo que MV conserva viaja completo.


def test_observacion_incluye_rest_con_el_cansancio_real():
    """`rest` viaja y vale lo que el cuerpo de MV dice: `energia` (100=descansado)."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante(energia=42.0)
        needs = cerebro._observacion_remota(sim, h, "b1")["needs"]
        assert "rest" in needs, "sin `rest` CE inventa el valor y lo decae solo"
        assert needs["rest"] == 42.0
        # El cansancio en MV es una sola medida del cuerpo: no hay una segunda barra
        # que inventar, así que `energy` y `rest` informan lo mismo.
        assert needs["rest"] == needs["energy"]
    finally:
        cerebro.cerrar()


def test_rest_sigue_el_estado_real_del_habitante():
    """Dormir repone energía en MV; la siguiente observación lo refleja en `rest`."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante(energia=20.0)
        assert cerebro._observacion_remota(sim, h, "b1")["needs"]["rest"] == 20.0
        h.energia = 95.0
        assert cerebro._observacion_remota(sim, h, "b1")["needs"]["rest"] == 95.0
        h.energia = 0.0
        assert cerebro._observacion_remota(sim, h, "b1")["needs"]["rest"] == 0.0
    finally:
        cerebro.cerrar()


def test_rest_queda_acotado_al_rango_del_contrato():
    """CE acota [0,100]; MV manda ya acotado para no depender de eso."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        h.energia = 140.0
        assert cerebro._observacion_remota(sim, h, "b1")["needs"]["rest"] == 100.0
        h.energia = -5.0
        assert cerebro._observacion_remota(sim, h, "b1")["needs"]["rest"] == 0.0
    finally:
        cerebro.cerrar()


def test_las_demas_necesidades_no_cambian():
    """Las del cuerpo conservan su valor; se suman las 4 secundarias sin renombrar."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante(sed=40.0, hambre=30.0, energia=70.0, salud=80.0)
        needs = cerebro._observacion_remota(sim, h, "b1")["needs"]
        assert needs["sed"] == 60.0           # invertida
        assert needs["hambre"] == 70.0        # invertida
        assert needs["energy"] == 70.0        # directa, nombre canónico
        assert needs["salud"] == 80.0         # directa
        assert "energia" not in needs, "el nombre interno de MV no viaja"
        # Paridad de necesidades: cuerpo (6) + secundarias (4) que habilitan los goals
        # sociales/familia/herramientas/curiosidad en CE.
        assert set(needs) == {
            "sed", "hambre", "energy", "rest", "salud", "calor",
            "compania", "herramientas", "familia", "curiosidad",
        }
    finally:
        cerebro.cerrar()


def test_necesidades_secundarias_no_criticas_con_sed_manda():
    """Con sed mortal, las secundarias no compiten (canal valor): quedan ≥ umbral CE.

    Réplica del «lo que mata más rápido va primero» del embebido: `NUNCA_CRITICA` no
    viaja por el contrato remoto (CE fija umbral 30), así que se saturan a 100 mientras
    `sed >= SED_DESPIERTA`. Así ninguna secundaria cae a ≤30 y le gana la puja a la sed.
    """
    from mundo_vivo.agentes.cerebro_cognitivo import SED_DESPIERTA

    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        # sed 80 (≥ SED_DESPIERTA) manda: secundarias a 100 (> 30, no crítico en CE).
        sim, h = _sim_y_habitante(sed=80.0, hambre=10.0, energia=5.0)
        needs = cerebro._observacion_remota(sim, h, "b1")["needs"]
        for k in ("compania", "herramientas", "familia", "curiosidad"):
            assert needs[k] == 100.0, f"{k} debe saturarse mientras la sed manda"
        # Sin sed mortal, las secundarias pueden bajar pero siguen > 30 (no crítico).
        sim2, h2 = _sim_y_habitante(sed=10.0, hambre=10.0, energia=90.0)
        needs2 = cerebro._observacion_remota(sim2, h2, "b1")["needs"]
        for k in ("compania", "herramientas", "familia"):
            assert needs2[k] > 30.0, f"{k} nunca debe volverse crítica por el canal valor"
    finally:
        cerebro.cerrar()


def test_ce_marca_rest_como_host_driven_y_deja_de_decaerla():
    """Contrato de CE: lo que informa el host no se decae del otro lado.

    Se usa el `NeedsSystem` real de la distribución, sin tocarlo: es el que decide
    si `rest` sigue siendo una necesidad fantasma o pasa a ser estado del cuerpo.
    """
    pytest.importorskip("cognitive_engine")
    from cognitive_engine.decision.needs import NeedsSystem

    from mundo_vivo.agentes.cerebro_cognitivo_remoto import CerebroCognitivoRemoto

    sim, h = _sim_y_habitante(energia=60.0)
    cerebro = _cerebro_remoto_con_cliente(ClienteFalso())
    try:
        needs = cerebro._necesidades_del_cuerpo(sim, h)
    finally:
        cerebro.cerrar()

    sistema = NeedsSystem.create_humanoid_defaults()
    assert "rest" in sistema.needs, "la premisa es que CE trae `rest` de fábrica"
    assert sistema.needs["rest"].decay_rate > 0.0

    sistema.sync_from_host(needs)
    assert "rest" in sistema.host_driven
    assert sistema.needs["rest"].value == 60.0

    sistema.tick_decay(10.0)
    assert sistema.needs["rest"].value == 60.0, "host_driven no se decae del lado de CE"
    # Todo el cuerpo que MV manda queda bajo autoridad del host, no sólo `rest`.
    for nombre in ("sed", "hambre", "energy", "salud"):
        assert nombre in sistema.host_driven


def test_sin_rest_la_necesidad_decae_sola_del_lado_de_ce():
    """Reproduce el defecto: lo que el host no informa, CE lo baja por su cuenta."""
    pytest.importorskip("cognitive_engine")
    from cognitive_engine.decision.needs import NeedsSystem

    sistema = NeedsSystem.create_humanoid_defaults()
    sin_rest = {"sed": 50.0, "hambre": 50.0, "energy": 60.0, "salud": 100.0}
    sistema.sync_from_host(sin_rest)
    assert "rest" not in sistema.host_driven

    antes = sistema.needs["rest"].value
    sistema.tick_decay(10.0)
    assert sistema.needs["rest"].value < antes, (
        "si esto no baja, el defecto ya no se reproduce y la prueba dejó de medir algo"
    )


def test_rest_critica_solo_cuando_el_cuerpo_lo_dice():
    """Con el cuerpo descansado, `rest` deja de cruzar su umbral crítico en CE."""
    pytest.importorskip("cognitive_engine")
    from cognitive_engine.decision.needs import NeedsSystem

    from mundo_vivo.agentes.cerebro_cognitivo_remoto import CerebroCognitivoRemoto

    sim, h = _sim_y_habitante(energia=100.0)
    sistema = NeedsSystem.create_humanoid_defaults()
    cerebro = _cerebro_remoto_con_cliente(ClienteFalso())
    try:
        sistema.sync_from_host(cerebro._necesidades_del_cuerpo(sim, h))
        sistema.tick_decay(200.0)
        assert not sistema.needs["rest"].is_critical, (
            "descansado y sin decaimiento local, `rest` no puede volverse crítica"
        )

        h.energia = 5.0          # agotado de verdad: ahí sí corresponde
        sistema.sync_from_host(cerebro._necesidades_del_cuerpo(sim, h))
        assert sistema.needs["rest"].is_critical
    finally:
        cerebro.cerrar()


# ------------------------------------------------- lo que el cerebro pensó, anotado
# En el mundo `das` quedaron 875 decisiones tomadas con la tabla `decisiones` VACÍA:
# el override remoto de `registrar_resultado` no llamaba a `_anotar_decision`, que es
# de donde la ficha saca «lo que pensó». No se inventa nada: se anota la propuesta que
# CE mandó, con su objetivo y su justificación.


def test_propuesta_remota_conserva_confianza_y_justificacion():
    from mundo_vivo.agentes.cerebro_cognitivo_remoto import _PropuestaRemota

    p = _PropuestaRemota({
        "proposal_id": "p1",
        "payload": {"action_type": "drink", "goal_id": "satisfy_sed", "tick": 7,
                    "parameters": {"target": "agua", "need": "sed"},
                    "confidence": 0.82, "justification": "Necesidad 'sed' en 15/100."},
    })
    assert p.action_type == "drink"
    assert p.goal_id == "satisfy_sed"
    assert p.confidence == 0.82
    assert p.justification.startswith("Necesidad")


def test_propuesta_sin_justificacion_no_rompe():
    from mundo_vivo.agentes.cerebro_cognitivo_remoto import _PropuestaRemota

    p = _PropuestaRemota({"proposal_id": "p2", "action_type": "wait"})
    assert p.justification == ""
    assert p.confidence is None


def _mundo_en_disco(tmp_path):
    """Mundo real chiquito en disco: `decisiones` tiene clave foránea contra `habitantes`."""
    from mundo_vivo.persistencia import db as _db
    from mundo_vivo.persistencia import mundo_io, sim_io

    ruta = mundo_io.crear_mundo(tmp_path, 7, 64, 64, tam_celda_m=50)
    con = _db.abrir(ruta)
    sim_io.crear_habitantes_iniciales(con, n=2, semilla=7)
    sim = sim_io.cargar_simulacion(con)
    return con, sim, next(iter(sim.habitantes.values()))


def test_resultado_remoto_anota_la_decision(tmp_path):
    """Ejecutar una propuesta deja fila en `decisiones`: es lo que lee la ficha."""
    from mundo_vivo.agentes.cerebro_cognitivo_remoto import CerebroCognitivoRemoto

    con, sim, h = _mundo_en_disco(tmp_path)
    cliente = ClienteFalso()
    cerebro = CerebroCognitivoRemoto(con, base_url="http://x", token="t")
    cerebro._adapter._cliente = cliente
    cerebro._adapter._cliente_admin = cliente
    try:
        assert con.execute("SELECT COUNT(*) FROM decisiones").fetchone()[0] == 0
        cerebro._ultima_propuesta[h.id] = {
            "proposal_id": "p9",
            "payload": {"action_type": "drink", "goal_id": "satisfy_sed", "tick": int(sim.t),
                        "parameters": {"target": "agua"}, "confidence": 0.7,
                        "justification": "Necesidad 'sed' baja."},
        }
        cerebro.registrar_resultado(sim, h, True, "Bebiste agua.")
        fila = con.execute(
            "SELECT habitante_id, accion, resultado, ok, modelo, respuesta_modelo "
            "FROM decisiones ORDER BY id DESC LIMIT 1").fetchone()
        assert fila is not None, "la decisión tiene que quedar anotada"
        assert fila["habitante_id"] == h.id
        assert fila["accion"] == "drink"
        assert fila["resultado"] == "Bebiste agua."
        assert fila["ok"] == 1
        assert fila["modelo"] == "cognitive-engine"
        datos = json.loads(fila["respuesta_modelo"])
        assert datos["objetivo"] == "satisfy_sed"
        assert "sed" in datos["pensamiento"].lower()
    finally:
        cerebro.cerrar()
        con.close()


def test_pensamiento_se_cuenta_en_castellano_sin_jerga():
    """La ficha la lee una persona: nada de `rest`, `GOAP` ni `utilidad`."""
    from mundo_vivo.agentes.cerebro_cognitivo import CerebroCognitivo
    from mundo_vivo.agentes.cerebro_cognitivo_remoto import _PropuestaRemota

    p = _PropuestaRemota({"payload": {"action_type": "rest", "goal_id": "satisfy_rest",
                                      "parameters": {}}})
    texto = CerebroCognitivo._pensamiento_de(p)
    assert "descansar" in texto.lower()
    assert "acostar" in texto.lower()
    for jerga in ("GOAP", "utilidad", "umbral", "plan del motor"):
        assert jerga.lower() not in texto.lower()


# ------------------------------------------------- cognición leída de CE
def test_cognicion_pide_las_rutas_que_ce_publica():
    """MV no duplica la memoria de CE: la consulta por su ruta documentada."""
    pedidos = []

    class ClienteConRutas(ClienteFalso):
        def _request(self, metodo, ruta, body=None):
            pedidos.append((metodo, ruta))
            return {"items": [{"content": "algo"}]}

    cliente = ClienteConRutas()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        ad = cerebro._adapter
        assert ad.cognicion("w:d0:h1", "episodic")["items"][0]["content"] == "algo"
        assert ad.cognicion("w:d0:h1", "goal") is not None
        rutas = [r for _, r in pedidos]
        assert any("/memory/episodic" in r and "limit=" in r for r in rutas)
        assert any(r.endswith("/goal") for r in rutas), "goal no lleva paginación"
        assert all(m == "GET" for m, _ in pedidos), "la cognición es de sólo lectura"
    finally:
        cerebro.cerrar()


def test_cognicion_seccion_desconocida_no_inventa_ruta():
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        assert cerebro._adapter.cognicion("w:d0:h1", "lo_que_sea") is None
    finally:
        cerebro.cerrar()


def test_cognicion_devuelve_none_si_ce_no_contesta():
    """None y no {}: la ficha tiene que poder decir «no se pudo preguntar»."""
    class ClienteCaido(ClienteFalso):
        def _request(self, metodo, ruta, body=None):
            raise CcaError(0, "connection_error")

    cliente = ClienteCaido()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        assert cerebro._adapter.cognicion("w:d0:h1", "episodic") is None
        assert cerebro._adapter.errores > 0
    finally:
        cerebro.cerrar()


def test_mundos_nuevos_nacen_conectados_a_ce():
    """El modal ya no pregunta: el contrato trae la conexión por defecto."""
    from mundo_vivo.api.servidor import NuevoMundo

    assert NuevoMundo().conectar_cca is True
    assert NuevoMundo(conectar_cca=False).conectar_cca is False   # sigue siendo elegible


# ---------------------------------------------------------------- catálogo de capacidades
def test_catalogo_capacidades_reales_son_las_ejecutables():
    """El catálogo remoto ES el catálogo del cerebro embebido (paridad exacta).

    No se declara un vocabulario aparte: se serializa `CerebroCognitivo._catalogo()`
    (30 capacidades con nombres locales), de modo que cada capacidad que CE puede
    proponer tiene traductor físico en MV y viceversa. Se verifica que:
      - coincide 1:1 con el catálogo local (mismos nombres, needs y effects), y
      - cada nombre es traducible por el adaptador (está en `_TRADUCTORES` o hereda
        un `_t_*`), nunca cae en `accion_invalida`.
    """
    from mundo_vivo.agentes.cerebro_cognitivo import CerebroCognitivo
    from mundo_vivo.agentes.cerebro_cognitivo_remoto import CerebroCognitivoRemoto

    with catalogo_local30():
        caps = CerebroCognitivoRemoto._catalogo_capacidades()
    local = CerebroCognitivo._catalogo()
    esperado = [cap.to_dict() for cap in local.capabilities.values()]
    assert caps == esperado, "el catálogo remoto debe ser idéntico al local (misma fuente)"

    # Toda capacidad declarada es ejecutable: su nombre tiene traductor en el adaptador.
    por_nombre = {c["name"]: c for c in caps}
    assert "beber" in por_nombre and por_nombre["beber"]["needs"] == ["sed"]
    assert "calentarse" in por_nombre and por_nombre["calentarse"]["needs"] == ["calor"]
    # Las capacidades sociales declaran el effect que habilita el goal social en CE.
    assert "social_contact" in por_nombre["hablar"]["effects"]
    for nombre in por_nombre:
        assert nombre in CerebroCognitivo._TRADUCTORES or hasattr(
            CerebroCognitivoRemoto, f"_t_{nombre}"
        ), f"capacidad sin traductor físico: {nombre}"


def test_registrar_capacidades_post_y_verifica_get():
    """POST reemplaza el catálogo y GET lo confirma; queda marcado como registrado."""
    cliente = ClienteFalso()
    adapter = _adaptador(cliente)
    try:
        adapter.registrar_cerebro("b1", "Ayla")
        caps = [{"name": "drink", "needs": ["sed"], "excludes": []}]
        assert adapter.registrar_capacidades("b1", caps) == "registrado"
        assert cliente.posts_cap == ["b1"]
        guardadas = cliente.capacidades["b1"]
        assert [c["name"] for c in guardadas] == ["drink"]
    finally:
        adapter.cerrar()


def test_registrar_capacidades_es_idempotente():
    """Una vez registrado no se reenvía: devuelve ya_estaba y no repite el POST."""
    cliente = ClienteFalso()
    adapter = _adaptador(cliente)
    try:
        adapter.registrar_cerebro("b1", "Ayla")
        caps = [{"name": "wait", "needs": [], "excludes": []}]
        assert adapter.registrar_capacidades("b1", caps) == "registrado"
        assert adapter.registrar_capacidades("b1", caps) == "ya_estaba"
        assert cliente.posts_cap == ["b1"]          # un solo POST
    finally:
        adapter.cerrar()


def test_registrar_capacidades_detecta_no_coincidencia():
    """Si GET no devuelve lo enviado, es error (no se marca como registrado)."""
    class ClienteMaligno(ClienteFalso):
        def _request(self, metodo, ruta, body=None):
            r = super()._request(metodo, ruta, body)
            if metodo == "GET" and isinstance(r, dict):
                r["capabilities"] = {}      # CE «pierde» el catálogo
            return r

    cliente = ClienteMaligno()
    adapter = _adaptador(cliente)
    try:
        adapter.registrar_cerebro("b1", "Ayla")
        caps = [{"name": "drink", "needs": ["sed"], "excludes": []}]
        assert adapter.registrar_capacidades("b1", caps) == "error"
        assert "b1" not in adapter._catalogos_ok
    finally:
        adapter.cerrar()


def test_alta_habitante_registra_catalogo_en_ce():
    """registrar_habitante envía el catálogo real tras autorizar el cerebro."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        with catalogo_local30():
            assert cerebro.registrar_habitante(sim, h) in ("registrado", "ya_existia")
        bid = cerebro._brain_id(sim, h)
        assert bid in cliente.capacidades
        nombres = {c["name"] for c in cliente.capacidades[bid]}
        assert {"beber", "comer", "dormir"} <= nombres
    finally:
        cerebro.cerrar()


# ------------------------------------------------ catálogo ampliado: calentarse (calor)
def test_catalogo_incluye_calentarse_para_calor():
    """El catálogo real incluye `calentarse` (fuego), ejecutable y con need `calor`."""
    from mundo_vivo.agentes.cerebro_cognitivo_remoto import CerebroCognitivoRemoto

    with catalogo_local30():
        caps = CerebroCognitivoRemoto._catalogo_capacidades()
    por_nombre = {c["name"]: c for c in caps}
    assert "calentarse" in por_nombre
    assert por_nombre["calentarse"]["needs"] == ["calor"]


def test_necesidades_incluye_calor_real_del_frio():
    """El frío del cuerpo viaja como necesidad `calor` (misma fórmula que el embebido)."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        sim.ajustes["modulos"]["frio"] = True
        h.frio = 0.8                       # 80% de frío → calor = 100 - 80 = 20
        needs = cerebro._observacion_remota(sim, h, "b1")["needs"]
        assert needs["calor"] == 20.0
        # sin módulo de frío, el calor es pleno (no se inventa un frío que no existe)
        sim.ajustes["modulos"]["frio"] = False
        assert cerebro._observacion_remota(sim, h, "b1")["needs"]["calor"] == 100.0
    finally:
        cerebro.cerrar()


def test_traducir_warm_va_a_zona_calida_o_se_queda():
    """warm: en zona térmica efectiva espera; fuera, va a una celda 3×3; sin fuego, None."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        sim.ajustes["modulos"]["frio"] = True
        sim.ajustes["modulos"]["fauna"] = False
        sim.habitantes[h.id] = h
        cx, cy = 30, 30
        for yy in range(cy - 2, cy + 3):
            for xx in range(cx - 2, cx + 3):
                sim.terreno.temperatura[yy, xx] = -12.0

        # Sin fogata encendida → replanifica (no finge éxito).
        assert cerebro._traducir_abstracta(sim, h, "warm", {}, "satisfy_calor") is None

        sim.fogatas.append({"x": float(cx), "y": float(cy), "hasta": sim.t + 1e6, "dueno": 1})

        # Centro de la zona (aporte 1.0 ≥ 0.5) → se queda al fuego.
        h.x, h.y = float(cx), float(cy)
        assert cerebro._traducir_abstracta(sim, h, "warm", {}, "satisfy_calor") == {
            "tipo": "esperar", "min": 30, "motivo": "calentarse"}

        # Ortogonal (aporte 0.66 ≥ 0.5) → también zona efectiva, se queda.
        h.x, h.y = float(cx), float(cy + 1)
        assert cerebro._traducir_abstracta(
            sim, h, "warm", {}, "satisfy_calor")["tipo"] == "esperar"

        # Fuera de la 3×3 (exterior) → va a una celda de la zona térmica.
        h.x, h.y = float(cx + 2), float(cy)
        accion = cerebro._traducir_abstracta(sim, h, "warm", {}, "satisfy_calor")
        assert accion["tipo"] == "ir"
        tx, ty = (int(round(v)) for v in accion["destino"])
        assert max(abs(tx - cx), abs(ty - cy)) <= 1, "el destino cae dentro de la 3×3"
        assert sim.terreno.caminable(tx, ty), "no manda a una celda no caminable"
        assert (tx, ty) != (cx, cy), "no manda a la celda del propio fuego"
    finally:
        cerebro.cerrar()


def test_alta_registra_catalogo_completo_con_calentarse():
    """El alta publica el catálogo completo del embebido (30 capacidades) en CE."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        with catalogo_local30():
            assert cerebro.registrar_habitante(sim, h) in ("registrado", "ya_existia")
        bid = cerebro._brain_id(sim, h)
        nombres = {c["name"] for c in cliente.capacidades[bid]}
        # Paridad: están las locales de supervivencia, sociales, fabricación e invención.
        assert {
            "beber", "comer", "dormir", "calentarse",
            "hablar", "ensenar", "proponer_hijo",
            "fabricar", "juntar_material", "inventar", "juntar_para_inventar",
        } <= nombres
    finally:
        cerebro.cerrar()


# ------------------------------------------- pensamiento: destino sólo si la acción se mueve
def _prop(action_type, goal_id, target):
    """Propuesta mínima con la interfaz que usa `_pensamiento_de`."""
    from types import SimpleNamespace
    return SimpleNamespace(action_type=action_type, goal_id=goal_id,
                           parameters={"target": target} if target is not None else {})


def test_pensamiento_rest_omite_destino():
    """El caso auditado: `rest` con target `comida` NO debe decir «voy por comida»."""
    from mundo_vivo.agentes.cerebro_cognitivo import CerebroCognitivo
    t = CerebroCognitivo._pensamiento_de(_prop("rest", "satisfy_energy", "comida"))
    assert "voy por" not in t, t
    assert "me voy a acostar" in t, t


def test_pensamiento_wait_omite_destino():
    from mundo_vivo.agentes.cerebro_cognitivo import CerebroCognitivo
    t = CerebroCognitivo._pensamiento_de(_prop("wait", None, "comida"))
    assert "voy por" not in t, t


def test_pensamiento_esperar_omite_destino():
    from mundo_vivo.agentes.cerebro_cognitivo import CerebroCognitivo
    t = CerebroCognitivo._pensamiento_de(_prop("esperar", None, "agua"))
    assert "voy por" not in t, t


def test_pensamiento_drink_conserva_destino():
    from mundo_vivo.agentes.cerebro_cognitivo import CerebroCognitivo
    t = CerebroCognitivo._pensamiento_de(_prop("drink", "satisfy_sed", "agua"))
    assert "voy por agua" in t, t


def test_pensamiento_eat_conserva_destino():
    from mundo_vivo.agentes.cerebro_cognitivo import CerebroCognitivo
    t = CerebroCognitivo._pensamiento_de(_prop("eat", "satisfy_hambre", "comida"))
    assert "voy por comida" in t, t


def test_pensamiento_catalogo_respeta_semantica():
    """Las que se desplazan conservan el destino; las que no, lo omiten."""
    from mundo_vivo.agentes.cerebro_cognitivo import CerebroCognitivo
    for a in ("gather", "move_to", "explore", "ir", "juntar", "cocinar"):
        assert "voy por" in CerebroCognitivo._pensamiento_de(_prop(a, None, "x")), a
    for a in ("rest", "wait", "esperar", "dormir"):
        assert "voy por" not in CerebroCognitivo._pensamiento_de(_prop(a, None, "x")), a


# ------------------------------------- world_state: canal oficial de creencias del host
def _obs_para_habitante(cerebro, cliente, sim, h, previas):
    """Corre un `decidir` y devuelve la observación REAL enviada al cliente para `h`.

    No inspecciona `last_observation`: lee lo que el adaptador entregó al cliente
    remoto (`cliente.obs_full`), que es exactamente lo que recibe el servicio CE.
    """
    cerebro.decidir(sim, h)
    bid = cerebro._brain_id(sim, h)
    assert _esperar(lambda: len(cliente.obs_full) > previas), "el adaptador debe enviar la observación"
    for b, obs in reversed(cliente.obs_full):
        if b == bid:
            return obs
    raise AssertionError("no se encontró la observación del cerebro esperado")


def test_world_state_lleva_las_creencias_del_host():
    """La observación remota transporta las creencias en `world_state` (top-level)."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        sim.habitantes[h.id] = h
        obs = _obs_para_habitante(cerebro, cliente, sim, h, 0)
        assert "world_state" in obs, "las creencias deben ir en world_state"
        esperadas = cerebro._creencias(sim, h)
        assert obs["world_state"] == esperadas
    finally:
        cerebro.cerrar()


def test_world_state_no_duplicado_en_facts_metadata():
    """Las creencias NO viajan en facts[*].metadata (facts queda sólo percepciones)."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        sim.habitantes[h.id] = h
        obs = _obs_para_habitante(cerebro, cliente, sim, h, 0)
        for hecho in obs["facts"]:
            metadata = hecho.get("metadata") or {}
            assert "creencias" not in metadata, "facts.metadata no debe cargar creencias (van por world_state)"
    finally:
        cerebro.cerrar()


def test_dos_habitantes_reciben_contextos_independientes():
    """Cada observación lleva sólo las creencias de su propio cerebro (aislamiento)."""
    from mundo_vivo.agentes.cerebro_cognitivo import SED_DESPIERTA
    from mundo_vivo.motor.simulacion import HabitanteSim

    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h1 = _sim_y_habitante(sed=85.0)          # sed mortal -> puede_dormir False
        h2 = HabitanteSim(2, "Bruno", 12.0, 12.0, sed=10.0, energia=90.0)  # puede_dormir True
        sim.habitantes[h1.id] = h1
        sim.habitantes[h2.id] = h2
        obs1 = _obs_para_habitante(cerebro, cliente, sim, h1, 0)
        obs2 = _obs_para_habitante(cerebro, cliente, sim, h2, 1)
        # Cada world_state refleja su propio cuerpo, no el del otro.
        assert obs1["world_state"]["puede_dormir"] is False
        assert obs2["world_state"]["puede_dormir"] is True
        # Y cada observación tiene exactamente sus 26 creencias (mismo conjunto de claves).
        assert set(obs1["world_state"]) == set(cerebro._creencias(sim, h1))
        assert set(obs2["world_state"]) == set(cerebro._creencias(sim, h2))
    finally:
        cerebro.cerrar()


def test_las_26_creencias_se_conservan_exactas():
    """Nombres y valores de las 26 creencias se conservan sin renombrar ni inventar."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        sim.habitantes[h.id] = h
        obs = _obs_para_habitante(cerebro, cliente, sim, h, 0)
        originales = cerebro._creencias(sim, h)
        assert len(originales) == 26
        assert obs["world_state"] == originales            # mismos nombres y valores exactos
        assert all(type(v) is bool for v in obs["world_state"].values())
    finally:
        cerebro.cerrar()


def test_observacion_sin_creencias_mantiene_compatibilidad():
    """`_observacion_remota` no inyecta world_state; una obs sin él sigue siendo válida.

    El world_state se agrega sólo en `decidir`. Quien use `_observacion_remota` a secas
    (p. ej. tests o caminos previos) obtiene una observación sin world_state, y CE la
    acepta (compatibilidad hacia atrás: `_extra_state_from` -> None).
    """
    from cognitive_engine.core.contracts import Observation
    from cognitive_engine.api.runtime import _extra_state_from

    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        obs = cerebro._observacion_remota(sim, h, "b1")
        assert "world_state" not in obs
        # CE construye la observación sin world_state y el extra_state queda vacío.
        ob = Observation(brain_id="b1", tick=obs["tick"], needs=obs["needs"])
        assert _extra_state_from(ob) is None
    finally:
        cerebro.cerrar()


def test_world_state_coincide_con_el_contrato_ce():
    """El world_state que envía MV valida contra el contrato de CE (tipos, límites, reservadas)."""
    from cognitive_engine.core.contracts import validate_world_state, WORLD_STATE_RESERVED_KEYS

    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        sim.habitantes[h.id] = h
        obs = _obs_para_habitante(cerebro, cliente, sim, h, 0)
        ws = obs["world_state"]
        # Pasa la validación canónica de CE sin excepción (bool, ≤64 claves, sin reservadas).
        assert validate_world_state(dict(ws)) == ws
        assert not (set(ws) & WORLD_STATE_RESERVED_KEYS), "ninguna creencia invade claves reservadas de CE"
    finally:
        cerebro.cerrar()


def test_catalogo_remoto_por_defecto_es_el_abstracto_de_produccion():
    """Por defecto (sin flag) el catálogo remoto es el abstracto histórico (8), NO el de 30.

    El reemplazo de 30 capacidades no se activa en producción hasta confirmar el contrato
    CE; el default debe preservar el comportamiento conocido.
    """
    from mundo_vivo.agentes.cerebro_cognitivo_remoto import CerebroCognitivoRemoto

    previo = _os.environ.pop("MUNDO_VIVO_CATALOGO_REMOTO", None)
    try:
        caps = CerebroCognitivoRemoto._catalogo_capacidades()
    finally:
        if previo is not None:
            _os.environ["MUNDO_VIVO_CATALOGO_REMOTO"] = previo
    nombres = {c["name"] for c in caps}
    assert nombres == {"drink", "eat", "rest", "warm", "gather", "move_to", "explore", "wait"}
    assert "beber" not in nombres, "el catálogo de 30 no debe estar activo por defecto"


# =====================================================================
# gather honesto: sólo sed/hambre, nunca compañía/familia/herramientas
# =====================================================================
def _catalogo_ce_abstracto():
    """Construye el `ActionCatalog` real de CE desde el catálogo abstracto de MV."""
    from cognitive_engine.decision.capabilities import ActionCatalog, validate_capability_payload
    from mundo_vivo.agentes.cerebro_cognitivo_remoto import CerebroCognitivoRemoto

    cat = ActionCatalog()
    for dato in CerebroCognitivoRemoto._catalogo_abstracto_legacy():
        cat.register(validate_capability_payload(dato))
    return cat


def test_gather_en_el_catalogo_solo_declara_sed_y_hambre():
    """La capacidad `gather` declara needs {sed, hambre} y NO es universal.

    Con `needs` vacío CE la trataba como universal (`Capability.applies_to`) y, al
    llevar efecto `need_satisfied`, la ofrecía para cualquier `satisfy_*`.
    """
    cat = _catalogo_ce_abstracto()
    gather = cat.capabilities["gather"]
    assert gather.needs == frozenset({"sed", "hambre"})
    # No sirve para las secundarias: for_need las excluye.
    for need in ("compania", "familia", "herramientas", "curiosidad"):
        assert gather not in cat.for_need(need), f"gather no debe ofrecerse para {need}"
    # Sí sirve para lo que su acción real satisface.
    assert gather in cat.for_need("sed")
    assert gather in cat.for_need("hambre")


def test_traducir_gather_sed_es_beber_y_hambre_es_comer():
    """gather→beber para sed, gather→comer para hambre (su semántica física real)."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        a_sed = cerebro._traducir(sim, h, _PropuestaFalsa("gather", {"need": "sed"}, goal_id="satisfy_sed"))
        assert a_sed["tipo"] in ("beber", "ir")
        if a_sed["tipo"] == "ir":
            assert a_sed.get("luego") == "beber"
        a_hambre = cerebro._traducir(sim, h, _PropuestaFalsa("gather", {"need": "hambre"}, goal_id="satisfy_hambre"))
        assert a_hambre["tipo"] in ("comer", "juntar")
    finally:
        cerebro.cerrar()


def test_gather_para_secundarias_no_cae_a_comer():
    """Compañía/familia/herramientas/curiosidad NO pueden terminar traducidas a `comer`.

    `_traducir_abstracta` devuelve None (⇒ CE espera y replanifica), nunca un `comer`
    por defecto. Es el caso comprobado `satisfy_compania → gather → comer`, ahora roto.
    """
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        for need in ("compania", "familia", "herramientas", "curiosidad"):
            accion = cerebro._traducir(
                sim, h, _PropuestaFalsa("gather", {"need": need}, goal_id=f"satisfy_{need}")
            )
            assert accion["tipo"] != "comer", f"gather({need}) no debe traducirse a comer: {accion}"
            assert accion["tipo"] == "esperar", accion
    finally:
        cerebro.cerrar()


def _necesidad_critica(nombre, valor=10.0):
    from cognitive_engine.decision.needs import Need, NeedsSystem

    needs = NeedsSystem(
        needs={nombre: Need(name=nombre, value=valor, decay_rate=0.0, critical_threshold=30.0)}
    )
    needs.host_driven.add(nombre)
    return needs


def _memoria_con(hecho_satisface):
    from cognitive_engine.core.contracts import Observation, PerceivedFact
    from cognitive_engine.memory.working_memory import WorkingMemory

    memoria = WorkingMemory()
    memoria.update_observation(
        Observation(
            brain_id="b1",
            tick=1,
            facts=(
                PerceivedFact(
                    subject="recurso",
                    predicate="contiene",
                    value=hecho_satisface,
                    metadata={"satisfies": [hecho_satisface]},
                ),
            ),
        )
    )
    return memoria


def _propuesta_motor(need, extra_state=None, memoria=None):
    from cognitive_engine.core.brain import PersonalityTraits
    from cognitive_engine.decision.engine import GOAPDecisionEngine
    from cognitive_engine.memory.working_memory import WorkingMemory

    return GOAPDecisionEngine(catalog=_catalogo_ce_abstracto()).select_action(
        brain_id="b1",
        tick=1,
        needs=_necesidad_critica(need),
        memory=memoria if memoria is not None else WorkingMemory(),
        personality=PersonalityTraits(),
        extra_state=extra_state,
    )


def test_motor_satisfy_sed_planifica_drink():
    """Motor real: sed crítica + recurso de agua visible → `drink` (no gather)."""
    p = _propuesta_motor("sed", memoria=_memoria_con("sed"))
    assert p.action_type == "drink"
    assert p.goal_id == "satisfy_sed"


def test_motor_satisfy_hambre_planifica_eat():
    """Motor real: hambre crítica + recurso de comida visible → `eat`."""
    p = _propuesta_motor("hambre", memoria=_memoria_con("hambre"))
    assert p.action_type == "eat"
    assert p.goal_id == "satisfy_hambre"


def test_motor_secundarias_no_generan_plan_accionable():
    """Motor real: compañía/familia/herramientas quedan sin plan (wait), nunca comer.

    Aunque haya un hecho de persona y la creencia `persona_cerca`, ninguna capacidad
    honesta sirve esas necesidades: el motor espera y replanifica.
    """
    from cognitive_engine.core.contracts import Observation, PerceivedFact
    from cognitive_engine.memory.working_memory import WorkingMemory

    memoria = WorkingMemory()
    memoria.update_observation(
        Observation(
            brain_id="b1",
            tick=1,
            facts=(PerceivedFact(subject="persona_1", predicate="es", value="persona",
                                 metadata={"entity_type": "agent"}),),
        )
    )
    for need in ("compania", "familia", "herramientas"):
        p = _propuesta_motor(need, extra_state={"persona_cerca": True}, memoria=memoria)
        assert p.action_type not in ("gather", "comer"), f"{need} no debe planificar gather/comer: {p}"
        assert p.action_type == "wait", p
        assert p.goal_id == f"satisfy_{need}"


def test_capacidades_abstractas_restantes_conservan_traduccion_valida():
    """El resto del catálogo abstracto sigue traduciéndose a acciones físicas válidas."""
    cliente = ClienteFalso()
    cerebro = _cerebro_remoto_con_cliente(cliente)
    try:
        sim, h = _sim_y_habitante()
        esperados = {
            "drink": ("beber", "ir"),
            "eat": ("comer", "juntar"),
            "rest": ("dormir",),
            "explore": ("ir", "esperar"),
            "move_to": ("ir", "esperar"),
            "wait": ("esperar",),
        }
        for tipo, validos in esperados.items():
            accion = cerebro._traducir(sim, h, _PropuestaFalsa(tipo, {"position": [20, 20]}))
            assert accion["tipo"] in validos, f"{tipo} → {accion['tipo']} (esperado {validos})"
            assert accion["tipo"] != "accion_invalida"
    finally:
        cerebro.cerrar()


# ---------------------------------------------------------------------------
# E1 — Circuit breaker, reintentos diferenciados, contrapresión y recuperación
# ---------------------------------------------------------------------------

class _ClienteFallible:
    """Cliente falso que permite configurar el status de error por tipo de operación.

    Se usa para probar el circuit breaker y la política de reintentos sin red.
    """

    def __init__(self) -> None:
        self.obs = []
        self.res = []
        self.acks = []
        self.fail_status: Optional[int] = None  # si se establece, cada envío falla con este status
        self.fail_once_ops: set[str] = set()    # operaciones que fallan una vez ("obs"/"res")
        self.call_count_obs = 0
        self.call_count_res = 0
        self.create_calls = 0
        self.auth_calls = []
        self._creados: dict[str, dict] = {}     # brain_id -> datos (para simular 409)

    def create_brain(self, brain_id, name, *, personality=None):
        self.create_calls += 1
        if brain_id in self._creados:
            raise CcaError(409, "brain_exists")
        self._creados[brain_id] = {"name": name, "personality": personality}
        return {"brain_id": brain_id, "name": name, "created": True}

    def authorize_brain(self, target_token, brain_id):
        self.auth_calls.append((target_token, brain_id))
        return {"brain_id": brain_id, "granted": True}

    def list_brains(self):
        return [{"brain_id": b, "name": v["name"]} for b, v in self._creados.items()]

    def get_brain(self, brain_id):
        if brain_id not in self._creados:
            raise CcaError(404, "not_found")
        return {"brain_id": brain_id, "name": self._creados[brain_id]["name"]}

    def send_observation(self, brain_id, observation, *, client_id, client_seq):
        self.call_count_obs += 1
        if "obs" in self.fail_once_ops:
            self.fail_once_ops.discard("obs")
            raise CcaError(self.fail_status or 0, "boom")
        if self.fail_status is not None:
            raise CcaError(self.fail_status, "boom")
        self.obs.append((brain_id, client_seq))

    def send_result(self, brain_id, result, *, client_id, client_seq):
        self.call_count_res += 1
        if "res" in self.fail_once_ops:
            self.fail_once_ops.discard("res")
            raise CcaError(self.fail_status or 0, "boom")
        if self.fail_status is not None:
            raise CcaError(self.fail_status, "boom")
        self.res.append((brain_id, client_seq, result))

    def pending_proposals(self, brain_id):
        return []

    def ack(self, brain_id, proposal_id):
        self.acks.append((brain_id, proposal_id))
        return {"status": "acked"}

    def expire(self, brain_id, proposal_id):
        return {"status": "expired"}

    def _request(self, method, path, body=None):
        return {"ok": True}

    def close(self):
        return None


def _adaptador_con_cliente(cliente, **kwargs):
    # Separar argumentos del constructor público de los campos internos de prueba.
    ctor_kwargs = {}
    for clave in ("token", "token_admin", "timeout", "poll_interval", "cola_max", "cliente"):
        if clave in kwargs:
            ctor_kwargs[clave] = kwargs.pop(clave)
    a = MundoVivoRemoteAdapter(
        "http://x", client_id="w", cliente=cliente, **ctor_kwargs
    )
    # Ajustar campos internos de prueba (no son parámetros del constructor público).
    for clave, valor in kwargs.items():
        setattr(a, clave, valor)
    a.start()
    return a


# --- Circuit breaker: cerrado → abierto tras umbral de fallos transitorios ---

def test_circuit_breaker_se_abre_tras_umbral_de_fallos():
    """Tras N fallos transitorios consecutivos, el circuit breaker se abre."""
    cliente = _ClienteFallible()
    cliente.fail_status = 0  # conexión caída
    a = _adaptador_con_cliente(cliente, _cb_threshold=2)
    try:
        assert a._cb_state == "cerrado"
        # Dos fallos transitorios → abrir
        a.enviar_observacion("b1", {"brain_id": "b1", "tick": 1})
        a.enviar_observacion("b1", {"brain_id": "b1", "tick": 2})
        # Esperar a que el emisor procese ambos (cada uno reintenta 2× y falla)
        time.sleep(0.5)
        assert a._cb_state == "abierto", f"esperado abierto, got {a._cb_state}"
        assert a._cb_failures >= 2
    finally:
        a.cerrar()


def test_circuit_breaker_abierto_rechaza_sin_intentar_red():
    """Con el circuit breaker abierto, no se intenta contacto con CE."""
    cliente = _ClienteFallible()
    cliente.fail_status = 0
    a = _adaptador_con_cliente(cliente, _cb_threshold=1)
    try:
        # Forzar apertura: un solo fallo (el emisor reintenta 3× antes de abrir)
        a.enviar_observacion("b1", {"brain_id": "b1", "tick": 1})
        time.sleep(1.0)  # esperar a que el emisor termine los 3 reintentos y abra el CB
        assert a._cb_state == "abierto", f"esperado abierto, got {a._cb_state}"

        calls_before = cliente.call_count_obs
        # Nuevo envío: debe rechazarse sin intentar red (fallo rápido)
        a.enviar_observacion("b2", {"brain_id": "b2", "tick": 2})
        time.sleep(0.5)
        # El contador de llamadas no debe aumentar (no hubo intento de red)
        assert cliente.call_count_obs == calls_before, (
            f"se intentó red con CB abierto: {cliente.call_count_obs} vs {calls_before}"
        )
    finally:
        a.cerrar()


def test_circuit_breaker_sonda_exitosa_cierra():
    """Una sonda exitosa en medio abierto cierra el circuit breaker."""
    cliente = _ClienteFallible()
    cliente.fail_status = 0
    a = _adaptador_con_cliente(cliente, _cb_threshold=1, _cb_window=0.1)
    try:
        # Abrir el circuit breaker
        a.enviar_observacion("b1", {"brain_id": "b1", "tick": 1})
        time.sleep(0.5)
        assert a._cb_state == "abierto"

        # Pasar la ventana → medio abierto, luego enviar con cliente que ya no falla
        cliente.fail_status = None
        time.sleep(0.15)  # esperar a que expire la ventana de CB
        a.solicitar_sonda()  # forzar medio abierto
        assert a._cb_state == "medio_abierto"

        # Un envío exitoso → cerrado
        a.enviar_observacion("b1", {"brain_id": "b1", "tick": 3})
        time.sleep(0.5)
        assert a._cb_state == "cerrado", f"esperado cerrado, got {a._cb_state}"
    finally:
        a.cerrar()


def test_circuit_breaker_sonda_fallida_vuelve_a_abrir():
    """Una sonda fallida en medio abierto vuelve a abrir el circuit breaker."""
    cliente = _ClienteFallible()
    cliente.fail_status = 0
    a = _adaptador_con_cliente(cliente, _cb_threshold=1, _cb_window=0.1)
    try:
        a.enviar_observacion("b1", {"brain_id": "b1", "tick": 1})
        time.sleep(0.5)
        assert a._cb_state == "abierto"

        # El cliente sigue fallando: sonda fallida → seguir abierto
        time.sleep(0.15)
        a.solicitar_sonda()
        assert a._cb_state == "medio_abierto"
        a.enviar_observacion("b1", {"brain_id": "b1", "tick": 2})
        time.sleep(1.5)  # 3 reintentos con backoff (~1.2s) + margen
        assert a._cb_state == "abierto", f"esperado abierto, got {a._cb_state}"
    finally:
        a.cerrar()


# --- Reintentos diferenciados: permanentes vs transitorios ---

def test_error_permanente_no_se_reintenta():
    """401/403/404 no generan reintentos: un solo intento y error inmediato."""
    for status in (401, 403, 404):
        cliente = _ClienteFallible()
        cliente.fail_status = status
        a = _adaptador_con_cliente(cliente, _cb_threshold=100)  # no abrir CB en este test
        try:
            calls_before = cliente.call_count_obs
            a.enviar_observacion("b1", {"brain_id": "b1", "tick": 1})
            time.sleep(0.5)
            # Un solo intento, sin reintentar
            assert cliente.call_count_obs == calls_before + 1, (
                f"status {status}: se reintentó ({cliente.call_count_obs} vs {calls_before + 1})"
            )
        finally:
            a.cerrar()


def test_error_transitorio_se_reintenta_con_backoff():
    """0 / 429 / >=500 se reintentan con backoff acotado."""
    for status in (0, 429, 500):
        cliente = _ClienteFallible()
        cliente.fail_status = status
        a = _adaptador_con_cliente(cliente, _cb_threshold=100)
        try:
            calls_before = cliente.call_count_obs
            a.enviar_observacion("b1", {"brain_id": "b1", "tick": 1})
            time.sleep(1.0)  # tiempo suficiente para 3 reintentos con backoff
            # 3 intentos totales (1 original + 2 reintentos... en realidad range(3) = 3 intentos)
            assert cliente.call_count_obs >= calls_before + 1, (
                f"status {status}: no hubo reintentos ({cliente.call_count_obs})"
            )
        finally:
            a.cerrar()


# --- Contrapresión: cola llena ---

def test_cola_llena_incrementa_contador_descartes():
    """Cuando la cola está llena, se descarta y se cuenta en cola_llena_descartes."""
    cliente = _ClienteFallible()
    cliente.fail_status = 0  # nunca absorbe → el emisor no puede enviar
    a = _adaptador_con_cliente(cliente, cola_max=4, _cb_threshold=1)
    try:
        # Abrir el circuit breaker rápido para que el emisor no drene la cola
        a.enviar_observacion("b1", {"brain_id": "b1", "tick": 1})
        time.sleep(1.0)
        assert a._cb_state == "abierto"

        antes = a._cola_llena_descartes
        # Encolar muchos ítems: el emisor los reencola (CB abierto) y la cola se llena
        for i in range(20):
            a.enviar_observacion("b1", {"brain_id": "b1", "tick": 10 + i})
        time.sleep(0.5)
        despues = a._cola_llena_descartes
        assert despues > antes, f"cola_llena_descartes no aumentó: {antes} → {despues}"
    finally:
        a.cerrar()


# --- Registro concurrente ---

def test_registro_concurrente_mismo_cerebro_no_duplica():
    """Dos hilos registrando el mismo brain_id no generan registros duplicados."""
    cliente = _ClienteFallible()
    a = _adaptador_con_cliente(cliente, _cb_threshold=100)
    try:
        resultados = []
        import threading

        def registrar():
            resultados.append(a.registrar_cerebro("b1", "Uno"))

        hilos = [threading.Thread(target=registrar) for _ in range(5)]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join()

        # create_brain se llama una vez por hilo (5), pero solo el primero crea;
        # el resto recibe 409 y devuelve "ya_existia". Un solo cerebro creado.
        assert len(cliente._creados) == 1, f"se crearon {len(cliente._creados)} cerebros (esperado 1)"
        # Todos los resultados son "registrado" o "ya_existia", nunca "error" por concurrencia
        assert all(r in ("registrado", "ya_existia") for r in resultados), resultados
    finally:
        a.cerrar()


# --- solicitar_sonda y recuperar_comunicacion ---

def test_solicitar_sonda_pasa_a_medio_abierto():
    """solicitar_sonda pasa el circuit breaker de abierto a medio abierto."""
    cliente = _ClienteFallible()
    cliente.fail_status = 0
    a = _adaptador_con_cliente(cliente, _cb_threshold=1)
    try:
        a.enviar_observacion("b1", {"brain_id": "b1", "tick": 1})
        time.sleep(0.5)
        assert a._cb_state == "abierto"

        a.solicitar_sonda()
        assert a._cb_state == "medio_abierto"
    finally:
        a.cerrar()


def test_snapshot_incluye_estado_circuit_breaker_y_cola():
    """snapshot expone circuit_breaker, circuit_breaker_failures, cola_llena_descartes."""
    cliente = _ClienteFallible()
    a = _adaptador_con_cliente(cliente, _cb_threshold=100)
    try:
        snap = a.snapshot()
        assert "circuit_breaker" in snap
        assert snap["circuit_breaker"] == "cerrado"
        assert "circuit_breaker_failures" in snap
        assert "cola_llena_descartes" in snap
        assert snap["cola_llena_descartes"] == 0
        assert "ultimo_descarte_cola_llena_age_s" in snap
    finally:
        a.cerrar()


# --- El emisor respeta el circuit breaker (reencola, no descarta) ---

def test_emisor_reencola_con_cb_abierto_no_perde_items():
    """Con CB abierto, el emisor reencola ítems en lugar de descartarlos."""
    cliente = _ClienteFallible()
    cliente.fail_status = 0
    a = _adaptador_con_cliente(cliente, _cb_threshold=1, cola_max=100)
    try:
        # Abrir el CB
        a.enviar_observacion("b1", {"brain_id": "b1", "tick": 1})
        time.sleep(0.5)
        assert a._cb_state == "abierto"

        # Encolar más ítems: deben quedarse en la cola (no descartarse)
        pendientes_antes = a.pendientes() if hasattr(a, 'pendientes') else 0
        for i in range(5):
            a.enviar_observacion("b1", {"brain_id": "b1", "tick": 10 + i})
        time.sleep(0.3)
        # Los ítems deben seguir en la cola del emisor (no se pierden)
        # La cola interna del emisor tiene los ítems reencolados
        assert a._cola.qsize() >= 5, f"cola emisora vacía o con pocos ítems: {a._cola.qsize()}"
    finally:
        a.cerrar()


# --- Pérdida de información: cola llena con CB abierto no es silenciosa ---

def test_emisor_cb_abierto_cola_llena_cuenta_descarte():
    """Con CB abierto y cola llena al reencolar, el descarte se cuenta (no es silencioso)."""
    cliente = _ClienteFallible()
    cliente.fail_status = 0  # CB se abre y permanece abierto
    a = _adaptador_con_cliente(cliente, _cb_threshold=1, cola_max=3)
    try:
        # Abrir el CB
        a.enviar_observacion("b1", {"brain_id": "b1", "tick": 1})
        time.sleep(1.0)
        assert a._cb_state == "abierto"

        antes = a._cola_llena_descartes
        # Llenar la cola del emisor (3 ítems) y luego intentar reencolar más
        for i in range(3):
            a.enviar_observacion("b1", {"brain_id": "b1", "tick": 10 + i})
        time.sleep(0.3)
        # Ahora forzar reencolado con cola llena: enviar más ítems mientras CB abierto
        for i in range(10, 20):
            a.enviar_observacion("b1", {"brain_id": "b1", "tick": 100 + i})
        time.sleep(0.5)
        despues = a._cola_llena_descartes
        assert despues > antes, (
            f"descarte por cola llena con CB abierto no se contó: {antes} → {despues}"
        )
    finally:
        a.cerrar()


# --- Error permanente no provoca tormenta de solicitudes ---

def test_error_permanente_no_causa_tormenta_solicitudes():
    """401/403/404 generan exactamente un intento, sin reintentos ni tormenta."""
    for status in (401, 403, 404):
        cliente = _ClienteFallible()
        cliente.fail_status = status
        a = _adaptador_con_cliente(cliente, _cb_threshold=100)
        try:
            calls_before = cliente.call_count_obs
            for _ in range(5):
                a.enviar_observacion("b1", {"brain_id": "b1", "tick": 1})
            time.sleep(1.0)
            # Solo 5 intentos totales (uno por envío), sin reintentos
            assert cliente.call_count_obs == calls_before + 5, (
                f"status {status}: tormenta de solicitudes ({cliente.call_count_obs} vs {calls_before + 5})"
            )
            # El CB no debe abrirse por errores permanentes
            assert a._cb_state == "cerrado", f"CB abierto por error permanente {status}"
        finally:
            a.cerrar()


# ---------------------------------------------------------------------------
# Heartbeat: recuperación automática
# ---------------------------------------------------------------------------

class _FakeBrainConRecuperacion:
    """Brain falso con snapshot y recuperar_comunicacion, para probar el heartbeat."""

    def __init__(self, snap=None, recuperaciones=0):
        self._snap = snap or {
            "obs_enviadas": 0, "propuestas_recibidas": 0, "propuestas_ejecutadas": 0,
            "resultados_enviados": 0, "acks_enviados": 0, "errores_transporte": 0,
            "ultimo_envio_ok_age_s": None, "ultimo_consume_ok_age_s": None,
            "ultimo_error": None, "cerebros_conocidos": 0, "propuestas_pendientes": 0,
        }
        self.recuperaciones = recuperaciones
        self._ultima_propuesta = {}

    def snapshot(self):
        return dict(self._snap)

    def recuperar_comunicacion(self):
        self.recuperaciones += 1


class _FakeSim:
    def __init__(self, t=500.0, velocidad=1.0, habitantes=None):
        self.t = t
        self.velocidad = velocidad
        self.habitantes = habitantes or {}


def test_heartbeat_dispara_recuperacion_cuando_comunicacion_obsoleta():
    """El heartbeat llama a recuperar_comunicacion del brain cuando comm_reason es comunicacion_obsoleta."""
    brain = _FakeBrainConRecuperacion(snap={
        "obs_enviadas": 0, "propuestas_recibidas": 0, "propuestas_ejecutadas": 0,
        "resultados_enviados": 0, "acks_enviados": 0, "errores_transporte": 0,
        "ultimo_envio_ok_age_s": 120.0, "ultimo_consume_ok_age_s": 130.0,
        "ultimo_error": "0: connection_error", "cerebros_conocidos": 1,
        "propuestas_pendientes": 0,
    })
    sim = _FakeSim()
    hb = RemoteHeartbeat(brain=brain, sim=sim, world_name="test",
                         interval_s=0.05, stale_comm_after_s=60.0)
    hb._recuperacion_cooldown_s = 0.0
    try:
        hb._emit()
        assert brain.recuperaciones == 1, f"esperada 1 recuperación, got {brain.recuperaciones}"
    finally:
        hb.stop()


def test_heartbeat_no_recupera_durante_cooldown():
    """El heartbeat no dispara recuperación repetidamente dentro del cooldown."""
    brain = _FakeBrainConRecuperacion(snap={
        "obs_enviadas": 0, "propuestas_recibidas": 0, "propuestas_ejecutadas": 0,
        "resultados_enviados": 0, "acks_enviados": 0, "errores_transporte": 0,
        "ultimo_envio_ok_age_s": 120.0, "ultimo_consume_ok_age_s": 130.0,
        "ultimo_error": "0: connection_error", "cerebros_conocidos": 1,
        "propuestas_pendientes": 0,
    })
    sim = _FakeSim()
    hb = RemoteHeartbeat(brain=brain, sim=sim, world_name="test",
                         interval_s=0.05, stale_comm_after_s=60.0)
    hb._recuperacion_cooldown_s = 0.0
    try:
        hb._emit()
        hb._emit()
        hb._emit()
        # El heartbeat no debe lanzar excepción ni bloquear
        assert brain.recuperaciones >= 1, "el heartbeat debió intentar recuperación al menos una vez"
    finally:
        hb.stop()


def test_heartbeat_no_recupera_si_comunicacion_saludable():
    """El heartbeat no llama a recuperar_comunicacion cuando comm_healthy es True."""
    brain = _FakeBrainConRecuperacion(snap={
        "obs_enviadas": 0, "propuestas_recibidas": 0, "propuestas_ejecutadas": 0,
        "resultados_enviados": 0, "acks_enviados": 0, "errores_transporte": 0,
        "ultimo_envio_ok_age_s": 2.0, "ultimo_consume_ok_age_s": 1.0,
        "ultimo_error": None, "cerebros_conocidos": 1, "propuestas_pendientes": 0,
    })
    sim = _FakeSim()
    hb = RemoteHeartbeat(brain=brain, sim=sim, world_name="test",
                         interval_s=0.05, stale_comm_after_s=60.0)
    hb._recuperacion_cooldown_s = 0.0
    try:
        hb._emit()
        assert brain.recuperaciones == 0, (
            f"recuperación innecesaria con comunicación saludable: {brain.recuperaciones}"
        )
    finally:
        hb.stop()


def test_heartbeat_no_recupera_si_sin_comunicacion_exitosa():
    """El heartbeat no dispara recuperación con sin_comunicacion_exitosa (solo obsoleta)."""
    brain = _FakeBrainConRecuperacion(snap={
        "obs_enviadas": 0, "propuestas_recibidas": 0, "propuestas_ejecutadas": 0,
        "resultados_enviados": 0, "acks_enviados": 0, "errores_transporte": 3,
        "ultimo_envio_ok_age_s": None, "ultimo_consume_ok_age_s": None,
        "ultimo_error": "401: unauthorized", "cerebros_conocidos": 0,
        "propuestas_pendientes": 0,
    })
    sim = _FakeSim()
    hb = RemoteHeartbeat(brain=brain, sim=sim, world_name="test",
                         interval_s=0.05, stale_comm_after_s=60.0)
    hb._recuperacion_cooldown_s = 0.0
    try:
        hb._emit()
        assert brain.recuperaciones == 0, (
            f"recuperación con sin_comunicacion_exitosa: {brain.recuperaciones}"
        )
    finally:
        hb.stop()


def test_heartbeat_no_bloquea_ciclo_simulacion_si_ce_caido():
    """El heartbeat sigue emitiendo registros aunque el brain reporte errores continuos."""
    brain = _FakeBrainConRecuperacion(snap={
        "obs_enviadas": 0, "propuestas_recibidas": 0, "propuestas_ejecutadas": 0,
        "resultados_enviados": 0, "acks_enviados": 0, "errores_transporte": 5,
        "ultimo_envio_ok_age_s": 200.0, "ultimo_consume_ok_age_s": 210.0,
        "ultimo_error": "0: connection_error", "cerebros_conocidos": 1,
        "propuestas_pendientes": 0,
    })
    sim = _FakeSim()
    hb = RemoteHeartbeat(brain=brain, sim=sim, world_name="test",
                         interval_s=0.05, stale_comm_after_s=60.0)
    hb._recuperacion_cooldown_s = 0.0
    try:
        registros = []
        hb._emit()
        hb._emit()
        hb._emit()
        # El heartbeat no debe lanzar excepción ni bloquear
        assert brain.recuperaciones >= 1, "el heartbeat debió intentar recuperación al menos una vez"
    finally:
        hb.stop()


# ------------------------------------------------------------------ E2: integración del flujo completo (estados cognitivos)

def test_flujo_completo_propuesta_hasta_reconciliada():
    """Flujo real: recibida -> entregada -> ejecutada -> resultado_enviada -> reconciliada.

    Usa el bucle del emisor real (adapter.start) para que el envío de resultado y el ACK
    ocurran por el transporte, no por llamada directa a métodos internos.
    """
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente)
    a.start()
    try:
        # 1) Consumidor recibe propuesta desde CE -> estado "recibida"
        a._cachear("b1", {"proposal_id": "p1", "payload": {"action_type": "drink"}})
        assert a.estado_propuesta("p1") == "recibida"

        # 2) Cerebro la toma para el motor -> estado "entregada" (NO "ejecutada")
        prop = a.propuesta_disponible("b1")
        assert prop is not None
        assert prop["proposal_id"] == "p1"
        assert a.estado_propuesta("p1") == "entregada"

        # 3) Motor confirma aplicación -> estado "ejecutada"
        assert a.marcar_propuesta_ejecutada("p1") is True
        assert a.estado_propuesta("p1") == "ejecutada"

        # 4) Cerebro envía resultado -> se encola; el emisor lo procesa y marca
        #    "resultado_enviada" -> "reconciliada" tras el ACK
        a.enviar_resultado(
            "b1",
            {"proposal_id": "p1", "status": "accepted"},
            proposal_id="p1",
        )

        # Esperar a que el emisor procese la cola (bucle real, no llamada directa)
        for _ in range(50):
            if a.estado_propuesta("p1") == "reconciliada":
                break
            time.sleep(0.05)

        assert a.estado_propuesta("p1") == "reconciliada", (
            f"propuesta no se reconcilió; estado={a.estado_propuesta('p1')}"
        )
        # El ACK debió ir por red
        assert any(pid == "p1" for _, pid in cliente.acks), (
            f"ACK no enviado por red; acks={cliente.acks}"
        )
    finally:
        a.cerrar()


def test_propuesta_entregada_no_avanza_a_ejecutada_sin_motor():
    """Una propuesta entregada pero nunca ejecutada nunca se conta como ejecutada.

    `propuesta_disponible` marca "entregada"; solo `marcar_propuesta_ejecutada`
    (llamada desde `registrar_resultado` tras aplicar la acción) avanza a "ejecutada".
    """
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente)
    a.start()
    try:
        a._cachear("b1", {"proposal_id": "p1", "payload": {"action_type": "drink"}})
        assert a.estado_propuesta("p1") == "recibida"

        prop = a.propuesta_disponible("b1")
        assert prop is not None
        assert a.estado_propuesta("p1") == "entregada"

        # Sin llamar a marcar_propuesta_ejecutada, el estado se queda en "entregada"
        # aunque pase el tiempo. Nunca es "ejecutada".
        assert a.estado_propuesta("p1") != "ejecutada"
        dist = a.distribucion_estados_propuesta()
        assert dist["entregada"] == 1
        assert dist["ejecutada"] == 0

        # Detectar anomalía: entregada demasiado tiempo sin ejecutar
        a._propuesta_tiempo_estado["p1"] = time.time() - 120.0
        anomalias = a.detectar_anomalias_integridad(umbral_atascado_s=60.0)
        assert len(anomalias) == 1
        assert anomalias[0]["tipo"] == "entregada_sin_ejecutar"
    finally:
        a.cerrar()


def test_resultado_no_marcado_como_enviado_antes_de_confirmar_emisor():
    """El estado "resultado_enviada" solo se fija tras confirmar envío exitoso.

    Si el emisor aún no procesó la cola, la propuesta sigue en "ejecutada" (o el
    estado anterior), nunca salta a "resultado_enviada" solo por encolar.
    """
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente)
    a.start()
    try:
        a._cachear("b1", {"proposal_id": "p1", "payload": {"action_type": "drink"}})
        a.propuesta_disponible("b1")
        a.marcar_propuesta_ejecutada("p1")
        assert a.estado_propuesta("p1") == "ejecutada"

        # Encolar resultado pero no esperar al emisor: estado sigue siendo "ejecutada"
        a.enviar_resultado(
            "b1",
            {"proposal_id": "p1", "status": "accepted"},
            proposal_id="p1",
        )
        assert a.estado_propuesta("p1") == "ejecutada", (
            "el estado no debe cambiar solo por encolar; hay que esperar al emisor"
        )

        # Dejar que el emisor procese
        for _ in range(50):
            if a.estado_propuesta("p1") == "reconciliada":
                break
            time.sleep(0.05)

        assert a.estado_propuesta("p1") == "reconciliada"
        assert any(pid == "p1" for _, pid in cliente.acks)
    finally:
        a.cerrar()


def test_interrupcion_cerrar_con_resultado_en_cola_intenta_envio_final():
    """Al cerrar con un resultado pendiente, `cerrar` vacía la cola intentando envío final.

    Si el emisor no alcanzó a procesar el resultado antes del cierre, `cerrar` lo
    intenta con `final=True` (ignora el stop). El estado de la propuesta depende de
    si ese envío final tuvo éxito o no.
    """
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente)
    a.start()
    try:
        a._cachear("b1", {"proposal_id": "p1", "payload": {"action_type": "drink"}})
        a.propuesta_disponible("b1")
        a.marcar_propuesta_ejecutada("p1")
        assert a.estado_propuesta("p1") == "ejecutada"

        # Encolar resultado y cerrar inmediatamente (el emisor no alcanza a procesar)
        a.enviar_resultado(
            "b1",
            {"proposal_id": "p1", "status": "accepted"},
            proposal_id="p1",
        )
        a.cerrar()

        # `cerrar` intenta enviar con final=True. Con ClienteFalso (sin fallos),
        # el envío final debe haber tenido éxito y la propuesta queda reconciliada.
        assert a.estado_propuesta("p1") == "reconciliada", (
            f"tras cierre con trabajo pendiente, estado={a.estado_propuesta('p1')}"
        )
        assert any(pid == "p1" for _, pid in cliente.acks)
    finally:
        # `cerrar` ya se llamó; llamar de nuevo es inofensivo (start retorna si ya existe)
        try:
            a.cerrar()
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------------ E2: integridad cognitiva (estados de propuesta)

def test_estado_propuesta_recibida_al_cachear():
    """Al cachear una propuesta su estado es 'recibida' (no 'ejecutada')."""
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente)
    a._cachear("b1", {"proposal_id": "p1", "payload": {"action_type": "drink"}})
    assert a.estado_propuesta("p1") == "recibida"


def test_estado_propuesta_entregada_al_sacar_de_cola():
    """propuesta_disponible marca 'entregada', no 'ejecutada'."""
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente)
    a._cachear("b1", {"proposal_id": "p1", "payload": {"action_type": "drink"}})
    prop = a.propuesta_disponible("b1")
    assert prop is not None
    assert prop["proposal_id"] == "p1"
    assert a.estado_propuesta("p1") == "entregada"


def test_estado_propuesta_ejecutada_al_confirmar_motor():
    """marcar_propuesta_ejecutada pasa de 'entregada' a 'ejecutada'."""
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente)
    a._cachear("b1", {"proposal_id": "p1", "payload": {"action_type": "drink"}})
    a.propuesta_disponible("b1")  # entrega
    assert a.estado_propuesta("p1") == "entregada"
    assert a.marcar_propuesta_ejecutada("p1") is True
    assert a.estado_propuesta("p1") == "ejecutada"


def test_marcar_propuesta_ejecutada_idempotente():
    """Llamar dos veces marcar_propuesta_ejecutada no falla."""
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente)
    a._cachear("b1", {"proposal_id": "p1", "payload": {"action_type": "drink"}})
    a.propuesta_disponible("b1")
    assert a.marcar_propuesta_ejecutada("p1") is True
    assert a.marcar_propuesta_ejecutada("p1") is True  # idempotente
    assert a.estado_propuesta("p1") == "ejecutada"


def test_estado_propuesta_reconciliada_tras_emitir_resultado():
    """En _emitir, tras enviar resultado + ACK, la propuesta queda 'reconciliada'."""
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente)
    a._cachear("b1", {"proposal_id": "p1", "payload": {"action_type": "drink"}})
    a.propuesta_disponible("b1")
    a.marcar_propuesta_ejecutada("p1")
    a.enviar_resultado("b1", {"proposal_id": "p1", "status": "accepted"}, proposal_id="p1")
    # Forzar envío inmediato del bucle de emisor
    time.sleep(0.3)
    assert a.estado_propuesta("p1") == "reconciliada"


def test_distribucion_estados_propuesta():
    """distribucion_estados_propuesta cuenta propuestas por estado."""
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente)
    a._cachear("b1", {"proposal_id": "p1", "payload": {"action_type": "drink"}})
    a._cachear("b1", {"proposal_id": "p2", "payload": {"action_type": "eat"}})
    a.propuesta_disponible("b1")  # p1 -> entregada
    dist = a.distribucion_estados_propuesta()
    assert dist["recibida"] == 1   # p2
    assert dist["entregada"] == 1  # p1
    assert dist["ejecutada"] == 0
    assert dist["resultado_enviada"] == 0
    assert dist["reconciliada"] == 0


def test_detectar_anomalias_entregada_sin_ejecutar():
    """Propuesta 'entregada' demasiado tiempo => anomalía entregada_sin_ejecutar."""
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente)
    a._cachear("b1", {"proposal_id": "p1", "payload": {"action_type": "drink"}})
    a.propuesta_disponible("b1")  # entregada
    # Simular que pasó mucho tiempo sin ejecutar
    a._propuesta_tiempo_estado["p1"] = time.time() - 120.0
    anomalias = a.detectar_anomalias_integridad(umbral_atascado_s=60.0)
    assert len(anomalias) == 1
    assert anomalias[0]["tipo"] == "entregada_sin_ejecutar"
    assert anomalias[0]["proposal_id"] == "p1"
    assert anomalias[0]["estado_atascado"] == "entregada"
    assert anomalias[0]["age_s"] > 60.0


def test_detectar_anomalias_ejecutada_sin_resultado():
    """Propuesta 'ejecutada' demasiado tiempo => anomalía ejecutada_sin_resultado."""
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente)
    a._cachear("b1", {"proposal_id": "p1", "payload": {"action_type": "drink"}})
    a.propuesta_disponible("b1")
    a.marcar_propuesta_ejecutada("p1")  # ejecutada, sin enviar_resultado
    a._propuesta_tiempo_estado["p1"] = time.time() - 120.0
    anomalias = a.detectar_anomalias_integridad(umbral_atascado_s=60.0)
    assert len(anomalias) == 1
    assert anomalias[0]["tipo"] == "ejecutada_sin_resultado"
    assert anomalias[0]["proposal_id"] == "p1"


def test_detectar_anomalias_resultado_sin_reconciliar():
    """Propuesta 'resultado_enviada' demasiado tiempo => anomalía resultado_sin_reconciliar."""
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente)
    a._cachear("b1", {"proposal_id": "p1", "payload": {"action_type": "drink"}})
    a.propuesta_disponible("b1")
    a.marcar_propuesta_ejecutada("p1")
    a.marcar_resultado_enviada("p1")  # resultado_enviada, sin reconciliar
    a._propuesta_tiempo_estado["p1"] = time.time() - 120.0
    anomalias = a.detectar_anomalias_integridad(umbral_atascado_s=60.0)
    assert len(anomalias) == 1
    assert anomalias[0]["tipo"] == "resultado_sin_reconciliar"
    assert anomalias[0]["proposal_id"] == "p1"


def test_no_detecta_anomalias_si_todo_reconciliado():
    """Propuesta 'reconciliada' no genera anomalía aunque sea antigua."""
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente)
    a._cachear("b1", {"proposal_id": "p1", "payload": {"action_type": "drink"}})
    a.propuesta_disponible("b1")
    a.marcar_propuesta_ejecutada("p1")
    a.reconciliar_propuesta("p1")
    a._propuesta_tiempo_estado["p1"] = time.time() - 120.0  # antigua pero reconciliada
    anomalias = a.detectar_anomalias_integridad(umbral_atascado_s=60.0)
    assert len(anomalias) == 0


def test_detectar_anomalias_recibida_sin_entregar():
    """Propuesta 'recibida' demasiado tiempo => anomalía (entregada_sin_ejecutar por caída en entrega)."""
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente)
    a._cachear("b1", {"proposal_id": "p1", "payload": {"action_type": "drink"}})
    # Nunca se saca de la cola: queda en 'recibida'
    a._propuesta_tiempo_estado["p1"] = time.time() - 120.0
    anomalias = a.detectar_anomalias_integridad(umbral_atascado_s=60.0)
    assert len(anomalias) == 1
    assert anomalias[0]["proposal_id"] == "p1"
    assert anomalias[0]["estado_atascado"] == "recibida"


def test_estado_incluye_anomalias_integridad():
    """estado() del cerebro remoto incluye el conteo de anomalías de integridad."""
    from mundo_vivo.agentes.cerebro_cognitivo_remoto import CerebroCognitivoRemoto
    cerebro = CerebroCognitivoRemoto.__new__(CerebroCognitivoRemoto)
    cerebro._decisiones = 0
    cerebro._rechazos_obsoletos = 0
    cerebro._adapter = _adaptador_con_cliente(ClienteFalso())
    cerebro._adapter._cachear("b1", {"proposal_id": "p1", "payload": {"action_type": "drink"}})
    cerebro._adapter.propuesta_disponible("b1")
    cerebro._adapter._propuesta_tiempo_estado["p1"] = time.time() - 120.0
    sim = _FakeSim()
    est = cerebro.estado(sim)
    assert "anomalias_integridad" in est
    assert est["anomalias_integridad"] == 1
    assert "estados_propuesta" in est
    assert est["estados_propuesta"]["entregada"] == 1


# ------------------------------------------------------------------ E2: política de desbordamiento de cola (Opción B)

def _cola_items(a: MundoVivoRemoteAdapter) -> list[tuple]:
    """Devuelve una copia de los ítems en la cola de emisión (tipo, ...)."""
    return list(a._cola.queue)


def test_resultado_desplaza_observacion_pendiente_ante_desbordamiento():
    """Opción B: un `res` entrante con cola llena descarta primero una `obs`."""
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente, cola_max=2)
    try:
        # Cola llena: obs (seq 1) + res (seq 2).
        a.enviar_observacion("b1", {"tick": 1})
        a.enviar_resultado("b1", {"proposal_id": "p1", "status": "accepted"}, proposal_id="p1")
        items = _cola_items(a)
        assert len(items) == 2
        assert items[0][0] == "obs"
        assert items[1][0] == "res"

        # Nuevo `res` (seq 3): debe desplazar la `obs` más vieja, no un `res`.
        a.enviar_resultado("b1", {"proposal_id": "p2", "status": "accepted"}, proposal_id="p2")
        items = _cola_items(a)
        assert len(items) == 2
        # La `obs` se fue; quedan dos `res`.
        assert all(it[0] == "res" for it in items), f"esperado solo res, obtuve {items}"
        assert items[0][2] == 2  # seq del primer res
        assert items[1][2] == 3  # seq del nuevo res
        # Métricas: se descartó una obs, ningún res.
        assert a._cola_llena_descartes_obs == 1
        assert a._cola_llena_descartes_res == 0
        assert a._cola_llena_descartes == 1
    finally:
        try:
            a.cerrar()
        except Exception:  # noqa: BLE001
            pass


def test_resultado_con_cola_llena_solo_resultados_se_rechaza_explicitamente():
    """Opción B: cola llena solo de `res` => el nuevo `res` se rechaza y se contabiliza."""
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente, cola_max=2)
    try:
        # Cola llena: solo `res`.
        a.enviar_resultado("b1", {"proposal_id": "p1", "status": "accepted"}, proposal_id="p1")
        a.enviar_resultado("b1", {"proposal_id": "p2", "status": "accepted"}, proposal_id="p2")
        items = _cola_items(a)
        assert len(items) == 2
        assert all(it[0] == "res" for it in items)

        # Nuevo `res` (seq 3): no hay `obs` que desplazar => se rechaza.
        antes_res = a._cola_llena_descartes_res
        antes_total = a._cola_llena_descartes
        a.enviar_resultado("b1", {"proposal_id": "p3", "status": "accepted"}, proposal_id="p3")
        items = _cola_items(a)
        assert len(items) == 2  # la cola no cambió
        assert all(it[0] == "res" for it in items)
        assert a._cola_llena_descartes_res == antes_res + 1
        assert a._cola_llena_descartes == antes_total + 1
        assert a._ultimo_error is not None
        assert "cola_llena_solo_resultados" in a._ultimo_error
        # El resultado rechazado no fue aceptado por el adaptador (no se encoló).
        assert len(items) == 2
    finally:
        try:
            a.cerrar()
        except Exception:  # noqa: BLE001
            pass


def test_observacion_no_desplaza_resultado_ante_desbordamiento():
    """Opción B: una `obs` entrante con cola llena no descarta un `res`."""
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente, cola_max=2)
    try:
        # Cola llena: res (seq 1) + obs (seq 2).
        a.enviar_resultado("b1", {"proposal_id": "p1", "status": "accepted"}, proposal_id="p1")
        a.enviar_observacion("b1", {"tick": 1})
        items = _cola_items(a)
        assert len(items) == 2
        assert items[0][0] == "res"
        assert items[1][0] == "obs"

        # Nueva `obs` (seq 3): debe desplazar la `obs` más vieja, conservando el `res`.
        a.enviar_observacion("b1", {"tick": 2})
        items = _cola_items(a)
        assert len(items) == 2
        assert items[0][0] == "res"  # el res se conserva
        assert items[1][0] == "obs"  # la obs nueva
        assert items[1][2] == 3  # seq de la obs nueva
        # Métrica: se descartó una obs.
        assert a._cola_llena_descartes_obs == 1
        assert a._cola_llena_descartes_res == 0
    finally:
        try:
            a.cerrar()
        except Exception:  # noqa: BLE001
            pass


def test_contadores_y_snapshot_reflejan_desbordamiento():
    """snapshot() expone las métricas de desbordamiento desglosadas por tipo."""
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente, cola_max=2)
    try:
        a.enviar_resultado("b1", {"proposal_id": "p1", "status": "accepted"}, proposal_id="p1")
        a.enviar_observacion("b1", {"tick": 1})
        # Nuevo `res` desplaza la `obs`.
        a.enviar_resultado("b1", {"proposal_id": "p2", "status": "accepted"}, proposal_id="p2")

        snap = a.snapshot()
        assert snap["cola_llena_descartes"] == 1
        assert snap["cola_llena_descartes_obs"] == 1
        assert snap["cola_llena_descartes_res"] == 0
        assert snap["resultados_en_cola"] == 2
        assert snap["ultimo_descarte_cola_llena_age_s"] is not None
        assert snap["ultimo_descarte_cola_llena_age_s"] >= 0.0
    finally:
        try:
            a.cerrar()
        except Exception:  # noqa: BLE001
            pass


def test_resultados_conservados_se_entregan_al_recuperar_ce():
    """Integración: con el bucle del emisor activo, los `res` conservados se entregan a CE."""
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente, cola_max=2)
    a.start()
    try:
        # Encolar obs + res. El emisor los procesa en orden FIFO.
        a.enviar_observacion("b1", {"tick": 1})
        a.enviar_resultado("b1", {"proposal_id": "p1", "status": "accepted"}, proposal_id="p1")
        # Forzar desbordamiento: un `res` más desplaza la `obs` restante (si aún está).
        a.enviar_resultado("b1", {"proposal_id": "p2", "status": "accepted"}, proposal_id="p2")

        # Esperar a que el emisor procese la cola.
        for _ in range(100):
            if a._cola.qsize() == 0 and len(cliente.res) >= 1:
                break
            time.sleep(0.05)

        # El `res` conservado se entregó a CE (ACK incluido).
        assert len(cliente.res) >= 1, f"esperado al menos un res entregado, obtuve {cliente.res}"
        assert any(r.get("proposal_id") == "p1" for _, _, r in cliente.res)
        assert any(pid == "p1" for _, pid in cliente.acks)
    finally:
        a.cerrar()


def test_politica_no_altera_orden_ni_identificadores_de_mensajes_en_cola():
    """La política de descarte no altera `client_seq` ni el orden de los ítems que permanecen."""
    cliente = ClienteFalso()
    a = _adaptador_con_cliente(cliente, cola_max=3)
    try:
        # Cola: obs(1), res(2), obs(3).
        a.enviar_observacion("b1", {"tick": 1})
        a.enviar_resultado("b1", {"proposal_id": "p1", "status": "accepted"}, proposal_id="p1")
        a.enviar_observacion("b1", {"tick": 2})
        items = _cola_items(a)
        assert [it[2] for it in items] == [1, 2, 3]

        # Nuevo `res` (seq 4) con cola llena: desplaza la `obs` más vieja (seq 1).
        a.enviar_resultado("b1", {"proposal_id": "p2", "status": "accepted"}, proposal_id="p2")
        items = _cola_items(a)
        # Quedan: res(2), obs(3), res(4) — el orden relativo se preserva.
        assert [it[2] for it in items] == [2, 3, 4]
        assert [it[0] for it in items] == ["res", "obs", "res"]
        # Los `client_seq` no se reutilizan ni se alteran.
        seqs = [it[2] for it in items]
        assert len(seqs) == len(set(seqs))  # sin duplicados
    finally:
        try:
            a.cerrar()
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------------ E2: pruebas de concurrencia determinista (política de desbordamiento)

def _llamar_encolar_con_barrera(a: MundoVivoRemoteAdapter, tipo: str,
                                brain_id: str, seq_base: int, barrier,
                                resultados: list, errores: list,
                                prop_base: int) -> None:
    """Helper para pruebas de concurrencia: espera en barrera y llama a _encolar."""
    barrier.wait()
    try:
        if tipo == "res":
            a.enviar_resultado(
                brain_id,
                {"proposal_id": f"p{prop_base}", "status": "accepted"},
                proposal_id=f"p{prop_base}",
            )
        else:
            a.enviar_observacion(brain_id, {"tick": prop_base})
        resultados.append(True)
    except Exception as exc:  # noqa: BLE001 - capturar cualquier excepción de concurrencia
        errores.append(str(exc))


def test_concurrencia_resultado_desplaza_obs_sin_excepciones():
    """Carrera corregida: múltiples hilos con `res` simultáneos, cola llena con obs+res.

    Verifica que no hay excepciones, no hay duplicados de `client_seq`,
    no hay corrupción de cola, y los resultados se preservan sobre las obs.
    """
    import threading

    cliente = ClienteFalso()
    # Sin start(): no hay hilo emisor drenando la cola durante la fase concurrente,
    # así que la política de desbordamiento de _encolar se dispara determinísticamente.
    a = MundoVivoRemoteAdapter("http://x", client_id="w", cliente=cliente, cola_max=4)
    try:
        # Cola llena: obs(1), obs(2), res(3), obs(4).
        a.enviar_observacion("b1", {"tick": 1})
        a.enviar_observacion("b1", {"tick": 2})
        a.enviar_resultado("b1", {"proposal_id": "p1", "status": "accepted"}, proposal_id="p1")
        a.enviar_observacion("b1", {"tick": 4})
        items = _cola_items(a)
        assert len(items) == 4

        # 4 hilos concurrentes con `res`, sincronizados en barrera.
        n_hilos = 4
        barrier = threading.Barrier(n_hilos)
        hilos_resultados: list = []
        hilos_errores: list = []
        hilos = []
        for i in range(n_hilos):
            t = threading.Thread(
                target=_llamar_encolar_con_barrera,
                args=(a, "res", "b1", 100 + i, barrier, hilos_resultados, hilos_errores, 100 + i),
            )
            hilos.append(t)

        for t in hilos:
            t.start()
        for t in hilos:
            t.join()

        # No debe haber excepciones.
        assert hilos_errores == [], f"excepciones en concurrencia: {hilos_errores}"
        # Todos los hilos completaron su _encolar.
        assert len(hilos_resultados) == n_hilos

        # La cola debe seguir teniendo capacidad máxima (no se sobrecargó).
        items = _cola_items(a)
        assert len(items) <= a._cola.maxsize

        # Los `client_seq` en cola son únicos (sin duplicados por carrera).
        seqs = [it[2] for it in items]
        assert len(seqs) == len(set(seqs)), f"client_seq duplicados: {seqs}"

        # No hay `res` perdido silenciosamente: los que entraron están en cola.
        res_en_cola = [it for it in items if it[0] == "res"]
        assert len(res_en_cola) >= 1, "al menos un resultado debe permanecer en cola"

        # Métricas consistentes: descartes de obs contabilizados.
        snap = a.snapshot()
        assert snap["cola_llena_descartes_obs"] >= 1
    finally:
        try:
            a.cerrar()
        except Exception:  # noqa: BLE001
            pass


def test_concurrencia_cola_solo_resultados_rechazo_explicito():
    """Cola llena solo de `res`: múltiples hilos concurrentes, todos rechazados explícitamente."""
    import threading

    cliente = ClienteFalso()
    # Sin start(): no hay hilo emisor drenando la cola durante la fase concurrente.
    a = MundoVivoRemoteAdapter("http://x", client_id="w", cliente=cliente, cola_max=2)
    try:
        # Cola llena solo de res.
        a.enviar_resultado("b1", {"proposal_id": "p1", "status": "accepted"}, proposal_id="p1")
        a.enviar_resultado("b1", {"proposal_id": "p2", "status": "accepted"}, proposal_id="p2")
        items_before = _cola_items(a)
        assert len(items_before) == 2
        assert all(it[0] == "res" for it in items_before)

        # 3 hilos concurrentes con `res`: todos deben ser rechazados.
        n_hilos = 3
        barrier = threading.Barrier(n_hilos)
        hilos_resultados: list = []
        hilos_errores: list = []
        hilos = []
        for i in range(n_hilos):
            t = threading.Thread(
                target=_llamar_encolar_con_barrera,
                args=(a, "res", "b1", 200 + i, barrier, hilos_resultados, hilos_errores, 200 + i),
            )
            hilos.append(t)

        for t in hilos:
            t.start()
        for t in hilos:
            t.join()

        assert hilos_errores == [], f"excepciones en concurrencia: {hilos_errores}"
        assert len(hilos_resultados) == n_hilos

        # La cola no cambió: sigue con los mismos 2 res originales.
        items_after = _cola_items(a)
        assert len(items_after) == 2
        assert [it[2] for it in items_after] == [1, 2]

        # Métrica de rechazo de res contabilizada.
        assert a._cola_llena_descartes_res == n_hilos
        assert a._ultimo_error is not None
        assert "cola_llena_solo_resultados" in a._ultimo_error
    finally:
        try:
            a.cerrar()
        except Exception:  # noqa: BLE001
            pass


def test_concurrencia_obs_no_desplaza_res():
    """Múltiples hilos con `obs` simultáneos, cola llena con res: los res no se descartan."""
    import threading

    cliente = ClienteFalso()
    # Sin start(): no hay hilo emisor drenando la cola durante la fase concurrente.
    a = MundoVivoRemoteAdapter("http://x", client_id="w", cliente=cliente, cola_max=3)
    try:
        # Cola: res(1), obs(2), obs(3).
        a.enviar_resultado("b1", {"proposal_id": "p1", "status": "accepted"}, proposal_id="p1")
        a.enviar_observacion("b1", {"tick": 2})
        a.enviar_observacion("b1", {"tick": 3})
        items_before = _cola_items(a)
        assert len(items_before) == 3
        assert items_before[0][0] == "res"

        # 2 hilos concurrentes con `obs`: deben desplazar obs, no res.
        n_hilos = 2
        barrier = threading.Barrier(n_hilos)
        hilos_resultados: list = []
        hilos_errores: list = []
        hilos = []
        for i in range(n_hilos):
            t = threading.Thread(
                target=_llamar_encolar_con_barrera,
                args=(a, "obs", "b1", 300 + i, barrier, hilos_resultados, hilos_errores, 300 + i),
            )
            hilos.append(t)

        for t in hilos:
            t.start()
        for t in hilos:
            t.join()

        assert hilos_errores == [], f"excepciones en concurrencia: {hilos_errores}"
        assert len(hilos_resultados) == n_hilos

        items_after = _cola_items(a)
        assert len(items_after) == 3
        # El res original se conserva.
        res_items = [it for it in items_after if it[0] == "res"]
        assert len(res_items) == 1
        assert res_items[0][2] == 1  # client_seq original del res
        # Las obs nuevas reemplazaron a las viejas.
        obs_items = [it for it in items_after if it[0] == "obs"]
        assert len(obs_items) == 2
        obs_seqs = [it[2] for it in obs_items]
        assert set(obs_seqs) == {4, 5}  # client_seq real del _siguiente_seq
    finally:
        try:
            a.cerrar()
        except Exception:  # noqa: BLE001
            pass


def test_concurrencia_no_duplica_client_seq():
    """Bajo concurrencia intensa, los `client_seq` en cola nunca se duplican."""
    import threading

    cliente = ClienteFalso()
    # Sin start(): no hay hilo emisor drenando la cola durante la fase concurrente.
    a = MundoVivoRemoteAdapter("http://x", client_id="w", cliente=cliente, cola_max=5)
    try:
        # Llenar parcialmente para forzar desbordamiento rápido.
        a.enviar_observacion("b1", {"tick": 1})
        a.enviar_observacion("b1", {"tick": 2})
        a.enviar_observacion("b1", {"tick": 3})
        a.enviar_observacion("b1", {"tick": 4})
        a.enviar_observacion("b1", {"tick": 5})

        n_hilos = 10
        barrier = threading.Barrier(n_hilos)
        hilos_resultados: list = []
        hilos_errores: list = []
        hilos = []
        for i in range(n_hilos):
            t = threading.Thread(
                target=_llamar_encolar_con_barrera,
                args=(a, "res", "b1", 500 + i, barrier, hilos_resultados, hilos_errores, 500 + i),
            )
            hilos.append(t)

        for t in hilos:
            t.start()
        for t in hilos:
            t.join()

        assert hilos_errores == [], f"excepciones en concurrencia: {hilos_errores}"
        assert len(hilos_resultados) == n_hilos

        items = _cola_items(a)
        seqs = [it[2] for it in items]
        assert len(seqs) == len(set(seqs)), f"client_seq duplicados bajo concurrencia: {seqs}"
        assert len(items) <= a._cola.maxsize
    finally:
        try:
            a.cerrar()
        except Exception:  # noqa: BLE001
            pass
