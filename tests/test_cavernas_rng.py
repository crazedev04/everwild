"""Escalón 1 / S5b: el sorteo de las cavernas sale del hash posicional, no de numpy.

`_generar_cavernas` usaba `np.random.default_rng(s)` para sembrar la roca inicial del autómata
celular, justo lo que `motor/ruido.py` promete no usar: el mapa dependía del generador de bits de
numpy, así que una actualización de numpy podía cambiar una caverna sin que nadie tocara el código.

Ahora la siembra sale de `derivar_semilla` (identificador estable del subsistema) + `ruido_blanco`
(datos posicionales), igual que el resto del generador. Esto CAMBIA la caverna que sale de una
misma semilla respecto de la versión 1.1.0: por eso `VERSION_GENERADOR` pasó a 1.2.0.
"""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

import numpy as np

from mundo_vivo.generador import generar_mundo
from mundo_vivo.motor.semilla import derivar_semilla
from mundo_vivo.persistencia.mundo_io import hash_capas

RAIZ = Path(__file__).resolve().parents[1]
SEMILLA, LADO = 1234567, 96


def _caverna(semilla=SEMILLA, lado=LADO):
    return generar_mundo(semilla, lado, lado, 5, dimension="cavernas")


class TestRngCavernas(unittest.TestCase):
    def test_reproducible_en_el_mismo_proceso(self):
        self.assertEqual(hash_capas(_caverna()["capas"]), hash_capas(_caverna()["capas"]))

    def test_reproducible_entre_procesos(self):
        """Dos procesos distintos, con hash de strings aleatorio, dan la misma caverna."""
        guion = (
            "from mundo_vivo.generador import generar_mundo\n"
            "from mundo_vivo.persistencia.mundo_io import hash_capas\n"
            "m = generar_mundo(%d, %d, %d, 5, dimension='cavernas')\n"
            "print(hash_capas(m['capas']))\n" % (SEMILLA, LADO, LADO)
        )
        salidas = []
        for semilla_hash in ("0", "1"):                      # PYTHONHASHSEED distinto en cada proceso
            r = subprocess.run([sys.executable, "-c", guion], cwd=RAIZ, capture_output=True, text=True,
                               env={"PYTHONPATH": "src", "PATH": "/usr/bin:/bin",
                                    "PYTHONHASHSEED": semilla_hash, "HOME": "/tmp"})
            self.assertEqual(r.returncode, 0, r.stderr[-2000:])
            salidas.append(r.stdout.strip())
        self.assertEqual(salidas[0], salidas[1])
        self.assertEqual(salidas[0], hash_capas(_caverna()["capas"]))

    def test_no_depende_del_rng_global_de_numpy(self):
        np.random.seed(1)
        uno = hash_capas(_caverna()["capas"])
        np.random.seed(999)
        np.random.random(1000)                               # mueve el estado global
        self.assertEqual(hash_capas(_caverna()["capas"]), uno)

    def test_no_depende_del_orden_de_consumo_de_otros_streams(self):
        """Gastar otros streams antes no corre la caverna: `derivar_semilla` es posicional."""
        import random
        uno = hash_capas(_caverna()["capas"])
        for nombre in ("vida", "fauna", "psique", "generador.cavernas.relieve"):
            r = random.Random(derivar_semilla(SEMILLA, nombre))
            [r.random() for _ in range(100)]
        self.assertEqual(hash_capas(_caverna()["capas"]), uno)

    def test_aislado_de_otros_subsistemas(self):
        """El nombre del subsistema separa los streams: otro nombre, otra siembra."""
        from mundo_vivo.motor.ruido import ruido_blanco
        xs = np.arange(16)[None, :]
        ys = np.arange(16)[:, None]
        roca = ruido_blanco(xs, ys, derivar_semilla(SEMILLA, "generador.cavernas.roca"))
        otro = ruido_blanco(xs, ys, derivar_semilla(SEMILLA, "fauna"))
        self.assertEqual(roca.shape, (16, 16))
        self.assertTrue(((roca >= 0) & (roca <= 1)).all())
        self.assertFalse(np.array_equal(roca, otro), "dos subsistemas comparten la siembra")

    def test_semillas_distintas_dan_cavernas_distintas(self):
        self.assertNotEqual(hash_capas(_caverna(SEMILLA)["capas"]),
                            hash_capas(_caverna(SEMILLA + 1)["capas"]))

    def test_la_caverna_sigue_siendo_una_caverna(self):
        """La siembra cambió; las propiedades del resultado no."""
        m = _caverna()
        self.assertEqual(m["meta"]["generador"], "cavernas")
        self.assertGreater(m["meta"]["huecos"], 0, "una caverna sin huecos deja a todos encerrados")
        self.assertLess(m["meta"]["huecos"], LADO * LADO)
        self.assertEqual(m["meta"]["version_generador"], "1.2.0")


class TestContratoDerivarSemilla(unittest.TestCase):
    def test_el_nombre_de_las_cavernas_respeta_el_contrato(self):
        from mundo_vivo.generador import pipeline
        for nombre in (pipeline._SEMILLA_ROCA, pipeline._SEMILLA_RELIEVE):
            self.assertIsInstance(nombre, str)
            self.assertTrue(nombre)
            self.assertEqual(derivar_semilla(SEMILLA, nombre), derivar_semilla(SEMILLA, nombre))
        self.assertNotEqual(derivar_semilla(SEMILLA, pipeline._SEMILLA_ROCA),
                            derivar_semilla(SEMILLA, pipeline._SEMILLA_RELIEVE))
