"""El agua no puede desaparecer de la percepción justo cuando la sed es mortal.

Hallazgo de campo del 27 de noviembre de 2026, mundo real `ssa` (1024x1024, celdas de 5 m,
cerebro cognitivo remoto): los cuatro habitantes murieron de sed a 60, 85, 85 y 240 metros de
agua con ruta del A* valida de 12, 17, 17 y 48 celdas. Ningun test fallaba.

Dos cuentas lo causaban, las dos en `motor/simulacion.py`:

1. `_costo_ruta` sumaba `Terreno.costo` en crudo, sin el tope que `velocidad_en` SI aplica al
   mover gente. En las cuatro posiciones sobreestimaba el viaje entre 5 y 23 veces: 12 celdas
   (60 m) daban 2531 segundos cuando el movimiento real tarda 132.
2. `_t_marcha_agua` medía el tiempo hasta `SED_CRITICO` y nada mas, asi que valia exactamente 0
   con la sed ya pasada. Con presupuesto 0 ninguna orilla pasa el filtro de `agua_cercana`, y el
   agua se volvia invisible con sed entre 77,8 y 82,3 segun la ruta: por debajo de
   `SED_DESPIERTA`. Es un estado absorbente, porque lo unico que baja la sed es beber.

Ver `docs/MUERTE_POR_SED.md`.
"""
from __future__ import annotations

import random
import unittest

import numpy as np

from mundo_vivo.generador.pipeline import generar_mundo
from mundo_vivo.motor.navegacion import VEL_CAMINAR_MPS, INF
from mundo_vivo.motor.simulacion import (
    MARGEN_MARCHA_AGUA,
    SALUD_BAJA_SED,
    SED_CRITICO,
    SED_SUBE_MIN,
    HabitanteSim,
    Simulacion,
)

# Largos de ruta al agua que se buscan en el mundo de prueba. Son el mismo régimen que las
# cuatro muertes medidas en `ssa` (12, 17, 17 y 48 celdas): varias celdas de marcha, no estar
# pegado a la orilla, que es el caso que el filtro roto descartaba.
LARGOS = (12, 13, 14, 17)


def _mundo():
    m = generar_mundo(7, 128, 128, 50)
    return Simulacion(m["capas"], m["meta"])


def _habitante(x: int, y: int) -> HabitanteSim:
    """Habitante sano parado en el centro de la celda (x, y)."""
    return HabitanteSim(1, "Prueba", x + 0.5, y + 0.5, salud=100.0, sed=0.0)


def _posiciones_con_ruta(sim: Simulacion, largos=LARGOS) -> dict[int, tuple[int, int]]:
    """Celdas caminables, no pegadas al agua, cuya ruta al agua mide exactamente `largo` celdas."""
    t = sim.terreno
    h = _habitante(0, 0)
    out: dict[int, tuple[int, int]] = {}
    rng = random.Random(1)
    for _ in range(4000):
        if len(out) == len(largos):
            break
        x, y = rng.randrange(2, t.ancho - 2), rng.randrange(2, t.alto - 2)
        if not t.caminable(x, y) or t.agua_adyacente(x, y):
            continue
        h.x, h.y, h.sed, h.salud = x + 0.5, y + 0.5, 0.0, 100.0
        orilla = sim.agua_cercana(h, sim.r_agua_cerca)
        if orilla is None:
            continue
        ruta = t.buscar_camino((x, y), tuple(orilla), sim.nodos_camino)
        if not ruta:
            continue
        largo = len(ruta)
        if largo in largos and largo not in out:
            out[largo] = (x, y)
    return out


class TestCostoDeRuta(unittest.TestCase):
    """El costo de una ruta tiene que ser el tiempo que el motor va a tardar en recorrerla."""

    @classmethod
    def setUpClass(cls):
        cls.sim = _mundo()
        cls.t = cls.sim.terreno

    def test_el_mundo_de_prueba_tiene_celdas_por_encima_del_tope(self):
        """Sin esto el resto no prueba nada: el defecto sólo aparece donde el crudo se dispara."""
        fin = np.isfinite(self.t.costo)
        sobre = int((self.t.costo[fin] > self.t.tope_segundos_celda).sum())
        self.assertGreater(sobre, 0, "mundo de prueba sin celdas por encima del tope de marcha")

    def test_segundos_celda_nunca_supera_el_tope_del_movimiento(self):
        fin = np.isfinite(self.t.costo)
        ys, xs = np.nonzero(fin)
        for x, y in list(zip(xs.tolist(), ys.tolist()))[:2000]:
            self.assertLessEqual(self.t.segundos_celda(x, y), self.t.tope_segundos_celda)

    def test_segundos_celda_es_infinito_en_celda_intransitable(self):
        ys, xs = np.nonzero(~np.isfinite(self.t.costo))
        if not len(xs):
            self.skipTest("mundo de prueba sin celdas intransitables")
        self.assertEqual(self.t.segundos_celda(int(xs[0]), int(ys[0])), INF)

    def test_costo_ruta_coincide_con_el_tiempo_real_de_marcha(self):
        """El costo es la suma de los segundos por celda que usa `velocidad_en`, no el crudo."""
        posiciones = _posiciones_con_ruta(self.sim)
        self.assertTrue(posiciones, "no se encontraron posiciones con ruta al agua")
        hubo_recorte = False
        for largo, (x, y) in sorted(posiciones.items()):
            h = _habitante(x, y)
            orilla = self.sim.agua_cercana(h, self.sim.r_agua_cerca)
            ruta = self.t.buscar_camino((x, y), tuple(orilla), self.sim.nodos_camino)
            esperado = sum(self.t.segundos_celda(cx, cy) for cx, cy in ruta)
            crudo = sum(float(self.t.costo[cy, cx]) for cx, cy in ruta)
            medido = self.sim._costo_ruta(ruta)
            self.assertAlmostEqual(medido, esperado, places=6, msg=f"ruta de {largo} celdas")
            self.assertLessEqual(medido, largo * self.t.tope_segundos_celda)
            if crudo > medido:
                hubo_recorte = True
        self.assertTrue(hubo_recorte, "ninguna ruta recortó el costo crudo: el defecto no se reproduce")

    def test_costo_ruta_es_coherente_con_la_velocidad_del_movimiento(self):
        """Celda por celda, el costo usado es 60/velocidad_en: la misma cuenta que mueve al habitante."""
        fin = np.isfinite(self.t.costo)
        ys, xs = np.nonzero(fin)
        for x, y in list(zip(xs.tolist(), ys.tolist()))[:500]:
            v = self.t.velocidad_en(x + 0.5, y + 0.5)   # celdas por minuto
            self.assertGreater(v, 0.0)
            self.assertAlmostEqual(self.sim._costo_ruta([(x, y)]), 60.0 / v, places=6)

    def test_velocidad_en_no_cambio_al_centralizar_el_tope(self):
        """Comportamiento previo congelado: la fórmula vieja, con el tope inline."""
        tope_viejo = 4.0 * (self.t.tam_celda_m / VEL_CAMINAR_MPS)
        ys, xs = np.nonzero(np.isfinite(self.t.costo))
        for x, y in list(zip(xs.tolist(), ys.tolist()))[:500]:
            c = self.t._c[y][x]
            self.assertAlmostEqual(
                self.t.velocidad_en(x + 0.5, y + 0.5), 60.0 / min(c, tope_viejo), places=9
            )
        ys, xs = np.nonzero(~np.isfinite(self.t.costo))
        if len(xs):
            self.assertEqual(self.t.velocidad_en(int(xs[0]) + 0.5, int(ys[0]) + 0.5), 0.0)


class TestPresupuestoDeMarcha(unittest.TestCase):
    """`_t_marcha_agua` es tiempo físico hasta morirse, no un umbral que prohíba buscar agua."""

    @classmethod
    def setUpClass(cls):
        cls.sim = _mundo()

    def _esperado(self, sed: float, salud: float) -> float:
        minutos = max(0.0, SED_CRITICO - sed) / SED_SUBE_MIN
        minutos += max(0.0, salud) / SALUD_BAJA_SED
        return minutos * 60.0 * MARGEN_MARCHA_AGUA

    def test_sed_bajo_igual_y_sobre_el_umbral_critico(self):
        h = _habitante(10, 10)
        for sed in (0.0, 55.0, 80.0, 89.9, SED_CRITICO, 95.0, 100.0):
            h.sed, h.salud = sed, 100.0
            self.assertAlmostEqual(self.sim._t_marcha_agua(h), self._esperado(sed, 100.0), places=6)

    def test_sed_critica_no_anula_el_presupuesto(self):
        """El defecto original: con sed >= SED_CRITICO el presupuesto era exactamente 0."""
        h = _habitante(10, 10)
        h.sed, h.salud = 100.0, 100.0
        viejo = max(0.0, SED_CRITICO - h.sed) / SED_SUBE_MIN * 60.0 * MARGEN_MARCHA_AGUA
        self.assertEqual(viejo, 0.0, "la cuenta vieja no daba 0: el defecto no se reproduce")
        self.assertGreater(self.sim._t_marcha_agua(h), 0.0)

    def test_el_presupuesto_no_supera_el_tiempo_que_queda_de_vida(self):
        """Nunca puede prometer más marcha que los minutos que faltan para `_morir`."""
        h = _habitante(10, 10)
        for sed, salud in ((0.0, 100.0), (80.0, 100.0), (95.0, 50.0), (100.0, 1.0)):
            h.sed, h.salud = sed, salud
            vida_min = max(0.0, SED_CRITICO - sed) / SED_SUBE_MIN + max(0.0, salud) / SALUD_BAJA_SED
            self.assertLessEqual(self.sim._t_marcha_agua(h), vida_min * 60.0)

    def test_salud_agotada_deja_presupuesto_nulo(self):
        """Con la salud en 0 ya no queda tiempo: el motor lo mata en el tick siguiente."""
        h = _habitante(10, 10)
        h.sed, h.salud = 100.0, 0.0
        self.assertEqual(self.sim._t_marcha_agua(h), 0.0)

    def test_salud_negativa_no_da_presupuesto_negativo(self):
        h = _habitante(10, 10)
        h.sed, h.salud = 100.0, -5.0
        self.assertEqual(self.sim._t_marcha_agua(h), 0.0)

    def test_menos_salud_es_menos_presupuesto(self):
        h = _habitante(10, 10)
        h.sed = 100.0
        h.salud = 100.0
        mucho = self.sim._t_marcha_agua(h)
        h.salud = 10.0
        poco = self.sim._t_marcha_agua(h)
        self.assertLess(poco, mucho)

    def test_salud_baja_sed_es_la_constante_que_usa_el_motor(self):
        """La constante que alimenta el presupuesto es la misma que baja la salud en `_actualizar`."""
        sim = self.sim
        h = _habitante(*(sim.terreno.caminable_cerca(64, 64, 40) or (10, 10)))
        h.sed, h.salud, h.energia = 100.0, 100.0, 90.0
        sim.habitantes[1] = h
        antes = h.salud
        sim._actualizar(h, 1.0)
        self.assertAlmostEqual(antes - h.salud, SALUD_BAJA_SED, places=6)


class TestAguaCercanaConSedMortal(unittest.TestCase):
    """La misma orilla con sed 0 y con sed 100, siempre que la ruta sea alcanzable."""

    @classmethod
    def setUpClass(cls):
        cls.sim = _mundo()
        cls.posiciones = _posiciones_con_ruta(cls.sim)

    def test_hay_posiciones_de_prueba(self):
        self.assertEqual(
            sorted(self.posiciones), sorted(LARGOS),
            f"faltan posiciones con ruta de {LARGOS} celdas: {sorted(self.posiciones)}",
        )

    def test_misma_orilla_con_sed_0_y_sed_100(self):
        for largo, (x, y) in sorted(self.posiciones.items()):
            h = _habitante(x, y)
            h.sed, h.salud = 0.0, 100.0
            sano = self.sim.agua_cercana(h, self.sim.r_agua_cerca)
            self.assertIsNotNone(sano, f"ruta de {largo} celdas: sin agua ni con sed 0")
            h.sed = 100.0
            moribundo = self.sim.agua_cercana(h, self.sim.r_agua_cerca)
            self.assertEqual(
                moribundo, sano,
                f"ruta de {largo} celdas: el agua desaparece con sed 100 (estado absorbente)",
            )

    def test_misma_orilla_en_todo_el_rango_de_sed(self):
        for largo, (x, y) in sorted(self.posiciones.items()):
            h = _habitante(x, y)
            h.salud = 100.0
            h.sed = 0.0
            sano = self.sim.agua_cercana(h, self.sim.r_agua_cerca)
            for sed in (55.0, 80.0, 89.9, SED_CRITICO, 95.0, 100.0):
                h.sed = sed
                self.assertEqual(
                    self.sim.agua_cercana(h, self.sim.r_agua_cerca), sano,
                    f"ruta de {largo} celdas: cambió la orilla con sed {sed}",
                )

    def test_con_la_cuenta_vieja_el_agua_era_inalcanzable(self):
        """Reproduce el defecto: el crudo contra un presupuesto que se anula en crítico."""
        for largo, (x, y) in sorted(self.posiciones.items()):
            h = _habitante(x, y)
            orilla = self.sim.agua_cercana(h, self.sim.r_agua_cerca)
            ruta = self.sim.terreno.buscar_camino((x, y), tuple(orilla), self.sim.nodos_camino)
            crudo = sum(float(self.sim.terreno.costo[cy, cx]) for cx, cy in ruta)
            h.sed, h.salud = 100.0, 100.0
            viejo_presupuesto = 0.0            # (SED_CRITICO - 100) recortado a 0
            self.assertGreater(crudo, viejo_presupuesto)
            self.assertLessEqual(
                self.sim._costo_ruta(ruta), self.sim._t_marcha_agua(h),
                f"ruta de {largo} celdas: sigue descartada con la cuenta nueva",
            )

    def test_ruta_que_no_se_alcanza_antes_de_morir_se_sigue_descartando(self):
        """El filtro no se desarma: con la salud casi agotada no hay tiempo de llegar."""
        descartadas = 0
        for largo, (x, y) in sorted(self.posiciones.items()):
            h = _habitante(x, y)
            h.sed, h.salud = 100.0, 0.05       # ~10 segundos de marcha
            if self.sim.agua_cercana(h, self.sim.r_agua_cerca) is None:
                descartadas += 1
        self.assertEqual(descartadas, len(self.posiciones))

    def test_agua_al_lado_se_devuelve_sin_importar_sed_ni_salud(self):
        """Pegado a la orilla no hay marcha que presupuestar: beber es inmediato."""
        t = self.sim.terreno
        celda = None
        for y in range(2, t.alto - 2):
            for x in range(2, t.ancho - 2):
                if t.caminable(x, y) and t.agua_adyacente(x, y):
                    celda = (x, y)
                    break
            if celda:
                break
        self.assertIsNotNone(celda, "mundo de prueba sin orilla caminable")
        h = _habitante(*celda)
        h.sed, h.salud = 100.0, 0.0
        self.assertEqual(self.sim.agua_cercana(h, self.sim.r_agua_cerca), celda)


if __name__ == "__main__":
    unittest.main()
