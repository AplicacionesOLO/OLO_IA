"""El puente de detecciones a lecturas: formas de código y agrupamiento en escenas.

── POR QUE ESTO NECESITA PRUEBAS Y NO SOLO REVISION ────────────────────────────────

Porque los dos fallos que tenía producían datos que PARECÍAN buenos:

  · el ruido del OCR —`1 1 W`, `2 2 7`, `5`— entraba como código de hueco LEÍDO. Medido
    sobre un recorrido real: 40 de 80 lecturas afirmaban haber leído un hueco inexistente,
    y `v_reconciliation` las clasificaba con toda seriedad.
  · el agrupamiento por salto de tiempo encadenaba TODO en una escena: a 10 fotogramas por
    segundo los saltos son de 100 ms, siempre bajo el umbral, así que 124 detecciones
    produjeron 2 lecturas. Un recorrido entero atribuido a un hueco.

Ninguno de los dos se ve mirando la pantalla: sale un número, y el número está mal.
"""

from __future__ import annotations

from olo.domain.perception.lectura import (
    VENTANA_ESCENA_MS,
    convertir,
    es_codigo_de_pallet,
    es_codigo_de_ubicacion,
)

CLASE_UBI = "qr_ubicacion"
CLASE_PAL = "qr_pallet"
CLASE_BULTO = "pallet"
CLASE_VACIO = "hueco_vacio"


def det(clase: str, ms: int, texto: str | None = None, conf: float = 0.8, fotograma: int = 0):
    return {
        "class_name": clase,
        "frame_ms": ms,
        "frame_number": fotograma or ms // 100,
        "confidence": conf,
        "text_value": texto,
        "bbox_x": 0.1,
        "bbox_y": 0.1,
        "bbox_width": 0.2,
        "bbox_height": 0.2,
        "observed_at": "2026-08-11T10:00:00Z",
    }


# ── Las formas ─────────────────────────────────────────────────────────────
def test_una_ubicacion_completa_se_reconoce():
    assert es_codigo_de_ubicacion("RCL47-C018-N01-2")


def test_el_cuerpo_solo_no_es_una_ubicacion():
    """`RCL51-C020` es una altura y en el WMS el nivel lo elige el operador."""
    assert not es_codigo_de_ubicacion("RCL51-C020")


def test_el_ruido_del_ocr_no_es_ningun_codigo():
    """Los tres salieron de un recorrido real y los tres entraban como código leído."""
    for basura in ("1 1 W", "2 2 7", "5", "5,5 EX 1 COS 5"):
        assert not es_codigo_de_ubicacion(basura)
        assert not es_codigo_de_pallet(basura)


def test_los_codigos_de_pallet_de_este_almacen():
    for bueno in ("22O0010471953", "22C0005993390", "22A0001234567"):
        assert es_codigo_de_pallet(bueno)


def test_una_ubicacion_nunca_es_un_codigo_de_pallet():
    """El caso medido: una anotación marcada `qr_pallet` era una etiqueta de hueco."""
    assert not es_codigo_de_pallet("RCL47-C018-N01-2")


def test_el_patron_de_pallet_es_configurable():
    """Otra empresa, otra serie. Con el patrón por omisión, `AB-123` no pasa; con el suyo sí
    — salvo el guion, que sigue delatando una ubicación."""
    assert not es_codigo_de_pallet("PAL0099887")
    assert es_codigo_de_pallet("PAL0099887", patron=r"^PAL[0-9]{7}$")


def test_un_patron_roto_no_tumba_la_lectura():
    """Una expresión mal escrita en la configuración cae al patrón de omisión en vez de
    reventar la reconciliación entera."""
    assert es_codigo_de_pallet("22O0010471953", patron="(sin cerrar")


# ── Las escenas ────────────────────────────────────────────────────────────
def test_la_cadena_completa_da_una_lectura_identificada():
    """Ubicación, luego pallet, luego su QR: el caso que da valor al módulo.

    Las tres en fotogramas DISTINTOS a propósito: con la cámara barriendo, así llegan.
    """
    r = convertir([
        det(CLASE_UBI, 0, "RCL47-C018-N01-2"),
        det(CLASE_BULTO, 300),
        det(CLASE_PAL, 600, "22O0010471953"),
    ])
    assert len(r.lecturas) == 1
    lec = r.lecturas[0]
    assert lec.location_qr == "read"
    assert lec.location_code_observed == "RCL47-C018-N01-2"
    assert lec.content == "pallet"
    assert lec.pallet_qr == "read"
    assert lec.pallet_code_observed == "22O0010471953"


def test_dos_ubicaciones_distintas_son_dos_escenas():
    """El corte lo marca el código, que es el ancla del recorrido."""
    r = convertir([
        det(CLASE_UBI, 0, "RCL47-C018-N01-2"),
        det(CLASE_BULTO, 200),
        det(CLASE_UBI, 400, "RCL47-C019-N01-2"),
        det(CLASE_BULTO, 600),
    ])
    assert len(r.lecturas) == 2
    assert [x.location_code_observed for x in r.lecturas] == [
        "RCL47-C018-N01-2",
        "RCL47-C019-N01-2",
    ]


def test_detecciones_seguidas_no_se_encadenan_sin_fin():
    """El fallo medido: a 10 fps los saltos son de 100 ms y TODO caía en una escena.

    Veinte segundos de detecciones cada 100 ms tienen que dar varias escenas, no una.
    """
    seguidas = [det(CLASE_BULTO, ms) for ms in range(0, 20_000, 100)]
    r = convertir(seguidas)
    assert len(r.lecturas) >= 20_000 // VENTANA_ESCENA_MS


def test_el_hueco_vacio_no_es_lo_mismo_que_no_haber_visto():
    """La distinción que pidió el almacén, y la que más valor tiene.

    `empty` se puede contrastar con el WMS; `unknown` no dice nada del almacén, solo de la
    grabación. Meterlos en el mismo cubo convertiría un no-dato en un dato.
    """
    vacio = convertir([det(CLASE_UBI, 0, "RCL47-C018-N01-2"), det(CLASE_VACIO, 100)])
    assert vacio.lecturas[0].content == "empty"
    assert vacio.lecturas[0].pallet_qr == "absent"

    sin_ver = convertir([det(CLASE_UBI, 0, "RCL47-C018-N01-2")])
    assert sin_ver.lecturas[0].content == "unknown"
    assert sin_ver.lecturas[0].pallet_qr == "not_attempted"


def test_pallet_sin_identidad_no_inventa_una():
    """Hay bulto y su etiqueta no se leyó: `object_no_qr`, no `pallet`."""
    r = convertir([det(CLASE_UBI, 0, "RCL47-C018-N01-2"), det(CLASE_BULTO, 100)])
    assert r.lecturas[0].content == "object_no_qr"
    assert r.lecturas[0].pallet_code_observed is None


def test_el_ruido_no_se_guarda_como_codigo_y_se_cuenta():
    """Un texto sin forma de código deja la etiqueta como ILEGIBLE, no como leída."""
    r = convertir([det(CLASE_UBI, 0, "1 1 W"), det(CLASE_BULTO, 100)])
    lec = r.lecturas[0]
    assert lec.location_qr == "unreadable"
    assert lec.location_code_observed is None
    assert r.textos_descartados >= 1


def test_una_ubicacion_leida_en_una_caja_de_pallet_sigue_ubicando():
    """El modelo confunde la clase; la forma del código no.

    Se midió: una etiqueta de hueco anotada como `qr_pallet`. Tirar esa lectura sería
    perder una atribución buena por un error de clase.
    """
    r = convertir([det(CLASE_PAL, 0, "RCL47-C018-N01-2"), det(CLASE_BULTO, 100)])
    assert r.lecturas[0].location_code_observed == "RCL47-C018-N01-2"
    assert r.lecturas[0].location_qr == "read"
    assert r.lecturas[0].pallet_code_observed is None


def test_se_prefiere_la_deteccion_que_LEYO_sobre_la_mas_segura():
    """El fallo que perdía ubicaciones perfectamente leídas.

    Medido en un recorrido real, los primeros dos segundos de `dataset5`:

        ms 0     qr_ubicacion  0,62  «RCL47-C018-N01-2»   ← el código bueno
        ms 400   qr_ubicacion  0,65  «KAR OS 5»           ← ruido, más confianza
        ms 600   qr_ubicacion  0,66  (nada)               ← ruido, aún más

    La escena se quedaba con la de 0,66 —que no leyó nada— y la reconciliación decía «hueco
    no identificado» de un hueco que sí se había leído. La confianza mide si hay una
    etiqueta, no si el código se pudo leer.
    """
    r = convertir([
        det(CLASE_UBI, 0, "RCL47-C018-N01-2", conf=0.62),
        det(CLASE_UBI, 400, "KAR OS 5", conf=0.65),
        det(CLASE_UBI, 600, None, conf=0.66),
        det(CLASE_BULTO, 800),
    ])
    assert len(r.lecturas) == 1
    assert r.lecturas[0].location_qr == "read"
    assert r.lecturas[0].location_code_observed == "RCL47-C018-N01-2"


def test_si_ninguna_leyo_la_etiqueta_sigue_contando_como_vista():
    """Sin código no se inventa uno, pero tampoco se olvida que había una etiqueta ahí.

    `unreadable` lleva a limpiar o reponer la etiqueta; `not_attempted` diría que nadie miró.
    """
    r = convertir([
        det(CLASE_UBI, 0, "ruido", conf=0.62),
        det(CLASE_UBI, 400, None, conf=0.66),
        det(CLASE_BULTO, 800),
    ])
    assert r.lecturas[0].location_qr == "unreadable"
    assert r.lecturas[0].location_code_observed is None


# ── Pallet y hueco vacío en la misma escena (directo 2026-11-24) ────────────
def _en(d: dict, x: float, y: float) -> dict:
    d.update(bbox_x=x, bbox_y=y, bbox_width=0.1, bbox_height=0.1)
    return d


def test_el_hueco_vacio_junto_a_la_etiqueta_gana_al_pallet_vecino():
    """La etiqueta está bajo el hueco vacío; el pallet del slot vecino, lejos."""
    r = convertir([
        _en(det(CLASE_UBI, 0, "RCL50-C001-N03-2", fotograma=5), 0.70, 0.80),
        _en(det(CLASE_VACIO, 0, fotograma=5), 0.70, 0.40),
        _en(det(CLASE_BULTO, 0, fotograma=5), 0.10, 0.40),
    ])
    assert len(r.lecturas) == 1
    assert r.lecturas[0].content == "empty"
    assert r.lecturas[0].location_code_observed == "RCL50-C001-N03-2"


def test_el_pallet_junto_a_la_etiqueta_sigue_ganando():
    r = convertir([
        _en(det(CLASE_UBI, 0, "RCL50-C001-N03-1", fotograma=5), 0.10, 0.80),
        _en(det(CLASE_VACIO, 0, fotograma=5), 0.70, 0.40),
        _en(det(CLASE_BULTO, 0, fotograma=5), 0.10, 0.40),
    ])
    assert r.lecturas[0].content in ("pallet", "object_no_qr")


def test_sin_fotograma_comun_se_conserva_la_regla_de_antes():
    """Pallet y vacío en fotogramas distintos a la etiqueta: gana el pallet, como antes."""
    r = convertir([
        _en(det(CLASE_UBI, 0, "RCL50-C001-N03-2", fotograma=5), 0.70, 0.80),
        _en(det(CLASE_VACIO, 300, fotograma=8), 0.70, 0.40),
        _en(det(CLASE_BULTO, 400, fotograma=9), 0.10, 0.40),
    ])
    assert r.lecturas[0].content in ("pallet", "object_no_qr")


# ── -1 / -2 POR EL LADO DEL PARAL (27/11) ───────────────────────────────────────────
#
# Las dos etiquetas de un cuerpo van apiladas en el paral donde empieza. Rack PAR: el
# cuerpo va a la IZQUIERDA del paral (visto desde el pasillo); rack IMPAR, a la derecha.
# El -1 es el pallet pegado al paral; el -2 el siguiente. Del otro lado: el -2 del cuerpo
# anterior. Antes se elegia la etiqueta mas cercana EN VERTICAL y salian al reves.


def _caja(d: dict, x: float, ancho: float, y: float = 0.4, alto: float = 0.4) -> dict:
    return {**d, "bbox_x": x, "bbox_width": ancho, "bbox_y": y, "bbox_height": alto}


def _etiquetas_del_paral(base: str, x: float, fotograma: int = 7) -> list[dict]:
    #  Apiladas: misma x, la -1 arriba y la -2 debajo.
    return [
        _caja(det(CLASE_UBI, 700, f"{base}-1", fotograma=fotograma), x, 0.04, 0.30, 0.05),
        _caja(det(CLASE_UBI, 700, f"{base}-2", fotograma=fotograma), x, 0.04, 0.37, 0.05),
    ]


def _ubicacion_del_pallet(base: str, paral_x: float, pallet_x: float, ancho: float = 0.3):
    dets = _etiquetas_del_paral(base, paral_x) + [
        _caja(det(CLASE_BULTO, 700, fotograma=7), pallet_x, ancho)
    ]
    r = convertir(dets)
    assert len(r.lecturas) == 1
    return r.lecturas[0].location_code_observed


def test_rack_par_el_pallet_pegado_a_la_izquierda_del_paral_es_el_1():
    #  Paral en x≈0.82; pallet de 0.50 a 0.80 (pegado, a su izquierda).
    assert _ubicacion_del_pallet("RCL50-C011-N03", 0.80, 0.50) == "RCL50-C011-N03-1"


def test_rack_par_el_siguiente_hacia_la_izquierda_es_el_2():
    #  Pallet de 0.10 a 0.40: hay mas de medio pallet de espacio hasta el paral.
    assert _ubicacion_del_pallet("RCL50-C011-N03", 0.80, 0.10) == "RCL50-C011-N03-2"


def test_rack_par_a_la_derecha_del_paral_es_el_2_del_cuerpo_anterior():
    assert _ubicacion_del_pallet("RCL50-C011-N03", 0.30, 0.36) == "RCL50-C010-N03-2"


def test_rack_impar_es_el_espejo():
    #  Rack 51: el cuerpo va a la DERECHA del paral.
    assert _ubicacion_del_pallet("RCL51-C011-N03", 0.20, 0.25) == "RCL51-C011-N03-1"
    assert _ubicacion_del_pallet("RCL51-C011-N03", 0.10, 0.60) == "RCL51-C011-N03-2"
    assert _ubicacion_del_pallet("RCL51-C011-N03", 0.70, 0.35) == "RCL51-C010-N03-2"


def test_el_contenido_encima_del_paral_no_tiene_lado():
    #  El pallet abarca el paral: no hay geometria, mandan las reglas de antes (ambigua).
    dets = _etiquetas_del_paral("RCL50-C011-N03", 0.50) + [
        _caja(det(CLASE_BULTO, 700, fotograma=7), 0.30, 0.40)
    ]
    r = convertir(dets)
    assert r.lecturas[0].location_code_observed in (None, "RCL50-C011-N03-1", "RCL50-C011-N03-2")


def test_manda_el_qr_del_pallet_leido_y_no_la_caja_del_vecino():
    #  Caso real del vuelo 27/11 13:49 (fotograma 4490): el QR 2200018092725 a la
    #  IZQUIERDA del paral de C020 (pegado) y la caja «pallet» del modelo a la DERECHA,
    #  que es la del vecino. El WMS lo tiene en C020-N03-1.
    dets = _etiquetas_del_paral("RCL50-C020-N03", 0.32, fotograma=4490) + [
        _caja(det(CLASE_PAL, 700, "2200018092725", fotograma=4490), 0.19, 0.04),
        _caja(det(CLASE_BULTO, 700, fotograma=4490), 0.40, 0.40),
    ]
    r = convertir(dets, patron_pallet=r"^22[0-9A-Z]{9,}$")
    lec = r.lecturas[0]
    assert lec.location_code_observed == "RCL50-C020-N03-1"
    assert lec.pallet_code_observed == "2200018092725"


def test_dos_pallets_leidos_en_cuadro_son_dos_lecturas_con_su_posicion():
    #  Vuelo 27/11 (fotograma 2975): etiquetas de C016 en x≈0.18; a la DERECHA del paral
    #  (rack par: cuerpo anterior) un QR pegado (C015-2) y otro mas alla (C015-1).
    dets = _etiquetas_del_paral("RCL50-C016-N03", 0.16, fotograma=2975) + [
        _caja(det(CLASE_PAL, 700, "2200017910406", fotograma=2975), 0.49, 0.04),
        _caja(det(CLASE_PAL, 700, "2200015232854", fotograma=2975), 0.83, 0.03),
    ]
    r = convertir(dets, patron_pallet=r"^22[0-9A-Z]{9,}$")
    por_pallet = {lc.pallet_code_observed: lc.location_code_observed for lc in r.lecturas}
    assert por_pallet["2200017910406"] == "RCL50-C015-N03-2"
    assert por_pallet["2200015232854"] == "RCL50-C015-N03-1"


def test_hueco_vacio_con_qr_de_pallet_leido_es_un_pallet_y_no_rompe_la_regla():
    #  2/12: «hueco_vacio» y el QR 2200017109356 leidos en la misma escena violaban
    #  `chk_read_empty_sin_pallet` y la reconciliacion entera fallaba.
    dets = _etiquetas_del_paral("RCL50-C019-N03", 0.32, fotograma=900) + [
        _caja(det(CLASE_PAL, 700, "2200017109356", fotograma=900), 0.19, 0.04),
        _caja(det(CLASE_VACIO, 700, fotograma=900), 0.05, 0.25),
    ]
    r = convertir(dets, patron_pallet=r"^22[0-9A-Z]{9,}$")
    for lc in r.lecturas:
        assert not (lc.content == "empty" and lc.pallet_qr not in ("absent", "not_attempted"))
        assert (lc.pallet_qr == "read") == (lc.pallet_code_observed is not None)
        assert (lc.location_qr == "read") == (lc.location_code_observed is not None)
    assert any(lc.pallet_code_observed == "2200017109356" and lc.content == "pallet" for lc in r.lecturas)
