"""La firma que decide qué lectura en vivo se envía y cuál es repetición.

── POR QUE ESTO NO PUEDE QUEDAR SIN PRUEBA (vuelos del 2/12) ────────────────────────

El dron ve la misma etiqueta en decenas de fotogramas, así que una lectura solo se manda
una vez por ventana. La firma decide qué es «la misma»: si se equivoca por defecto, se
pierden pallets reales —con su foto—; si se equivoca por exceso, la pantalla se llena de
la misma lectura repetida.

El fallo que esto fija: la firma miraba SOLO la ubicación. Un cuerpo de rack tiene una
etiqueta de ubicación arriba y dos pallets debajo (-1 y -2); el dron mantiene la etiqueta
a la vista al pasar de uno al otro, así que (U, P1) y (U, P2) compartían firma y el
segundo pallet se tiraba como repetición. Por eso «no detecta todo» y «a veces omite la
imagen del pallet».
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from inferir import (  # noqa: E402
    REPETIR_LECTURA_S,
    REPETIR_SIN_CODIGO_S,
    _firma_de_lectura,
)


def det(clase, texto=None):
    return {"class_name": clase, "text_value": texto}


UBI, PAL, VACIO = "qr_ubicacion", "qr_pallet", "hueco_vacio"


# ── Dos pallets bajo la misma ubicación son dos lecturas distintas ──────────────
def test_pallet_distinto_cambia_la_firma():
    uno = _firma_de_lectura([det(UBI, "01A010203040506"), det(PAL, "220000000001")])
    dos = _firma_de_lectura([det(UBI, "01A010203040506"), det(PAL, "220000000002")])
    assert uno is not None and dos is not None
    assert uno[0] != dos[0], "el -1 y el -2 del mismo cuerpo deben separarse"


def test_el_mismo_pallet_repetido_mantiene_la_firma():
    a = _firma_de_lectura([det(UBI, "01A010203040506"), det(PAL, "220000000001")])
    b = _firma_de_lectura([det(PAL, "220000000001"), det(UBI, "01A010203040506")])
    assert a is not None and b is not None
    assert a[0] == b[0], "el orden de las detecciones no cambia la lectura"


# ── Un pallet sin la etiqueta de ubicación ya es una lectura ────────────────────
def test_pallet_solo_se_envia():
    d = _firma_de_lectura([det(PAL, "220000000007")])
    assert d is not None, "la etiqueta está en el paral y el bulto en el hueco: casi nunca juntos"
    assert d[1] == REPETIR_LECTURA_S, "con código se sabe qué es: ventana larga"


# ── Las ventanas ────────────────────────────────────────────────────────────────
def test_hueco_sin_codigo_ventana_corta():
    d = _firma_de_lectura([det(VACIO)])
    assert d is not None
    assert d[1] == REPETIR_SIN_CODIGO_S, "dos huecos seguidos sin código son ubicaciones distintas"


def test_ubicacion_leida_ventana_larga():
    d = _firma_de_lectura([det(UBI, "01A010203040506"), det(VACIO)])
    assert d is not None
    assert d[1] == REPETIR_LECTURA_S


# ── Nada que leer ───────────────────────────────────────────────────────────────
def test_sin_codigos_ni_huecos_no_hay_lectura():
    # Un bulto sin QR y sin ubicación no se puede colocar: no es una lectura.
    assert _firma_de_lectura([det("pallet")]) is None
    assert _firma_de_lectura([]) is None


# ── La firma distingue estado ───────────────────────────────────────────────────
def test_ocupada_y_vacia_no_comparten_firma():
    ocup = _firma_de_lectura([det(UBI, "01A010203040506"), det(PAL, "220000000001")])
    vacia = _firma_de_lectura([det(UBI, "01A010203040506"), det(VACIO)])
    assert ocup is not None and vacia is not None
    assert ocup[0] != vacia[0]
