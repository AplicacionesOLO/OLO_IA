"""El enviador en vivo: dos carriles (lotes en orden, fotos en paralelo).

── POR QUE (vuelo del 3/12) ─────────────────────────────────────────────────────────

Con un solo carril FIFO, las fotos —muchas y pesadas— se encolaban más rápido de lo que
subían y la cola crecía sin parar (llegó a 92). Al cerrar el directo no daba tiempo a
vaciarla y se perdían fotos de pallet. Separar las fotos a varios hilos arregla las dos
cosas; esta prueba fija el contrato de esa separación.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from inferir import EnviadorEnVivo


def test_los_lotes_criticos_corren_en_orden():
    e = EnviadorEnVivo(hilos_foto=3)
    visto: list[int] = []
    for n in range(10):
        e.encolar(lambda n=n: visto.append(n), critica=True)
    e.vaciar(espera=5)
    assert visto == list(range(10)), "el carril crítico es FIFO: cada lote AÑADE sobre el anterior"


def test_las_fotos_suben_en_paralelo():
    # 6 fotos que bloquean 0,3 s cada una. En serie serían ~1,8 s; con 6 hilos, ~0,3 s.
    e = EnviadorEnVivo(hilos_foto=6)
    hechas: list[int] = []
    cerrojo = threading.Lock()

    def foto(n: int) -> None:
        time.sleep(0.3)
        with cerrojo:
            hechas.append(n)

    t0 = time.monotonic()
    for n in range(6):
        e.encolar(lambda n=n: foto(n), critica=False)
    e.vaciar(espera=5)
    transcurrido = time.monotonic() - t0
    assert len(hechas) == 6, "no se debe perder ninguna foto al cerrar"
    assert transcurrido < 1.2, f"deberían subir en paralelo (~0,3 s), tardó {transcurrido:.2f} s"


def test_un_fallo_de_foto_no_rompe_pero_uno_de_lote_si():
    e = EnviadorEnVivo(hilos_foto=2)

    def explota() -> None:
        raise RuntimeError("boom")

    e.encolar(explota, critica=False)  # foto: accesoria, se ignora
    e.vaciar(espera=5)
    assert e.error is None, "un fallo de foto NO debe tumbar el directo"

    e2 = EnviadorEnVivo(hilos_foto=2)
    e2.encolar(explota, critica=True)  # lote: su fallo sí se reporta
    e2.vaciar(espera=5)
    assert isinstance(e2.error, RuntimeError), "el fallo de un lote se guarda en `error`"


def test_pendientes_cuenta_los_dos_carriles():
    e = EnviadorEnVivo(hilos_foto=1)
    puerta = threading.Event()
    # Ocupa el único hilo de foto para que la cola no se drene mientras contamos.
    e.encolar(lambda: puerta.wait(2), critica=False)
    time.sleep(0.1)
    for _ in range(3):
        e.encolar(lambda: puerta.wait(2), critica=False)
    assert e.pendientes() >= 3
    puerta.set()
    e.vaciar(espera=5)
    assert e.pendientes() == 0
