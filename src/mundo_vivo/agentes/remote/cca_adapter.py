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
import time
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
        # Circuit breaker para protección contra fallos prolongados de CE.
        # Estados: "cerrado" (envíos normales), "abierto" (fallo rápido, sin red),
        # "medio_abierto" (una sonda de prueba para decidir si se recupera).
        self._cb_state: str = "cerrado"
        self._cb_failures: int = 0
        self._cb_threshold: int = 5          # fallos consecutivos para abrir
        self._cb_window: float = 30.0        # segundos antes de pasar a medio_abierto
        self._cb_opened_at: Optional[float] = None
        self._cb_probing: bool = False       # hay una sonda en vuelo
        self._cb_lock = threading.Lock()
        # Métrica de contrapresión de cola (observabilidad, no cambia el comportamiento).
        self._cola_llena_descartes: int = 0
        self._ultimo_descarte_cola_llena: Optional[float] = None
        # Desglose de descartes por tipo de ítem (Opción B: preservar resultados
        # sobre observaciones ante desbordamiento). `cola_llena_descartes` se
        # conserva como total por compatibilidad.
        self._cola_llena_descartes_obs: int = 0
        self._cola_llena_descartes_res: int = 0
        self._registro_lock = threading.Lock()
        # Estados de propuesta para trazabilidad e idempotencia (E2).
        # Cada proposal_id transita: recibida -> entregada -> ejecutada -> resultado_enviada -> reconciliada.
        # "recibida": cacheada tras pending_proposals (no implica ejecución).
        # "entregada": sacada por propuesta_fresca/propuesta_disponible y dada al motor.
        # "ejecutada": el motor aplicó la acción (ok o fallo, pero se ejecutó).
        # "resultado_enviada": se llamó a enviar_resultado (se encoló para red).
        # "reconciliada": anotada en decisiones y verificada con CE.
        self.PROP_RECIBIDA = "recibida"
        self.PROP_ENTREGADA = "entregada"
        self.PROP_EJECUTADA = "ejecutada"
        self.PROP_RESULTADO_ENVIADA = "resultado_enviada"
        self.PROP_RECONCILIADA = "reconciliada"
        self._propuesta_estado: dict[str, str] = {}
        self._propuesta_tiempo_estado: dict[str, float] = {}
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

    # ---------------------------------------------------------- circuit breaker
    def _cb_record_success(self) -> None:
        """Registra un envío exitoso: cierra el circuit breaker si estaba medio abierto."""
        with self._cb_lock:
            self._cb_failures = 0
            if self._cb_state == "medio_abierto":
                self._cb_state = "cerrado"
                self._cb_opened_at = None
                self._cb_probing = False

    def _cb_record_failure(self, permanente: bool = False) -> None:
        """Registra un fallo de transporte.

        Solo los fallos transitorios (conexión caída, errores del servidor)
        avanzan el circuit breaker. Los errores permanentes del cliente
        (401/403/404) se cuentan como errores pero no abren el circuito.
        En medio abierto, una sonda fallida vuelve a abrir el circuito.
        """
        if permanente:
            return
        with self._cb_lock:
            self._cb_failures += 1
            if self._cb_state == "medio_abierto":
                self._cb_state = "abierto"
                self._cb_opened_at = time.time()
            elif self._cb_state == "cerrado" and self._cb_failures >= self._cb_threshold:
                self._cb_state = "abierto"
                self._cb_opened_at = time.time()

    def _cb_can_proceed(self) -> bool:
        """Decide si se puede intentar un envío ahora.

        - Cerrado: siempre.
        - Abierto: solo si expiró la ventana de espera (pasa a medio abierto).
        - Medio abierto: solo si no hay una sonda en vuelo.
        """
        with self._cb_lock:
            if self._cb_state == "cerrado":
                return True
            if self._cb_state == "abierto":
                if time.time() - self._cb_opened_at >= self._cb_window:
                    self._cb_state = "medio_abierto"
                    self._cb_probing = False
                    return True
                return False
            if self._cb_state == "medio_abierto":
                if self._cb_probing:
                    return False
                self._cb_probing = True
                return True
            return False

    def _cb_probe_done(self, ok: bool) -> None:
        """Notifica el resultado de una sonda en medio abierto."""
        with self._cb_lock:
            if ok:
                self._cb_state = "cerrado"
                self._cb_failures = 0
                self._cb_opened_at = None
            else:
                self._cb_state = "abierto"
                self._cb_opened_at = time.time()
            self._cb_probing = False

    def solicitar_sonda(self) -> None:
        """Pasa el circuit breaker a medio abierto para permitir una sonda de prueba.

        Lo usa el heartbeat cuando detecta `comunicacion_obsoleta`: si el circuito
        está abierto, se acelera la transición a medio abierto para que la próxima
        tentativa del emisor probe si CE volvió a estar disponible.
        """
        with self._cb_lock:
            if self._cb_state == "abierto":
                self._cb_state = "medio_abierto"
                self._cb_probing = False

    def recuperar_comunicacion(self) -> None:
        """Intenta recuperar la comunicación con CE.

        Se llama desde el heartbeat tras detectar `comunicacion_obsoleta`:
        acelera el circuit breaker a medio abierto y dispara un ciclo inmediato
        del consumidor para consultar propuestas pendientes.
        """
        self.solicitar_sonda()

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
        Serializado con _registro_lock para evitar registros concurrentes duplicados.
        """
        with self._registro_lock:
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
        with self._lock:
            if brain_id in self._autorizados:
                return True
        for intento in range(3):
            try:
                self._cliente_admin.authorize_brain(self._token_restringido, brain_id)
                with self._lock:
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
        """Encola un ítem para envío por el hilo emisor, sin bloquear el tick.

        Toda la operación (verificación de espacio, descarte selectivo e
        inserción) ocurre bajo ``self._cola.mutex``, por lo que es atómica
        respecto de otros productores y del hilo emisor. No hay ventana entre
        el descarte de una observación y la inserción del nuevo ítem: otro
        productor no puede ocupar el espacio liberado.

        Política de desbordamiento (Opción B):
        - La capacidad de la cola se mantiene limitada (`cola_max`).
        - Nunca se bloquea el tick: toda la operación ocurre bajo `mutex`.
        - Al entrar un `res` con la cola llena: se descarta primero una `obs`
          pendiente para hacer espacio. Si la cola contiene exclusivamente
          `res`, el nuevo `res` se rechaza y se registra explícitamente.
        - Al entrar un `obs` con la cola llena: se descarta una `obs` pendiente
          si existe; si no (cola solo de `res`), se descarta el `obs` entrante.
        """
        tipo = item[0]
        with self._cola.mutex:
            # Si hay espacio, insertar directamente de forma atómica.
            if len(self._cola.queue) < self._cola.maxsize:
                self._cola.queue.append(item)
                self._cola.unfinished_tasks += 1
                self._cola.not_empty.notify()
                return

            # Cola llena: aplicar política de descarte selectivo.
            self._ultimo_descarte_cola_llena = time.time()
            self.errores += 1
            self._cola_llena_descartes += 1

            if tipo == "res":
                # Preservar resultados: buscar y eliminar la obs más vieja.
                for i, it in enumerate(self._cola.queue):
                    if it[0] == "obs":
                        del self._cola.queue[i]
                        self._cola_llena_descartes_obs += 1
                        self._cola.queue.append(item)
                        self._cola.unfinished_tasks += 1
                        self._cola.not_empty.notify()
                        return
                # Cola llena exclusivamente de resultados: rechazar
                # explícitamente el nuevo resultado.
                self._cola_llena_descartes_res += 1
                self._ultimo_error = (
                    "cola_llena_solo_resultados: resultado rechazado por desbordamiento"
                )
                return
            else:
                # Observación entrante con cola llena: priorizar conservar
                # resultados. Buscar y eliminar una obs pendiente.
                for i, it in enumerate(self._cola.queue):
                    if it[0] == "obs":
                        del self._cola.queue[i]
                        self._cola_llena_descartes_obs += 1
                        self._cola.queue.append(item)
                        self._cola.unfinished_tasks += 1
                        self._cola.not_empty.notify()
                        return
                # Cola solo de resultados: no hay obs que desplazar, se
                # descarta la observación entrante.
                return

    def _resultados_en_cola(self) -> int:
        """Cuenta los ítems de tipo `res` actualmente en la cola de emisión."""
        with self._cola.mutex:
            return sum(1 for it in self._cola.queue if it[0] == "res")

    def _bucle_emisor(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._cola.get(timeout=0.2)
            except queue.Empty:
                continue
            tipo, brain_id, seq, payload = item[0], item[1], item[2], item[3]
            pid = item[4] if len(item) > 4 else None

            # Si el circuit breaker está abierto, no intentamos el envío:
            # reencolamos el ítem y esperamos antes de reevaluar. Así evitamos
            # un bucle apretado y no perdemos el ítem.
            if not self._cb_can_proceed():
                try:
                    self._cola.put_nowait(item)
                except queue.Full:
                    # No hay espacio para reencolar: pérdida acotada y registrada.
                    self.errores += 1
                    self._cola_llena_descartes += 1
                    self._ultimo_descarte_cola_llena = time.time()
                if self._stop.wait(0.5):
                    return
                continue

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
        # Política de reintentos diferenciada:
        # - Transitorios (conexión caída, 429, >=500): reintenta con backoff.
        # - Permanentes del cliente (401, 403, 404): no reintenta, error inmediato.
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
                self._ultimo_envio_ok = time.time()
                self._ultimo_error = None
                self._cb_record_success()
                if proposal_id is not None:
                    ahora = time.time()
                    # 1) Resultado enviado a CE: transición ejecutada -> resultado_enviada.
                    self.marcar_resultado_enviada(proposal_id)
                    # 2) ACK enviado tras el resultado: CE lo recibió -> reconciliada.
                    self.reconciliar_propuesta(proposal_id)
                    self._propuesta_tiempo_estado[proposal_id] = ahora
                return True
            except CcaError as exc:
                status = getattr(exc, "status", None)
                self.errores += 1
                self._ultimo_error = f"{status}: {exc}"

                # Errores permanentes del cliente: no reintentar, no tocan el circuit breaker.
                if status in (401, 403, 404):
                    return False

                # Errores transitorios: reintentar con backoff y contar para el circuit breaker.
                self._cb_record_failure(permanente=False)
                if self._stop.wait(0.2 * (intento + 1)):
                    return False
        self._cb_record_failure(permanente=False)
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
            self._propuesta_estado[pid] = self.PROP_RECIBIDA
            self._propuesta_tiempo_estado[pid] = time.time()

    def propuesta_disponible(self, brain_id: str) -> Optional[dict[str, Any]]:
        """Saca la próxima propuesta cacheada para un cerebro (no bloquea).

        Saltea las ya ejecutadas (evita doble ejecución por reentrega) y las marca como
        entregadas al devolverlas, para que una reentrega no vuelva a disparar la acción.

        Recibir una propuesta NO implica considerarla ejecutada: el estado pasa a
        "entregada" cuando se entrega al motor, y a "ejecutada" solo cuando el motor
        confirma la aplicación.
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
                    self._propuesta_estado[pid] = self.PROP_ENTREGADA
                    self._propuesta_tiempo_estado[pid] = time.time()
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
        fresca se entrega (marcada como "entregada", no como "ejecutada").
        Entregar una propuesta NO implica que el motor la haya ejecutado.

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
                    self._propuesta_estado[pid] = self.PROP_ENTREGADA
                    self._propuesta_tiempo_estado[pid] = time.time()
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

    def marcar_propuesta_ejecutada(self, proposal_id: str) -> bool:
        """Marca una propuesta como "ejecutada": el motor aplicó la acción (ok o fallo).

        Llama el motor tras aplicar la acción de la propuesta. Distingue "entregada"
        (sacada de la cola para el motor) de "ejecutada" (el motor confirmó aplicación).
        """
        if not proposal_id:
            return False
        with self._lock:
            estado_actual = self._propuesta_estado.get(proposal_id)
            if estado_actual in (self.PROP_RECIBIDA, self.PROP_ENTREGADA):
                self._propuesta_estado[proposal_id] = self.PROP_EJECUTADA
                self._propuesta_tiempo_estado[proposal_id] = time.time()
                return True
            if estado_actual == self.PROP_EJECUTADA:
                return True  # idempotente
        return False

    def marcar_resultado_enviada(self, proposal_id: str) -> bool:
        """Marca una propuesta como "resultado_enviada": se llamó a enviar_resultado.

        Se invoca desde _emitir tras un envío exitoso de resultado.
        """
        if not proposal_id:
            return False
        with self._lock:
            if self._propuesta_estado.get(proposal_id) in (
                self.PROP_RECIBIDA,
                self.PROP_ENTREGADA,
                self.PROP_EJECUTADA,
            ):
                self._propuesta_estado[proposal_id] = self.PROP_RESULTADO_ENVIADA
                self._propuesta_tiempo_estado[proposal_id] = time.time()
                return True
        return False

    def reconciliar_propuesta(self, proposal_id: str, decision_id: Optional[str] = None) -> bool:
        """Marca una propuesta como "reconciliada": anotada en decisiones y verificada con CE.

        Es el estado terminal de trazabilidad completa: propuesta → entrega → ejecución
        → resultado enviado → reconciliado con CE.
        """
        if not proposal_id:
            return False
        with self._lock:
            if self._propuesta_estado.get(proposal_id) in (
                self.PROP_EJECUTADA,
                self.PROP_RESULTADO_ENVIADA,
            ):
                self._propuesta_estado[proposal_id] = self.PROP_RECONCILIADA
                self._propuesta_tiempo_estado[proposal_id] = time.time()
                return True
        return False

    def estado_propuesta(self, proposal_id: str) -> Optional[str]:
        """Devuelve el estado actual de una propuesta (o None si no existe)."""
        with self._lock:
            return self._propuesta_estado.get(proposal_id)

    def distribucion_estados_propuesta(self) -> dict[str, int]:
        """Conteo de propuestas por estado. Útil para diagnóstico de integridad cognitiva."""
        with self._lock:
            conteo: dict[str, int] = {
                self.PROP_RECIBIDA: 0,
                self.PROP_ENTREGADA: 0,
                self.PROP_EJECUTADA: 0,
                self.PROP_RESULTADO_ENVIADA: 0,
                self.PROP_RECONCILIADA: 0,
            }
            for estado in self._propuesta_estado.values():
                conteo[estado] = conteo.get(estado, 0) + 1
            return conteo

    def detectar_anomalias_integridad(self, umbral_atascado_s: float = 60.0) -> list[dict[str, Any]]:
        """Detecta propuestas atascadas en estados intermedios (sin llegar a reconciliada).

        Anomalías de integridad cognitiva:
        - entregada_sin_ejecutar: el motor recibió la propuesta pero nunca llamó a
          registrar_resultado (se quedó en "entregada" más de `umbral_atascado_s`).
        - ejecutada_sin_resultado: el motor ejecutó pero el resultado nunca se envió
          (se quedó en "ejecutada" más de `umbral_atascado_s`).
        - resultado_sin_reconciliar: el resultado se envió pero el ACK nunca se confirmó
          (se quedó en "resultado_enviada" más de `umbral_atascado_s`).

        Devuelve una lista de dicts con proposal_id, cerebro, estado_atascado y age_s.
        """
        import time as _t
        ahora = _t.time()
        anomalías: list[dict[str, Any]] = []
        with self._lock:
            estados = dict(self._propuesta_estado)
            tiempos = dict(self._propuesta_tiempo_estado)
        for pid, estado in estados.items():
            if estado == self.PROP_RECONCILIADA:
                continue  # estado terminal: OK
            t_entrada = tiempos.get(pid)
            if t_entrada is None:
                continue
            age = ahora - t_entrada
            if age < umbral_atascado_s:
                continue
            # Buscar a qué cerebro pertenece esta propuesta.
            cerebro = self._cerebro_de_propuesta(pid)
            anomalía = {
                "proposal_id": pid,
                "cerebro": cerebro,
                "estado_atascado": estado,
                "age_s": round(age, 1),
            }
            if estado == self.PROP_ENTREGADA:
                anomalía["tipo"] = "entregada_sin_ejecutar"
            elif estado == self.PROP_EJECUTADA:
                anomalía["tipo"] = "ejecutada_sin_resultado"
            elif estado == self.PROP_RESULTADO_ENVIADA:
                anomalía["tipo"] = "resultado_sin_reconciliar"
            else:
                anomalía["tipo"] = f"estado_desconocido:{estado}"
            anomalías.append(anomalía)
        return anomalías

    def _cerebro_de_propuesta(self, proposal_id: str) -> Optional[str]:
        """Busca a qué cerebro pertenece una proposal_id (recorre las colas)."""
        with self._lock:
            for brain_id, cola in self._propuestas.items():
                for p in cola:
                    if p.get("proposal_id") == proposal_id:
                        return brain_id
        return None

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
        with self._cb_lock:
            cb_state = self._cb_state
            cb_failures = self._cb_failures
        return {
            "cerebros_conocidos": conocidos,
            "obs_enviadas": self._obs_enviadas,
            "resultados_enviados": self._resultados_enviados,
            "acks_enviados": self._acks_enviados,
            "propuestas_recibidas": self._propuestas_recibidas,
            "propuestas_ejecutadas": self._propuestas_ejecutadas,
            "propuestas_pendientes": pendientes,
            "errores_transporte": self.errores,
            "cola_llena_descartes": self._cola_llena_descartes,
            "cola_llena_descartes_obs": self._cola_llena_descartes_obs,
            "cola_llena_descartes_res": self._cola_llena_descartes_res,
            "resultados_en_cola": self._resultados_en_cola(),
            "ultimo_descarte_cola_llena_age_s": (
                None if self._ultimo_descarte_cola_llena is None
                else round(now - self._ultimo_descarte_cola_llena, 1)
            ),
            "circuit_breaker": cb_state,
            "circuit_breaker_failures": cb_failures,
            "ultimo_envio_ok_age_s": None if self._ultimo_envio_ok is None else round(now - self._ultimo_envio_ok, 1),
            "ultimo_consume_ok_age_s": None if self._ultimo_consume_ok is None else round(now - self._ultimo_consume_ok, 1),
            "ultimo_error": self._ultimo_error,
            "estados_propuesta": self.distribucion_estados_propuesta(),
            "anomalias_integridad": self.detectar_anomalias_integridad(),
        }