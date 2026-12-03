"""Worker de inferencia: coge un trabajo encolado, analiza el medio, y deposita lo leído.

═══════════════════════════════════════════════════════════════════════════════
ESTO ES LA PIEZA QUE FALTABA

Hasta ahora `worker_available` era la constante `False` y la pantalla lo decía:
«los trabajos en cola esperan y no van a avanzar solos». Era verdad. Este guion es lo
que la vuelve mentira, y por eso 0075 convirtió esa constante en un latido.

Es un GUION y no un endpoint por lo mismo que `entrenar.py`: decodificar un vídeo de
1 GB y pasarlo por un modelo tarda minutos y quiere GPU. Dentro de la API sería un
proceso web bloqueado sin forma de repartir el trabajo, y sin poder analizar en una
máquina y servir en otra.

═══════════════════════════════════════════════════════════════════════════════
LO QUE HACE, EN ORDEN

  1. late en `/perception/workers/heartbeat` y sigue latiendo en segundo plano
  2. pide un trabajo `queued`
  3. lo mueve a `running`
  4. pide la URL firmada del medio y lo descarga
  5. decodifica los fotogramas que toque según `frame_sampling_rate`
  6. corre el modelo sobre cada uno; si el `pipeline` lleva OCR, lee el texto
  7. `POST /detections` con todo el lote, que además cierra el trabajo

Si algo falla entre 3 y 7, cierra el trabajo como `failed` CON el motivo. Un trabajo
que se queda en `running` para siempre porque el proceso murió es peor que uno fallido:
parece que sigue trabajando y nadie va a mirarlo.

═══════════════════════════════════════════════════════════════════════════════
SIN LAS LIBRERÍAS NO ANALIZA, Y NO FINGE

Si falta `opencv-python` o `rfdetr`, este guion NO manda detecciones inventadas ni
cierra el trabajo como si hubiera analizado: se detiene y lo dice, y el trabajo
sigue encolado para que lo coja una maquina que si pueda.

    pip install opencv-python rfdetr    # rfdetr arrastra torch: ~2,5 GB
    pip install easyocr                 # solo si el pipeline lleva OCR

RF-DETR y no YOLO por LICENCIA, no por preferencia: la migracion 0061 desactivo las
11 arquitecturas de Ultralytics porque son AGPL-3.0 y OLO_IA es SaaS multi-tenant.
Ver la nota de `_cargar_modelo`.

La diferencia entre «todavía no hay con qué analizar» y «se analizó y esto se vio» es
la que decide si alguien mueve mercancía. Confundirlas metería en la base detecciones
que nadie vio nunca.

═══════════════════════════════════════════════════════════════════════════════
POR QUÉ EL LATIDO VA EN UN HILO

Analizar un vídeo de diez minutos tarda más que la ventana de 90 s de 0075. Con el
latido en el bucle principal, el worker se declararía muerto a sí mismo a mitad del
primer trabajo y la pantalla diría que no hay quien procese mientras procesa. El hilo
late cada 30 s pase lo que pase en el principal.

═══════════════════════════════════════════════════════════════════════════════
USO

    python tools/inferir.py --listar          # qué hay en cola y quién está vivo
    python tools/inferir.py                   # coge el siguiente y sale
    python tools/inferir.py --bucle           # se queda esperando trabajo
    python tools/inferir.py --job <uuid>      # uno concreto
    python tools/inferir.py --pesos <ruta.pth>    # con un checkpoint local
    python tools/inferir.py --segundos 60         # corta un directo al minuto
    python tools/inferir.py --job <uuid> --seco   # sin modelo, para probar la fontanería

`--seco` recorre el ciclo completo —late, descarga, decodifica, cuenta fotogramas— SIN
correr ningún modelo, y cierra el trabajo como `failed` con el motivo «prueba en seco».
Sirve para comprobar la subida, la firma y la descarga en una máquina sin GPU sin dejar
detecciones falsas en la base.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

#  El codigo del backend (`olo`) sin depender de PYTHONPATH: el servicio de Windows
#  (`worker_servicio.ps1`) lanza `pythonw.exe` sin shell ni variables, y sin esto el
#  worker moria al importar en cuanto arrancaba la tarea.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

#  La sesión renovable vive aparte: la necesitan este guion y el entrenador, y por el
#  mismo motivo — los dos corren más de una hora y el token dura una.
from sesion import Sesion

#  Los umbrales de legibilidad y la regla de trocear viven en el dominio, no aquí: el
#  worker los aplica y el backend los usa para explicar el resultado en la pantalla. Dos
#  copias de esos números acabarían diciendo cosas distintas del mismo vídeo.
from olo.domain.perception.resolucion import CLASES_DE_CODIGO, decidir_trozos

VERSION = "0.1.0"
SECRETS = Path(r"C:\OLO_IA\.secrets")
#  Mismo archivo que lee el backend (`Settings.model_config`). Se reutiliza la clave
#  de OLOBOT en vez de pedir una propia: es el mismo proveedor, y una segunda clave
#  para lo mismo es una segunda cosa que rotar.
ENV_LOCAL = Path(r"C:\OLO_IA\.env.local")

#: Cada cuánto late. La ventana de 0075 son 90 s, así que tolera dos perdidos.
LATIDO_S = 30

#: Cada cuántos segundos se manda un lote en un directo. Ni por fotograma —una
#: petición cada 500 ms— ni al final, porque un directo no tiene final y las
#: detecciones no aparecerían nunca en la pantalla.
LOTE_S = 5

#: En un DIRECTO, las clases que forman una lectura (ubicacion + contenido + pallet).
#: Lo demas (`larguero`, `paral`) solo sirve para deducir la rejilla y no se envia.
CLASES_DE_LECTURA = frozenset(
    {"qr_ubicacion", "hueco_vacio", "pallet", "qr_pallet", "etiqueta_ilegible"}
)

#: Segundos durante los que la MISMA lectura (mismos codigos, mismo estado) no se
#: reenvia en un directo: el dron ve la misma etiqueta en decenas de fotogramas.
REPETIR_LECTURA_S = 8.0

#: Lo mismo cuando NO se leyo el codigo de la ubicacion. Con 8 s, todas las lecturas
#: «hueco vacio sin codigo» tenian la misma firma y se fundian en una: el 25/11 se
#: pasaron varios huecos seguidos y salio uno. Sin codigo no se sabe si es la misma
#: ubicacion u otra, asi que la ventana es corta (lo que el dron tarda en moverse).
REPETIR_SIN_CODIGO_S = 2.0

#: Cada cuanto se manda un lote en un DIRECTO. Mas corto que `LOTE_S`: el envio va en
#: su propio hilo y ya no frena el analisis, y la pantalla lo ve antes.
LOTE_DIRECTO_S = 2.0

#: Segundos que un directo intenta reconectar tras una lectura fallida antes de darse
#: por terminado. Mas que un salto de WiFi; menos que lo que tarda alguien en notar
#: que el dron aterrizo.
RECONEXION_S = 20.0


# ═══════════════════════════════════════════════════════════════════════════
# CLIENTE
#
# `urllib` y no `httpx`, por lo mismo que en `entrenar.py`: este guion tiene que poder
# correr en una máquina de GPU que solo tenga Python, sin las dependencias del backend.
# Cada `import` extra es una razón más para que no arranque justo donde hace falta.
# ═══════════════════════════════════════════════════════════════════════════
if TYPE_CHECKING:
    from collections.abc import Callable


#: Cada cuánto se le cuenta a la API lo que se lleva analizado. Más frecuente que el
#: refresco de la pantalla —dos segundos—, así que el cuello nunca es este; y agrupado por
#: tiempo y no por fotogramas, porque un vídeo rápido daría decenas de peticiones por
#: segundo y uno lento dejaría la pantalla parada medio minuto.
INTERVALO_AVISO_S = 1.5

#: Cuánto se solapan los trozos. Un 20 % garantiza que cualquier objeto más pequeño que el
#: solape aparezca ENTERO en algún trozo — y los códigos, que son lo que se persigue, lo son
#: siempre. Más solape es más trozos para el mismo fotograma, o sea más tiempo.
SOLAPE_TROZOS = 0.2

#: Cuantas regiones (el fotograma completo + sus trozos) entran en una sola pasada del
#: modelo. RF-DETR admite una LISTA de imagenes y las apila en un unico tensor — una
#: pasada de 8 no cuesta 8 veces lo que una de 1, porque el coste fijo (lanzar el kernel,
#: mover datos a la tarjeta) se paga una vez para todo el lote.
#:
#: No es "meter las 31 de golpe": un lote asi de grande multiplica la memoria pico por
#: 31 en vez de por 1, y una tarjeta que hoy soporta el analisis dejaria de soportarlo.
#: 8 es un punto medio sin medir esta maquina en concreto — ver `_analizar_por_lotes`
#: para el respaldo si aun asi no cabe.
LOTE_REGIONES = 8

#: GB de VRAM LIBRE que hacen falta, ademas del detector ya cargado, para que el OCR
#: tambien corra en GPU. Ver `_ocr_en_gpu`.
VRAM_MIN_OCR_GB = 4.0


class TrabajoBorradoError(RuntimeError):
    """El trabajo ya no esta en la base: alguien lo borro mientras se analizaba.

    ── POR QUE TIENE SU PROPIA CLASE ─────────────────────────────────────────────

    Porque es el UNICO error del que no tiene sentido recuperarse. Todo lo demas que
    falla aqui es accesorio —un recorte que no sube, un contador que no cuadra— y el
    analisis debe seguir: perderlo por un extra seria confundir el termometro con la
    fiebre.

    Esto es lo contrario. Si el trabajo no existe, no hay donde escribir el resultado, y
    cada fotograma que se siga analizando es tiempo tirado. Medido: un trabajo se borro
    desde la pantalla a mitad de analisis y el worker siguio UNA HORA, fallando en cada
    volcado con un 404 y guardando cero, hasta morir al final.

    Con esto se para en el primer 404 y se dice lo que paso.
    """


class Api:
    def __init__(self, base: str, sesion: Sesion) -> None:
        # El esquema se COMPRUEBA. `urlopen` acepta `file:`, así que un
        # `--api file:///c:/algo` leería el disco local creyendo hablar con la API. Es
        # la clase de cosa que no falla: devuelve algo.
        if not base.startswith(("http://", "https://")):
            msg = f"--api tiene que ser http o https, no {base.split(':', 1)[0]!r}"
            raise ValueError(msg)
        self._base = base.rstrip("/")
        self._sesion = sesion

    def _pedir(self, metodo: str, ruta: str, cuerpo: Any = None) -> Any:
        #  Dos intentos y no mas: el primero con el token que toque, el segundo con uno
        #  recien pedido. Un bucle de reintentos ante un 401 que no fuera de caducidad
        #  daria vueltas pidiendo credenciales para siempre.
        for intento in (1, 2):
            token = self._sesion.vigente() if intento == 1 else self._sesion.token
            generacion = self._sesion.generacion
            req = urllib.request.Request(
                f"{self._base}{ruta}",
                method=metodo,
                data=json.dumps(cuerpo).encode() if cuerpo is not None else None,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req) as r:
                    crudo = r.read()
                    return json.loads(crudo)["data"] if crudo else None
            except urllib.error.HTTPError as e:
                if e.code == 401 and intento == 1:
                    #  401 es «tu token ya no vale», y aqui eso casi siempre significa que
                    #  caduco. 403 NO entra: eso es «no tienes permiso», y pedir otro token
                    #  no cambia los permisos — reintentarlo solo esconderia el problema.
                    e.read()
                    self._sesion.renovar(generacion)
                    print("  sesion renovada tras un 401", flush=True)
                    continue
                detalle = e.read().decode("utf-8", "replace")[:600]
                msg = f"HTTP {e.code} en {metodo} {ruta}: {detalle}"
                #  Un 404 sobre la ruta de un trabajo no es un fallo transitorio: el
                #  trabajo se borro. Se distingue con su propia excepcion para que quien
                #  este analizando pueda PARAR en vez de seguir tirando tiempo.
                if e.code == 404 and "/jobs/" in ruta:
                    raise TrabajoBorradoError(msg) from e
                raise RuntimeError(msg) from e
        msg = f"no se pudo completar {metodo} {ruta} ni renovando la sesion"
        raise RuntimeError(msg)

    def get(self, ruta: str) -> Any:
        return self._pedir("GET", ruta)

    def post(self, ruta: str, cuerpo: Any = None) -> Any:
        return self._pedir("POST", ruta, cuerpo)

    def put_binario(self, url: str, datos: bytes, tipo: str) -> None:
        """Sube bytes a Storage con el token de la sesion. Para los recortes de 0091.

        Va a una URL ABSOLUTA de Storage y no a la API: los binarios no atraviesan el
        backend —mismo criterio que la subida del video— y la ruta la genero el servidor al
        dar el prefijo, asi que aqui no hay nada que decidir.

        `x-upsert` para que reanalizar el mismo video sobrescriba en vez de fallar: el
        nombre del recorte es determinista —instante, indice y clase— asi que el segundo
        analisis produce las mismas rutas.
        """
        #  ── `vigente()` Y NO `token` ─────────────────────────────────────
        #
        #  `vigente()` renueva por adelantado si le queda poco. Importa aqui mas que en
        #  ningun otro sitio: un video de 8K tarda una hora en analizarse y cada recorte
        #  es una peticion nueva, asi que el token CADUCA a mitad del trabajo.
        #
        #  Antes esto era `self._sesion.token()`, y `token` es una PROPIEDAD: llamarla
        #  ejecutaba una cadena. `'str' object is not callable` en cada recorte, tragado
        #  por `_guardar_prueba` porque la prueba visual no puede tumbar un analisis. Dos
        #  analisis completos con 180 detecciones y ni una imagen.
        req = urllib.request.Request(url, data=datos, method="POST")
        req.add_header("Authorization", f"Bearer {self._sesion.vigente()}")
        req.add_header("Content-Type", tipo)
        req.add_header("x-upsert", "true")
        with urllib.request.urlopen(req, timeout=60) as r:
            r.read()

    @staticmethod
    def descargar(url: str, destino: Path) -> Path:
        """Descarga la URL FIRMADA del medio. Va sin cabeceras: la firma es la
        autorización, y añadir un Bearer de la API a una petición a Storage no aporta."""
        if not url.startswith(("http://", "https://")):
            msg = "la url firmada no es http(s)"
            raise ValueError(msg)
        with (
            urllib.request.urlopen(url) as r,
            destino.open("wb") as f,
        ):
            shutil.copyfileobj(r, f)
        return destino




# ═══════════════════════════════════════════════════════════════════════════
# DEPENDENCIAS
# ═══════════════════════════════════════════════════════════════════════════
def _hay(modulo: str) -> bool:
    try:
        __import__(modulo)
    except ImportError:
        return False
    return True


def _dispositivo() -> str:
    """`cuda:0`, `mps` o `cpu`. Se guarda en el registro: cuando un trabajo salga mal,
    la primera pregunta va a ser con qué se procesó."""
    try:
        import torch
    except ImportError:
        return "cpu"
    if torch.cuda.is_available():
        return "cuda:0"
    if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def _vram_libre_gb(device: str) -> float | None:
    """GB libres en la tarjeta AHORA MISMO, o `None` si no hay CUDA que medir.

    Libre y no total: el detector ya cargado reservo parte, y lo que importa para
    decidir si cabe algo mas es lo que queda, no lo que trae la tarjeta de fabrica.
    """
    if not device.startswith("cuda"):
        return None
    try:
        import torch

        libres, _total = torch.cuda.mem_get_info()
        return float(libres) / (1024**3)
    except Exception:
        return None


def _ocr_en_gpu(device: str) -> bool:
    """Si el OCR puede compartir tarjeta con el detector sin arriesgar el analisis.

    ── LA REGLA VIEJA MEDIA UNA SOLA MAQUINA, NO TODAS ─────────────────────────────

    `gpu=False` a secas fue correcto mientras la unica tarjeta conocida era modesta y
    compartirla tiraba el analisis a mitad. Pero apagarlo siempre penaliza tambien a una
    tarjeta con memoria de sobra. Aqui se MIDE en vez de asumir: hace falta CUDA y un
    margen —`VRAM_MIN_OCR_GB`— por encima de lo que el detector ya reservo. Sin ese
    margen medible —tarjeta chica, o ninguna—, se cae al CPU de siempre: el mismo camino
    que ya esta probado en produccion, nunca uno nuevo sin probar.
    """
    libres = _vram_libre_gb(device)
    return libres is not None and libres >= VRAM_MIN_OCR_GB


# ═══════════════════════════════════════════════════════════════════════════
# LATIDO EN SEGUNDO PLANO
# ═══════════════════════════════════════════════════════════════════════════
class Latido:
    """Late cada 30 s en un hilo aparte. Ver la nota de la cabecera.

    Los fallos del latido se TRAGAN a propósito. Un corte de red de diez segundos no
    debe abortar un análisis de veinte minutos: la consecuencia de perder un latido es
    que la pantalla diga «no hay worker» un rato, y la de abortar el trabajo es perder
    el trabajo.
    """

    def __init__(self, api: Api, nombre: str, capacidades: list[str], device: str) -> None:
        self._api = api
        self._cuerpo: dict[str, Any] = {
            "kind": "inference",
            "name": nombre,
            "capabilities": capacidades,
            "agent_version": VERSION,
            "device": device,
            "current_job": None,
        }
        self._parar = threading.Event()
        self._hilo: threading.Thread | None = None
        self._lock = threading.Lock()

    def latir_ahora(self) -> dict[str, Any]:
        """Un latido sincrónico. El primero SÍ propaga el fallo: si el registro no
        funciona, mejor saberlo antes de empezar a analizar."""
        with self._lock:
            cuerpo = dict(self._cuerpo)
        return dict(self._api.post("/v1/perception/workers/heartbeat", cuerpo))

    def en_trabajo(self, job_id: str | None) -> None:
        with self._lock:
            self._cuerpo["current_job"] = job_id

    def arrancar(self) -> None:
        def bucle() -> None:
            while not self._parar.wait(LATIDO_S):
                try:
                    self.latir_ahora()
                except Exception as exc:
                    print(f"  (latido perdido: {exc})", flush=True)

        self._hilo = threading.Thread(target=bucle, daemon=True, name="latido")
        self._hilo.start()

    def detener(self) -> None:
        self._parar.set()
        if self._hilo:
            self._hilo.join(timeout=2)


# ═══════════════════════════════════════════════════════════════════════════
# DECODIFICAR
# ═══════════════════════════════════════════════════════════════════════════
def _fotogramas(
    ruta: Path, es_video: bool, fps_objetivo: float | None
) -> tuple[list[tuple[int, int, Any]], int]:
    """Los fotogramas a analizar —`(numero, ms, imagen)`— y CUANTOS tiene el vídeo.

    Se muestrea según `frame_sampling_rate` del trabajo, que es lo que el operador
    eligió. Analizar los 25 fps de un vídeo de diez minutos son 15.000 fotogramas para
    ver lo mismo que en 600: un rack no cambia entre dos fotogramas consecutivos.

    ── EL RECUENTO SALE DEL RECORRIDO, NO DE `CAP_PROP_FRAME_COUNT` ───────────────

    Este bucle ya lee TODOS los fotogramas —muestrear decide cuáles se analizan, no
    cuáles se leen—, así que al terminar el índice es el recuento exacto. Y es mejor dato
    que `CAP_PROP_FRAME_COUNT`, que en muchos contenedores es una estimación de la
    cabecera: duración por cadencia declarada, redondeado.

    Hace falta porque nadie más lo sabe. El navegador conoce la duración y las medidas al
    subir, pero no hay API que le diga el recuento, así que `perception.media.total_frames`
    quedaba nulo — y sin él se pierde la cadencia real del material.
    """
    import cv2

    if not es_video:
        img = cv2.imread(str(ruta))
        if img is None:
            msg = f"no se pudo leer la imagen {ruta.name}"
            raise RuntimeError(msg)
        #  Una foto es un fotograma. El recuento va a cero porque no es un vídeo y
        #  anotarle un «1» haría que pareciera un vídeo de un solo fotograma.
        return [(0, 0, img)], 0

    cap = cv2.VideoCapture(str(ruta))
    if not cap.isOpened():
        msg = f"no se pudo abrir el video {ruta.name}"
        raise RuntimeError(msg)
    try:
        fps_real = cap.get(cv2.CAP_PROP_FPS) or 25.0
        # Cada cuántos fotogramas se coge uno. `max(1, ...)` porque pedir más fps de
        # los que tiene el vídeo no puede inventar fotogramas: se coge cada uno.
        paso = max(1, round(fps_real / (fps_objetivo or fps_real)))
        salida: list[tuple[int, int, Any]] = []
        indice = 0
        while True:
            ok, marco = cap.read()
            if not ok:
                break
            if indice % paso == 0:
                salida.append((indice, int(indice / fps_real * 1000), marco))
            indice += 1
        return salida, indice
    finally:
        cap.release()


# ═══════════════════════════════════════════════════════════════════════════
# TROZOS — para que los objetos pequeños lleguen al modelo con forma
#
# RF-DETR redimensiona lo que le entra al tamaño con el que se entrenó: 736 px de lado en
# el modelo actual. Un fotograma de 2160 por 3840 —lo que graba el móvil en 4K— se reduce casi
# seis veces antes de que el modelo lo vea, así que un código QR de 100 px acaba en 18. A
# ese tamaño no hay nada que detectar, por bien entrenado que esté el modelo.
#
# La solución estándar es analizar por trozos: se corta el fotograma en piezas del tamaño
# de la entrada del modelo, cada pieza se analiza a su resolución nativa —sin reducir— y
# las cajas se devuelven a coordenadas del fotograma completo.
#
# Cuesta lo que parece: un fotograma en 15 trozos son 15 pasadas del modelo. Es la razón de
# que esto sea opcional y no el comportamiento por omisión.
# ═══════════════════════════════════════════════════════════════════════════
def _rejilla(ancho: int, alto: int, lado: int, solape: float) -> list[tuple[int, int, int, int]]:
    """Los rectángulos `(x0, y0, x1, y1)` en que se corta un fotograma.

    ── EL SOLAPE NO ES OPCIONAL ──────────────────────────────────────────────────

    Sin solape, un objeto que caiga sobre una junta queda partido en dos mitades y ninguna
    de las dos se parece a lo que el modelo aprendió. Con un 20 %, cualquier objeto más
    pequeño que el solape aparece ENTERO en al menos un trozo — y para códigos, que son lo
    que se persigue aquí, eso siempre se cumple.

    El paso se ajusta para que los trozos cubran justo el fotograma: el último se pega al
    borde en vez de salirse. Así no hay franjas negras que el modelo tenga que interpretar.
    """
    if lado <= 0:
        msg = "el lado del trozo tiene que ser positivo"
        raise ValueError(msg)
    lado_x, lado_y = min(lado, ancho), min(lado, alto)
    paso_x = max(1, int(lado_x * (1 - solape)))
    paso_y = max(1, int(lado_y * (1 - solape)))

    xs = list(range(0, max(1, ancho - lado_x + 1), paso_x))
    ys = list(range(0, max(1, alto - lado_y + 1), paso_y))
    if xs[-1] + lado_x < ancho:
        xs.append(ancho - lado_x)
    if ys[-1] + lado_y < alto:
        ys.append(alto - lado_y)

    return [(x, y, x + lado_x, y + lado_y) for y in ys for x in xs]


def _iou(a: dict[str, Any], b: dict[str, Any]) -> float:
    """Cuánto se solapan dos cajas normalizadas, de 0 a 1."""
    ax2, ay2 = a["bbox_x"] + a["bbox_width"], a["bbox_y"] + a["bbox_height"]
    bx2, by2 = b["bbox_x"] + b["bbox_width"], b["bbox_y"] + b["bbox_height"]
    ix = max(0.0, min(ax2, bx2) - max(a["bbox_x"], b["bbox_x"]))
    iy = max(0.0, min(ay2, by2) - max(a["bbox_y"], b["bbox_y"]))
    interseccion = ix * iy
    if interseccion <= 0:
        return 0.0
    union = (
        a["bbox_width"] * a["bbox_height"] + b["bbox_width"] * b["bbox_height"] - interseccion
    )
    return interseccion / union if union > 0 else 0.0


def _fusionar(candidatas: list[dict[str, Any]], umbral_iou: float = 0.5) -> list[dict[str, Any]]:
    """Quita las repetidas que dejan los trozos solapados.

    Un objeto en la zona de solape lo ven DOS trozos, y sin esto entraría dos veces: el
    recuento diría el doble y la pantalla dibujaría dos cajas encima de la misma cosa.

    Se comparan solo detecciones de la MISMA clase: un pallet y el código pegado a él se
    solapan casi por completo y son dos cosas distintas. Y se conserva la de más confianza,
    que es la del trozo donde el objeto se veía mejor centrado.
    """
    fusionadas: list[dict[str, Any]] = []
    for d in sorted(candidatas, key=lambda x: -float(x["confidence"])):
        if any(
            v["class_name"] == d["class_name"] and _iou(v, d) >= umbral_iou for v in fusionadas
        ):
            continue
        fusionadas.append(d)
    return fusionadas


# ═══════════════════════════════════════════════════════════════════════════
# ANALIZAR
# ═══════════════════════════════════════════════════════════════════════════
#: A que escalas se intenta decodificar el codigo. El orden importa poco; que haya VARIAS,
#: mucho.
#:
#: Medido sobre una etiqueta real de 143 px de lado: a tamano nativo NO se lee, y reducida
#: al 80 % si. Suena al reves y tiene explicacion — a resolucion nativa el JPEG deja ruido
#: y bordes duros entre modulos, y reducir promedia ese ruido—. Con una sola escala, la
#: lectura sale o no sale por suerte.
ESCALAS_CODIGO = (1.0, 0.8, 0.6, 1.5, 0.45)

#: A que tamano se reduce un recorte antes de intentar decodificarlo. Un QR necesita ~50 px
#: de lado y el doble para ser fiable: en 1.600 px cualquier codigo visible los tiene de
#: sobra, y el trabajo se divide por cuatro frente a un recorte de 8K sin tocar.
LADO_MAXIMO_RECORTE = 1600

#: Por encima de esto, ampliar no aporta: si el codigo no se leyo con este tamano, el problema
#: es desenfoque o suciedad. Ampliar un recorte grande fue lo que hizo el analisis cinco veces
#: mas lento.
LADO_SUFICIENTE = 500


#: Cuantos segmentos tiene una ubicacion COMPLETA: rack, cuerpo, nivel y posicion.
#: `RCL51-C020-N01-2` los tiene; `RCL51-C020` se queda en el cuerpo.
SEGMENTOS_UBICACION = 4

#: Las clases que nombran una ubicacion. Solo estas llevan un codigo de hueco, y por tanto
#: solo estas pueden promoverse a una observacion espacial.
CLASES_DE_UBICACION = frozenset({"qr_ubicacion"})

#: Donde va a parar una etiqueta que se ve pero no sirve para ubicar.
CLASE_ILEGIBLE = "etiqueta_ilegible"


#: Fraccion de pixeles rojo/naranja por encima de la cual un «qr_ubicacion» es en
#: realidad la etiqueta roja de la caja de un pallet. Ver `_procesar_directo`.
ROJO_ETIQUETA_PALLET = 0.09


def _fraccion_roja(recorte: Any) -> float:
    import cv2

    if recorte is None or recorte.size == 0:
        return 0.0
    hsv = cv2.cvtColor(recorte, cv2.COLOR_BGR2HSV)
    h, sat, val = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    return float((((h < 14) | (h > 165)) & (sat > 110) & (val > 90)).mean())


def es_ubicacion_completa(codigo: str | None) -> bool:
    """Si el codigo identifica un HUECO concreto y no algo mas grande.

    ── LA REGLA VIENE DEL WMS, NO DE LA VISION ───────────────────────────────────

    `RCL51-C020` es un cuerpo de estanteria —una «altura», en el lenguaje del almacen— y en
    el WMS el operador elige el nivel a mano. Una lectura asi no dice en que hueco esta el
    pallet: dice en que columna. Tratarla como ubicacion seria inventar una precision que
    la etiqueta no tiene, y el inventario hueco a hueco se llenaria de datos que parecen
    exactos y no lo son.

    Solo cuenta el codigo completo —rack, cuerpo, nivel y posicion, `RCL51-C020-N01-2`—,
    que es el que van a llevar las etiquetas nuevas. Lo demas se trata como etiqueta que se
    ve y no ubica.

    Se cuentan SEGMENTOS y no se valida cada uno con su forma. Es a proposito: el formato
    del rack varia entre almacenes y una expresion regular ajustada a `RCL` rechazaria el
    almacen siguiente. Lo que no varia es que una ubicacion completa baja cuatro niveles.
    """
    if not codigo:
        return False
    partes = [p for p in str(codigo).strip().split("-") if p]
    return len(partes) >= SEGMENTOS_UBICACION


def _leer_codigo(recorte: Any) -> str | None:
    """El contenido de un codigo QR del recorte, o `None`.

    ── ESTO ES LEER, Y EL OCR NO LO ERA ──────────────────────────────────────────

    El `pipeline` traia easyocr, que lee TEXTO impreso. Un QR no es texto: es un patron de
    modulos, y ningun OCR lo descifra. Sobre la etiqueta de un hueco el OCR devolvia
    `RCL51 C020 NO1` —leyendo la linea impresa, con una O donde hay un cero y sin el ultimo
    digito— mientras el QR de al lado contenia `RCL51-C020-N01-2` exacto.

    La diferencia no es de calidad, es de naturaleza: un codigo decodificado esta bien o no
    esta; un texto leido por OCR hay que adivinarlo. Y para casar contra el catalogo de
    ubicaciones eso es todo.

    ── SE DECODIFICA SOBRE EL RECORTE, NO SOBRE EL FOTOGRAMA ─────────────────────

    Medido sobre la misma foto: en la imagen completa el decodificador falla en casi todas
    las escalas —hay estanteria, cajas y agujeros compitiendo—, y sobre el recorte de la
    etiqueta acierta en las cinco que se probaron. Aislar la etiqueta es justo lo que aporta
    el detector, y por eso los dos pasos se necesitan.
    """
    import cv2

    if recorte is None or recorte.size == 0:
        return None

    """
    ── UN RECORTE DE 8K SE NORMALIZA ANTES DE EMPEZAR ────────────────────────────

    Medido en `dataset7`: los recortes de `pallet` en 8K miden 3.338 px de ancho de media y
    hasta 4.103. La escalera de escalas los ampliaba hasta 4x —16.400 px, unos 270
    megapixeles— y eso seis veces por deteccion. El analisis paso de 15 a 82 segundos POR
    FOTOGRAMA, cinco veces mas lento, buscando un QR que ya tenia pixeles de sobra.

    Un QR necesita unos 50 px de lado para decodificarse y el doble para ser fiable. En un
    recorte de 1.600 px cualquier codigo visible los tiene con holgura, asi que reducir a ese
    tope no pierde nada y divide el trabajo por cuatro o mas.
    """
    if max(recorte.shape[:2]) > LADO_MAXIMO_RECORTE:
        f = LADO_MAXIMO_RECORTE / max(recorte.shape[:2])
        recorte = cv2.resize(recorte, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)

    """
    ── PRIMERO ZXING ─────────────────────────────────────────────────────────────

    Medido el 26/11 sobre los 45 recortes `qr_ubicacion` que los directos dejaron «sin
    leer» (720p, etiquetas de 86-240 px): el detector de OpenCV de abajo leia 0, zxing-cpp
    13 (`RCL50-C001-N03-2`, `RCL50-C004-N03-2`, `RCL50-C009-N03-1`…), y diez veces mas
    rapido (2,1 s contra 21 s el lote). OpenCV se queda detras como respaldo. Sin el
    paquete `zxing-cpp` instalado, se sigue como antes.
    """
    try:
        import zxingcpp

        gris = cv2.cvtColor(recorte, cv2.COLOR_BGR2GRAY) if recorte.ndim == 3 else recorte
        for factor in (1, 2, 3):
            g = gris if factor == 1 else cv2.resize(
                gris, None, fx=factor, fy=factor, interpolation=cv2.INTER_CUBIC
            )
            for variante in (g, cv2.equalizeHist(g)):
                for b in zxingcpp.read_barcodes(variante, try_rotate=True, try_downscale=True):
                    if b.text:
                        return str(b.text).strip()[:200]
    except ImportError:
        pass

    #: El detector con Aruco (OpenCV 4.7+) es mejor con codigos pequenos o girados, pero no
    #: esta en todas las versiones. Se prueban los dos: cuesta milisegundos.
    #  `list[Any]` y no `list[type[QRCodeDetector]]`: `QRCodeDetectorAruco` NO hereda de
    #  `QRCodeDetector` en los tipos de OpenCV, aunque tenga el mismo `detectAndDecode`.
    #  Lo que se guarda son dos fabricas que responden a lo mismo, no una jerarquia.
    detectores: list[Any] = [cv2.QRCodeDetector]
    if hasattr(cv2, "QRCodeDetectorAruco"):
        detectores.append(cv2.QRCodeDetectorAruco)

    def _intentar(imagen: Any) -> str | None:
        if imagen is None or min(imagen.shape[:2]) < 20:
            return None
        for fabrica in detectores:
            try:
                texto, _, _ = fabrica().detectAndDecode(imagen)
            except Exception:  # noqa: S112  fallar aquí es lo normal, ver abajo
                #  No se registra a propósito, y es la única excepción que se calla en este
                #  guion. Aquí fallar es lo NORMAL: se prueban varias escalas por dos
                #  detectores y la mayoría no encuentran nada. Escribir una línea por cada
                #  intento fallido llenaría el log de un análisis con miles de avisos que no
                #  significan nada, y enterraría los que sí. Lo que importa —si al final se
                #  leyó el código o no— queda en la detección.
                continue
            if texto:
                return str(texto).strip()[:200]
        return None

    #  ── Primero lo barato: el recorte tal cual y a varias escalas ──────────────
    for escala in ESCALAS_CODIGO:
        if escala == 1.0:
            imagen = recorte
        else:
            interp = cv2.INTER_AREA if escala < 1 else cv2.INTER_CUBIC
            imagen = cv2.resize(recorte, None, fx=escala, fy=escala, interpolation=interp)
        leido = _intentar(imagen)
        if leido:
            return leido

    """
    ── Y SOLO SI ESO FALLA, LO CARO ──────────────────────────────────────────────

    Ampliar mucho y enfocar desbloquea códigos que las escalas suaves no alcanzan. Medido
    sobre los 64 recortes que fallaban con lo barato: ampliar 2-4x desbloquea 3 y la máscara
    de enfoque los mismos 3 —incluida una ubicación completa, `RCL50-C019-N01-2`—.

    Son 3 de 64, o sea que esto NO es la solución al problema: la mayoría de esos recortes
    miden 105 por 60 píxeles y están borrosos, y ahí el código no existe como información.
    Se hace porque cuesta milisegundos y solo se ejecuta cuando lo barato ya falló; lo que
    de verdad mueve el número es acercar la cámara.
    """
    gris = cv2.cvtColor(recorte, cv2.COLOR_BGR2GRAY)
    borroso = cv2.GaussianBlur(gris, (0, 0), 3)
    nitido = cv2.addWeighted(gris, 1.8, borroso, -0.8, 0)

    #  El enfoque se prueba siempre: cuesta poco y desbloquea codigos borrosos.
    leido = _intentar(nitido)
    if leido:
        return leido

    #  Pero AMPLIAR solo tiene sentido si el recorte es pequeno. Si ya es grande y el codigo
    #  no se leyo, el problema es desenfoque o suciedad, no tamano — y ampliar multiplica el
    #  coste sin cambiar nada. Es lo que ralentizo `dataset7` cinco veces.
    if min(recorte.shape[:2]) >= LADO_SUFICIENTE:
        return None

    for base in (recorte, nitido):
        for factor in (2, 3, 4):
            grande = cv2.resize(base, None, fx=factor, fy=factor, interpolation=cv2.INTER_CUBIC)
            leido = _intentar(grande)
            if leido:
                return leido
    return None


def _leer_texto(recorte: Any, lector: Any) -> str | None:
    """El texto de un recorte, o `None`.

    Se devuelve tal cual lo lee el OCR, SIN corregirlo. «RCL104» y «RCL1O4» se
    diferencian en un carácter, y adivinar cuál quiso decir convertiría un error de
    lectura en un dato. El puente a observaciones ya devuelve los que no casan como
    `unresolved`, que es la respuesta honesta.
    """
    if lector is None:
        return None
    try:
        leido = lector.readtext(recorte, detail=0)
    except Exception:
        return None
    if not leido:
        return None
    texto = " ".join(str(x) for x in leido).strip().upper()
    return texto[:200] or None


class ConfigVision:
    """Credenciales del lector de vision: mismo proveedor que OLOBOT, otro uso."""

    __slots__ = ("api_key", "base_url", "modelo")

    def __init__(self, api_key: str, base_url: str, modelo: str) -> None:
        self.api_key = api_key
        self.base_url = base_url
        self.modelo = modelo


def _config_vision() -> ConfigVision | None:
    """Lee `OLOBOT_API_KEY` de `.env.local`, o `None` si no esta.

    `None` es un estado valido y NO impide arrancar: el lector de vision es un
    RESPALDO opcional (`--lector-vision`), no un requisito del analisis. Sin clave se
    avisa una vez y se sigue solo con QR + OCR, igual que se hacia antes de que esto
    existiera.
    """
    if not ENV_LOCAL.exists():
        return None
    valores: dict[str, str] = {}
    for linea in ENV_LOCAL.read_text(encoding="utf-8-sig").splitlines():
        linea = linea.strip()
        if not linea or linea.startswith("#") or "=" not in linea:
            continue
        clave, _, valor = linea.partition("=")
        valores[clave.strip()] = valor.strip().strip('"').strip("'")
    api_key = valores.get("OLOBOT_API_KEY")
    if not api_key:
        return None
    return ConfigVision(
        api_key=api_key,
        base_url=valores.get("OLOBOT_BASE_URL") or "https://api.openai.com/v1",
        modelo=valores.get("OLOBOT_MODEL") or "gpt-4o-mini",
    )


def _leer_con_vision(recorte: Any, vision: ConfigVision) -> str | None:
    """Ultimo recurso: le pide a un modelo con vision que lea el recorte.

    ── POR QUE EXISTE, CUANDO YA HAY QR Y OCR ────────────────────────────────────

    Medido sobre un vuelo real: el QR se localiza pero no decodifica —muy pocos
    pixeles por modulo a esta distancia— y EasyOCR falla sobre el texto impreso de
    una etiqueta grabada/brillante que SI se lee a simple vista. Un modelo de vision
    interpreta el texto con el mismo criterio contextual que una persona —sabe que
    seguramente seguira el patron `RCLnn-Cnnn-Nnn-n`— en vez de reconocer caracter a
    caracter, que es justo donde EasyOCR se atasca con esta fuente.

    ── ES CARO, ASI QUE SOLO SE LLAMA CUANDO YA FALLO TODO LO GRATIS ─────────────

    Cada llamada cuesta dinero y tiempo de red. Por eso `--lector-vision` es opcional
    y por eso quien llama a esta funcion (`_analizar`/`_procesar_directo`) solo lo
    hace tras QR + OCR fallidos — nunca como primera opcion.

    ── SIGUE SIN CORREGIR NADA ────────────────────────────────────────────────────

    El texto vuelve TAL COMO el modelo dice haberlo leido, igual que `_leer_texto`:
    si es basura o esta incompleto, la validacion de forma que ya existe aguas abajo
    lo trata igual que a un OCR fallido.
    """
    import base64

    import cv2

    ok, buf = cv2.imencode(".jpg", recorte, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
    if not ok:
        return None
    b64 = base64.b64encode(buf.tobytes()).decode("ascii")

    cuerpo = {
        "model": vision.modelo,
        "temperature": 0,
        "max_tokens": 40,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "Es el recorte de una etiqueta de almacen, fotografiada por "
                            "un dron. Lee el texto IMPRESO (no el patron del codigo QR) "
                            "y responde SOLO ese texto, tal como aparece, sin explicar "
                            "nada mas. Si de verdad no se puede leer ninguna parte, "
                            "responde exactamente ILEGIBLE."
                        ),
                    },
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                    },
                ],
            }
        ],
    }
    peticion = urllib.request.Request(
        f"{vision.base_url.rstrip('/')}/chat/completions",
        data=json.dumps(cuerpo).encode(),
        headers={
            "Authorization": f"Bearer {vision.api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(peticion, timeout=20) as r:
            datos = json.load(r)
    except Exception as exc:
        #  Un fallo del proveedor (cuota, red, 500) no debe tumbar el analisis: se
        #  avisa y se sigue con lo que QR + OCR ya dieron, que puede ser `None`.
        print(f"  aviso: el lector de vision fallo ({exc})", flush=True)
        return None
    try:
        texto = str(datos["choices"][0]["message"]["content"]).strip()
    except (KeyError, IndexError, TypeError):
        return None
    if not texto or texto.upper() == "ILEGIBLE":
        return None
    return texto.upper()[:200]


#: Lado maximo de un recorte de CONTEXTO —`pallet`, `hueco_vacio`—.
#:
#: Un `pallet` en 8K mide miles de pixeles de lado y guardarlo entero serian megabytes por
#: deteccion sin ganar nada: esa imagen responde «¿hay algo ahi?», y para eso una tarjeta
#: de pantalla basta.
LADO_PRUEBA = 720

#: Lado maximo de un recorte de CODIGO —`qr_ubicacion`, `qr_pallet`—. NO se reduce.
#:
#: ── POR QUE ESTOS SI Y LOS OTROS NO ───────────────────────────────────────────
#:
#: Porque la pregunta que contestan es otra. La del pallet es «¿hay algo?»; la de la
#: etiqueta es «¿dice de verdad lo que el sistema afirma que dice?». Para eso hay que
#: poder LEER el codigo, y reducir es tirar justo la informacion que se necesita.
#:
#: Medido en un recorte real de este almacen: la etiqueta salia de 970x879 px y se guardaba
#: a 720x652. Sobre un QR que ya llega con arrastre de movimiento, ese 26 % menos de lado
#: es la diferencia entre distinguir los modulos y una mancha. Y el texto impreso —que es
#: lo que una persona acaba leyendo cuando el QR no se decodifica— tambien se difumina.
#:
#: El coste es pequeno: una etiqueta ocupa una fraccion del fotograma, asi que estos
#: recortes son de cientos de kilopixeles, no de millones. El del `pallet` es el que pesa,
#: y ese sigue reducido.
LADO_PRUEBA_CODIGO = 0  # 0 = sin reducir

#: Que clases son «codigo» para lo de arriba. La lista vive en el dominio: el backend la
#: usa para diagnosticar el mismo analisis, y dos copias medirian cosas distintas.

#: Calidad JPEG del recorte de contexto. 82 es donde deja de notarse a simple vista y el
#: archivo se queda en decenas de kilobytes.
CALIDAD_PRUEBA = 82

#: Calidad JPEG del recorte de codigo. Mas alta a proposito: el artefacto de bloque del JPEG
#: cae justo sobre los modulos del QR, que es lo unico que hay que mirar. 95 sobre un recorte
#: pequeno sigue siendo un archivo de pocos cientos de kilobytes.
CALIDAD_PRUEBA_CODIGO = 95

#: Las clases cuyo recorte se guarda. Las tres de la lectura mas el hueco vacio, que es la
#: que decide el contenido cuando no hay bulto. `etiqueta_ilegible` NO entra: su recorte no
#: prueba nada — precisamente no se pudo leer— y multiplicaria el volumen sin informar.
CLASES_CON_PRUEBA = frozenset({"qr_ubicacion", "qr_pallet", "pallet", "hueco_vacio"})


def _guardar_prueba(
    subir: Callable[[str, bytes], str | None] | None,
    recorte: Any,
    nombre: str,
    clase: str = "",
) -> str | None:
    """Codifica el recorte y lo sube. Devuelve la ruta, o `None` si no se pudo.

    ── UN FALLO AQUI NO PUEDE TUMBAR EL ANALISIS ────────────────────────────────

    La prueba visual es un extra: si la red falla, si el bucket rechaza, si el recorte sale
    vacio, la deteccion sigue siendo valida y el analisis tiene que terminar. Perder un
    video de ocho minutos porque no se pudo subir un JPEG seria cambiar lo importante por
    lo accesorio.
    """
    if subir is None or recorte is None or recorte.size == 0:
        return None
    #  `cv2` se importa dentro, como en el resto del archivo: cargarlo arriba haria que
    #  `--listar` tardara segundos en un proceso que no va a analizar nada.
    import cv2

    es_codigo = clase in CLASES_DE_CODIGO
    tope = LADO_PRUEBA_CODIGO if es_codigo else LADO_PRUEBA
    calidad = CALIDAD_PRUEBA_CODIGO if es_codigo else CALIDAD_PRUEBA
    try:
        lado = max(recorte.shape[:2])
        #  `tope` a 0 significa «no reducir»: en una etiqueta, reducir es tirar lo unico
        #  que hay que mirar.
        if tope and lado > tope:
            f = tope / lado
            recorte = cv2.resize(recorte, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", recorte, [int(cv2.IMWRITE_JPEG_QUALITY), calidad])
        if not ok:
            return None
        return subir(nombre, buf.tobytes())
    except Exception as exc:
        print(f"  aviso: no se pudo guardar la prueba de {nombre} ({exc})", flush=True)
        return None


#: Lado mayor de la copia. Se conserva la RESOLUCION NATIVA hasta 4K, y no es un capricho:
#: la copia no sirve solo para mirar. El modal que manda fotogramas a anotar los saca
#: pintando el video en un `canvas`, y si el navegador no puede decodificar el original
#: —H.265, lo que graba el dron— ese modal se queda sin material del que recortar.
#:
#: Con la copia a 720p el dataset se entrenaria con fotogramas de 1280 px mientras la
#: inferencia corre a 3840: el modelo aprenderia de una imagen que nunca va a ver.
#:
#: El tope existe porque un 8K vertical recomprimido a resolucion nativa se sale de lo que
#: un navegador reproduce con soltura. Un 4K pasa intacto; un 8K baja a 4K.
LADO_MAXIMO_COPIA = 3840

#: Calidad de la copia. 24 y no 30 porque de esta copia salen los fotogramas que se
#: mandan a anotar cuando el navegador no puede con el original, y un fotograma con
#: artefactos de compresion enseña al modelo a reconocer artefactos.
#:
#: Medido sobre 130 s de 4K en H.265 de 1,41 GB: 92,7 MB y 2 min 9 s de conversion. Un
#: 6,4 % del original, y por debajo del tope de subida que el original no pasaba.
CRF_COPIA = 24

class _SinCopia(Exception):  # noqa: N818  no es un error, es un camino
    """No hace falta copia. No es un fallo: sale del bloque sin imprimir un aviso."""


#: Tope de la conversion. Un video largo puede tardar, pero si se pasa de aqui hay algo
#: raro y el analisis no puede quedarse esperando por una comodidad.
PLAZO_COPIA_S = 900


def _hace_falta_copia(ruta: Path, ancho: int, alto: int) -> bool:
    """Si este material necesita una copia para poder verse en un navegador.

    NO la necesita cuando ya es H.264 y no pasa de 4K: el navegador lo reproduce tal cual,
    y hacerla serian dos minutos de CPU y decenas de megas de Storage por nada. Medido en
    un H.265 de 130 s: la copia son 92,7 MB — no es un coste despreciable como para
    pagarlo cuando no aporta—.

    Si NO se puede averiguar el codec, se dice que si hace falta. Equivocarse hacia el lado
    de sobrar deja una copia inutil; equivocarse hacia el otro deja al operador con una
    pantalla en negro y el analisis hecho detras, que es el fallo que esto vino a arreglar.
    """
    import struct

    import cv2

    if ancho and alto and max(ancho, alto) > LADO_MAXIMO_COPIA:
        #  Un 8K no lo reproduce con soltura ni siendo H.264: la copia lo baja a 4K.
        return True
    cap = cv2.VideoCapture(str(ruta))
    try:
        if not cap.isOpened():
            return True
        crudo = int(cap.get(cv2.CAP_PROP_FOURCC)) & 0xFFFFFFFF
    finally:
        cap.release()
    fourcc = struct.pack("<I", crudo).decode("latin-1").strip().lower()
    #  `avc1` y `h264` son H.264; `hvc1`, `hev1` y `hevc` son H.265. Cualquier otra cosa
    #  —AV1, VP9, un contenedor raro— entra por el lado de hacer la copia.
    return fourcc not in ("avc1", "h264")


def _copia_para_ver(
    origen: Path, destino: Path, ancho: int = 0, alto: int = 0
) -> Path | None:
    """Una copia 720p H.264 del video, para poder VERLO en el navegador.

    ── POR QUE HACE FALTA ────────────────────────────────────────────────────────

    Los drones graban en H.265 y Chrome no lo reproduce salvo que el sistema le de
    decodificacion por hardware. Medido: sobre `DJI_20260308105811_0008_D` el navegador
    devuelve `MEDIA_ERR_SRC_NOT_SUPPORTED` mientras aqui se leen sus 634 fotogramas sin
    problema. El analisis estaba bien y no habia forma de mirarlo.

    ── EL ORIGINAL NO SE TOCA ────────────────────────────────────────────────────

    Esto es un archivo APARTE. Recomprimir el original perderia justo los pixeles de los
    que depende leer un codigo, y el material que se conserva tiene que ser el que se
    grabo. La copia es para ver; lo que se analiza es siempre el original.

    ── Y SI NO HAY FFMPEG, NO PASA NADA ──────────────────────────────────────────

    Devuelve `None`. Un worker sin ffmpeg analiza igual: lo unico que se pierde es poder
    reproducir el video en la pantalla, y eso no puede ser motivo de que un analisis de
    ocho minutos no se haga.
    """
    import subprocess

    exe = shutil.which("ffmpeg")
    if exe is None:
        return None

    #  ── `yuv420p` NO ES OPCIONAL ───────────────────────────────────────────
    #
    #  El dron graba en 10 bits —`hevc Main 10`, medido— y libx264 heredaria esa
    #  profundidad produciendo un H.264 `High 10`, que los navegadores NO reproducen. La
    #  copia se veria igual de mal que el original y por un motivo distinto, que es la
    #  clase de fallo que cuesta un dia entender.
    filtros = ["format=yuv420p"]
    #  Y se conserva la resolucion nativa salvo que pase de 4K. `-2` mantiene la
    #  proporcion con un lado par, que H.264 exige.
    if ancho and alto and max(ancho, alto) > LADO_MAXIMO_COPIA:
        filtros.insert(
            0,
            f"scale={LADO_MAXIMO_COPIA}:-2"
            if ancho >= alto
            else f"scale=-2:{LADO_MAXIMO_COPIA}",
        )

    orden = [
        exe, "-y", "-loglevel", "error",
        "-i", str(origen),
        "-vf", ",".join(filtros),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(CRF_COPIA),
        #  Sin audio: no se usa para nada y es peso.
        "-an",
        #  El indice al PRINCIPIO. Sin esto el navegador tiene que descargar el archivo
        #  entero antes de pintar el primer fotograma, que es justo lo que se venia a
        #  evitar.
        "-movflags", "+faststart",
        str(destino),
    ]
    try:
        #  `S603` avisa de ejecutar entrada no confiable, y aqui no la hay: la orden es
        #  una lista fija —nunca una cadena que pase por el shell— y lo unico que viene de
        #  fuera son dos rutas de archivo que genero este mismo proceso en su temporal.
        subprocess.run(orden, check=True, timeout=PLAZO_COPIA_S, capture_output=True)  # noqa: S603
    except Exception as exc:
        print(f"  aviso: no se pudo hacer la copia para ver ({exc})", flush=True)
        return None
    return destino if destino.exists() and destino.stat().st_size > 0 else None


def _rotacion_del_contenedor(ruta: Path) -> int:
    """Los grados (0/90/180/270) que hay que girar el fotograma decodificado
    para que coincida con lo que se VE, no con lo que esta ALMACENADO.

    ── POR QUE HACE FALTA ────────────────────────────────────────────────────

    `cv2.VideoCapture.read()` no aplica la matriz de rotacion del contenedor:
    devuelve el fotograma tal como esta grabado en los pixeles, no como el
    reproductor lo gira al mostrarlo. Un dron que filma en vertical pero
    almacena el video en horizontal con una etiqueta «girar 90°» decodifica
    aqui con ancho y alto INTERCAMBIADOS respecto a lo que cualquier
    reproductor —incluido el navegador que subio el archivo— enseña en
    pantalla.

    Sin esto, el `width`/`height` de respaldo que se manda en `_analizar()`
    —solo se usa cuando el navegador no pudo leerlos, ver esa funcion—
    queda con los ejes cambiados en cualquier video rotado, y ESE es el dato
    del que depende toda la superposicion de cajas en la pantalla: una caja
    calculada sobre un ancho y alto invertidos sale desplazada del objeto
    real, no por precision del modelo sino por un metadato que nunca se leyo.

    ── Y SI NO HAY FFPROBE, O NO HAY ETIQUETA, 0 ─────────────────────────────

    0 es exactamente el comportamiento de siempre: sin rotacion que corregir,
    ancho y alto se quedan como los decodifico OpenCV. Un worker sin ffmpeg
    sigue analizando igual; lo unico que se pierde es la correccion.
    """
    import subprocess

    exe = shutil.which("ffprobe")
    if exe is None:
        return 0

    orden = [
        exe, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream_tags=rotate:stream_side_data_list",
        "-of", "json", str(ruta),
    ]
    try:
        #  Mismo criterio de seguridad que `_copia_para_ver`: la orden es una lista
        #  fija, nunca una cadena de shell, y lo unico externo es la ruta del propio
        #  archivo que este proceso descargo.
        r = subprocess.run(orden, check=True, timeout=15, capture_output=True)  # noqa: S603
        datos = json.loads(r.stdout)
    except Exception as exc:
        print(f"  aviso: no se pudo leer la rotacion del video ({exc})", flush=True)
        return 0

    for flujo in datos.get("streams", []) or []:
        #  Los contenedores recientes —el dron incluido— lo guardan como una
        #  «Display Matrix» en los side data, no como la etiqueta `rotate` vieja.
        for sd in flujo.get("side_data_list", []) or []:
            rotacion = sd.get("rotation")
            if rotacion is not None:
                try:
                    return round(float(rotacion)) % 360
                except (TypeError, ValueError):
                    continue
        etiqueta = (flujo.get("tags") or {}).get("rotate")
        if etiqueta is not None:
            try:
                return int(etiqueta) % 360
            except ValueError:
                continue
    return 0


#: A que escala se mide el flujo optico. A 4K no aporta nada y cuesta cuatro veces mas: lo
#: que se mide es el movimiento de REGIONES grandes, no de pixeles sueltos.
ESCALA_FLUJO = 0.5


def _caja_rejilla(d: dict[str, Any]) -> Any:
    from olo.domain.perception.rejilla import Caja

    return Caja(
        float(d["bbox_x"]),
        float(d["bbox_y"]),
        float(d["bbox_x"]) + float(d["bbox_width"]),
        float(d["bbox_y"]) + float(d["bbox_height"]),
    )


def _huecos_de_fotograma(
    grupo: dict[str, list[dict[str, Any]]],
    a: Any,
    b: Any,
    umbral: float,
    cuenta: dict[str, int] | None = None,
    numero: int | None = None,
) -> list[dict[str, Any]]:
    """Los `hueco_vacio` de UN fotograma: rejilla (largueros x parales) + flujo optico.

    `a` es el fotograma analizado y `b` el SIGUIENTE (BGR). Compartido por el analisis de
    archivo (`_deducir_huecos_vacios`, que hace `seek`) y por el directo, que simplemente
    lee un fotograma mas del stream. Ver `_deducir_huecos_vacios` para el porque.
    """
    import cv2
    import numpy as np

    from olo.domain.perception.rejilla import (
        celdas_de_rejilla,
        clasificar_celda,
        slots_de_celda,
    )

    if len(grupo.get("larguero", [])) < 2 or len(grupo.get("paral", [])) < 2:
        return []
    celdas = celdas_de_rejilla(
        [_caja_rejilla(d) for d in grupo["larguero"]],
        [_caja_rejilla(d) for d in grupo["paral"]],
    )
    if not celdas:
        return []

    ga = cv2.cvtColor(cv2.resize(a, None, fx=ESCALA_FLUJO, fy=ESCALA_FLUJO), cv2.COLOR_BGR2GRAY)
    gb = cv2.cvtColor(cv2.resize(b, None, fx=ESCALA_FLUJO, fy=ESCALA_FLUJO), cv2.COLOR_BGR2GRAY)
    if ga.shape != gb.shape:
        return []
    mag = np.linalg.norm(
        cv2.calcOpticalFlowFarneback(ga, gb, None, 0.5, 3, 25, 3, 5, 1.2, 0), axis=2
    )
    #  El p75 del fotograma es la referencia: el dron no lleva velocidad constante, asi
    #  que un umbral sobre el valor ABSOLUTO mediria la velocidad y no la profundidad.
    referencia = float(np.percentile(mag, 75))
    alto_f, ancho_f = mag.shape
    pallets = [_caja_rejilla(d) for d in grupo.get("pallet", [])]
    modelo_de = grupo["larguero"][0]

    salida: list[dict[str, Any]] = []
    #  Cada celda se parte en sus posiciones (dos tarimas por celda sin poste en medio).
    for celda in [s for c in celdas for s in slots_de_celda(c)]:
        x1 = int(max(0, celda.x1 * ancho_f))
        x2 = int(min(ancho_f, celda.x2 * ancho_f))
        y1 = int(max(0, celda.y1 * alto_f))
        y2 = int(min(alto_f, celda.y2 * alto_f))
        relativo = None
        if x2 > x1 and y2 > y1 and referencia > 0:
            relativo = float(np.median(mag[y1:y2, x1:x2])) / referencia
        v = clasificar_celda(
            celda,
            flujo_relativo=relativo,
            movimiento_del_fotograma=referencia,
            pallets=pallets,
        )
        if cuenta is not None:
            cuenta[v.estado] += 1
        if v.estado != "vacio" or v.confianza < umbral:
            continue
        salida.append(
            {
                #  Mismo instante que una deteccion del MISMO fotograma.
                "observed_at": modelo_de["observed_at"],
                "frame_number": numero if numero is not None else modelo_de["frame_number"],
                "frame_ms": modelo_de["frame_ms"],
                "class_name": "hueco_vacio",
                "crop_path": None,
                "confidence": round(v.confianza, 4),
                "bbox_x": round(celda.x1, 6),
                "bbox_y": round(celda.y1, 6),
                "bbox_width": round(celda.ancho, 6),
                "bbox_height": round(celda.alto, 6),
                "bbox_format": "normalized",
                "text_value": None,
            }
        )
    return salida


def _deducir_huecos_vacios(
    ruta: Path,
    detecciones: list[dict[str, Any]],
    umbral: float,
) -> list[dict[str, Any]]:
    """Los huecos VACIOS que se deducen de la rejilla y del movimiento.

    ── POR QUE ESTO NO ES UNA DETECCION MAS ──────────────────────────────────────

    Porque un hueco vacio no es una cosa que un detector pueda proponer: es una ausencia, y
    su aspecto cambia por completo segun lo que se vea detras. Medido: con 15 anotaciones el
    modelo encontro CERO.

    Lo que si detecta bien son las vigas. Con dos largueros y dos parales sale la celda por
    interseccion, y entonces la pregunta pasa a ser «¿que hay dentro?», que se mide: los
    racks estan pegados de espaldas, asi que por un hueco vacio se ve el rack de detras y lo
    lejano se desplaza MENOS entre dos fotogramas. Ver `olo.domain.perception.rejilla`.

    ── SE HACE EN UNA SEGUNDA PASADA, Y A PROPOSITO ──────────────────────────────

    El flujo necesita el fotograma SIGUIENTE, y el analisis solo tiene en memoria los
    muestreados —separados por el paso, no consecutivos—. Guardar los pares durante el
    analisis serian gigabytes para un video 4K.

    Asi que se vuelve a abrir el video y se hace `seek` a los fotogramas que tienen rejilla,
    que son muchos menos que el total. Medido: 25 fotogramas en pocos segundos.

    ── LO QUE DEVUELVE PASA EL UMBRAL DEL TRABAJO ────────────────────────────────

    Se filtra aqui porque el backend rechaza el LOTE ENTERO si alguna deteccion baja del
    umbral que el propio trabajo declaro. Una celda al borde tumbaria el volcado completo.
    """
    import cv2

    #  ── Lo que hay en cada fotograma ────────────────────────────────────────
    por_fotograma: dict[int, dict[str, list[dict[str, Any]]]] = {}
    for d in detecciones:
        clase = d.get("class_name")
        if clase not in ("larguero", "paral", "pallet"):
            continue
        por_fotograma.setdefault(int(d["frame_number"]), {}).setdefault(clase, []).append(d)

    con_rejilla = {
        f: g
        for f, g in por_fotograma.items()
        if len(g.get("larguero", [])) >= 2 and len(g.get("paral", [])) >= 2
    }
    if not con_rejilla:
        print("  huecos    : ningun fotograma con dos largueros y dos parales")
        return []

    cap = cv2.VideoCapture(str(ruta))
    if not cap.isOpened():
        print("  aviso: no se pudo reabrir el video para deducir huecos", flush=True)
        return []

    salida: list[dict[str, Any]] = []
    cuenta = {"vacio": 0, "lleno": 0, "sin_decidir": 0}
    try:
        for numero in sorted(con_rejilla):
            grupo = con_rejilla[numero]
            cap.set(cv2.CAP_PROP_POS_FRAMES, numero)
            ok1, a = cap.read()
            ok2, b = cap.read()
            if not (ok1 and ok2):
                continue
            salida.extend(_huecos_de_fotograma(grupo, a, b, umbral, cuenta, numero))
    finally:
        cap.release()

    print(
        f"  huecos    : {len(salida)} vacio(s) sobre el umbral, de {sum(cuenta.values())} "
        f"posicion(es) en {len(con_rejilla)} fotograma(s) con rejilla "
        f"(vacias {cuenta['vacio']}, llenas {cuenta['lleno']}, sin decidir "
        f"{cuenta['sin_decidir']})"
    )
    return salida


def _lado_de_trozo(valor: str) -> int | None:
    """Lo que escribio el operador en `--trozos`, en lo que entiende `_analizar`.

    `auto` es `None` —decide la sonda—, `no` y `0` son cero —no se trocea, y eso es una
    ORDEN, no una ausencia de opinion— y cualquier otra cosa tiene que ser un numero.

    Se valida aqui y no se deja caer al `int()` de argparse porque el mensaje importa: un
    analisis de dos horas que muere con `invalid int value` obliga a repetirlo entero.
    """
    texto = str(valor).strip().lower()
    if texto == "auto":
        return None
    if texto in ("no", "0", ""):
        return 0
    try:
        lado = int(texto)
    except ValueError:
        msg = f"--trozos admite `auto`, `no` o un numero de pixeles; llego `{valor}`"
        raise SystemExit(msg) from None
    if lado < 0:
        msg = f"--trozos no puede ser negativo; llego `{valor}`"
        raise SystemExit(msg)
    return lado


def _sondar(
    fotogramas: list[tuple[int, int, Any]],
    modelo: Any,
    umbral: float,
    clases: dict[int, str],
    cuantos: int = 6,
) -> float | None:
    """El ancho MEDIANO de las etiquetas de codigo, en pixeles del fotograma.

    ── PARA QUE SE MIRA ANTES DE EMPEZAR ─────────────────────────────────────────

    Para decidir si hace falta trocear, que es una decision que multiplica el tiempo del
    analisis por 28 y que hasta ahora habia que tomar a mano con `--trozos`. La regla
    ingenua seria mirar la resolucion del video, y esta MEDIDO que no funciona: el 8K
    vertical se reduce el doble que el 4K y aun asi lee mejor, porque lo que decide es el
    tamaño de la etiqueta y eso lo manda la distancia de la camara.

    Asi que no se adivina: se miran unos fotogramas y se mide lo que hay.

    ── LA MEDIANA, Y NO LA MEDIA ─────────────────────────────────────────────────

    Un pallet en primer plano deja una etiqueta enorme que arrastra la media y haria creer
    que el material es mejor de lo que es. La mediana describe el material tipico, que es
    sobre lo que hay que decidir.

    ── CUESTA SEIS PASADAS ───────────────────────────────────────────────────────

    Repartidas por todo el video, no las seis primeras: los primeros fotogramas de un vuelo
    suelen ser el despegue, y medir ahi describiria un material que no es el que se va a
    analizar. Seis pasadas sobre un analisis de cientos es ruido.

    Devuelve `None` si no encontro ninguna etiqueta, que NO es lo mismo que encontrarlas
    pequeñas: quien decide trata los dos casos distinto.
    """
    import cv2

    if not fotogramas:
        return None

    paso = max(1, len(fotogramas) // cuantos)
    anchos: list[float] = []
    for _, _, marco in fotogramas[::paso][:cuantos]:
        rgb = cv2.cvtColor(marco, cv2.COLOR_BGR2RGB)
        resultado = modelo.predict(rgb, threshold=umbral)
        for i in range(len(resultado.xyxy)):
            idx = int(resultado.class_id[i]) if resultado.class_id is not None else 0
            if clases.get(idx, "") not in CLASES_DE_CODIGO:
                continue
            x1, _, x2, _ = (float(v) for v in resultado.xyxy[i])
            anchos.append(abs(x2 - x1))

    if not anchos:
        return None
    anchos.sort()
    mitad = len(anchos) // 2
    if len(anchos) % 2:
        return anchos[mitad]
    return (anchos[mitad - 1] + anchos[mitad]) / 2


def _predecir_por_lotes(
    modelo: Any, regiones: list[tuple[int, int, Any]], umbral: float
) -> list[Any]:
    """Corre el modelo sobre TODAS las regiones de un fotograma, en lotes de
    `LOTE_REGIONES`, y devuelve un resultado por region en el MISMO orden.

    ── POR QUE UN LOTE Y NO UNA LLAMADA POR REGION ─────────────────────────────────

    `RFDETR.predict` acepta una LISTA de imagenes y las apila en un solo tensor: una
    pasada de 8 no cuesta 8 veces lo que una de 1, porque el coste fijo —lanzar el
    kernel, mover datos a la tarjeta— se paga una vez para el lote entero, no una vez
    por region. Con troceado activo son hasta 31 regiones por fotograma, asi que
    llamarlas una por una son 31 viajes de ida y vuelta a la GPU donde podrian caber 4.

    ── Y POR QUE NO TODAS DE GOLPE ──────────────────────────────────────────────────

    Un lote de 31 multiplica la memoria PICO por 31 en vez de por 1. `LOTE_REGIONES`
    limita eso a un numero conservador para no reventar una tarjeta que hoy si soporta
    el analisis secuencial.

    ── SI AUN ASI NO CABE ───────────────────────────────────────────────────────────

    Un lote que no cabe en memoria no debe tumbar el trabajo: se reintenta ESE lote
    region por region, que es exactamente el comportamiento de antes de este cambio.
    Peor caso, ese fotograma va tan lento como siempre — nunca el trabajo entero falla
    por esto.
    """
    resultados: list[Any] = []
    for inicio in range(0, len(regiones), LOTE_REGIONES):
        lote = regiones[inicio : inicio + LOTE_REGIONES]
        try:
            resultados.extend(modelo.predict([r for _, _, r in lote], threshold=umbral))
        except RuntimeError as exc:
            if "out of memory" not in str(exc).lower():
                raise
            print(
                f"  aviso: sin memoria para un lote de {len(lote)} regiones, "
                "se reintenta una por una",
                flush=True,
            )
            try:
                import torch

                torch.cuda.empty_cache()
            except Exception as exc_cache:
                # Vaciar la cache es una ayuda, no un requisito: si falla, se sigue
                # igual al reintento por region, que es el respaldo que de verdad importa.
                print(f"  aviso: no se pudo vaciar la cache de CUDA ({exc_cache})", flush=True)
            for _, _, region in lote:
                resultados.append(modelo.predict(region, threshold=umbral))
    return resultados


def _analizar(
    fotogramas: list[tuple[int, int, Any]],
    pesos: Path | str,
    umbral: float,
    con_ocr: bool,
    observado_base: datetime,
    clases: dict[int, str],
    #  Solo para el pipeline `ubicaciones`: lee unicamente `qr_ubicacion` y se salta el
    #  OCR del resto (qr_pallet y las clases de contexto). Mas rapido y sin ruido de
    #  pallets. Por defecto False -> comportamiento identico a antes.
    solo_ubicaciones: bool = False,
    al_avanzar: Callable[[int, list[dict[str, Any]]], None] | None = None,
    #  `None` es AUTOMATICO: se sonda el material y se decide. Un entero es la orden de
    #  quien lanzo el analisis, y manda — incluido el 0, que significa «no trocees».
    trozos: int | None = 0,
    #  Sube un recorte y devuelve su ruta. `None` desactiva la prueba visual, que es lo
    #  que pasa cuando el trabajo tiene la casilla de guardar fotogramas apagada.
    subir_prueba: Callable[[str, bytes], str | None] | None = None,
    #  `None` desactiva el respaldo de vision (el caso normal: es opcional y de pago).
    vision: ConfigVision | None = None,
) -> list[dict[str, Any]]:
    """Corre el modelo y devuelve las detecciones en el contrato de la API.

    `bbox_format: normalized` porque las coordenadas se guardan relativas al tamaño del
    fotograma: en píxeles, un vídeo reescalado dejaría las cajas de los análisis
    anteriores apuntando a otro sitio.

    Se filtran las que no llegan al umbral ANTES de mandarlas. El backend rechaza el
    lote entero si alguna baja del umbral que el propio trabajo declaró —y hace bien:
    filtrarlas en silencio dejaría al operador con un recuento que no cuadra—.

    ── `al_avanzar` ES LO QUE HACE QUE SE VEA ALGO MIENTRAS TANTO ────────────────

    Se llama tras CADA fotograma con lo que ese fotograma dio. Antes esta función
    devolvía todo junto al terminar, así que la pantalla enseñaba «0 de 58 fotogramas ·
    0 detecciones» durante todo el análisis y luego saltaba al resultado completo. Quien
    miraba no podía distinguir «está trabajando» de «se colgó», que es exactamente la
    duda que había que quitar.

    Quien recibe el aviso decide cada cuánto lo manda: avisar por fotograma es barato,
    mandarlo a la API por fotograma no.
    """
    modelo = _cargar_modelo(pesos, clases)

    #  ── Trocear o no, visto lo que hay delante ─────────────────────────────
    #
    #  Solo si nadie lo decidio a mano. La sonda cuesta seis pasadas y evita las dos
    #  equivocaciones caras: trocear un 8K que ya funciona —91 pasadas por fotograma para
    #  el mismo resultado— y no trocear un 4K a distancia, que es lo que venia pasando.
    if trozos is None:
        alto_s, ancho_s = (fotogramas[0][2].shape[:2] if fotogramas else (0, 0))
        mediana = _sondar(fotogramas, modelo, umbral, clases)
        decision = decidir_trozos(
            ancho=int(ancho_s), alto=int(alto_s), ancho_mediano_etiqueta=mediana
        )
        trozos = decision.lado
        print(f"  sonda     : {decision.motivo}", flush=True)

    lector = None
    if con_ocr:
        import easyocr

        #  Antes `gpu=False` a secas. Ahora se MIDE cuanta VRAM queda libre tras cargar
        #  el detector, y solo se enciende con margen de sobra — ver `_ocr_en_gpu`. Sin
        #  ese margen, cae al CPU de siempre.
        device = _dispositivo()
        en_gpu = _ocr_en_gpu(device)
        print(f"  OCR       : {'GPU' if en_gpu else 'CPU'} ({device})", flush=True)
        lector = easyocr.Reader(["es", "en"], gpu=en_gpu, verbose=False)

    if vision is not None:
        print(
            f"  vision    : respaldo activo ({vision.modelo}), solo tras QR+OCR fallidos",
            flush=True,
        )
    #: Cuantas veces se llamo al respaldo de vision y cuantas SI devolvio texto. Es
    #: dinero real por llamada — ver el resumen al final — asi que se cuenta, no se
    #: adivina.
    llamadas_vision = 0
    aciertos_vision = 0

    detecciones: list[dict[str, Any]] = []
    for numero, ms, marco in fotogramas:
        del_fotograma: list[dict[str, Any]] = []
        alto, ancho = marco.shape[:2]

        # RF-DETR quiere RGB; cv2 entrega BGR. Sin la conversión el modelo analiza una
        # imagen con los canales cruzados: no falla, detecta PEOR, y la causa no se ve
        # en ningún sitio.
        import cv2

        rgb = cv2.cvtColor(marco, cv2.COLOR_BGR2RGB)

        # ── Las regiones a analizar ─────────────────────────────────────────
        #
        # Siempre el fotograma COMPLETO, y además los trozos si se pidieron.
        #
        # El completo no se puede quitar: un pallet que ocupa media imagen no cabe entero
        # en ningún trozo, y analizar solo por trozos cambiaría un problema —los objetos
        # pequeños— por el simétrico. Cada región lleva su origen para devolver las cajas
        # a coordenadas del fotograma.
        regiones: list[tuple[int, int, Any]] = [(0, 0, rgb)]
        if trozos and trozos > 0:
            for x0, y0, x1r, y1r in _rejilla(ancho, alto, trozos, SOLAPE_TROZOS):
                regiones.append((x0, y0, rgb[y0:y1r, x0:x1r]))

        resultados = _predecir_por_lotes(modelo, regiones, umbral)
        for (ox, oy, _region), resultado in zip(regiones, resultados, strict=True):
            # `Detections` de supervision: arrays paralelos, no una lista de objetos.
            for i in range(len(resultado.xyxy)):
                conf = (
                    float(resultado.confidence[i]) if resultado.confidence is not None else 1.0
                )
                if conf < umbral:
                    continue
                #  Las coordenadas vienen en píxeles DE LA REGIÓN. Se les suma el origen
                #  del trozo y se dividen por el tamaño del FOTOGRAMA, no de la región:
                #  dividir por la región dejaría cada caja normalizada contra un lienzo
                #  distinto, y todas caerían en el sitio equivocado menos las del completo.
                rx1, ry1, rx2, ry2 = (float(v) for v in resultado.xyxy[i])
                x1, y1, x2, y2 = rx1 + ox, ry1 + oy, rx2 + ox, ry2 + oy
                idx = int(resultado.class_id[i]) if resultado.class_id is not None else 0
                # El nombre sale del `class_map` del propio trabajo. Sin él, un índice
                # crudo —«3»— no le dice nada a nadie en la pantalla de revisión.
                clase = clases.get(idx, f"clase_{idx}")

                texto = None
                if con_ocr and (not solo_ubicaciones or clase in CLASES_DE_UBICACION):
                    # El recorte se acota al marco: una caja que sobresale un píxel daría
                    # un recorte vacío y el OCR devolvería nada sin decir por qué.
                    #
                    # Y se ENSANCHA un poco: el modelo aprende a ajustar la caja al código,
                    # y un QR pegado al borde del recorte pierde el margen blanco que el
                    # decodificador necesita para encontrar sus esquinas. Un 12 % basta.
                    margen = int(0.12 * max(x2 - x1, y2 - y1))
                    cx1, cy1 = max(0, int(x1) - margen), max(0, int(y1) - margen)
                    cx2, cy2 = min(ancho, int(x2) + margen), min(alto, int(y2) + margen)
                    if cx2 > cx1 and cy2 > cy1:
                        recorte = marco[cy1:cy2, cx1:cx2]
                        #  Primero DECODIFICAR y solo si no hay código, leer con OCR. Un
                        #  código decodificado es exacto; un texto de OCR hay que
                        #  adivinarlo. Anteponer el OCR habría dejado `RCL51 C020 NO1`
                        #  —con una O por un cero— donde el QR dice `RCL51-C020-N01-2`.
                        codigo = _leer_codigo(recorte)
                        texto = codigo or _leer_texto(recorte, lector)

                        #  El respaldo de vision, SOLO si QR y OCR fallaron los dos —o si
                        #  el QR dio un código de ubicación incompleto, que es la misma
                        #  situación con otro nombre—. Nunca sustituye una lectura que ya
                        #  sirve.
                        necesita_vision = not texto or (
                            clase in CLASES_DE_UBICACION and not es_ubicacion_completa(texto)
                        )
                        if vision is not None and necesita_vision:
                            llamadas_vision += 1
                            de_vision = _leer_con_vision(recorte, vision)
                            if de_vision:
                                aciertos_vision += 1
                                texto = de_vision
                                codigo = None  # el texto ya no viene del QR

                        #  Un código de ubicación INCOMPLETO no es una ubicación. Se guarda
                        #  el texto —quien revise tiene derecho a ver qué se leyó— pero la
                        #  clase pasa a `etiqueta_ilegible`, que es exactamente lo que es:
                        #  una etiqueta que se ve y no sirve para ubicar. Sin esto, un
                        #  `RCL51-C020` viajaría como ubicación y el puente al WMS
                        #  promovería una precisión que la etiqueta no tiene.
                        if (
                            clase in CLASES_DE_UBICACION
                            and codigo
                            and not es_ubicacion_completa(codigo)
                        ):
                            clase = CLASE_ILEGIBLE

                #  ── LA PRUEBA VISUAL (0091) ──────────────────────────────────
                #
                #  El recorte se hace AQUI y no en la rama de los codigos: aquella solo
                #  corre con OCR activado y solo para las clases de etiqueta, y la prueba
                #  hace falta tambien para el `pallet` y el `hueco_vacio` — que son los que
                #  contestan «que hay dentro»—.
                #
                #  Mismo margen del 12 % que usa el decodificador: una etiqueta pegada al
                #  borde del recorte se lee mal y se MIRA mal.
                ruta_prueba = None
                if subir_prueba is not None and clase in CLASES_CON_PRUEBA:
                    m = int(0.12 * max(x2 - x1, y2 - y1))
                    px1, py1 = max(0, int(x1) - m), max(0, int(y1) - m)
                    px2, py2 = min(ancho, int(x2) + m), min(alto, int(y2) + m)
                    if px2 > px1 and py2 > py1:
                        ruta_prueba = _guardar_prueba(
                            subir_prueba,
                            marco[py1:py2, px1:px2],
                            #  `recorte_` delante porque ahora comparten carpeta con lo
                            #  demas del trabajo: el bucket exige cuatro segmentos y no
                            #  admite una subcarpeta, asi que la separacion va en el
                            #  nombre. El resto —instante, indice y clase— lo hace unico y
                            #  determinista: reanalizar sobrescribe en vez de duplicar.
                            f"recorte_{ms}_{len(del_fotograma)}_{clase}.jpg",
                            clase,
                        )

                del_fotograma.append(
                    {
                        # La hora de CAPTURA, no la de llegada: es la clave de partición
                        # de 0069, y con la hora de llegada las 8.000 detecciones de un
                        # vuelo caerían en la misma partición.
                        "observed_at": observado_base.timestamp() + ms / 1000,
                        "frame_number": numero,
                        "frame_ms": ms,
                        "class_name": clase,
                        "crop_path": ruta_prueba,
                        "confidence": round(conf, 4),
                        "bbox_x": round(x1 / ancho, 6),
                        "bbox_y": round(y1 / alto, 6),
                        "bbox_width": round((x2 - x1) / ancho, 6),
                        "bbox_height": round((y2 - y1) / alto, 6),
                        "bbox_format": "normalized",
                        "text_value": texto,
                        "is_manual": False,
                    }
                )

        #  Con trozos solapados, un objeto en la junta lo ven dos regiones. Sin fusionar,
        #  el recuento diría el doble y la pantalla dibujaría dos cajas sobre la misma cosa.
        if len(regiones) > 1:
            del_fotograma = _fusionar(del_fotograma)

        detecciones.extend(del_fotograma)
        if al_avanzar is not None:
            #  Un fotograma analizado es un fotograma del que ya se puede informar. Si
            #  avisar falla, el análisis NO se para: contar el progreso es para que se vea
            #  algo, y perder el resultado entero por no poder contarlo sería absurdo.
            #
            #  MENOS por una cosa. Si el trabajo ya no existe no hay donde escribir nada, y
            #  seguir es tiempo tirado: medido, un trabajo se borro desde la pantalla a
            #  mitad de analisis y el worker siguio UNA HORA fallando en cada volcado con un
            #  404 y guardando cero. Eso se corta en el primero.
            try:
                al_avanzar(1, del_fotograma)
            except TrabajoBorradoError:
                raise
            except Exception as exc:
                print(f"  aviso: no se pudo informar del progreso ({exc})", flush=True)
    if llamadas_vision:
        print(
            f"  vision    : {llamadas_vision} llamadas · {aciertos_vision} con texto "
            f"({aciertos_vision / llamadas_vision:.0%})",
            flush=True,
        )
    return detecciones


def _cargar_modelo(pesos: Path | str, clases: dict[int, str]) -> Any:
    """El modelo RF-DETR, desde un punto de control entrenado o preentrenado.

    ── POR QUÉ RF-DETR Y NO YOLO ───────────────────────────────────────────

    Decisión del proyecto, no preferencia técnica: la migración 0061 desactivó las 11
    arquitecturas de Ultralytics porque YOLO11 y YOLOv8 son **AGPL-3.0**, y su §13
    obliga a entregar el código fuente completo a cualquier usuario que interactúe con
    el software por red. OLO_IA es SaaS multi-tenant: cada tenant es un usuario remoto,
    así que la obligación alcanzaría al producto entero. Ultralytics sostiene además
    que la licencia alcanza a los PESOS entrenados con su código.

    RF-DETR es Apache 2.0 y acepta `bbox` —que es lo que hay anotado— y vídeo.

    Si el punto de control no existe, se cae al preentrenado del tamaño nano. Se AVISA:
    lo que salga no es del modelo entrenado y las detecciones se guardan con el
    `model_label` del trabajo.
    """
    from rfdetr import RFDETRNano, from_checkpoint

    ruta = Path(pesos) if not isinstance(pesos, str) or pesos != "__preentrenado__" else None
    if ruta is not None and ruta.exists():
        # `trust_checkpoint` no se pasa: el punto de control viene del propio Storage
        # del proyecto, pero cargarlo es un `torch.load` y confiar por omisión en un
        # fichero descargado es exactamente lo que la bandera existe para evitar.
        return from_checkpoint(str(ruta))

    print(
        "  AVISO: sin punto de control entrenado. Se usa RF-DETR Nano preentrenado\n"
        "         (COCO), y lo que salga NO es del modelo del proyecto."
    )
    # `num_classes` NO se fuerza al vocabulario del proyecto: el preentrenado trae las
    # 80 de COCO y cambiar el número reinicializaría la cabeza, dejando un modelo que
    # no detecta nada. Los nombres se traducen después con `clases`, y los índices que
    # no estén en el mapa salen como `clase_N`, que es visiblemente raro y por tanto
    # revisable.
    return RFDETRNano()


# ═══════════════════════════════════════════════════════════════════════════
# DIRECTOS
#
# La diferencia con un archivo no es de dónde se leen los fotogramas: es que NO SE
# ACABAN. Eso cambia tres cosas, y las tres importan.
#
#   1. No se puede decodificar todo y analizar después. Un vuelo de media hora en
#      memoria son gigabytes, y el resultado llegaría media hora tarde. Se analiza
#      fotograma a fotograma y se manda en lotes.
#
#   2. Hay que TIRAR fotogramas. Si el modelo tarda 300 ms y la cámara entrega 25 fps,
#      encolarlos todos hace que la latencia crezca sin techo: al minuto se estarían
#      analizando imágenes de hace un minuto. Se lee el más reciente y se descarta el
#      resto — es lo contrario de lo que se hace con un archivo, donde no se pierde uno.
#
#   3. El corte lo decide una persona, no el final del archivo. El bucle para con
#      Ctrl-C o cuando el trabajo deja de estar `running`, y en los dos casos cierra el
#      trabajo diciendo cuántos fotogramas vio.
# ═══════════════════════════════════════════════════════════════════════════
def _abrir_stream(url: str) -> Any:
    """Abre la URL con cv2 y comprueba que de verdad entrega fotogramas.

    `isOpened()` no basta: con RTMP devuelve `True` en cuanto la conexión se establece,
    antes de recibir el primer fotograma, así que un stream que conecta y no emite pasaría
    por bueno. Se lee uno de prueba.
    """
    import os

    import cv2

    #  RTSP por TCP: el servidor de video esta en la nube y por UDP los paquetes se
    #  pierden (o el firewall los corta). Respeta lo que ya venga configurado.
    os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")
    cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
    if not cap.isOpened():
        cap.release()
        msg = (
            f"no se pudo abrir el directo {url}. Comprueba que el servidor de medios "
            "este emitiendo: OLO_IA no acepta la emision, la LEE de donde la sirvan."
        )
        raise RuntimeError(msg)

    # Un buffer pequeño para que `read()` devuelva lo ÚLTIMO y no lo más antiguo. No
    # todos los backends lo respetan —de ahí el descarte explícito del bucle— pero
    # cuando lo hace ahorra el trabajo.
    #
    # `suppress` y no un `except: pass`: es una optimización, así que si el backend no
    # admite la propiedad da igual. Lo que NO puede es tirar el directo por eso.
    with contextlib.suppress(Exception):
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

    ok, primero = cap.read()
    if not ok or primero is None:
        cap.release()
        msg = f"el directo {url} conecta pero no entrega fotogramas"
        raise RuntimeError(msg)
    return cap


def _reconectar(cap: Any, url: str) -> Any:
    """Reabre el directo durante `RECONEXION_S`. Devuelve la captura nueva o None."""
    with contextlib.suppress(Exception):
        cap.release()
    limite = time.monotonic() + RECONEXION_S
    print(f"  sin fotogramas: reintentando {RECONEXION_S:.0f} s...", flush=True)
    while time.monotonic() < limite:
        try:
            nueva = _abrir_stream(url)
            print("  reconectado", flush=True)
            return nueva
        except Exception:
            time.sleep(2)
    return None


#: El sincronizador del WMS de este worker, si lo hay. Global porque lo usan el bucle
#: principal (lo arranca) y `_procesar_directo` (pide una foto al abrir un directo).
_WMS: Any = None


def _arrancar_wms(api: Api) -> Any:
    """Arranca la sincronizacion del WMS, o None si esta PC no puede leerlo."""
    import wms_eflow

    if not wms_eflow.disponible():
        print("WMS: sin credenciales o sin pyodbc en esta PC; no se sincroniza", flush=True)
        return None
    almacen = os.environ.get("OLO_WMS_WAREHOUSE_ID") or wms_eflow._credenciales_extra(
        "DIRECTO_WAREHOUSE_ID"
    )
    if not almacen:
        print("WMS: falta DIRECTO_WAREHOUSE_ID; no se sincroniza", flush=True)
        return None

    def enviar(lineas: list[dict[str, Any]]) -> dict[str, Any]:
        r = api.post(
            f"/v1/inventory/warehouses/{almacen}/wms-sync",
            {"origen": platform.node(), "lineas": lineas},
        )
        return r.get("data", r) if isinstance(r, dict) else {}

    print(f"WMS: sincronizando cada {wms_eflow.CADA_S:.0f} s", flush=True)
    return wms_eflow.SincronizadorWms(enviar)


#: Forma de un codigo de pallet del WMS: `22` y luego letras o digitos (`22O0000186515`,
#: `2200017109374`). La misma regla que `patron_codigo_pallet` del backend.
PATRON_PALLET_QR = re.compile(r"^22[0-9A-Z]{9,}$")


def _qr_del_fotograma(marco: Any) -> list[tuple[str, tuple[float, float, float, float]]]:
    """Todos los QR legibles del fotograma con su caja en pixeles. Sin zxing, ninguno.

    A tamaño real y ampliado x1,5, SIEMPRE las dos: la etiqueta grande de un pallet sale
    en la primera y las de ubicacion de al lado, mas pequeñas, solo en la segunda (se vio
    en el vuelo del 27/11). Un fallo aqui no tumba el directo: devuelve lo que haya.
    """
    try:
        import cv2
        import zxingcpp
    except ImportError:
        return []
    gris = cv2.cvtColor(marco, cv2.COLOR_BGR2GRAY)
    encontrados: dict[str, tuple[float, float, float, float]] = {}
    for factor in (1.0, 1.5):
        g = gris if factor == 1.0 else cv2.resize(
            gris, None, fx=factor, fy=factor, interpolation=cv2.INTER_CUBIC
        )
        try:
            codigos = zxingcpp.read_barcodes(
                g, formats=zxingcpp.BarcodeFormat.QRCode, try_rotate=True, try_downscale=True
            )
        except Exception:  # accesorio: el directo sigue sin estos QR
            return list(encontrados.items())
        for b in codigos:
            texto = (b.text or "").strip().upper()
            if not texto or texto in encontrados:
                continue
            pos = b.position
            xs = [pos.top_left.x, pos.top_right.x, pos.bottom_left.x, pos.bottom_right.x]
            ys = [pos.top_left.y, pos.top_right.y, pos.bottom_left.y, pos.bottom_right.y]
            encontrados[texto] = (
                min(xs) / factor, min(ys) / factor, max(xs) / factor, max(ys) / factor
            )
    return list(encontrados.items())


class BuscadorQR:
    """Lee QR en SU hilo, de todos los fotogramas que pueda, no solo de los que analiza el
    modelo.

    El modelo analiza ~5 fotogramas por segundo y llegan 30. Con el dron en movimiento
    muchos salen movidos, y una etiqueta se ve nitida en uno o dos: mirar 1 de cada 6 la
    dejaba pasar (vuelo 27/11 13:49: 6 pallets leidos de ~18). zxing tarda ~9 ms y suelta
    el GIL, asi que este hilo revisa casi cada fotograma sin frenar al modelo.

    Guarda cada codigo nuevo con su caja y el RECORTE de su propio fotograma (la foto de
    la prueba tiene que ser de donde se leyo). El mismo codigo no se repite en 1,5 s.
    """

    def __init__(self, lector: LectorEnVivo) -> None:
        import threading

        self._lector = lector
        self._lock = threading.Lock()
        self._hallados: list[dict[str, Any]] = []
        self._ultimo_visto: dict[str, float] = {}
        self.revisados = 0
        self._parar = False
        self._hilo = threading.Thread(target=self._bucle, name="buscador-qr", daemon=True)
        self._hilo.start()

    def _bucle(self) -> None:
        seq = 0
        while not self._parar and not self._lector.terminado:
            nuevo, marco = self._lector.ultimo(seq, espera=1.0)
            if nuevo == seq or marco is None:
                continue
            seq = nuevo
            self.revisados += 1
            alto, ancho = marco.shape[:2]
            ahora = time.monotonic()
            for texto, (x1, y1, x2, y2) in _qr_del_fotograma(marco):
                if ahora - self._ultimo_visto.get(texto, -1e9) < 1.5:
                    continue
                self._ultimo_visto[texto] = ahora
                m = int(0.15 * max(x2 - x1, y2 - y1))
                px1, py1 = max(0, int(x1) - m), max(0, int(y1) - m)
                px2, py2 = min(ancho, int(x2) + m), min(alto, int(y2) + m)
                with self._lock:
                    self._hallados.append({
                        "texto": texto,
                        "caja": (x1 / ancho, y1 / alto, (x2 - x1) / ancho, (y2 - y1) / alto),
                        "recorte": marco[py1:py2, px1:px2].copy(),
                        "seq": seq,
                    })

    def sacar(self) -> list[dict[str, Any]]:
        """Lo hallado desde la ultima vez (y lo olvida)."""
        with self._lock:
            hallados, self._hallados = self._hallados, []
        return hallados

    def cerrar(self) -> None:
        self._parar = True
        self._hilo.join(timeout=3)


class LectorEnVivo:
    """Lee el directo SIN PARAR en su propio hilo y guarda solo el ULTIMO fotograma.

    ── POR QUE (directo del 25/11 15:48-16:06) ─────────────────────────────────────

    El bucle hacia todo en serie: leer, inferir, QR/OCR, subir la foto, mandar el lote
    a Render. Mientras subia o esperaba al servidor (1-5 s) nadie leia el stream y el
    video se apilaba: el log muestra lotes de 300 fotogramas leidos de golpe y otros de
    3, el analisis iba por fotogramas de segundos atras —el dron quieto frente a un QR
    y la lectura llegaba tarde o de otro sitio— y MediaMTX cortaba la sesion por
    inactividad (`reintentando 20 s`), perdiendo veinte segundos de vuelo cada vez.

    Con el hilo, el stream se vacia a su ritmo, el analisis toma SIEMPRE lo ultimo que
    vio la camara y la sesion nunca queda sin leer. Reconecta solo.
    """

    def __init__(self, cap: Any, url: str) -> None:
        import threading

        self._cap = cap
        self._url = url
        self._cond = threading.Condition()
        self._marco: Any = None
        self._seq = 0
        self.leidos = 0
        self.terminado = False
        self._parar = False
        self._hilo = threading.Thread(target=self._bucle, name="lector-directo", daemon=True)
        self._hilo.start()

    def _bucle(self) -> None:
        while not self._parar:
            ok, marco = self._cap.read()
            if not ok or marco is None:
                nueva = _reconectar(self._cap, self._url)
                if nueva is None:
                    break
                self._cap = nueva
                continue
            with self._cond:
                self._marco = marco
                self._seq += 1
                self.leidos += 1
                self._cond.notify_all()
        with self._cond:
            self.terminado = True
            self._cond.notify_all()

    def ultimo(self, despues_de: int, espera: float = 5.0) -> tuple[int, Any]:
        """El fotograma mas reciente con numero > `despues_de` (espera a que llegue)."""
        with self._cond:
            self._cond.wait_for(lambda: self._seq > despues_de or self.terminado, espera)
            return self._seq, self._marco

    def cerrar(self) -> None:
        self._parar = True
        self._hilo.join(timeout=3)
        with contextlib.suppress(Exception):
            self._cap.release()


#: Hilos que suben FOTOS en paralelo. Las subidas de recortes son independientes entre si
#: —cada una es un PUT a Storage— y el orden no importa: la pantalla reintenta la imagen
#: hasta 4 veces si aun no esta (ver `useCropUrl`). Con un solo hilo, un directo rapido
#: encola fotos mas rapido de lo que suben y la cola crece sin parar: el 3/12 llego a 92 y,
#: al cerrar, lo que no cupo en el tope de `vaciar()` se perdia —fotos de pallet que faltaban—.
HILOS_FOTO = 5


class EnviadorEnVivo:
    """Manda al backend en OTRO(S) hilo(s) para que la red no frene el analisis. Dos carriles:

    · CRITICO (un hilo, en orden): los lotes de detecciones y el cierre. El orden importa
      —cada lote AÑADE— y un fallo se guarda en `error` para que el bucle lo vea (un HTTP
      409 es «Terminar directo» pulsado en la app).
    · FOTOS (`HILOS_FOTO` hilos, en paralelo): los recortes. Son accesorios, independientes
      y sin orden, asi que no deben ir detras de los lotes ni frenarlos. Un fallo se ignora.

    Antes era un solo carril FIFO y las fotos —muchas y pesadas— atascaban los lotes y, al
    cerrar, no daba tiempo a vaciarlas. Separarlas arregla las dos cosas.
    """

    def __init__(self, hilos_foto: int = HILOS_FOTO) -> None:
        import queue
        import threading

        self._cola: queue.Queue[tuple[Callable[[], Any], bool] | None] = queue.Queue()
        self._cola_foto: queue.Queue[Callable[[], Any] | None] = queue.Queue()
        self.error: Exception | None = None
        self._hilo = threading.Thread(target=self._bucle, name="enviador-directo", daemon=True)
        self._hilo.start()
        self._hilos_foto = [
            threading.Thread(target=self._bucle_foto, name=f"foto-directo-{i}", daemon=True)
            for i in range(max(1, hilos_foto))
        ]
        for h in self._hilos_foto:
            h.start()

    def _bucle(self) -> None:
        while True:
            tarea = self._cola.get()
            if tarea is None:
                return
            fn, _ = tarea
            try:
                fn()
            except Exception as exc:  # el fallo de un lote se reporta por `error`
                self.error = exc

    def _bucle_foto(self) -> None:
        while True:
            fn = self._cola_foto.get()
            if fn is None:
                return
            try:
                fn()
            except Exception as exc:  # la foto es accesoria: se ignora
                print(f"  aviso: foto sin subir ({type(exc).__name__}: {exc})", flush=True)

    def encolar(self, fn: Callable[[], Any], *, critica: bool = True) -> None:
        if critica:
            self._cola.put((fn, True))
        else:
            self._cola_foto.put(fn)

    def pendientes(self) -> int:
        return self._cola.qsize() + self._cola_foto.qsize()

    def vaciar(self, espera: float = 60.0) -> None:
        """Termina lo encolado (al cerrar el directo). Primero las fotos (en paralelo, con
        tope), luego el carril critico en orden."""
        fin = time.monotonic() + espera
        for _ in self._hilos_foto:
            self._cola_foto.put(None)
        for h in self._hilos_foto:
            h.join(timeout=max(0.0, fin - time.monotonic()))
        self._cola.put(None)
        self._hilo.join(timeout=max(5.0, fin - time.monotonic()))


def _firma_de_lectura(
    lectura: list[dict[str, Any]],
) -> tuple[tuple[tuple[str, ...], tuple[str, ...], bool], float] | None:
    """La FIRMA y la VENTANA de una lectura en vivo, o `None` si no hay nada que leer.

    La firma dice QUE se vio para no reenviar lo mismo decenas de fotogramas seguidos.
    Reune las tres cosas que identifican una lectura: las ubicaciones, los PALLETS y si
    habia hueco.

    ── POR QUE EL PALLET VA EN LA FIRMA (vuelos del 2/12) ───────────────────────────

    Antes la firma era solo `(ubicaciones, ¿hueco?)`. Un cuerpo de rack tiene UNA etiqueta
    de ubicacion arriba del paral y DOS pallets debajo (-1 y -2). El dron mantiene esa
    etiqueta a la vista mientras pasa de un pallet al otro, asi que las dos lecturas
    —(U, P1) y (U, P2)— compartian firma y la SEGUNDA se tiraba como repeticion... con su
    foto. Resultado: pallets sin detectar y «a veces omite la imagen del pallet». Con el
    pallet en la firma, un pallet nuevo es SIEMPRE una lectura nueva.

    ── POR QUE UN PALLET SIN UBICACION YA ES UNA LECTURA ────────────────────────────

    La etiqueta de ubicacion esta en el paral y el bulto en el hueco: rara vez entran
    juntos en el fotograma. Antes se exigia ubicacion o hueco, asi que un fotograma con
    solo el QR del pallet no mandaba nada. La reconciliacion empareja el pallet con su
    ubicacion por instante (±10 s), asi que el pallet leido solo TAMBIEN sirve.

    La ventana: con codigo (de ubicacion O de pallet) se sabe QUE es y se repite muchos
    fotogramas → ventana larga. Sin ningun codigo, solo huecos sin identificar → ventana
    corta, porque dos huecos seguidos sin codigo son ubicaciones distintas (vuelo 25/11).
    """
    codigos_ubic = sorted(
        {d["text_value"] for d in lectura
         if d["class_name"] == "qr_ubicacion" and d["text_value"]}
    )
    codigos_pallet = sorted(
        {d["text_value"] for d in lectura
         if d["class_name"] == "qr_pallet" and d["text_value"]}
    )
    huecos_n = sum(1 for d in lectura if d["class_name"] == "hueco_vacio")
    if not (codigos_ubic or codigos_pallet or huecos_n):
        return None
    firma = (tuple(codigos_ubic), tuple(codigos_pallet), huecos_n > 0)
    ventana = REPETIR_LECTURA_S if (codigos_ubic or codigos_pallet) else REPETIR_SIN_CODIGO_S
    return firma, ventana


def _procesar_directo(
    api: Api,
    job: dict[str, Any],
    latido: Latido,
    *,
    local: Path | None,
    clases_manual: list[str] | None,
    max_segundos: int | None,
) -> int:
    """Analiza un directo hasta que alguien lo pare.

    Manda un lote por cada `LOTE_S` segundos de analisis: ni por fotograma —seria una
    peticion cada 500 ms— ni al final —un directo no tiene final, y las detecciones no
    aparecerian nunca en la pantalla—.
    """
    import cv2

    job_id = job["id"]
    url = job.get("media_stream_url") or job.get("media_filename")
    umbral = float(job["confidence_threshold"])
    fps = float(job.get("frame_sampling_rate") or 2.0)
    con_ocr = job["pipeline"] in ("ocr", "detection-ocr", "ubicaciones")
    #  `ubicaciones`: lee SOLO `qr_ubicacion`. Se salta el OCR de qr_pallet y de las
    #  clases de contexto (pallet, larguero, paral, hueco). Mas rapido y sin ruido de
    #  pallets, para el caso de «donde hay huecos y que ubicacion son».
    solo_ubicaciones = job["pipeline"] == "ubicaciones"

    print(f"\n→ DIRECTO {job_id}")
    print(f"  nombre    : {job['name']}")
    print(f"  origen    : {url}")
    print(f"  muestreo  : {fps} fps · umbral {umbral}")
    print("  para con Ctrl-C\n")

    latido.en_trabajo(job_id)
    #  El WMS se PAUSA mientras dura el directo. Sincronizarlo arma y sube ~40.000 lineas
    #  en este mismo proceso, y le quitaba el turno al hilo que lee el video: en el vuelo
    #  del 26/11 dos cortes del stream cayeron justo en el segundo en que terminaba una
    #  sincronizacion. El corte vigente tiene como mucho 3 minutos, y se refresca al acabar.
    cap = None
    modelo = None
    lector_ocr = None
    lector: LectorEnVivo | None = None
    enviador: EnviadorEnVivo | None = None
    enviadas = 0
    arranque = time.monotonic()
    try:
        #  El WMS se PAUSA mientras dura el directo; se reanuda en el `finally`. Va DENTRO
        #  del try a proposito: cuando estaba antes y el paso a `running` de abajo fallaba,
        #  el `finally` no corria y el WMS quedaba pausado para siempre (vuelo del 3/12).
        if _WMS is not None:
            _WMS.pausar()
        #  A `running` SOLO desde `queued` —la unica transicion valida; ver
        #  `check_job_transition` en la migracion 0069—. Un directo `reservado` ya llega
        #  `running` y se salta este paso. En cualquier otro estado el job no es nuestro
        #  —otro worker lo tomo, o ya cerro—: forzar `running` daba un HTTP 422 que, al no
        #  estar protegido el bucle, tumbaba el worker entero (vuelo del 3/12, 14:47).
        estado_job = job.get("status")
        if estado_job == "queued":
            api.post(f"/v1/perception/jobs/{job_id}/status", {"to_status": "running"})
        elif estado_job != "running":
            raise RuntimeError(
                f"el directo llego en estado '{estado_job}', ni 'queued' ni 'running': "
                "otro worker lo tomo o ya cerro; no lo proceso"
            )

        #  ── EL MODELO ENTRENADO, NO EL GENERICO ─────────────────────────────
        #  Antes el directo cargaba `local or "__preentrenado__"`: sin `--pesos`, un
        #  RF-DETR de COCO que no conoce racks ni etiquetas. Medido: dos directos frente
        #  a racks con CERO detecciones. Se resuelven como en un archivo, por el
        #  catalogo, y se cachean por version para no bajar ~120 MB en cada vuelo.
        cache = Path(tempfile.gettempdir()) / "olo_pesos" / str(
            job.get("model_version_id") or "sin_version"
        )
        cache.mkdir(parents=True, exist_ok=True)
        en_cache = cache / "pesos.pt"
        pesos = _descargar_pesos(
            api, job, cache, local or (en_cache if en_cache.exists() else None)
        )
        print(f"  pesos     : {pesos}", flush=True)
        clases = _mapa_de_clases(job, clases_manual)
        modelo = _cargar_modelo(pesos, clases)
        if con_ocr:
            import easyocr

            #  Misma medicion que en `_analizar`: GPU solo con margen de VRAM de sobra
            #  tras cargar el detector, si no CPU. Ver `_ocr_en_gpu`.
            device = _dispositivo()
            en_gpu = _ocr_en_gpu(device)
            print(f"  OCR       : {'GPU' if en_gpu else 'CPU'} ({device})", flush=True)
            lector_ocr = easyocr.Reader(["es", "en"], gpu=en_gpu, verbose=False)

        #  El stream se abre DESPUES de cargar modelo y OCR. Al reves, la sesion RTSP
        #  quedaba >10 s sin leerse mientras cargaban y MediaMTX la cerraba por
        #  inactividad (`readTimeout`): el worker creia que el dron habia cortado.
        #  Medido: dos directos cerrados a los ~20 s con el dron en el aire.
        cap = _abrir_stream(str(url))
        #  Desde aqui el stream lo lee SU hilo (ver `LectorEnVivo`) y la red va por el
        #  suyo (`EnviadorEnVivo`): el analisis solo analiza.
        lector = LectorEnVivo(cap, str(url))
        cap = None
        enviador = EnviadorEnVivo()
        buscador = BuscadorQR(lector)

        #  ── LA PRUEBA VISUAL EN DIRECTO (0091) ──────────────────────────────
        #  Sin foto, la reconciliacion decia «hueco vacio en RCL50-…» sin nada que lo
        #  sostenga. Se sube un recorte por cada deteccion de cada LECTURA enviada (no de
        #  cada fotograma: las lecturas ya vienen sin repetir). La ruta se conoce antes
        #  de subir, asi que la subida va a la cola del enviador y no espera a la red.
        subir_prueba = None
        try:
            sitio = api.get(f"/v1/perception/jobs/{job_id}/crop-prefix")
            base_prueba = f"{sitio['upload_base']}/{sitio['prefix']}"
            prefijo_prueba = sitio["prefix"]

            def subir_prueba(nombre: str, datos: bytes) -> str | None:
                enviador.encolar(
                    lambda: api.put_binario(f"{base_prueba}/{nombre}", datos, "image/jpeg"),
                    critica=False,
                )
                return f"{prefijo_prueba}/{nombre}"

            print("  prueba visual: activada", flush=True)
        except Exception as exc:
            print(f"  aviso: directo sin fotos de prueba ({type(exc).__name__}: {exc})")

        pendientes: list[dict[str, Any]] = []
        ya_enviadas: dict[tuple[tuple[str, ...], tuple[str, ...], bool], float] = {}
        ultimo_envio = time.monotonic()
        seq = 0
        proximo = 0.0
        leidos_antes = 0
        analizados = 0
        t_analisis = 0.0

        def _enviar_lote(lote: list[dict[str, Any]], marcos: int) -> None:
            # `replace: False` y `mark_completed: False`: en un directo cada lote
            # AÑADE. Con `replace` el segundo lote borraría el primero.
            if lote:
                api.post(
                    f"/v1/perception/jobs/{job_id}/detections",
                    {"detections": lote[:5000], "replace": False, "mark_completed": False},
                )
            api.post(f"/v1/perception/jobs/{job_id}/live-progress", {"frames": marcos})

        while True:
            if enviador.error is not None:
                raise enviador.error
            #  El ritmo: `fps` analisis por segundo como mucho. Si analizar tarda mas, se
            #  va tan rapido como se pueda — sin acumular retraso: se toma lo ULTIMO.
            espera = proximo - time.monotonic()
            if espera > 0:
                time.sleep(espera)
            nuevo, marco = lector.ultimo(seq)
            if nuevo == seq or marco is None:
                if lector.terminado:
                    print("  el emisor dejo de enviar")
                    break
                continue
            seq = nuevo
            t0 = time.monotonic()
            proximo = t0 + 1.0 / fps
            ahora = t0 - arranque

            alto, ancho = marco.shape[:2]
            resultado = modelo.predict(
                cv2.cvtColor(marco, cv2.COLOR_BGR2RGB), threshold=umbral
            )
            capturado = datetime.now(UTC)
            del_fotograma: list[dict[str, Any]] = []
            for i in range(len(resultado.xyxy)):
                conf = (
                    float(resultado.confidence[i])
                    if resultado.confidence is not None
                    else 1.0
                )
                if conf < umbral:
                    continue
                x1, y1, x2, y2 = (float(v) for v in resultado.xyxy[i])
                idx = int(resultado.class_id[i]) if resultado.class_id is not None else 0
                clase = clases.get(idx, f"clase_{idx}")

                texto = None
                if con_ocr and (not solo_ubicaciones or clase in CLASES_DE_UBICACION):
                    rx1, ry1 = max(0, int(x1)), max(0, int(y1))
                    rx2, ry2 = min(ancho, int(x2)), min(alto, int(y2))
                    if rx2 > rx1 and ry2 > ry1:
                        #  Primero el QR, como en un archivo (ver `_leer_codigo`): un
                        #  codigo decodificado es exacto, el OCR de la linea impresa hay
                        #  que adivinarlo. Medido en directo: solo con OCR salian
                        #  `89 AE` y `@9 A` de etiquetas de ubicacion, 0 casadas.
                        recorte = marco[ry1:ry2, rx1:rx2]
                        texto = _leer_codigo(recorte) or _leer_texto(recorte, lector_ocr)
                        #  Solo vale un codigo de ubicacion COMPLETO. El OCR de una
                        #  etiqueta borrosa devolvia basura que se tomaba por codigo
                        #  (`70017109176`, `(001710AJ7 ;, [FICHA 1179…`, vuelo 26/11):
                        #  mejor «sin leer», que es la verdad, que un codigo inventado.
                        if clase in CLASES_DE_UBICACION and not es_ubicacion_completa(texto):
                            texto = None
                        #  Etiqueta ROJA de la caja del pallet confundida con una de
                        #  ubicacion: no tiene QR y nunca se va a leer. En los directos
                        #  del 25-26/11 eran ~1 de cada 3 «qr_ubicacion sin leer» y
                        #  ensuciaban la lectura. Las de ubicacion reales tienen <=5 % de
                        #  rojo, estas 10-42 % (medido sobre 90 recortes). Solo si no se
                        #  leyo codigo: una etiqueta leida no se descarta nunca.
                        if (
                            clase in CLASES_DE_UBICACION
                            and texto is None
                            and _fraccion_roja(recorte) > ROJO_ETIQUETA_PALLET
                        ):
                            continue

                del_fotograma.append(
                    {
                        "observed_at": capturado.isoformat(),
                        "frame_number": seq,
                        "frame_ms": int(ahora * 1000),
                        "class_name": clase,
                        "confidence": round(conf, 4),
                        "bbox_x": round(x1 / ancho, 6),
                        "bbox_y": round(y1 / alto, 6),
                        "bbox_width": round((x2 - x1) / ancho, 6),
                        "bbox_height": round((y2 - y1) / alto, 6),
                        "bbox_format": "normalized",
                        "text_value": texto,
                        "is_manual": False,
                    }
                )

            #  ── TODOS LOS QR DEL FOTOGRAMA, SIN DEPENDER DEL MODELO ─────────
            #  Vuelo del 27/11 con etiquetas grandes (15 cm ubicacion, 10 cm pallet): el
            #  modelo, entrenado con las etiquetas pequeñas viejas, marco 3 qr_ubicacion
            #  y 1 qr_pallet en 6.778 fotogramas, y solo se intenta leer DENTRO de sus
            #  cajas. Las etiquetas estaban en la imagen y nadie las leia. zxing sobre el
            #  fotograma entero las lee todas (~25 ms) y el CONTENIDO dice que son.
            for texto_qr, (qx1, qy1, qx2, qy2) in _qr_del_fotograma(marco):
                if es_ubicacion_completa(texto_qr):
                    clase_qr = "qr_ubicacion"
                elif PATRON_PALLET_QR.match(texto_qr):
                    clase_qr = "qr_pallet"
                else:
                    continue
                cx, cy = (qx1 + qx2) / 2 / ancho, (qy1 + qy2) / 2 / alto
                ya = next(
                    (d for d in del_fotograma
                     if d["class_name"] == clase_qr
                     and d["bbox_x"] <= cx <= d["bbox_x"] + d["bbox_width"]
                     and d["bbox_y"] <= cy <= d["bbox_y"] + d["bbox_height"]),
                    None,
                )
                if ya is not None:
                    ya["text_value"] = texto_qr
                    continue
                del_fotograma.append(
                    {
                        "observed_at": capturado.isoformat(),
                        "frame_number": seq,
                        "frame_ms": int(ahora * 1000),
                        "class_name": clase_qr,
                        "confidence": 0.99,
                        "bbox_x": round(qx1 / ancho, 6),
                        "bbox_y": round(qy1 / alto, 6),
                        "bbox_width": round((qx2 - qx1) / ancho, 6),
                        "bbox_height": round((qy2 - qy1) / alto, 6),
                        "bbox_format": "normalized",
                        "text_value": texto_qr,
                        "is_manual": False,
                    }
                )

            #  Y lo que el BUSCADOR leyo en los fotogramas que el modelo no miro.
            ya_textos = {d.get("text_value") for d in del_fotograma if d.get("text_value")}
            for h in buscador.sacar():
                if h["texto"] in ya_textos:
                    continue
                if es_ubicacion_completa(h["texto"]):
                    clase_qr = "qr_ubicacion"
                elif PATRON_PALLET_QR.match(h["texto"]):
                    clase_qr = "qr_pallet"
                else:
                    continue
                bx, by, bw, bh = h["caja"]
                ya_textos.add(h["texto"])
                del_fotograma.append(
                    {
                        "observed_at": capturado.isoformat(),
                        "frame_number": h["seq"],
                        "frame_ms": int(ahora * 1000),
                        "class_name": clase_qr,
                        "confidence": 0.99,
                        "bbox_x": round(bx, 6),
                        "bbox_y": round(by, 6),
                        "bbox_width": round(bw, 6),
                        "bbox_height": round(bh, 6),
                        "bbox_format": "normalized",
                        "text_value": h["texto"],
                        "is_manual": False,
                        "_recorte": h["recorte"],
                    }
                )

            #  ── Huecos vacios EN VIVO ───────────────────────────────────────
            #  El modelo no detecta ausencias: se deducen de la rejilla (largueros x
            #  parales) y del flujo optico contra el fotograma SIGUIENTE del stream.
            #  Accesorio: si falla, sigue el directo.
            grupo: dict[str, list[dict[str, Any]]] = {}
            for d in del_fotograma:
                if d["class_name"] in ("larguero", "paral", "pallet"):
                    grupo.setdefault(d["class_name"], []).append(d)
            if len(grupo.get("larguero", [])) >= 2 and len(grupo.get("paral", [])) >= 2:
                otro, siguiente_marco = lector.ultimo(seq, espera=0.5)
                if otro > seq and siguiente_marco is not None:
                    try:
                        for h in _huecos_de_fotograma(grupo, marco, siguiente_marco, umbral):
                            h["is_manual"] = False
                            h.pop("crop_path", None)
                            del_fotograma.append(h)
                    except Exception as exc:
                        print(f"  aviso: huecos en vivo ({type(exc).__name__}: {exc})")

            #  ── SOLO LECTURAS ───────────────────────────────────────────────
            #  Al sistema va la LECTURA (que ubicacion, y si esta vacia u ocupada), no
            #  cada caja de cada fotograma: largueros y parales solo sirven para
            #  deducir la rejilla. La misma lectura repetida se manda una vez cada
            #  `REPETIR_LECTURA_S` (con codigo) o `REPETIR_SIN_CODIGO_S` (sin el).
            lectura = [d for d in del_fotograma if d["class_name"] in CLASES_DE_LECTURA]
            decision = _firma_de_lectura(lectura)
            if decision is not None:
                firma, ventana = decision
                codigos = list(firma[0])
                codigos_pallet = list(firma[1])
                huecos_n = sum(1 for d in lectura if d["class_name"] == "hueco_vacio")
                t = time.monotonic()
                if t - ya_enviadas.get(firma, -1e9) >= ventana:
                    ya_enviadas[firma] = t
                    #  La foto de cada deteccion de la lectura, con el margen del 12 %
                    #  que usa el analisis de archivos (una etiqueta pegada al borde se
                    #  mira mal).
                    for k, d in enumerate(lectura):
                        if subir_prueba is None or d["class_name"] not in CLASES_CON_PRUEBA:
                            continue
                        if d.get("_recorte") is not None:
                            d["crop_path"] = _guardar_prueba(
                                subir_prueba,
                                d["_recorte"],
                                f"recorte_{int(ahora * 1000)}_{k}_{d['class_name']}.jpg",
                                d["class_name"],
                            )
                            continue
                        bx1, by1 = d["bbox_x"] * ancho, d["bbox_y"] * alto
                        bx2 = bx1 + d["bbox_width"] * ancho
                        by2 = by1 + d["bbox_height"] * alto
                        m = int(0.12 * max(bx2 - bx1, by2 - by1))
                        px1, py1 = max(0, int(bx1) - m), max(0, int(by1) - m)
                        px2, py2 = min(ancho, int(bx2) + m), min(alto, int(by2) + m)
                        if px2 > px1 and py2 > py1:
                            d["crop_path"] = _guardar_prueba(
                                subir_prueba,
                                marco[py1:py2, px1:px2],
                                f"recorte_{int(ahora * 1000)}_{k}_{d['class_name']}.jpg",
                                d["class_name"],
                            )
                    for d in lectura:
                        d.pop("_recorte", None)
                    pendientes.extend(lectura)
                    if huecos_n:
                        estado = f"{huecos_n} HUECO(S) VACIO(S)"
                    elif codigos_pallet:
                        estado = f"pallet {', '.join(codigos_pallet)}"
                    else:
                        estado = "ocupada"
                    print(
                        f"  > {', '.join(codigos) or '(ubicacion sin leer)'} · {estado}",
                        flush=True,
                    )

            analizados += 1
            t_analisis += time.monotonic() - t0

            if time.monotonic() - ultimo_envio >= LOTE_DIRECTO_S:
                marcos = lector.leidos - leidos_antes
                leidos_antes = lector.leidos
                enviador.encolar(lambda lote=pendientes, n=marcos: _enviar_lote(lote, n))
                enviadas += len(pendientes[:5000])
                #  Para medir si da abasto: cuanto tarda analizar un fotograma y si la
                #  cola de red se atrasa (deberia estar en 0-2).
                ms = (t_analisis / analizados * 1000) if analizados else 0.0
                print(
                    f"  {int(time.monotonic() - arranque):4} s · {analizados} analizados "
                    f"({ms:.0f} ms c/u) de {marcos} recibidos · {enviadas} detecciones"
                    f" · cola red {enviador.pendientes()} · QR revisados {buscador.revisados}",
                    flush=True,
                )
                pendientes = []
                analizados = 0
                t_analisis = 0.0
                ultimo_envio = time.monotonic()

            if max_segundos is not None and time.monotonic() - arranque >= max_segundos:
                print(f"  alcanzado el limite de {max_segundos} s")
                break

        # Lo que quede sin mandar, y el cierre: en la MISMA cola, despues de todo lo
        # anterior, para que el cierre no adelante a un lote.
        marcos = lector.leidos - leidos_antes
        enviador.encolar(lambda lote=pendientes, n=marcos: _enviar_lote(lote, n))
        enviadas += len(pendientes[:5000])
        pendientes = []
        enviador.encolar(
            lambda: api.post(
                f"/v1/perception/jobs/{job_id}/detections",
                {"detections": [], "replace": False, "mark_completed": True},
            )
        )
        enviador.vaciar()
        if enviador.error is not None:
            raise enviador.error
        print(f"\n  CERRADO · {enviadas} detecciones en {time.monotonic() - arranque:.0f} s")
        return 0

    except KeyboardInterrupt:
        # Parar a mano NO es un fallo: es como se termina un directo. Se cierra como
        # completado con lo que se llevaba analizado.
        print("\n  interrumpido: cerrando el directo")
        try:
            if pendientes:
                api.post(
                    f"/v1/perception/jobs/{job_id}/detections",
                    {"detections": pendientes[:5000], "replace": False, "mark_completed": False},
                )
            api.post(
                f"/v1/perception/jobs/{job_id}/detections",
                {"detections": [], "replace": False, "mark_completed": True},
            )
            print(f"  CERRADO · {enviadas} detecciones")
        except Exception as exc:
            print(f"  y no se pudo cerrar: {exc}")
        return 130

    except Exception as exc:
        #  409 = el directo ya no esta `running`: alguien pulso «Terminar directo» en la
        #  app (o se cerro de otra forma). No es un fallo: se para sin tocar su estado.
        if "HTTP 409" in str(exc):
            print("\n  directo TERMINADO desde la app: me detengo")
            return 0
        motivo = f"{type(exc).__name__}: {exc}"[:2000]
        print(f"\n  FALLO: {motivo}")
        try:
            api.post(
                f"/v1/perception/jobs/{job_id}/status",
                {"to_status": "failed", "reason": motivo},
            )
        except Exception as cierre:
            print(f"  Y NO SE PUDO CERRAR: {cierre}")
        return 1

    finally:
        latido.en_trabajo(None)
        if _WMS is not None:
            _WMS.reanudar()
        if lector is not None:
            lector.cerrar()
        if cap is not None:
            cap.release()


# ═══════════════════════════════════════════════════════════════════════════
# UN TRABAJO
# ═══════════════════════════════════════════════════════════════════════════
def _procesar(
    api: Api,
    job: dict[str, Any],
    latido: Latido,
    *,
    seco: bool,
    local: Path | None = None,
    clases_manual: list[str] | None = None,
    max_segundos: int | None = None,
    trozos: int | None = 0,
    #  `None` desactiva el respaldo de vision. NO se pasa a `_procesar_directo`: un
    #  directo no tiene fin, y una llamada de pago por fotograma en un bucle sin
    #  limite es un gasto sin techo. El respaldo solo tiene sentido donde el volumen
    #  esta acotado por el propio material —un video o una foto—, no en un directo.
    vision: ConfigVision | None = None,
) -> int:
    # Un directo se analiza de otra forma: los fotogramas no se acaban. Ver el
    # bloque DIRECTOS de arriba.
    if job.get("media_kind") == "stream":
        return _procesar_directo(
            api,
            job,
            latido,
            local=local,
            clases_manual=clases_manual,
            max_segundos=max_segundos,
        )

    job_id = job["id"]
    pipeline = job["pipeline"]
    umbral = float(job["confidence_threshold"])
    es_video = job["media_kind"] == "video"

    print(f"\n→ trabajo {job_id}")
    print(f"  nombre    : {job['name']}")
    print(f"  pipeline  : {pipeline}")
    print(f"  medio     : {job['media_filename']} ({job['media_kind']})")
    print(f"  modelo    : {job.get('model_label') or '(ninguno)'}")
    print(f"  umbral    : {umbral}")

    # `local is None` en la condición: con `--pesos` SÍ hay modelo que correr, aunque el
    # trabajo no apunte a ninguna versión publicada. Es justo el caso de la máquina que
    # acaba de entrenar y del checkpoint que no cabe en Storage.
    if not seco and local is None and job.get("model_version_id") is None:
        # No se falla el trabajo: se deja encolado. Que no haya modelo publicado es un
        # estado del sistema, no un defecto de este trabajo, y cerrarlo como fallido
        # obligaría a recrearlo cuando lo haya.
        print(
            "\n  este trabajo no tiene modelo asignado y no hay nada que correr.\n"
            "  entrena y publica una version primero:  python tools/entrenar.py\n"
            "  o pasa un checkpoint local:             --pesos <ruta.pth>\n"
            "  el trabajo se queda ENCOLADO."
        )
        return 3

    if local is not None and job.get("model_version_id") is None:
        # Se DICE, y fuerte: las detecciones van a quedar con `model_label` vacío, así
        # que dentro de un mes nadie sabrá con qué se produjeron si no está en las notas.
        print(
            "\n  AVISO: el trabajo no apunta a ninguna version publicada y se analiza\n"
            "         con un checkpoint local. Las detecciones NO quedaran atribuidas\n"
            "         a ninguna version del registro."
        )

    latido.en_trabajo(job_id)
    api.post(f"/v1/perception/jobs/{job_id}/status", {"to_status": "running"})
    arranque = time.monotonic()

    trabajo_dir = Path(tempfile.mkdtemp(prefix="olo-inferencia-"))
    try:
        # ── El medio ────────────────────────────────────────────────────────
        firma = api.get(f"/v1/perception/jobs/{job_id}/media-url")
        destino = trabajo_dir / job["media_filename"]
        print("  descargando el medio…", flush=True)
        Api.descargar(firma["url"], destino)
        print(f"  {destino.stat().st_size / 1024 / 1024:.1f} MB")

        # ── Los fotogramas ──────────────────────────────────────────────────
        marcos, total_real = _fotogramas(destino, es_video, job.get("frame_sampling_rate"))
        print(f"  {len(marcos)} fotogramas a analizar de {total_real or 1} que tiene")

        # ── Se devuelve el recuento a quien no puede saberlo ────────────────
        #
        # El navegador no puede contar los fotogramas al subir, así que el medio llega con
        # `total_frames` nulo. Aquí ya están contados, y con la duración sale la cadencia
        # real: lo que hace falta para que un fotograma mandado a anotar diga su número de
        # verdad y no uno derivado a 25 fps por convención.
        #
        # No corta el análisis si falla: el recuento es un dato útil, no un requisito. Que
        # el trabajo entero se caiga porque no se pudo anotar un metadato sería confundir
        # lo accesorio con lo esencial.
        #
        # ── Y CUANTOS SE VAN A ANALIZAR, QUE ES OTRA COSA ─────────────────────
        #
        # `total_real` son los que TIENE el vídeo; `len(marcos)` los que se van a mirar
        # según el muestreo. El segundo es el que el trabajo anuncia como total, y su
        # estimación del alta puede estar muy lejos: sale de la duración que mandó el
        # navegador, y un navegador que no sabe decodificar el vídeo manda ceros.
        #
        # Medido en `DJI_20260308105811_0008_D`, un H.265 que Chrome no decodifica: el
        # trabajo decía «1 de 1» mientras guardaba 545 detecciones en 203 fotogramas
        # distintos. Aquí es donde el número deja de ser mentira.
        if total_real > 0:
            try:
                #  Y las medidas. El navegador las manda cuando puede leerlas, pero
                #  aqui hay un fotograma decodificado delante: `shape` es (alto, ancho, 3).
                #  Solo rellenan huecos, asi que no pisan las del navegador.
                alto_px, ancho_px = (marcos[0][2].shape[:2] if marcos else (0, 0))
                #  OpenCV decodifica el fotograma SIN aplicar la rotacion del
                #  contenedor (ver `_rotacion_del_contenedor`): con un giro de 90
                #  o 270 grados, lo que el navegador ve como ancho es lo que aqui
                #  se decodifico como alto, y viceversa. Sin este intercambio, un
                #  video de dron rotado manda medidas con los ejes cambiados, y
                #  cada caja de deteccion que se dibuje sobre el sale desplazada
                #  del objeto real — no por el modelo, por el metadato sin leer.
                if ancho_px:
                    giro = _rotacion_del_contenedor(destino)
                    if giro in (90, 270):
                        ancho_px, alto_px = alto_px, ancho_px
                r = api.post(
                    f"/v1/perception/jobs/{job_id}/frame-count",
                    {
                        "total_frames": total_real,
                        "frames_to_analyze": len(marcos),
                        **({"width": int(ancho_px), "height": int(alto_px)} if ancho_px else {}),
                    },
                )
                anotado = r.get("job_frames_total")
                if anotado is not None and anotado != len(marcos):
                    #  El trabajo ya no admite corrección —terminado o cancelado—, o su
                    #  progreso iba por delante. Se dice: el porcentaje va a mentir.
                    print(f"  aviso: el trabajo anuncia {anotado} y se analizan {len(marcos)}")
                if r.get("cambio"):
                    print(f"  recuento  : anotados {total_real} fotogramas en el medio")
            except Exception as exc:
                print(f"  aviso: no se pudo anotar el recuento ({exc})", flush=True)

        if seco:
            api.post(
                f"/v1/perception/jobs/{job_id}/status",
                {
                    "to_status": "failed",
                    "reason": (
                        f"prueba en seco: se descargo el medio y se decodificaron "
                        f"{len(marcos)} fotogramas, pero no se corrio ningun modelo"
                    ),
                },
            )
            print("\n  SECO: la fontaneria funciona. El trabajo queda `failed` con el motivo.")
            return 0

        # ── El modelo ───────────────────────────────────────────────────────
        pesos = _descargar_pesos(api, job, trabajo_dir, local)
        print(f"  pesos     : {pesos}")

        """
        ── SE INFORMA MIENTRAS SE ANALIZA, NO AL FINAL ─────────────────────────

        Antes esto corría entero y luego mandaba el resultado de golpe. Desde fuera, un
        análisis de un minuto se veía así: «0 de 58 fotogramas · 0 detecciones» durante
        todo el rato, y de pronto todo hecho. No había forma de distinguir un worker
        trabajando de uno colgado, y la pregunta era siempre la misma: ¿está procesando,
        o falló?

        Ahora cada fotograma analizado suma en el trabajo y sus detecciones se depositan
        según aparecen, así que la pantalla —que ya se refresca sola cada dos segundos—
        enseña la barra avanzando y las cajas saliendo una a una.

        El envío se agrupa por TIEMPO, no por fotogramas: con un vídeo rápido, mandar uno
        por fotograma serían decenas de peticiones por segundo; con uno lento, agrupar de
        diez en diez dejaría la pantalla parada medio minuto. Metro y medio de segundo es
        más frecuente que el refresco de la pantalla, así que nunca es el cuello.
        """

        # El primer envío, VACÍO y con `replace`, limpia lo que dejara un intento
        # anterior. Tiene que ir antes de la primera detección: hacerlo después borraría
        # justo lo que se acaba de mandar.
        api.post(
            f"/v1/perception/jobs/{job_id}/detections",
            {"detections": [], "replace": True, "mark_completed": False},
        )

        pendientes: list[dict[str, Any]] = []
        sin_contar = 0
        ultimo_aviso = time.monotonic()
        vistos = 0

        def _volcar() -> None:
            nonlocal sin_contar, ultimo_aviso
            if pendientes:
                #  ── SE ENVIA UNA COPIA, Y NO ES UN CAPRICHO ─────────────────────
                #
                #  Convertir la hora EN EL SITIO ahorraba una lista y provoco el peor
                #  fallo posible de este archivo: si el POST falla —basta un DNS que
                #  parpadea, y hay uno en el log: «getaddrinfo failed»—, `pendientes`
                #  conserva los dicts YA convertidos a texto. El siguiente intento vuelve
                #  a convertir una cadena, `datetime.fromtimestamp("2026-...")` lanza
                #  «'str' object cannot be interpreted as an integer», y el llamador se lo
                #  traga como «no se pudo informar del progreso».
                #
                #  A partir de ahi, para siempre: ni una deteccion mas guardada, ni un
                #  fotograma mas contado. El analisis termina «bien» y la pantalla se
                #  queda parada. Paso de verdad —dataset7, una hora de video, 189
                #  detecciones de 455 y la barra congelada en el minuto 34—.
                #
                #  Con la copia, un fallo de red vuelve a ser lo que debia ser: se
                #  reintenta en el siguiente volcado con los datos intactos.
                cuerpo = [
                    {
                        **d,
                        "observed_at": datetime.fromtimestamp(
                            d["observed_at"], UTC
                        ).isoformat(),
                    }
                    for d in pendientes
                ]
                api.post(
                    f"/v1/perception/jobs/{job_id}/detections",
                    {"detections": cuerpo, "replace": False, "mark_completed": False},
                )
                pendientes.clear()
            if sin_contar:
                api.post(f"/v1/perception/jobs/{job_id}/live-progress", {"frames": sin_contar})
                sin_contar = 0
            ultimo_aviso = time.monotonic()

        def _avanzar(fotogramas: int, nuevas: list[dict[str, Any]]) -> None:
            nonlocal sin_contar, vistos
            sin_contar += fotogramas
            vistos += fotogramas
            pendientes.extend(nuevas)
            if time.monotonic() - ultimo_aviso >= INTERVALO_AVISO_S:
                _volcar()
                print(f"  {vistos}/{len(marcos)} fotogramas", flush=True)

        #  ── LA PRUEBA VISUAL (0091) ──────────────────────────────────────────
        #
        #  Se construye el subidor UNA vez por trabajo: el servidor da el prefijo —la ruta
        #  la genera siempre el servidor— y aqui solo se anade el nombre del archivo.
        #
        #  Si el trabajo tiene la casilla apagada, o si el prefijo no se puede pedir, queda
        #  a `None` y el analisis corre exactamente como antes. La prueba es un extra: nunca
        #  puede ser el motivo de que un video de ocho minutos no se analice.
        subir_prueba = None
        if job.get("save_detected_frames"):
            try:
                sitio = api.get(f"/v1/perception/jobs/{job_id}/crop-prefix")
                base = f"{sitio['upload_base']}/{sitio['prefix']}"

                def subir_prueba(nombre: str, datos: bytes) -> str | None:
                    api.put_binario(f"{base}/{nombre}", datos, "image/jpeg")
                    return f"{sitio['prefix']}/{nombre}"

                print("  prueba visual: activada")
            except Exception as exc:
                #  El mensaje dice QUE fallo y que consecuencia tiene. La primera version
                #  imprimia solo «('data')» —una KeyError desnuda— y costo un analisis
                #  entero descubrir que el endpoint devolvia el objeto sin el sobre.
                print(
                    f"  aviso: sin prueba visual, el analisis sigue sin imagenes "
                    f"({type(exc).__name__}: {exc})",
                    flush=True,
                )

        detecciones = _analizar(
            marcos,
            pesos,
            umbral,
            con_ocr=pipeline in ("ocr", "detection-ocr", "ubicaciones"),
            solo_ubicaciones=pipeline == "ubicaciones",
            observado_base=datetime.now(UTC),
            clases=_mapa_de_clases(job, clases_manual),
            al_avanzar=_avanzar,
            trozos=trozos,
            subir_prueba=subir_prueba,
            vision=vision,
        )
        #  El ultimo vuelco va protegido por lo mismo que los de dentro del bucle: informar
        #  del progreso es para que se vea algo, y perder un analisis entero porque el
        #  contador no cuadra seria confundir el termometro con la fiebre. Paso de verdad —
        #  `dataset7`, 455 detecciones tiradas por un 422 de `live-progress`— porque ESTA
        #  llamada estaba fuera de la proteccion.
        try:
            _volcar()
        except TrabajoBorradoError:
            raise
        except Exception as exc:
            print(f"  aviso: no se pudo cerrar el progreso ({exc})", flush=True)
        print(f"  {len(detecciones)} detecciones sobre el umbral")

        # ── Los huecos VACIOS, deducidos de la rejilla ──────────────────────
        #
        # No los detecta el modelo: se deducen cruzando `larguero` con `paral` y midiendo
        # cuanto se mueve lo que hay dentro de cada celda. Ver `_deducir_huecos_vacios`.
        #
        # Va dentro de un `try` como todo lo accesorio: si esto falla, el analisis que ya
        # esta hecho no se pierde. Un hueco deducido es un extra, no el resultado.
        if es_video and detecciones:
            try:
                huecos = _deducir_huecos_vacios(destino, detecciones, umbral)
                if huecos:
                    #  `replace: False` porque estas AÑADEN a lo que el modelo ya
                    #  encontro; con `replace` borrarian el analisis entero. Y
                    #  `mark_completed: False` porque cerrar el trabajo es del volcado
                    #  final, no de un extra.
                    api.post(
                        f"/v1/perception/jobs/{job_id}/detections",
                        {
                            "detections": huecos[:5000],
                            "replace": False,
                            "mark_completed": False,
                        },
                    )
                    detecciones.extend(huecos)
            except Exception as exc:
                print(
                    f"  aviso: no se pudieron deducir los huecos "
                    f"({type(exc).__name__}: {exc})",
                    flush=True,
                )

        # ── La copia para poder VER el video ────────────────────────────────
        #
        # DESPUES del analisis, no antes: son medio minuto de CPU y el analisis no puede
        # esperar por una comodidad. Y todo va dentro de un `try`: un worker sin ffmpeg,
        # una subida que falla o un video que no se deja convertir dejan el trabajo
        # exactamente igual de bien que antes. Lo unico que se pierde es poder mirarlo.
        if es_video and job.get("media_available", True):
            try:
                alto_v, ancho_v = (marcos[0][2].shape[:2] if marcos else (0, 0))
                if not _hace_falta_copia(destino, int(ancho_v), int(alto_v)):
                    print("  copia para ver: no hace falta, ya es H.264 y el navegador puede")
                    raise _SinCopia
                copia = _copia_para_ver(
                    destino, trabajo_dir / "vista.mp4", int(ancho_v), int(alto_v)
                )
                if copia is None:
                    print("  copia para ver: no (falta ffmpeg o no se pudo convertir)")
                else:
                    sitio = api.get(f"/v1/perception/jobs/{job_id}/crop-prefix")
                    nombre = "vista.mp4"
                    api.put_binario(
                        f"{sitio['upload_base']}/{sitio['prefix']}/{nombre}",
                        copia.read_bytes(),
                        "video/mp4",
                    )
                    ruta = f"{sitio['prefix']}/{nombre}"
                    api.post(f"/v1/perception/jobs/{job_id}/preview", {"path": ruta})
                    mb = copia.stat().st_size / 1024 / 1024
                    print(f"  copia para ver: {mb:.1f} MB en H.264")
            except _SinCopia:
                pass
            except Exception as exc:
                print(f"  aviso: sin copia para ver ({type(exc).__name__}: {exc})", flush=True)

        # ── Cerrar ──────────────────────────────────────────────────────────
        #
        # Las detecciones ya están depositadas: fueron saliendo durante el análisis. Aquí
        # solo queda marcar el final, con un envío vacío.
        #
        # `mark_completed` fija además `frames_processed` al total del trabajo, así que
        # corrige de paso cualquier desajuste que hubieran dejado los avisos parciales —un
        # aviso perdido por un corte de red dejaría la cuenta corta, y terminar diciendo
        # «56 de 58» sería mentir sobre un trabajo que sí acabó—.
        api.post(
            f"/v1/perception/jobs/{job_id}/detections",
            {"detections": [], "replace": False, "mark_completed": True},
        )

        print(f"\n  LISTO en {time.monotonic() - arranque:.1f} s")
        return 0

    except TrabajoBorradoError:
        #  No se intenta cerrar nada: no hay trabajo que cerrar, y pedirlo daria otro
        #  404 encima del mensaje que explica lo que paso.
        print()
        print(f"  PARADO: el trabajo {job_id} ya no existe.")
        print("  Alguien lo borro desde la pantalla mientras se analizaba. Lo")
        print("  analizado NO se guarda —la cascada se llevo sus detecciones— y se")
        print("  para aqui para no gastar mas tiempo de proceso sin sitio donde")
        print("  escribir el resultado.")
        return 1

    except Exception as exc:
        motivo = f"{type(exc).__name__}: {exc}"[:2000]
        print(f"\n  FALLO: {motivo}")
        try:
            api.post(
                f"/v1/perception/jobs/{job_id}/status",
                {"to_status": "failed", "reason": motivo},
            )
            print("  el trabajo queda `failed` con el motivo escrito")
        except Exception as cierre:
            # Aquí sí importa avisar fuerte: el trabajo se queda en `running` para
            # siempre y alguien va a creer que sigue trabajando.
            print(f"  Y NO SE PUDO CERRAR: {cierre}")
            print(f"  el trabajo {job_id} se queda en `running` — ciérralo a mano")
        return 1
    finally:
        latido.en_trabajo(None)
        shutil.rmtree(trabajo_dir, ignore_errors=True)


def _mapa_de_clases(
    job: dict[str, Any], manual: list[str] | None = None
) -> dict[int, str]:
    """Índice de clase → nombre, tal como lo declaró el modelo.

    Sale del catálogo publicado, que trae `classes` con su `index` de entrenamiento.
    Sin esto, la pantalla de revisión enseñaría «3» donde debería decir «pallet», y una
    detección que no se puede nombrar no se puede revisar. Peor: el puente al WMS la
    rechaza, porque no puede saber si es un hueco vacío o un pallet.

    `manual` es la lista pasada con `--clases`, EN EL ORDEN DE ENTRENAMIENTO. Hace falta
    cuando se analiza con un checkpoint que no está en el registro: entonces no hay
    versión publicada de la que sacar el vocabulario.
    """
    if manual:
        return dict(enumerate(manual))

    mapa: dict[int, str] = {}
    for c in job.get("model_classes") or []:
        idx = c.get("index")
        if idx is not None:
            mapa[int(idx)] = str(c.get("name") or f"clase_{idx}")
    return mapa


def _descargar_pesos(
    api: Api, job: dict[str, Any], destino_dir: Path, local: Path | None = None
) -> Path | str:
    """Los pesos del modelo del trabajo.

    Se resuelven por el catálogo publicado, que es lo único que un tenant ve de `ai`.
    Si la versión no trae asset de pesos, se cae al RF-DETR preentrenado: es mejor
    analizar con un detector genérico —y que se vea qué detecta— que no analizar. Queda
    dicho en la salida para que nadie confunda un resultado genérico con el del modelo
    entrenado.
    """
    # ── Un checkpoint LOCAL, si se indicó ──────────────────────────────────
    #
    # Para la máquina que acaba de entrenar: tiene los pesos en disco y darles la vuelta
    # por Storage para volver a bajarlos son 240 MB de ida y vuelta para nada.
    #
    # Y es la única vía cuando el checkpoint no cabe en Storage. RF-DETR Nano son ~30 M
    # parámetros = 120 MB en fp32, y el plan gratuito de Supabase corta la subida en
    # 50 MB —medido: 40 MB pasa, 60 MB no—, un tope de PLAN que no se sube con un ajuste.
    #
    # El `model_label` del trabajo sigue siendo el del modelo que declaró, así que la
    # procedencia no se pierde: lo que se salta es el transporte, no el registro.
    if local is not None:
        if not local.exists():
            msg = f"no existe el checkpoint local {local}"
            raise RuntimeError(msg)
        print(f"  pesos LOCALES: {local.name} ({local.stat().st_size / 1e6:.1f} MB)")
        # Las clases se piden igual: sin ellas las detecciones saldrían como `clase_3`.
        version_id_local = job.get("model_version_id")
        if version_id_local:
            catalogo = api.get("/v1/perception/models")
            v = next(
                (
                    m
                    for m in catalogo["models"]
                    if str(m.get("model_version_id")) == str(version_id_local)
                ),
                None,
            )
            if v and v.get("classes"):
                job["model_classes"] = v["classes"]
        return local

    version_id = job.get("model_version_id")
    modelos = api.get("/v1/perception/models")
    version = next(
        (m for m in modelos["models"] if str(m.get("model_version_id")) == str(version_id)),
        None,
    )
    # Las clases viajan con el modelo en el catálogo; se guardan en el trabajo para que
    # `_mapa_de_clases` las tenga sin repetir la consulta.
    if version and version.get("classes"):
        job["model_classes"] = version["classes"]

    asset_id = (version or {}).get("weights_asset_id")
    if not asset_id or not (version or {}).get("weights_object_path"):
        # Se AVISA fuerte y no se falla: analizar con un detector generico y decirlo
        # es mas util que no analizar. Lo que no se puede es callarlo, porque las
        # detecciones se guardan con el `model_label` del modelo del trabajo y nadie
        # sabria despues que las produjo otro.
        print(
            "  AVISO: la version publicada no trae pesos descargables. Se usa el"
            " RF-DETR preentrenado, y lo que salga NO es del modelo entrenado."
        )
        return "__preentrenado__"

    destino = destino_dir / "pesos.pt"
    # `/url` y no `/download`: es el nombre real del endpoint. Y exige PLATFORM
    # OWNER —el bucket `ai-assets` lo pide en sus cuatro politicas (0045)—, asi que
    # este worker necesita una cuenta que lo sea. El medio del trabajo, en cambio,
    # es del tenant y le basta `perception:ingest`. Ver la cabecera de 0077.
    firma = api.get(f"/v1/ai/assets/{asset_id}/url")
    Api.descargar(firma["url"], destino)
    return destino


def _abrir_log(ruta: Path) -> None:
    """Manda `print` a un archivo ademas de a la consola, y con marca de tiempo.

    Un worker que lleva dias corriendo produce un registro donde «cogi el trabajo X»
    sin hora no sirve para nada: lo que se pregunta siempre es CUANDO dejo de
    funcionar.

    Se rota por tamaño —2 MB— porque esto corre indefinidamente y un log que crece sin
    limite acaba llenando el disco meses despues, cuando ya nadie recuerda que existe.
    """
    ruta.parent.mkdir(parents=True, exist_ok=True)
    if ruta.exists() and ruta.stat().st_size > 2 * 1024 * 1024:
        ruta.replace(ruta.with_suffix(ruta.suffix + ".1"))

    archivo = ruta.open("a", encoding="utf-8", buffering=1)
    original = sys.stdout

    class _Doble:
        """Escribe en los dos. `pythonw.exe` deja `sys.stdout` en None, y ahi el
        archivo es el unico destino — de ahi la comprobacion."""

        def write(self, texto: str) -> int:
            marcado = texto
            if texto.strip():
                marca = time.strftime("%Y-%m-%d %H:%M:%S")
                marcado = f"[{marca}] {texto}"
            archivo.write(marcado)
            if original is not None:
                # Se traga el fallo de la consola, NO el del archivo: si la consola
                # desaparece —pythonw, o una terminal cerrada— el registro debe seguir.
                # Al reves seria perder el log por un detalle cosmetico.
                with contextlib.suppress(ValueError, OSError):
                    original.write(texto)
            return len(texto)

        def flush(self) -> None:
            archivo.flush()
            if original is not None:
                with contextlib.suppress(ValueError, OSError):
                    original.flush()

    sys.stdout = _Doble()
    sys.stderr = sys.stdout


# ═══════════════════════════════════════════════════════════════════════════
def main() -> int:
    ap = argparse.ArgumentParser(description="Worker de inferencia de OLO_IA")
    ap.add_argument("--api", default="http://127.0.0.1:8000")
    ap.add_argument("--email", default="arojas@ologistics.com")
    ap.add_argument("--job", help="uuid del trabajo; sin esto coge el siguiente encolado")
    ap.add_argument("--listar", action="store_true", help="lista la cola y los workers")
    ap.add_argument(
        "--bucle",
        action="store_true",
        help="se queda esperando trabajo en vez de salir tras uno",
    )
    ap.add_argument("--espera", type=int, default=15, help="segundos entre sondeos en --bucle")
    ap.add_argument(
        "--seco",
        action="store_true",
        help="descarga y decodifica SIN correr modelo, y cierra el trabajo como fallido "
        "con el motivo. Para probar la fontaneria en una maquina sin GPU",
    )
    ap.add_argument(
        "--pesos",
        help="ruta a un checkpoint LOCAL, en vez de bajarlo del catalogo. Para la "
        "maquina que acaba de entrenar, o cuando el checkpoint no cabe en Storage",
    )
    ap.add_argument(
        "--clases",
        help="nombres de las clases separados por coma, EN EL ORDEN DE "
        "ENTRENAMIENTO. Solo hace falta con --pesos sobre un checkpoint que no "
        "esta en el registro: sin vocabulario, las detecciones salen como "
        "`clase_3` y el puente al WMS las rechaza",
    )
    ap.add_argument(
        "--segundos",
        type=int,
        help="corta un directo tras N segundos. Sin esto corre hasta Ctrl-C o hasta "
        "que el emisor pare",
    )
    ap.add_argument(
        "--trozos",
        default="auto",
        metavar="LADO|auto|no",
        help="analiza tambien por TROZOS de LADO pixeles, a resolucion nativa. Para "
        "objetos pequenos en material grande: el modelo redimensiona lo que le entra a "
        "736 px, asi que un fotograma 4K se reduce cinco veces y una etiqueta de 199 px "
        "acaba en 38 — a ese tamano el detector empieza a perderlas. CUESTA: un fotograma "
        "en 28 trozos son 28 pasadas del modelo, asi que el analisis tarda ese factor mas. "
        "Por omision `auto`: se miran seis fotogramas, se mide cuanto ocupan las etiquetas "
        "y se decide. `no` lo apaga; un numero fuerza ese lado",
    )
    ap.add_argument(
        "--lector-vision",
        action="store_true",
        help="respaldo de pago: cuando el codigo QR no decodifica Y el OCR tampoco "
        "lee (o lee un codigo de ubicacion incompleto), manda el recorte a un modelo "
        "con vision (la clave y el modelo de OLOBOT, en .env.local) antes de darlo "
        "por perdido. APAGADO por omision: cuesta dinero y tiempo de red por cada "
        "etiqueta que QR+OCR no resolvieron, y en un video con cientos de etiquetas "
        "eso son cientos de llamadas. El resumen de cuantas veces se uso, y con que "
        "acierto, sale al final de cada trabajo.",
    )
    ap.add_argument("--nombre", default=platform.node() or "worker")
    ap.add_argument(
        "--log",
        help="escribe la salida a este archivo ademas de a la consola. Hace falta para "
        "correr como servicio de Windows: la tarea programada usa `pythonw.exe`, que no "
        "abre consola —si abriera una, alguien la cerraria y mataria el worker— y "
        "entonces no hay nada que redirigir desde fuera.",
    )
    args = ap.parse_args()

    if args.log:
        _abrir_log(Path(args.log))

    pesos_local = Path(args.pesos) if args.pesos else None
    clases_manual = (
        [c.strip() for c in args.clases.split(",") if c.strip()] if args.clases else None
    )

    vision: ConfigVision | None = None
    if args.lector_vision:
        vision = _config_vision()
        if vision is None:
            print(
                "  AVISO: --lector-vision pedido pero no hay OLOBOT_API_KEY en "
                f"{ENV_LOCAL}. Se sigue solo con QR + OCR.",
                flush=True,
            )
        else:
            print(f"  lector de vision: activo ({vision.modelo})", flush=True)

    pw = SECRETS / "adminpw.txt"
    if not pw.exists():
        print(f"FALTA la contraseña en {pw}")
        return 2
    #  La sesion se renueva sola. La contraseña se queda aqui dentro y sirve de respaldo
    #  si el token de refresco deja de valer: un worker en `--bucle` tiene que sobrevivir a
    #  la caducidad de su propia sesion, que es de una hora.
    sesion = Sesion(args.api, args.email, pw.read_text(encoding="utf-8").strip())
    api = Api(args.api, sesion)

    if args.listar:
        cola = api.get("/v1/perception/jobs?limit=50")
        print(f"worker disponible segun la API: {cola['worker_available']}")
        registrados = api.get("/v1/perception/workers?kind=inference")
        print(f"workers registrados: {len(registrados['workers'])} · vivos: {registrados['alive']}")
        for w in registrados["workers"]:
            estado = "VIVO" if w["alive"] else f"muerto (hace {w['seconds_since']} s)"
            print(f"  {w['name']:20} {estado:24} {w['device'] or '-'}")
        print("\ntrabajos:")
        for j in cola["jobs"]:
            print(
                f"  {j['status']:10} {j['id']} · {j['name'][:30]:30} "
                f"· {j['media_kind']:5} · {j['detection_count']} detecciones"
            )
        if not cola["jobs"]:
            print("  (ninguno todavia)")
        return 0

    # ── Dependencias ───────────────────────────────────────────────────────
    if not _hay("cv2"):
        print(
            "\nFALTA `opencv-python`: sin el no se puede decodificar un video ni leer\n"
            "una imagen. NO se manda nada y los trabajos se quedan ENCOLADOS.\n"
            "  pip install opencv-python"
        )
        return 3
    if not args.seco and not _hay("rfdetr"):
        print(
            "\nFALTA `rfdetr`, asi que NO se analiza y el trabajo se queda ENCOLADO\n"
            "para una maquina que si pueda.\n"
            "  pip install rfdetr      (arrastra torch, ~2,5 GB)\n"
            "\nNo se mandan detecciones inventadas: «todavia no hay con que analizar» y\n"
            "«se analizo y esto se vio» no son lo mismo, y de la segunda alguien mueve\n"
            "mercancia.\n"
            "\nRF-DETR y no YOLO por licencia: ver la nota de `_cargar_modelo`."
        )
        return 3

    device = _dispositivo()
    latido = Latido(
        api,
        args.nombre,
        ["object-detection", "ocr", "detection-ocr", "ubicaciones"] if _hay("easyocr") else ["object-detection"],
        device,
    )
    fila = latido.latir_ahora()
    print(f"worker «{fila['name']}» registrado · {device} · v{VERSION}")
    latido.arrancar()

    #  El inventario del WMS en tiempo real (ver `wms_eflow.py`): solo en modo servicio
    #  (`--bucle`) y solo si esta PC alcanza la base del WMS.
    global _WMS
    if args.bucle:
        _WMS = _arrancar_wms(api)

    try:
        if args.job:
            trabajo = api.get(f"/v1/perception/jobs/{args.job}")
            return _procesar(
                api,
                trabajo,
                latido,
                seco=args.seco,
                local=pesos_local,
                clases_manual=clases_manual,
                max_segundos=args.segundos,
                trozos=_lado_de_trozo(args.trozos),
                vision=vision,
            )

        while True:
            """
            ── UN CORTE DE RED NO ES EL FIN DEL WORKER ───────────────────────────

            Sondear la cola falla si la API no está: se reinicia para desplegar, se corta
            el wifi del almacén, se cae un segundo. Medido hoy: al reiniciar la API, el
            worker respondió `URLError: WinError 10061 — el equipo de destino denegó la
            conexión` y se murió. Quedó igual que cuando le caducaba el token: un worker
            que no está, una cola que no avanza y nadie enterado.

            Con `--bucle` eso pasa a ser un aviso y un reintento. Sin `--bucle` sigue
            siendo un error que sale por la puerta: quien pide UNA pasada quiere saber que
            no se pudo hacer, no que se está reintentando en segundo plano.
            """
            try:
                #  `include_live`: este worker SI sabe leer directos del servidor de
                #  video. Los workers viejos no lo piden y el backend no se los da.
                cola = api.get("/v1/perception/jobs?status=queued&limit=1&include_live=true")
            except (OSError, RuntimeError) as exc:
                if not args.bucle:
                    raise
                print(
                    f"la API no responde ({type(exc).__name__}); reintento en "
                    f"{args.espera} s",
                    flush=True,
                )
                time.sleep(args.espera)
                continue

            if cola["jobs"]:
                job = api.get(f"/v1/perception/jobs/{cola['jobs'][0]['id']}")
                try:
                    codigo = _procesar(
                        api,
                        job,
                        latido,
                        seco=args.seco,
                        local=pesos_local,
                        clases_manual=clases_manual,
                        max_segundos=args.segundos,
                        trozos=_lado_de_trozo(args.trozos),
                        vision=vision,
                    )
                except Exception as exc:
                    #  UN trabajo que falla NO debe tumbar el worker. Antes solo el sondeo
                    #  de la cola estaba protegido; un error dentro de `_procesar` —p. ej.
                    #  un HTTP 422 al pasar un directo a `running`— subia hasta `main` y
                    #  mataba el bucle (vuelo del 3/12: el worker quedo muerto tras un 422,
                    #  y ningun directo posterior se analizo). `KeyboardInterrupt` es
                    #  BaseException, no Exception, asi que Ctrl-C sigue cerrando limpio.
                    if not args.bucle:
                        raise
                    print(
                        f"el trabajo {job['id']} fallo ({type(exc).__name__}: {exc}); "
                        "lo marco fallido y sigo con el siguiente",
                        flush=True,
                    )
                    #  Que no se quede colgado en 'running'/'queued' y vuelva a salir en la
                    #  cola en un bucle de fallos. Best-effort: si ya cerro, el 422 de
                    #  'failed'->'failed' se ignora aqui.
                    with contextlib.suppress(Exception):
                        api.post(
                            f"/v1/perception/jobs/{job['id']}/status",
                            {"to_status": "failed",
                             "reason": f"{type(exc).__name__}: {exc}"[:500]},
                        )
                    latido.en_trabajo(None)
                    time.sleep(args.espera)
                    continue
                if not args.bucle:
                    return codigo
            else:
                if not args.bucle:
                    print("no hay ningun trabajo encolado")
                    return 0
                print(f"cola vacia · esperando {args.espera} s", flush=True)
                time.sleep(args.espera)
    except KeyboardInterrupt:
        print("\ninterrumpido")
        return 130
    finally:
        latido.detener()


if __name__ == "__main__":
    sys.exit(main())
