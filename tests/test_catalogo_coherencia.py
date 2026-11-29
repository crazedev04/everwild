"""Coherencia entre las necesidades que este mundo informa y las que su catálogo declara.

El mundo `kakat` perdió a sus cuatro habitantes por un desajuste de una sola palabra:
`dormir` declaraba servir a `energia` mientras el mundo informaba `energy`. El motor
cognitivo compara esos identificadores por igualdad exacta, así que `satisfy_energy`
quedó sin ninguna capacidad que lo satisficiera: desde el minuto 1550 hasta la muerte,
las 328 propuestas fueron `wait` con la justificación «Sin plan viable para
'satisfy_energy' con las capacidades declaradas», mientras tenían agua al lado.

Dos redes distintas, porque fallan por motivos distintos:

- `TestIdentificadoresDelContrato` lee el fuente (sin levantar la simulación) y cruza
  los `needs` del catálogo contra las claves que viajan en `Observation.needs`. Atrapa
  el desajuste de nombres y, además, una necesidad informada que nadie pueda satisfacer
  —el mismo bloqueo con otro nombre—.
- `TestPropuestasBajoNecesidadCritica` ejercita el planificador real: lo que importa no
  es el contenido del catálogo sino que un cuerpo en estado crítico reciba una acción
  ejecutable y no una espera.
"""
from __future__ import annotations

import ast
import pathlib
import unittest

RAIZ = pathlib.Path(__file__).resolve().parents[1]
FUENTE_CATALOGO = RAIZ / "src" / "mundo_vivo" / "agentes" / "cerebro_cognitivo.py"
FUENTE_REMOTO = RAIZ / "src" / "mundo_vivo" / "agentes" / "cerebro_cognitivo_remoto.py"


def _constantes_de_texto(arbol: ast.Module) -> dict[str, str]:
    """Constantes de módulo `NOMBRE = "texto"`, para resolver los `needs` del catálogo."""
    fuera: dict[str, str] = {}
    for nodo in arbol.body:
        if isinstance(nodo, ast.Assign) and isinstance(nodo.value, ast.Constant):
            if isinstance(nodo.value.value, str):
                for destino in nodo.targets:
                    if isinstance(destino, ast.Name):
                        fuera[destino.id] = nodo.value.value
    return fuera


def _necesidades_por_capacidad() -> dict[str, set[str]]:
    """`{capacidad: needs}` leído de las llamadas `reg(...)` del catálogo."""
    arbol = ast.parse(FUENTE_CATALOGO.read_text(encoding="utf-8"))
    constantes = _constantes_de_texto(arbol)

    def texto(nodo: ast.AST) -> str | None:
        if isinstance(nodo, ast.Name):
            return constantes.get(nodo.id)
        if isinstance(nodo, ast.Constant) and isinstance(nodo.value, str):
            return nodo.value
        return None

    fuera: dict[str, set[str]] = {}
    for nodo in ast.walk(arbol):
        if not (isinstance(nodo, ast.Call) and isinstance(nodo.func, ast.Name)):
            continue
        if nodo.func.id != "reg":
            continue
        nombre = texto(nodo.args[0])
        if nombre is None:
            continue
        necesidades: set[str] = set()
        if len(nodo.args) >= 5:
            quinto = nodo.args[4]
            interno = quinto.args[0] if isinstance(quinto, ast.Call) and quinto.args else quinto
            if isinstance(interno, (ast.Set, ast.Tuple, ast.List)):
                for elemento in interno.elts:
                    valor = texto(elemento)
                    if valor is not None:
                        necesidades.add(valor)
        fuera[nombre] = necesidades
    return fuera


def _necesidades_informadas() -> set[str]:
    """Claves que viajan en `Observation.needs`, leídas de `_necesidades_del_cuerpo`."""
    arbol = ast.parse(FUENTE_REMOTO.read_text(encoding="utf-8"))
    # El contrato remoto importa las constantes del catálogo: se resuelven con las de allá.
    constantes = _constantes_de_texto(ast.parse(FUENTE_CATALOGO.read_text(encoding="utf-8")))
    constantes.update(_constantes_de_texto(arbol))

    fuera: set[str] = set()
    for nodo in ast.walk(arbol):
        if not (isinstance(nodo, ast.FunctionDef) and nodo.name == "_necesidades_del_cuerpo"):
            continue
        for interno in ast.walk(nodo):
            if not isinstance(interno, ast.Dict):
                continue
            for clave in interno.keys:
                if isinstance(clave, ast.Constant) and isinstance(clave.value, str):
                    fuera.add(clave.value)
                elif isinstance(clave, ast.Name) and clave.id in constantes:
                    fuera.add(constantes[clave.id])
    return fuera


class TestIdentificadoresDelContrato(unittest.TestCase):
    def test_dormir_declara_las_necesidades_que_repone(self):
        """Dormir es lo único que repone el cansancio, y el mundo lo informa dos veces.

        `energy` y `rest` llevan la misma medida del cuerpo (`h.energia`), así que ambas
        tienen que estar declaradas: si falta una, su objetivo queda sin capacidad.
        """
        necesidades = _necesidades_por_capacidad()
        self.assertIn("dormir", necesidades, "el catálogo perdió la capacidad de dormir")
        self.assertEqual({"energy", "rest", "salud"}, necesidades["dormir"])

    def test_ninguna_capacidad_declara_una_necesidad_inexistente(self):
        """Una `needs` que el mundo no informa es una capacidad que nunca se elige."""
        declaradas: set[str] = set()
        for necesidades in _necesidades_por_capacidad().values():
            declaradas |= necesidades
        huerfanas = sorted(declaradas - _necesidades_informadas())
        self.assertEqual(
            [], huerfanas,
            f"capacidades que piden necesidades que este mundo no informa: {huerfanas}",
        )

    def test_toda_necesidad_informada_tiene_quien_la_satisfaga(self):
        """El otro lado del mismo agujero: informar una necesidad que nadie puede saciar.

        El objetivo se forma, gana prioridad al volverse crítico y no hay plan posible:
        el cerebro espera hasta morir. Es exactamente lo que pasó con `energy`.
        """
        declaradas: set[str] = set()
        for necesidades in _necesidades_por_capacidad().values():
            declaradas |= necesidades
        sin_capacidad = sorted(_necesidades_informadas() - declaradas)
        self.assertEqual(
            [], sin_capacidad,
            f"necesidades informadas que ninguna capacidad puede satisfacer: {sin_capacidad}",
        )


class TestPropuestasBajoNecesidadCritica(unittest.TestCase):
    """Lo que se verifica es la propuesta, no el catálogo."""

    def _cerebro(self):
        from cognitive_engine.core.brain import AutonomousBrain
        from cognitive_engine.core.contracts import BrainIdentity

        from mundo_vivo.agentes.cerebro_cognitivo import CerebroCognitivo

        cerebro = AutonomousBrain(identity=BrainIdentity(brain_id="prueba", name="Prueba"))
        cerebro.decision_engine.catalog = CerebroCognitivo._catalogo()
        return cerebro

    # Cuerpo sano salvo lo que cada caso vuelve crítico (escala del contrato: 100 = saciada).
    CUERPO_SANO = {
        "sed": 95.0, "hambre": 95.0, "energy": 95.0, "rest": 95.0, "salud": 100.0,
        "calor": 100.0, "compania": 100.0, "herramientas": 100.0,
        "familia": 100.0, "curiosidad": 100.0,
    }
    # Un mundo donde beber y dormir son ambos posibles: así la elección es del motor.
    MUNDO = {"agua_al_lado": True, "agua_conocida": True, "puede_dormir": True}

    def _propuesta(self, **criticas):
        from cognitive_engine.core.contracts import Observation, PerceivedFact

        cuerpo = dict(self.CUERPO_SANO)
        cuerpo.update(criticas)
        observacion = Observation(
            brain_id="prueba", tick=1, simulation_time=1.0, delta_simulation_time=1.0,
            needs=cuerpo, world_state=self.MUNDO,
            facts=(PerceivedFact(subject="agua", predicate="fuente", value="agua",
                                 metadata={"satisfies": ["sed"], "position": (1.0, 1.0)}),),
        )
        return self._cerebro().tick(observacion, extra_state=dict(self.MUNDO))

    def test_con_energia_critica_propone_dormir_y_no_esperar(self):
        propuesta = self._propuesta(energy=0.0, rest=0.0)
        self.assertEqual("satisfy_energy", propuesta.goal_id)
        self.assertEqual("dormir", propuesta.action_type)
        self.assertNotEqual("wait", propuesta.action_type, "volvió el bloqueo de kakat")

    def test_con_sed_critica_propone_beber(self):
        propuesta = self._propuesta(sed=0.0)
        self.assertEqual("satisfy_sed", propuesta.goal_id)
        self.assertIn(propuesta.action_type, {"beber", "ir_al_agua"})

    def test_con_sed_y_energia_criticas_sigue_habiendo_accion_ejecutable(self):
        """Dos necesidades críticas a la vez no pueden degenerar en espera.

        Es el caso que mató a los cuatro habitantes de `kakat`: la energía dominaba la
        prioridad y no tenía plan, así que la sed —satisfacible, con agua al lado— nunca
        llegaba a elegirse.
        """
        propuesta = self._propuesta(sed=0.0, energy=0.0, rest=0.0)
        self.assertNotEqual(
            "wait", propuesta.action_type,
            f"espera con dos necesidades críticas y acciones disponibles: {propuesta.justification}",
        )
        self.assertIn(propuesta.action_type, {"dormir", "beber", "ir_al_agua"})

    def test_con_descanso_critico_hay_plan(self):
        """`rest` se informa aparte de `energy`: su objetivo también tiene que ser viable."""
        propuesta = self._propuesta(rest=0.0)
        self.assertNotEqual("wait", propuesta.action_type)
        self.assertEqual("dormir", propuesta.action_type)


if __name__ == "__main__":
    unittest.main()
