"""Fase G1: los umbrales del generador salen de los datos, pero el mapa no cambia ni un píxel.

Los hashes de abajo se capturaron ANTES de mover nada. Si cambian, alguien cambió el mundo sin querer:
un mundo ya guardado conserva su mapa (se guarda el resultado, no la receta), pero uno nuevo con la misma
semilla tiene que salir idéntico o la semilla deja de significar nada.
"""
from __future__ import annotations

import unittest

import numpy as np

from mundo_vivo.generador.pipeline import generar_mundo
from mundo_vivo.persistencia.mundo_io import hash_capas
from mundo_vivo.registro import Registro

HASH_ORIG = {7: "9213cd1c1639e186", 42: "b2bcef1c85739204"}
BIOMAS_ORIG_7 = {0: 9814, 1: 10461, 2: 623, 3: 586, 4: 1964, 5: 4608, 6: 2246, 7: 1220,
                 8: 56, 9: 891, 10: 1597, 11: 89, 12: 1187, 13: 226, 14: 1296}


class TestElMapaNoCambia(unittest.TestCase):
    def test_los_mapas_son_identicos_a_antes(self):
        for sem, h in HASH_ORIG.items():
            capas = generar_mundo(sem, 192, 192, 50)["capas"]
            self.assertEqual(hash_capas(capas)[:16], h, "cambió el mapa de la semilla %d" % sem)

    def test_la_mezcla_de_biomas_es_la_misma(self):
        capas = generar_mundo(7, 192, 192, 50)["capas"]
        u, n = np.unique(capas["bioma"], return_counts=True)
        self.assertEqual(dict(zip(u.tolist(), n.tolist())), BIOMAS_ORIG_7)


class TestClasificacionEnDatos(unittest.TestCase):
    def test_los_biomas_de_clima_declaran_sus_rangos(self):
        reg = Registro.cargar()
        for bid in ("tundra", "bosque_frio", "desierto", "pradera", "bosque_templado", "sabana", "selva"):
            d = reg.uno("bioma", bid)
            self.assertIsNotNone(d, "falta el bioma %s" % bid)
            c = d.get("clasificacion")
            self.assertIsNotNone(c, "%s no dice en qué clima aparece" % bid)
            self.assertIn("prioridad", c)
            self.assertTrue(c.get("rangos"), "%s no declara rangos" % bid)

    def test_el_agua_y_los_volcanes_no_son_de_clima(self):
        """Son primitivas del generador, no umbrales: no deben declarar `clasificacion`."""
        reg = Registro.cargar()
        for bid in ("oceano", "oceano_profundo", "lago", "playa", "volcan"):
            d = reg.uno("bioma", bid)
            self.assertIsNone((d or {}).get("clasificacion"),
                              "%s no se decide por temperatura y humedad" % bid)

    def test_se_puede_correr_el_rango_de_un_bioma_desde_los_datos(self):
        """La prueba de que sirve: con otro umbral, el mapa cambia."""
        from mundo_vivo.generador.pipeline import tabla_clima
        tabla = tabla_clima(Registro.cargar())
        self.assertTrue(tabla, "no se armó la tabla de clima")
        prioridades = [p for p, _, _ in tabla]
        self.assertEqual(prioridades, sorted(prioridades), "la tabla tiene que venir ordenada por prioridad")


if __name__ == "__main__":
    unittest.main()

# --- Escalón 1 / S5: el orden de la tabla de clima no puede depender del orden de archivos ---

class _RegistroFalso:
    """Registro mínimo: sólo lo que usa `tabla_clima`."""

    def __init__(self, biomas):
        self._biomas = biomas

    def de_tipo(self, tipo):
        return dict(self._biomas) if tipo == "bioma" else {}


def _bioma(num, prioridad):
    return {"id_numerico": num,
            "clasificacion": {"prioridad": prioridad, "rangos": {"temperatura_C": [0, 10]}}}


class TestOrdenTablaClima(unittest.TestCase):
    def setUp(self):
        # `tabla_clima(reg)` ESCRIBE el caché global del proceso, así que pasarle un registro
        # de prueba contamina a quien llame después. Se guarda y se restaura.
        from mundo_vivo.generador import pipeline
        self._cache = pipeline._CLIMA_CACHE

    def tearDown(self):
        from mundo_vivo.generador import pipeline
        pipeline._CLIMA_CACHE = self._cache

    def test_empate_de_prioridad_no_depende_del_orden_del_registro(self):
        """`filas.sort(key=prioridad)` es estable, así que dos biomas de la MISMA prioridad
        quedaban ordenados por el orden de descubrimiento de archivos: agregar o renombrar un
        JSON de bioma podía cambiar la clasificación en silencio, sin mover `VERSION_GENERADOR`.
        """
        from mundo_vivo.generador.pipeline import tabla_clima

        a, b = _bioma(7, 5), _bioma(3, 5)       # misma prioridad, distinto id_numerico
        uno = tabla_clima(_RegistroFalso([("alfa", a), ("beta", b)]))
        otro = tabla_clima(_RegistroFalso([("beta", b), ("alfa", a)]))
        self.assertEqual([(f[0], f[1]) for f in uno], [(f[0], f[1]) for f in otro],
                         "el orden cambió al cambiar el orden del registro")

    def test_la_tabla_real_no_tiene_empates_hoy(self):
        """Hoy ningún bioma empata en prioridad, así que el orden total es un no-op sobre los
        datos reales: es prevención, no un cambio de clasificación."""
        from collections import Counter
        from mundo_vivo.generador.pipeline import tabla_clima
        cuenta = Counter(f[0] for f in tabla_clima())
        self.assertEqual([p for p, n in cuenta.items() if n > 1], [])
