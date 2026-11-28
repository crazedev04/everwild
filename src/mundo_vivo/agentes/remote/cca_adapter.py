"""Adaptador remoto de CCA para Mundo Vivo (primera integración).

Usa EXCLUSIVAMENTE la API pública de la distribución Cognitive Engine
(`cognitive_engine.api.client.CcaClient`). NO instancia `CognitiveEngineService`,
`SQLiteBrainRepository`, `Runtime` ni el scheduler: ésos viven del otro lado del
servicio. Acá sólo vive la traducción de transporte y la concurrencia acotada.

Concurrencia (el tick NUNCA espera a CCA):
- Un hilo emisor desaloja una cola acotada: `enviar_observacion`/`enviar_resultado`
  encolan y vuelven. Si CCA no responde, el ítem se reintenta con el MISMO
  `client_seq` (mismo `msg_id` ⇒ idempotente del lado del servidor).
- Un hilo consumidor consulta `pending_proposals` por cerebro (contrato real de
  entrega: reintento hasta ACK) y llena una caché por habitante.
- `propuesta_disponible` saca de la caché sin bloquear; si no hay, la simulación
  continúa (el cerebro devuelve "esperar").
"""

from __future__ import annotations

import logging
import queue
import threading
from typing import Any, Optional

try:  # API pública de la distribución CCA
    from cognitive_engine.api.client import CcaClient, CcaError
except Exception:  # noqa: BLE001 - se maneja al construir el adaptador
    CcaClient = None  # type: ignore
    CcaError = Exception  # type: ignore

logger = logging.getLogger(__name__)


class MundoVivoRemoteAdapter:
    """Transporte remoto de CCA con cola emisora y consumidor de propuestas."""

    def __init__(
        self,
        base_url: str,
        *,
        token: Optional[str] = None,
        token_admin: Optional[str] = None,
        client_id: str,
        timeout: float = 5.0,
        poll_interval: float = 0.1,
        cola_max: int = 256,
        cliente: Any = None,
    ) -> None:
        inyectado = cliente is not None
        if cliente is None:
            if CcaClient is None:
                raise RuntimeError(
                    "Cognitive Engine (distribución) no está instalado. Instalá la rama "
                    "feat/distribution en modo editable; no se copia código de CCA acá."
                )
            cliente = CcaClient(base_url, token=token, timeout=timeout)
        self.client_id = client_id
        self.poll_interval = poll_interval
        self._cliente = cliente
        self._token_restringido = token
        # Cliente ADMIN (token con acceso total `*`) para crear/listar cerebros. Si no se
        # configura `token_admin` (o el cliente viene inyectado en tests), reutiliza el
        # cliente restringido. El token administrativo NO se reparte: sólo vive acá.
        self._token_admin_configurado = bool(token_admin) and not inyectado
        if not inyectado and token_admin and CcaClient is not None:
            self._cliente_admin = CcaClient(base_url, token=token_admin, timeout=timeout)
        else:
            self._cliente_admin = self._cliente
        self._cola: "queue.Queue[tuple]" = queue.Queue(maxsize=cola_max)
        self._seq: dict[str, int] = {}
        self._seq_lock = threading.Lock()
        self._propuestas: dict[str, list[dict[str, Any]]] = {}
        self._vistas: set[str] = set()
        self._ejecutadas: set[str] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._emisor: Optional[threading.Thread] = None
        self._consumidor: Optional[threading.Thread] = None
        self._conocidos: set[str] = set()
        self._autorizados: set[str] = set()
        # Catálogos de capacidades ya enviados y verificados por cerebro (evita re-POST
        # por tick; se recupera ante reinicios/reconexiones porque el adapter nuevo parte
        # con el set vacío y vuelve a registrar en el próximo alta).
        self._catalogos_ok: set[str] = set()
        self.errores = 0
        # Observabilidad: contadores y marcas de la última comunicación exitosa con
        # CE por tipo. El heartbeat los usa para distinguir "conectado" de "activo"
        # y para reconstruir el recorrido observación→propuesta→resultado→ACK.
        self._obs_enviadas = 0
        self._resultados_enviados = 0
        self._acks_enviados = 0
        self._propuestas_recibidas = 0
        self._propuestas_ejecutadas = 0
        self._ultimo_envio_ok: Optional[float] = None
        self._ultimo_consume_ok: Optional[float] = None
        self._ultimo_error: Optional[str] = None

    # ---------------------------------------------------------- ciclo de vida
    def start(self) -> None:
        if self._emisor is not None:
            return
        self._stop.clear()
        self._emisor = threading.Thread(target=self._bucle_emisor, name="cca-emisor", daemon=True)
        self._consumidor = threading.Thread(target=self._bucle_consumidor, name="cca-consumidor", daemon=True)
        self._emisor.start()
        self._consumidor.start()

    def cerrar(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._emisor is not None:
            self._emisor.join(timeout=timeout)
        # Vacía lo que haya quedado en la cola (mejor esfuerzo): un resultado encolado
        # pero no enviado NO debe confirmarse por ACK; se intenta enviarlo acá.
        while True:
            try:
                item = self._cola.get_nowait()
            except queue.Empty:
                break
            tipo, brain_id, seq, payload = item[0], item[1], item[2], item[3]
            pid = item[4] if len(item) > 4 else None
            self._emitir(tipo, brain_id, seq, payload, proposal_id=pid, final=True)
        if self._consumidor is not None:
            self._consumidor.join(timeout=timeout)
        for cli in (self._cliente, self._cliente_admin):
            try:
                cli.close()
            except Exception:  # noqa: BLE001
                pass

    # ---------------------------------------------------------- registro
    def registrar(self, brain_id: str) -> None:
        """Anota un cerebro para que el consumidor le busque propuestas."""
        with self._lock:
            self._conocidos.add(brain_id)

    def registrar_cerebro(
        self, brain_id: str, name: str, personality: Optional[dict[str, float]] = None
    ) -> str:
        """Registra y autoriza un cerebro en CE por la API pública.

        Idempotente: 201 lo crea; 409 (`brain_exists`) requiere verificar identidad.
        Devuelve "registrado" | "ya_existia" | "error". El éxito no se informa hasta
        autorizar el token restringido, salvo que ambos clientes compartan el token total.
        Reintenta acotado ante fallos de conexión (CE puede estar arrancando).
        """
        estado = "error"
        for intento in range(3):
            try:
                self._cliente_admin.create_brain(brain_id, name, personality=personality)
                estado = "registrado"
                break
            except CcaError as exc:
                status = getattr(exc, "status", None)
                if status == 409:
                    if not self._mismo_cerebro(brain_id, name):
                        self.errores += 1
                        return "error"
                    estado = "ya_existia"
                    break
                if status == 0:
                    self.errores += 1
                    if self._stop.wait(0.2 * (intento + 1)):
                        return "error"
                    continue
                if status in (401, 403):
                    # Error de credenciales: NO es transitorio. Visibilizar la causa raíz
                    # (token ausente/incorrecto en MV) en vez de un "error" silencioso.
                    logger.error(
                        "CE rechazó el registro del cerebro %r con HTTP %s: "
                        "revisá CCA_TOKEN/CCA_TOKEN_ADMIN en Mundo Vivo y el token del "
                        "servidor CE (local-8000 por defecto).",
                        brain_id,
                        status,
                    )
                    self.errores += 1
                    return "error"
                self.errores += 1
                logger.error(
                    "Falló el registro del cerebro %r contra CE (HTTP %s).", brain_id, status
                )
                return "error"
            except Exception:  # noqa: BLE001 - cliente inesperado: no rompe el init
                self.errores += 1
                return "error"

        if not self._autorizar_cerebro(brain_id):
            return "error"
        return estado

    def _autorizar_cerebro(self, brain_id: str) -> bool:
        """Concede acceso al token restringido mediante el cliente administrativo."""
        if not self._token_admin_configurado or not self._token_restringido:
            return True
        if brain_id in self._autorizados:
            return True
        for intento in range(3):
            try:
                self._cliente_admin.authorize_brain(self._token_restringido, brain_id)
                self._autorizados.add(brain_id)
                return True
            except CcaError as exc:
                status = getattr(exc, "status", None)
                self.errores += 1
                if status == 404:
                    # El token operativo debe existir en CE antes de concederle este cerebro.
                    return False
                if status in (0, 409, 429) or status >= 500:
                    if self._stop.wait(0.2 * (intento + 1)):
                        return False
                    continue
                return False
            except Exception:  # noqa: BLE001 - cliente inesperado: no rompe el init
                self.errores += 1
                return False
        return False

    def _mismo_cerebro(self, brain_id: str, name: str) -> bool:
        """True si el cerebro ya registrado en CE coincide (id y nombre) con el esperado."""
        try:
            est = self._cliente_admin.get_brain(brain_id)
        except CcaError:
            return False
        return bool(est) and est.get("brain_id") == brain_id and (est.get("name") or "").strip() == (name or "").strip()

    def listar_cerebros(self) -> list[dict[str, Any]]:
        """Cerebros registrados en CE (GET /brains). [] ante fallo (no rompe)."""
        try:
            return list(self._cliente_admin.list_brains())
        except CcaError:
            self.errores += 1
            return []

    def estado_cerebro(self, brain_id: str) -> Optional[dict[str, Any]]:
        """Estado de un cerebro en CE (GET /brains/{id}) o None ante fallo/ausencia."""
        try:
            return self._cliente.get_brain(brain_id)
        except CcaError:
            self.errores += 1
            return None

    # Rutas de LECTURA que el servicio CE ya publica y que su cliente todavía no
    # envuelve en un método propio. Se consultan por la misma ruta documentada, con
    # el mismo transporte (token, timeout y manejo de errores del cliente): no se
    # abre un canal paralelo ni se toca nada del lado de CE.
    SECCIONES_COGNICION: dict[str, str] = {
        "episodic": "/brains/{bid}/memory/episodic",
        "semantic": "/brains/{bid}/memory/semantic",
        "spatial": "/brains/{bid}/memory/spatial",
        "skills": "/brains/{bid}/skills",
        "profile": "/brains/{bid}/profile",
        "goal": "/brains/{bid}/goal",
    }

    def cognicion(self, brain_id: str, seccion: str, limite: int = 50) -> Optional[dict[str, Any]]:
        """Lee una sección cognitiva de CE. `None` si no se pudo (nunca inventa datos).

        Devolver `None` y no `{}` es a propósito: la interfaz tiene que poder decir
        "no se pudo consultar" en vez de mostrar una lista vacía como si el habitante
        no tuviera recuerdos.
        """
        plantilla = self.SECCIONES_COGNICION.get(seccion)
        if plantilla is None:
            return None
        import urllib.parse

        ruta = plantilla.format(bid=urllib.parse.quote(brain_id, safe=""))
        if seccion in ("episodic", "semantic", "spatial", "skills"):
            ruta += "?limit=%d" % max(1, min(500, int(limite)))
        pedir = getattr(self._cliente, "_request", None)
        if pedir is None:                     # cliente inyectado en pruebas: no hay transporte
            return None
        try:
            return pedir("GET", ruta)
        except CcaError as exc:
            self.errores += 1
            self._ultimo_error = f"{getattr(exc, 'status', '?')}: {exc}"
            return None
        except Exception:  # noqa: BLE001 - cliente inesperado: la ficha no puede romperse
            self.errores += 1
            return None

    # ---------------------------------------------------------- catálogo de capacidades
    def _ruta_capacidades(self, brain_id: str) -> str:
        # El id viaja literal (con sus `:`), igual que el resto del cliente CCA: el
        # servidor no decodifica segmentos de ruta, así que codificar rompería el match.
        return "/brains/%s/capabilities" % brain_id

    def enviar_capacidades(self, brain_id: str, capabilities: list[dict[str, Any]]) -> bool:
        """POST /brains/{id}/capabilities: reemplaza atómicamente el catálogo del cerebro.

        Usa el mismo transporte (token, timeout, errores) que el resto del cliente. El
        token restringido debe estar autorizado para el cerebro (lo hace `registrar_cerebro`).
        Reintenta acotado ante fallos transitorios. True si CE aceptó el catálogo.
        """
        pedir = getattr(self._cliente, "_request", None)
        if pedir is None:                     # cliente inyectado en pruebas sin transporte
            return False
        ruta = self._ruta_capacidades(brain_id)
        for intento in range(3):
            try:
                pedir("POST", ruta, {"capabilities": capabilities})
                return True
            except CcaError as exc:
                status = getattr(exc, "status", None)
                self.errores += 1
                if status in (0, 409, 429) or (status is not None and status >= 500):
                    if self._stop.wait(0.2 * (intento + 1)):
                        return False
                    continue
                self._ultimo_error = f"{status}: {exc}"
                return False
            except Exception:  # noqa: BLE001 - cliente inesperado: no rompe el alta
                self.errores += 1
                return False
        return False

    def capabilidades(self, brain_id: str) -> Optional[dict[str, Any]]:
        """GET /brains/{id}/capabilities: catálogo vigente, o None ante fallo/ausencia."""
        pedir = getattr(self._cliente, "_request", None)
        if pedir is None:
            return None
        try:
            return pedir("GET", self._ruta_capacidades(brain_id))
        except CcaError as exc:
            self.errores += 1
            self._ultimo_error = f"{getattr(exc, 'status', '?')}: {exc}"
            return None
        except Exception:  # noqa: BLE001 - cliente inesperado
            self.errores += 1
            return None

    @staticmethod
    def _nombres_catalogo(respuesta: dict[str, Any]) -> set[str]:
        """Nombres de capacidades de la respuesta GET (dict por nombre o lista)."""
        caps = respuesta.get("capabilities") if isinstance(respuesta, dict) else None
        if isinstance(caps, dict):
            return set(caps.keys())
        if isinstance(caps, list):
            return {str(c.get("name")) for c in caps if isinstance(c, dict)}
        return set()

    def registrar_capacidades(self, brain_id: str, capabilities: list[dict[str, Any]]) -> str:
        """Envía el catálogo y lo verifica por GET. Idempotente (no reenvía si ya coincide).

        Devuelve "registrado" | "ya_estaba" | "error". No se reenvía en cada tick: sólo
        la primera vez por cerebro (o tras un reinicio del adapter, que arranca con el set
        vacío). La verificación por GET confirma que CE recibió exactamente lo enviado.
        """
        if brain_id in self._catalogos_ok:
            return "ya_estaba"
        if not capabilities:
            return "error"
        if not self.enviar_capacidades(brain_id, capabilities):
            return "error"
        got = self.capabilidades(brain_id)
        if got is None:
            return "error"
        enviados = {str(c.get("name")) for c in capabilities if isinstance(c, dict)}
        if self._nombres_catalogo(got) != enviados:
            self.errores += 1
            self._ultimo_error = "el catálogo recibido por GET no coincide con el enviado"
            return "error"
        self._catalogos_ok.add(brain_id)
        return "registrado"

    # ---------------------------------------------------------- secuencia
    def _siguiente_seq(self, brain_id: str) -> int:
        with self._seq_lock:
            n = self._seq.get(brain_id, 0) + 1
            self._seq[brain_id] = n
            return n

    # ---------------------------------------------------------- envío (no bloqueante)
    def enviar_observacion(self, brain_id: str, observacion: dict[str, Any]) -> None:
        seq = self._siguiente_seq(brain_id)
        self._encolar(("obs", brain_id, seq, observacion))

    def enviar_resultado(self, brain_id: str, resultado: dict[str, Any], proposal_id: Optional[str] = None) -> None:
        seq = self._siguiente_seq(brain_id)
        # El ACK NO se manda acá: sólo cuando el emisor confirma que el resultado salió
        # (ACK = recepción; confirmar antes de enviar perdería la propuesta ante un cierre).
        self._encolar(("res", brain_id, seq, resultado, proposal_id))

    def _encolar(self, item: tuple) -> None:
        try:
            self._cola.put_nowait(item)
        except queue.Full:
            # La cola está llena (CCA no absorbe): se descarta la observación más vieja
            # para no bloquear el tick. Es una pérdida acotada y registrada.
            self.errores += 1
            try:
                self._cola.get_nowait()
                self._cola.put_nowait(item)
            except queue.Empty:
                pass

    def _bucle_emisor(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._cola.get(timeout=0.2)
            except queue.Empty:
                continue
            tipo, brain_id, seq, payload = item[0], item[1], item[2], item[3]
            pid = item[4] if len(item) > 4 else None
            enviado = self._emitir(tipo, brain_id, seq, payload, proposal_id=pid)
            if not enviado and not self._stop.is_set():
                continue
            if not enviado:
                # Cierre en medio del envío: se reencola para que `cerrar` lo vacíe.
                try:
                    self._cola.put_nowait(item)
                except queue.Full:
                    pass

    def _emitir(self, tipo: str, brain_id: str, seq: int, payload: dict[str, Any],
                proposal_id: Optional[str] = None, final: bool = False) -> bool:
        # Reintento acotado con el MISMO seq (msg_id estable ⇒ idempotente). Devuelve
        # True si se envió. Si agota, se descarta y se cuenta; el tick ya siguió.
        for intento in range(3):
            if self._stop.is_set() and not final:
                return False
            try:
                if tipo == "obs":
                    self._cliente.send_observation(brain_id, payload, client_id=self.client_id, client_seq=seq)
                    self._obs_enviadas += 1
                else:
                    self._cliente.send_result(brain_id, payload, client_id=self.client_id, client_seq=seq)
                    self._resultados_enviados += 1
                    # Resultado ENVIADO: ahora sí se confirma la recepción de la propuesta.
                    if proposal_id is not None:
                        self._cliente.ack(brain_id, proposal_id)
                        self._acks_enviados += 1
                import time as _t
                self._ultimo_envio_ok = _t.time()
                self._ultimo_error = None
                return True
            except CcaError as exc:
                self.errores += 1
                self._ultimo_error = f"{getattr(exc, 'status', '?')}: {exc}"
                if self._stop.wait(0.2 * (intento + 1)):
                    return False
        return False

    # ---------------------------------------------------------- propuestas (consumidor)
    def _bucle_consumidor(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                conocidos = list(self._conocidos)
            for brain_id in conocidos:
                if self._stop.is_set():
                    return
                try:
                    propuestas = self._cliente.pending_proposals(brain_id)
                except CcaError as exc:
                    self.errores += 1
                    self._ultimo_error = f"{getattr(exc, 'status', '?')}: {exc}"
                    continue
                import time as _t
                self._ultimo_consume_ok = _t.time()
                for p in propuestas:
                    self._propuestas_recibidas += 1
                    self._cachear(brain_id, p)
            self._stop.wait(self.poll_interval)

    def _cachear(self, brain_id: str, propuesta: dict[str, Any]) -> None:
        pid = propuesta.get("proposal_id")
        if pid is None:
            return
        with self._lock:
            if pid in self._vistas:
                return
            self._vistas.add(pid)
            self._propuestas.setdefault(brain_id, []).append(propuesta)

    def propuesta_disponible(self, brain_id: str) -> Optional[dict[str, Any]]:
        """Saca la próxima propuesta cacheada para un cerebro (no bloquea).

        Saltea las ya ejecutadas (evita doble ejecución por reentrega) y las marca como
        ejecutadas al entregarlas, para que una reentrega no vuelva a disparar la acción.
        """
        with self._lock:
            cola = self._propuestas.get(brain_id)
            while cola:
                p = cola.pop(0)
                pid = p.get("proposal_id")
                if pid is not None and pid in self._ejecutadas:
                    continue
                if pid is not None:
                    self._ejecutadas.add(pid)
                self._propuestas_ejecutadas += 1
                return p
        return None

    def ack(self, brain_id: str, proposal_id: str) -> None:
        try:
            self._cliente.ack(brain_id, proposal_id)
        except CcaError:
            self.errores += 1

    def expire(self, brain_id: str, proposal_id: str) -> None:
        """Marca una propuesta como EXPIRED en CE (no se reentregará)."""
        if not proposal_id:
            return
        try:
            self._cliente.expire(brain_id, proposal_id)
        except CcaError:
            self.errores += 1

    def propuesta_fresca(self, brain_id: str, tick_minimo: float) -> tuple[Optional[dict], list[str]]:
        """Entrega la propuesta más NUEVA de la cola y expira las rancias.

        Recorre la cola en orden LIFO (la más reciente primero). Las propuestas con
        `tick < tick_minimo` se marcan EXPIRED en CE y se descartan acá; la primera
        fresca se entrega (marcada como ejecutada). Devuelve (propuesta, ids_expirados).

        Esto corrige la obsolescencia sistemática sin subir el umbral: en vez de
        rechazar la más vieja (FIFO) y dejar la fresca atascada, se descarta lo rancio
        y se ejecuta lo vigente.
        """
        expirados: list[str] = []
        fresca: Optional[dict] = None
        with self._lock:
            cola = self._propuestas.get(brain_id)
            if not cola:
                return None, expirados
            # Primera pasada: separar rancias (a descartar) de la fresca más nueva.
            # Se recorre de la más nueva a la más vieja para que la fresca sea la vigente.
            idx = len(cola) - 1
            while idx >= 0:
                p = cola[idx]
                pid = p.get("proposal_id")
                if pid is not None and pid in self._ejecutadas:
                    del cola[idx]
                    idx -= 1
                    continue
                _pl = p.get("payload") if isinstance(p.get("payload"), dict) else {}
                ptick = _pl.get("tick", p.get("tick"))
                rancio = isinstance(ptick, (int, float)) and ptick < tick_minimo
                if rancio:
                    del cola[idx]
                    if pid is not None:
                        expirados.append(pid)
                    idx -= 1
                    continue
                # Fresca más nueva encontrada: entregarla y no seguir buscando.
                del cola[idx]
                if pid is not None:
                    self._ejecutadas.add(pid)
                self._propuestas_ejecutadas += 1
                fresca = p
                break
            # Segunda pasada: descartar rancias restantes (más viejas que la fresca).
            idx = len(cola) - 1
            while idx >= 0:
                p = cola[idx]
                pid = p.get("proposal_id")
                _pl = p.get("payload") if isinstance(p.get("payload"), dict) else {}
                ptick = _pl.get("tick", p.get("tick"))
                rancio = isinstance(ptick, (int, float)) and ptick < tick_minimo
                if rancio or (pid is not None and pid in self._ejecutadas):
                    del cola[idx]
                    if rancio and pid is not None:
                        expirados.append(pid)
                idx -= 1
        # Expiar en CE fuera del lock (por red).
        for eid in expirados:
            self.expire(brain_id, eid)
        return fresca, expirados

    def pendientes(self) -> int:
        with self._lock:
            return sum(len(v) for v in self._propuestas.values())

    def snapshot(self) -> dict[str, Any]:
        """Estado operativo del transporte remoto para el heartbeat (sin secretos)."""
        import time as _t
        now = _t.time()
        with self._lock:
            conocidos = len(self._conocidos)
            pendientes = sum(len(v) for v in self._propuestas.values())
        return {
            "cerebros_conocidos": conocidos,
            "obs_enviadas": self._obs_enviadas,
            "resultados_enviados": self._resultados_enviados,
            "acks_enviados": self._acks_enviados,
            "propuestas_recibidas": self._propuestas_recibidas,
            "propuestas_ejecutadas": self._propuestas_ejecutadas,
            "propuestas_pendientes": pendientes,
            "errores_transporte": self.errores,
            "ultimo_envio_ok_age_s": None if self._ultimo_envio_ok is None else round(now - self._ultimo_envio_ok, 1),
            "ultimo_consume_ok_age_s": None if self._ultimo_consume_ok is None else round(now - self._ultimo_consume_ok, 1),
            "ultimo_error": self._ultimo_error,
        }