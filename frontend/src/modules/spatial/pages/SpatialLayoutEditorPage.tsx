/**
 * EDITOR DE PLANO — donde se carga la imagen del almacen y se sitan los racks.
 *
 * ─────────────────────────────────────────────────────────────────────────────
 * POR QUE EXISTE ESTA PAGINA
 *
 * El editor estaba construido —store con historial, calibracion, snap, canvas,
 * inspector, cargador de plano— y NO estaba montado en ninguna ruta. El panel del
 * explorador decia «se configura desde el editor de plano» y no habia forma de
 * llegar a el: los 347 racks del catalogo no se podian situar porque faltaba la
 * puerta, no el editor.
 *
 * ── QUE ES Y QUE NO ES ──────────────────────────────────────────────────────
 *
 * ES una base VISUAL, local a este navegador (`localStorage`, una clave por
 * almacen). Sirve para colocar los racks sobre una imagen y calibrar cuantos
 * pixeles son un metro.
 *
 * NO ES el levantamiento metrico. `world_position` sigue NULL en la base y el
 * backend seguira respondiendo `with_world_geometry: 0`: lo que se dibuja aqui no
 * se convierte en geometria del dominio ni lo ve otro usuario. Eso llegara con el
 * importador CAD. Decirlo en pantalla es parte del diseño, no un descargo.
 * ─────────────────────────────────────────────────────────────────────────────
 */

import { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import {
  ArrowLeft,
  HardDriveDownload,
  Info,
  PanelLeftClose,
  PanelLeftOpen,
  PanelRightClose,
  PanelRightOpen,
  Trash2,
} from 'lucide-react';

//  `lazy` y no un import normal: es lo que saca `three` del paquete de arranque. Con un
//  import directo, los 150 KB del motor los pagarian todas las pantallas.
//  Con `importarConRecarga`: tras un deploy, una pestaña vieja pedia un archivo que ya no
//  existe y el 3D+ se quedaba cargando para siempre (27/11). Ver `lib/recargaTrasDeploy`.
const Almacen3DEditor = lazy(() =>
  importarConRecarga(() => import('../webgl/Almacen3DEditor')).then((m) => ({
    default: m.Almacen3DEditor,
  })),
);

import { importarConRecarga } from '../../../lib/recargaTrasDeploy';
import { PanelDeFiguras } from '../components/PanelDeFiguras';
import { PanelDeRecorridos } from '../simulacion/PanelDeRecorridos';
import { componerEscena } from '../cluster3d/escena';
import { useSessionStore } from '../../../auth/sessionStore';
import { Panel } from '../../../design/foundation/Panel';
import {
  BotonExpandir,
  CLASES_EXPANDIDO,
  useExpansion,
} from '../../../design/foundation/Expandible';
import { Modal } from '../../../design/foundation/Modal';
import { Button } from '../../../design/primitives/Button';
import { cn } from '../../../design/utils/cn';
import { CanvasHost } from '../../../shell/CanvasHost';
import { repartir, useAnchoDisponible } from '../../../design/utils/useAnchoDisponible';

import { WarehousePicker, useResolvedWarehouse } from '../components/WarehousePicker';
import { QueryError, SpatialError } from '../components/errors/SpatialError';
import {
  AlinearPanel,
  Cluster3DEditor,
  EditorLayerPanel,
  EditorToolbar,
  GuiaDeArranque,
  LayoutEditorCanvas,
  PanelPublicar,
  PlanLoader,
  RackInspector,
  UnpositionedRacks,
} from '../editor/components/index';
import { useEditorStore } from '../editor/store';
import type { LayoutDraft } from '../editor/types';
import { useEditorKeyboard } from '../editor/useEditorKeyboard';
import {
  useFloorPlanCompleto,
  useCoberturaInspeccion,
  useInspeccion,
  useMedidas,
  useOcupacionPorRack,
  useWarehouses,
} from '../services/useSpatial';
import { useLayoutRemoto, useLayoutRepo } from '../services/SpatialProvider';
import type { LayoutStatus } from '../repositories/LayoutRepository';
import type { InspeccionDeRack } from '../cluster3d/escena';
import type { SlotLeido } from '../inspection';
import type { FloorPlanCell } from '../types/index';

//  Vacío ESTABLE: un `?? []` en línea es un array nuevo en cada render y el 3D+ lo toma
//  como plano distinto y reconstruye la escena WebGL entera (renderer, mapa de entorno,
//  sombreadores y decenas de miles de piezas).
const SIN_CELDAS: FloorPlanCell[] = [];

export function SpatialLayoutEditorPage() {
  const persistedWarehouseId = useSessionStore((s) => s.activeWarehouseId);
  const setActiveWarehouse = useSessionStore((s) => s.setActiveWarehouse);
  const layoutRepo = useLayoutRepo();
  const remoto = useLayoutRemoto();
  //  El primer autoguardado tras CARGAR no es un cambio de la persona: no marca «sin guardar».
  const recienCargado = useRef(true);

  const warehouses = useWarehouses();
  const warehouseId = useResolvedWarehouse(
    warehouses.data,
    persistedWarehouseId,
    setActiveWarehouse,
  );

  // El catalogo agregado COMPLETO: una fila por rack, todas las paginas. Con la
  // version paginada el editor solo conoceria 200 de los 348 y los otros 148 no
  // se podrian situar sin que la pantalla lo dijera.
  const floorPlan = useFloorPlanCompleto(warehouseId);

  // Ocupacion para la capa de mapa de calor, indexada por CODIGO de rack: es la
  // clave con la que el editor identifica un rack, y traducir a uuid obligaria a
  // cruzar el catalogo solo para colorear. Si no hay foto del WMS el mapa llega
  // vacio y la capa se deshabilita explicandolo, en vez de pintar todo de gris.
  const ocupacionConsulta = useOcupacionPorRack(warehouseId);
  //  Lo que la camara encontro, por rack. Aqui y no solo en el explorador porque el
  //  explorador lee el layout PUBLICADO, y mientras se monta el plano el borrador es local
  //  a este navegador: sin esto, para ver lo observado sobre el plano habria que publicar.
  //  Las medidas REALES, si alguien las tomó. Deciden con qué tamaño nace un rack y qué
  //  ofrece el botón «medidas de su estructura». Sin ellas, el visor usa sus convenciones.
  const medidas = useMedidas(warehouseId);

  const cobertura = useCoberturaInspeccion(warehouseId);
  //  Y los huecos leidos uno a uno, para que al ampliar se pinten las celdas igual que en
  //  el plano del explorador. Es la MISMA consulta y el mismo vocabulario de color: si un
  //  hueco fuera ambar levantando el modelo y gris consultandolo, el color dejaria de ser
  //  informacion.
  const slotsConsulta = useInspeccion(warehouseId);
  const slotsPorRack = useMemo(() => {
    const m = new Map<string, SlotLeido[]>();
    for (const s of slotsConsulta.data ?? []) {
      if (!s.rackId) continue;
      const lista = m.get(s.rackId);
      if (lista) lista.push(s);
      else m.set(s.rackId, [s]);
    }
    return m;
  }, [slotsConsulta.data]);
  const inspeccionPorRack = useMemo(() => {
    const m = new Map<string, InspeccionDeRack>();
    for (const r of cobertura.data?.racks ?? []) {
      m.set(r.rackId, {
        huecos: r.locations,
        vistos: r.inspected,
        discrepan: r.mismatched,
        ultima: r.lastSeenAt,
      });
    }
    return m;
  }, [cobertura.data]);
  const ocupacionPorCodigo = useMemo(() => {
    const m = new Map<string, number | null>();
    for (const r of ocupacionConsulta.data?.racks ?? []) m.set(r.rack_code, r.occupancy_pct);
    return m;
  }, [ocupacionConsulta.data]);

  const {
    loadDraft, saveDraft, discardDraft, exportJson, importJson, resetEditor,
    plan, racks, calibration, reference, layers, viewDimension,
  } = useEditorStore();
  useEditorKeyboard();

  //  `?vista=3dmas` (no «3d+»: en una URL el + es un espacio) abre directo el 3D+ (el boton «Ver en 3D+» del Mapa del almacen). Se
  //  aplica DESPUES de cargar el borrador (ver abajo): el borrador trae su propia vista y
  //  la pisaba.
  const [busqueda] = useSearchParams();
  const pidio3dMas = busqueda.get('vista') === '3dmas';

  const [estado, setEstado] = useState<LayoutStatus | null>(null);
  const [errorImport, setErrorImport] = useState<string | null>(null);
  const importRef = useRef<HTMLInputElement>(null);

  /*
    ── DONDE CAE UNA FIGURA NUEVA ──────────────────────────────────────────────

    En el centro de lo colocado, en METROS. No en el origen del plano: el origen puede
    quedar a cuarenta metros de los racks, y una figura que aparece fuera de la pantalla se
    lee como «no funcionó».

    `null` cuando no hay ningún rack colocado. Entonces el panel la pone en el origen, que
    es lo único que se puede saber, en vez de inventar un centro.
  */
  //  Donde va el marcador del recorrido, y que hueco esta elegido para añadirlo como parada.
  //  Los dos viven aqui porque los comparten el panel y el visor, que son hermanos.
  const [posicionRecorrido, setPosicionRecorrido] = useState<{ x: number; y: number } | null>(
    null,
  );
  const [rumboRecorrido, setRumboRecorrido] = useState<number | null>(null);
  const [figuraDelRecorrido, setFiguraDelRecorrido] = useState<{
    glbUrl: string;
    escala: number;
  } | null>(null);
  const [huecoElegido, setHuecoElegido] = useState<{
    locationId: string;
    code: string | null;
  } | null>(null);

  /*
    La escena en METROS, compuesta igual que en el visor. La necesita el panel de recorridos
    para situar cada parada: sin ella no puede saber donde cae `RCL47-C018-N01-2`.

    Se compone AQUI y no dentro del panel porque el visor ya la compone, y tenerla dos veces
    haria que una parada pudiera caer en un sitio distinto del que se dibuja.
  */
  const escenaWebgl = useMemo(
    () =>
      componerEscena(
        racks,
        calibration.pixelsPerMeter,
        reference.origin,
        floorPlan.data?.items ?? SIN_CELDAS,
        new Map(),
      ),
    [racks, calibration.pixelsPerMeter, reference.origin, floorPlan.data?.items],
  );

  const centroDelPlano = useMemo(() => {
    if (racks.length === 0) return null;
    const ppm = calibration.pixelsPerMeter || 1;
    let sx = 0;
    let sy = 0;
    for (const r of racks) {
      sx += (r.x - reference.origin.x) / ppm;
      sy += (r.y - reference.origin.y) / ppm;
    }
    return { x: sx / racks.length, y: sy / racks.length };
  }, [racks, calibration.pixelsPerMeter, reference.origin]);

  // Se expande el area de trabajo COMPLETA —barra de herramientas, plano, lienzo
  // e inspector—, no solo el lienzo. Situar racks a pantalla completa sin poder
  // rotar, ajustar medidas ni guardar no serviria de nada: lo que sobra es el
  // marco de la aplicacion, no los controles.
  const exp = useExpansion();

  /**
   * Columnas abiertas o cerradas POR DECISION del operador.
   *
   * Se guarda aparte de lo que decide el reparto: si la ventana crece, una columna que
   * se colapso por falta de sitio debe volver a abrirse sola, y una que el operador
   * cerro a proposito debe seguir cerrada. Con un solo booleano las dos cosas se
   * confunden y el panel reaparece cada vez que se maximiza la ventana.
   */
  const [izqAbierta, setIzqAbierta] = useState(true);
  const [derAbierta, setDerAbierta] = useState(true);

  const { ref: filaRef, ancho: anchoFila } = useAnchoDisponible<HTMLDivElement>();
  const reparto = repartir(anchoFila, {
    izquierda: izqAbierta ? 300 : 0,
    derecha: derAbierta ? 320 : 0,
    // El lienzo del plano necesita mas que una tabla: por debajo de 420 px no cabe el
    // ancho de una nave con sus etiquetas, y colocar racks a ciegas no es colocar.
    minCentro: 420,
    anchoColapsado: 32,
    extra: 24,
  });

  // El borrador se carga UNA VEZ por almacen. `resetEditor` antes de cargar es
  // obligatorio: sin el, cambiar de almacen dejaria los racks del anterior sobre
  // el plano del nuevo, que es la forma mas silenciosa de mentir en esta pantalla.
  const cargadoDe = useRef<string | null>(null);
  useEffect(() => {
    if (!warehouseId || cargadoDe.current === warehouseId) return;
    recienCargado.current = true;
    resetEditor();
    loadDraft(warehouseId);
    if (pidio3dMas) useEditorStore.getState().setViewDimension('webgl');
    cargadoDe.current = warehouseId;
    setEstado(layoutRepo.getStatus(warehouseId));

    /*
      ── LO GUARDADO EN EL SERVIDOR ES EL MODELO (27/11) ─────────────────────────

      Pedido: «no quiero cargar planos ni nada; guardar y ese es el que queda, como en
      el simulador». Antes el editor abria el borrador de ESTE navegador y lo del
      servidor habia que traerlo a mano («Publicado → abrir»): un navegador nuevo veia
      el 3D+ vacio. Ahora se abre lo guardado en el servidor; solo se respeta el
      borrador local si es MAS NUEVO (cambios hechos aqui y aun sin guardar).
    */
    const local = layoutRepo.load(warehouseId);
    const id = warehouseId;
    void remoto
      .abrir(id, useEditorStore.getState().buildDraft(id))
      .then((servidor) => {
        if (!servidor || cargadoDe.current !== id) return;
        //  El SERVIDOR manda siempre: «guardar y ese es el que queda». Si este navegador
        //  tenia cambios mas nuevos sin guardar, no se aplican solos (un borrador local
        //  vacio o roto dejaba el 3D+ sin racks, 27/11): se ofrecen para recuperarlos.
        const localMasNuevo =
          local != null && local.racks.length > 0 && local.updatedAt > servidor.updatedAt;
        setBorradorLocalApartado(localMasNuevo ? local : null);
        recienCargado.current = true;
        useEditorStore.getState().applyDraft(servidor);
        if (pidio3dMas) useEditorStore.getState().setViewDimension('webgl');
        setGuardadoEnServidor(servidor.updatedAt);
      })
      .catch(() => {
        //  Sin servidor se trabaja con el borrador local, como antes.
      });
  }, [warehouseId, loadDraft, resetEditor, layoutRepo, pidio3dMas, remoto]);

  //  GUARDAR = queda en el SERVIDOR, para todos los navegadores y para el 3D+ (27/11).
  //  Lo que antes era «publicar». El borrador local se sigue guardando solo cada pocos
  //  segundos (abajo) para no perder trabajo si se cierra la pestaña sin guardar.
  const codigoARackId = useMemo(() => {
    const m = new Map<string, string>();
    for (const c of floorPlan.data?.items ?? SIN_CELDAS) m.set(c.rackCode, c.rackId);
    return m;
  }, [floorPlan.data?.items]);
  const [guardadoEnServidor, setGuardadoEnServidor] = useState<string | null>(null);
  const [guardandoServidor, setGuardandoServidor] = useState(false);
  const [errorServidor, setErrorServidor] = useState<string | null>(null);
  const [pendienteDeGuardar, setPendienteDeGuardar] = useState(false);
  //  Cambios de este navegador mas nuevos que lo guardado, apartados (ver la carga).
  const [borradorLocalApartado, setBorradorLocalApartado] = useState<LayoutDraft | null>(null);
  const recuperarLocal = useCallback(() => {
    if (!borradorLocalApartado) return;
    useEditorStore.getState().applyDraft(borradorLocalApartado);
    setBorradorLocalApartado(null);
    setPendienteDeGuardar(true);
  }, [borradorLocalApartado]);
  const guardar = useCallback(() => {
    if (!warehouseId) return;
    saveDraft(warehouseId);
    setEstado(layoutRepo.getStatus(warehouseId));
    setGuardandoServidor(true);
    setErrorServidor(null);
    void remoto
      .publicar(warehouseId, useEditorStore.getState().buildDraft(warehouseId), codigoARackId)
      .then((res) => {
        setGuardadoEnServidor(new Date().toISOString());
        setPendienteDeGuardar(false);
        if (res.excluidos.length > 0) {
          setErrorServidor(
            `Guardado, pero ${res.excluidos.length} rack(s) no estan en el catalogo y quedaron fuera.`,
          );
        }
      })
      .catch((e: unknown) => {
        setErrorServidor(e instanceof Error ? e.message : 'No se pudo guardar en el servidor.');
      })
      .finally(() => setGuardandoServidor(false));
  }, [warehouseId, saveDraft, layoutRepo, remoto, codigoARackId]);

  const descartar = useCallback(() => {
    if (!warehouseId) return;
    discardDraft(warehouseId);
    setEstado(layoutRepo.getStatus(warehouseId));
  }, [warehouseId, discardDraft, layoutRepo]);

  const exportar = useCallback(() => {
    const json = exportJson();
    const url = URL.createObjectURL(new Blob([json], { type: 'application/json' }));
    const a = document.createElement('a');
    a.href = url;
    a.download = `layout-${warehouseId ?? 'almacen'}.json`;
    a.click();
    URL.revokeObjectURL(url);
  }, [exportJson, warehouseId]);

  const importar = useCallback(
    async (file: File) => {
      if (!warehouseId) return;
      const ok = importJson(await file.text(), warehouseId);
      setEstado(layoutRepo.getStatus(warehouseId));
      // Modal del sistema y no `window.alert`: el del navegador bloquea el hilo
      // —congelando el lienzo— y en algunos navegadores se puede silenciar, con lo
      // que la importacion fallaria sin decir nada.
      if (!ok) setErrorImport(file.name);
    },
    [importJson, warehouseId, layoutRepo],
  );

  /**
   * GUARDADO AUTOMATICO.
   *
   * Antes solo se guardaba al pulsar «Guardar», y ese boton solo aparece en modo
   * edicion: se podia colocar veinte racks, cambiar de pantalla y perderlo todo
   * sin un solo aviso. Un editor que pierde trabajo por no haber pulsado un boton
   * esta roto, no incompleto.
   *
   * 900 ms de espera tras el ultimo cambio: arrastrar un rack dispara decenas de
   * actualizaciones por segundo y serializar el borrador —con la imagen en base64—
   * en cada una haria el arrastre a saltos.
   */
  const [guardando, setGuardando] = useState(false);
  useEffect(() => {
    if (!warehouseId || cargadoDe.current !== warehouseId) return;
    setGuardando(true);
    const t = window.setTimeout(() => {
      saveDraft(warehouseId);
      setEstado(layoutRepo.getStatus(warehouseId));
      setGuardando(false);
      //  Dentro del temporizador: cargar un modelo dispara VARIAS actualizaciones
      //  seguidas y solo la rafaga entera cuenta como una. Fuera, la segunda marcaba
      //  «sin guardar» recien abierto.
      if (recienCargado.current) recienCargado.current = false;
      else setPendienteDeGuardar(true);
    }, 900);
    return () => window.clearTimeout(t);
  }, [warehouseId, racks, plan, calibration, reference, layers, saveDraft, layoutRepo]);

  // ── Puertas ───────────────────────────────────────────────────────────────

  if (warehouses.isError) {
    return (
      <Marco>
        <QueryError error={warehouses.error} onRetry={() => void warehouses.refetch()} />
      </Marco>
    );
  }

  if (!warehouseId) {
    return (
      <Marco
        selector={
          <WarehousePicker
            warehouses={warehouses.data ?? []}
            activeId={null}
            onChange={(id) => setActiveWarehouse(id || null)}
            loading={warehouses.isLoading}
          />
        }
      >
        <Panel level="work" radius="lg" pad="lg" className="text-center">
          <p className="t-body py-8 text-[var(--text-secondary)]">
            Elige el almacen cuyo plano quieres configurar.
          </p>
        </Panel>
      </Marco>
    );
  }

  const almacen = warehouses.data?.find((w) => w.id === warehouseId);
  if (almacen && !almacen.hasCatalog) {
    return (
      <Marco
        selector={
          <WarehousePicker
            warehouses={warehouses.data ?? []}
            activeId={warehouseId}
            onChange={(id) => setActiveWarehouse(id || null)}
            loading={warehouses.isLoading}
          />
        }
      >
        <SpatialError
          kind="no-catalog"
          message={
            `El almacen ${almacen.code} no tiene catalogo espacial importado, asi que no ` +
            'hay racks que situar. Importa el catalogo antes de configurar el plano.'
          }
        />
      </Marco>
    );
  }

  return (
    <Marco
      selector={
        <WarehousePicker
          warehouses={warehouses.data ?? []}
          activeId={warehouseId}
          onChange={(id) => setActiveWarehouse(id || null)}
          loading={warehouses.isLoading}
        />
      }
    >
      {/* La guia de arranque solo con el almacen VACIO: con un modelo guardado sobra. */}
      {racks.length === 0 && <GuiaDeArranque warehouseId={warehouseId} />}

      <div
        ref={exp.ref}
        className={cn(
          exp.expandido ? CLASES_EXPANDIDO : 'flex min-h-0 flex-1 flex-col gap-3',
        )}
      >
        <div className="flex shrink-0 items-center gap-2">
          {/* `min-w-0 flex-1`: la barra tiene scroll horizontal propio y sin esto
              empujaria al boton fuera de la pantalla en lugar de desplazarse. */}
          <div className="min-w-0 flex-1">
            <EditorToolbar
              onSave={guardar}
              onExport={exportar}
              onImport={() => importRef.current?.click()}
              //  El catalogo lo necesita REPETIR: asi cada copia toma un rack real que
              //  todavia no esta en el plano en vez de dejar el codigo por teclear.
              catalogo={floorPlan.data?.items ?? SIN_CELDAS}
              medidas={medidas.data ?? []}
            />
            {/* El estado del guardado, en una linea y en palabras: lo unico que hay que
                saber es si lo que se ve ya quedo guardado o no. */}
            <p
              className={cn(
                't-mono-xs mt-1 px-1',
                errorServidor
                  ? 'text-[var(--text-warn)]'
                  : pendienteDeGuardar
                    ? 'text-[var(--text-warn)]'
                    : 'text-[var(--text-faint)]',
              )}
            >
              {guardandoServidor
                ? 'Guardando…'
                : errorServidor
                  ? errorServidor
                  : pendienteDeGuardar
                    ? 'Hay cambios sin guardar · pulsa Guardar para que queden'
                    : guardadoEnServidor
                      ? `Guardado · ${formatFecha(guardadoEnServidor)} · es el modelo que ve todo el equipo`
                      : racks.length === 0
                        ? 'Almacén sin modelo guardado todavía'
                        : 'Cargando el modelo guardado…'}
            </p>
            {/*
              Almacen SIN modelo: se dice CUAL y se ofrece cambiar. El navegador recuerda el
              ultimo almacen elegido, y si era uno sin plano (WH-002) el 3D+ salia vacio sin
              explicar por que (2/12: en localhost se veia y en produccion no).
            */}
            {racks.length === 0 && !guardadoEnServidor && (
              <p className="t-mono-xs flex flex-wrap items-center gap-2 px-1 text-[var(--text-warn)]">
                <span>
                  «{almacen?.name ?? 'Este almacén'}» no tiene modelo guardado, por eso el 3D+ sale
                  vacío.
                </span>
                {(warehouses.data ?? [])
                  .filter((w) => w.id !== warehouseId)
                  .map((w) => (
                    <button
                      key={w.id}
                      type="button"
                      onClick={() => setActiveWarehouse(w.id)}
                      className="rounded-[var(--radius-sm)] px-2 py-0.5 text-[var(--text-accent)] [background:var(--glass-1)] hover:[background:var(--glass-2)]"
                    >
                      Ver {w.name}
                    </button>
                  ))}
              </p>
            )}
            {borradorLocalApartado && (
              <p className="t-mono-xs px-1 text-[var(--text-faint)]">
                Este navegador tenía cambios sin guardar ({borradorLocalApartado.racks.length}{' '}
                racks, {formatFecha(borradorLocalApartado.updatedAt)}).{' '}
                <button
                  type="button"
                  onClick={recuperarLocal}
                  className="text-[var(--text-accent)] underline"
                >
                  Recuperarlos
                </button>
              </p>
            )}
          </div>
          <BotonExpandir expandido={exp.expandido} onClick={exp.alternar} />
        </div>
        <input
          ref={importRef}
          type="file"
          accept=".json,application/json"
          className="hidden"
          onChange={(e) => {
            const f = e.target.files?.[0];
            if (f) void importar(f);
            e.target.value = '';
          }}
        />

        {/*
          EL ANCHO DE LAS COLUMNAS SE ACOTA AL ESPACIO QUE HAY.
          
          Antes eran 300 y 320 px con `shrink-0`, sin comprobar si cabian. Con una
          ventana de 910 px CSS —un portatil de 1.366 con el escalado de Windows al
          150 %— esos 620 px dejaban al lienzo con 240: el plano no se podia trabajar y
          la columna derecha se salia del contenedor, que la recorta. Sin desborde de
          pagina, asi que nada avisaba.
          
          El reparto reserva el minimo del lienzo, encoge las dos columnas a la vez y,
          si no hay sitio, las colapsa: primero el inspector —es contextual— y despues
          el plano. Colapsadas dejan su boton; encogidas a 90 px serian texto cortado.
        */}
        <div ref={filaRef} className="flex min-h-0 flex-1 gap-3">
          {/* Izquierda: plano, capas y lo que falta por situar */}
          {reparto.izquierda === 0 ? (
            <BotonColumna
              lado="izquierda"
              etiqueta="Plano, capas y racks sin posicionar"
              forzado={reparto.izquierdaForzada}
              onClick={() => setIzqAbierta(true)}
            />
          ) : (
          <div
            className="flex shrink-0 flex-col gap-5 overflow-y-auto"
            style={{ width: reparto.izquierda }}
          >
            <div className="flex items-center justify-end">
              <button
                type="button"
                onClick={() => setIzqAbierta(false)}
                title="Ocultar esta columna"
                aria-label="Ocultar la columna del plano"
                className="flex size-6 items-center justify-center rounded-[var(--radius-xs)] text-[var(--icon-muted)] transition-colors hover:text-[var(--icon-accent)] hover:[background:var(--glass-1)]"
              >
                <PanelLeftClose strokeWidth={1.5} className="size-3.5" />
              </button>
            </div>
            <PlanLoader />
            {/*  ── LAS FIGURAS, ANTES DE LAS CAPAS ─────────────────────────────
                 Solo tienen sentido con el motor 3D delante: en planta y en axonométrico no
                 se pueden dibujar mallas, así que se enseñan donde se van a ver.

                 Y van AQUI y no debajo de «capas» porque la lista de capas es larga: puesto
                 después, el panel caía fuera de la pantalla y había que buscarlo
                 desplazándose. Se vio en una captura. Subir una figura es una acción; las
                 capas son interruptores, y las acciones van primero. */}
            {viewDimension === 'webgl' && (
              <>
                <PanelDeFiguras warehouseId={warehouseId} centro={centroDelPlano} />
                {/*  Los recorridos, debajo de las figuras: primero se pone quien anda y
                     despues por donde. El panel lleva el reloj y le dice al visor donde
                     esta el marcador, para que el numero y la animacion salgan del MISMO
                     calculo. */}
                <PanelDeRecorridos
                  warehouseId={warehouseId}
                  escena={escenaWebgl}
                  huecoElegido={huecoElegido}
                  onInstante={(pos, rumbo, figura) => {
                    setPosicionRecorrido(pos);
                    setRumboRecorrido(rumbo);
                    setFiguraDelRecorrido(figura);
                  }}
                />
              </>
            )}
            <EditorLayerPanel racksConOcupacion={ocupacionPorCodigo.size} />
            {floorPlan.isError ? (
              <QueryError
                error={floorPlan.error}
                onRetry={() => void floorPlan.refetch()}
                compact
              />
            ) : (
              <>
                <UnpositionedRacks
                allRacks={floorPlan.data?.items ?? SIN_CELDAS}
                medidas={medidas.data ?? []}
              />
                {floorPlan.data?.truncado && (
                  <p className="t-mono-xs text-[var(--text-warn)]">
                    Se alcanzo el tope de 4.000 racks: la lista esta incompleta.
                  </p>
                )}
              </>
            )}
          </div>

          )}

          {/* Centro: el lienzo. Uno o el otro, no los dos: son la misma escena
              mirada de dos maneras, y ponerlos lado a lado en el espacio que queda
              dejaria los dos demasiado pequeños para trabajar. El conmutador esta
              en la paleta, arriba a la izquierda. */}
          {viewDimension === 'webgl' ? (
            /*  En diferido, y con un aviso mientras llega: `three` son unos 150 KB
                comprimidos y cargarlos al arrancar haria mas lenta la entrada a TODAS las
                pantallas por una vista que se abre a proposito. */
            <Suspense
              fallback={
                <div className="flex min-h-0 flex-1 items-center justify-center">
                  <span className="t-mono-xs animate-pulse text-[var(--text-faint)]">
                    Cargando el motor 3D…
                  </span>
                </div>
              }
            >
              <Almacen3DEditor
                catalogo={floorPlan.data?.items ?? SIN_CELDAS}
                slots={slotsPorRack}
                warehouseId={warehouseId}
                posicionRecorrido={posicionRecorrido}
                rumboRecorrido={rumboRecorrido}
                figuraDelRecorrido={figuraDelRecorrido}
                onAbrirHueco={(s) =>
                  //  Pinchar un hueco en el plano lo deja ELEGIDO para poder añadirlo como
                  //  parada. Es el gesto que une el modelado con la simulación.
                  setHuecoElegido({ locationId: s.locationId, code: s.locationCode })
                }
                className="min-h-0 flex-1"
              />
            </Suspense>
          ) : viewDimension === '3d' ? (
            <Cluster3DEditor
              catalogo={floorPlan.data?.items ?? SIN_CELDAS}
              inspeccion={inspeccionPorRack}
              slots={slotsPorRack}
              className="min-h-0 flex-1"
            />
          ) : (
            <LayoutEditorCanvas className="min-h-0 flex-1" ocupacion={ocupacionPorCodigo} />
          )}

          {/* Derecha: propiedades del rack y estado del borrador */}
          {reparto.derecha === 0 ? (
            <BotonColumna
              lado="derecha"
              etiqueta="Inspector, borrador y publicacion"
              forzado={reparto.derechaForzada}
              onClick={() => setDerAbierta(true)}
            />
          ) : (
          <div
            className="flex shrink-0 flex-col gap-5 overflow-y-auto"
            style={{ width: reparto.derecha }}
          >
            <div className="flex items-center justify-start">
              <button
                type="button"
                onClick={() => setDerAbierta(false)}
                title="Ocultar esta columna"
                aria-label="Ocultar la columna del inspector"
                className="flex size-6 items-center justify-center rounded-[var(--radius-xs)] text-[var(--icon-muted)] transition-colors hover:text-[var(--icon-accent)] hover:[background:var(--glass-1)]"
              >
                <PanelRightClose strokeWidth={1.5} className="size-3.5" />
              </button>
            </div>
            {/* Con dos o mas racks, este panel sustituye al inspector: son dos
                modos de trabajo distintos y mezclarlos confunde lo que se edita. */}
            <AlinearPanel />
            {/* El catalogo hace falta para poder devolverle a un rack las medidas de su
                estructura: cuantos cuerpos y niveles tiene. */}
            <RackInspector
              catalogo={floorPlan.data?.items ?? SIN_CELDAS}
              medidas={medidas.data ?? []}
            />
            {/* Lo técnico (borrador local, publicado, retirar) queda plegado: para el dia a
                dia basta con Guardar y la linea de estado de arriba. */}
            <details className="rounded-[var(--radius-sm)] px-1">
              <summary className="t-mono-xs cursor-pointer py-1 text-[var(--text-faint)]">
                Opciones avanzadas
              </summary>
            <EstadoBorrador
              estado={estado}
              hayPlano={plan != null}
              racksSituados={racks.length}
              racksTotales={floorPlan.data?.total ?? null}
              guardando={guardando}
              onDescartar={descartar}
            />
            {/* Publicar va DEBAJO del borrador y no en la paleta a proposito: se
                lee «esto es mi borrador» y luego «esto es lo que ve el equipo»,
                que es el orden en el que ocurre. En la paleta, junto a guardar y
                exportar, los dos botones parecerian dos formas de lo mismo. */}
            <PanelPublicar
              warehouseId={warehouseId}
              warehouseCode={almacen?.code ?? warehouseId.slice(0, 8)}
              catalogo={floorPlan.data?.items ?? SIN_CELDAS}
              onAbrirPublicado={guardar}
            />
            {/* Borra SOLO los datos del plano que guarda este navegador (borradores) y
                recarga: el modelo guardado en el servidor no se toca. */}
            <button
              type="button"
              className="t-mono-xs mt-2 text-[var(--text-warn)] underline"
              onClick={() => {
                if (!window.confirm('¿Borrar los datos del plano guardados en ESTE navegador y recargar? El modelo guardado en el servidor no se toca.')) return;
                try {
                  for (const k of Object.keys(localStorage)) {
                    if (k.startsWith('olo.spatial.') || k.startsWith('olo.layout')) localStorage.removeItem(k);
                  }
                } catch {
                  /* sin localStorage no hay nada que borrar */
                }
                window.location.reload();
              }}
            >
              Restablecer este navegador
            </button>
            </details>
          </div>
          )}
        </div>

        <Modal
          abierto={errorImport !== null}
          titulo="No se pudo importar el layout"
          descripcion={
            errorImport
              ? `«${errorImport}» no es un layout de este editor. Se espera un JSON de version 1 con una lista de racks — el que produce el boton de exportar.`
              : undefined
          }
          onCerrar={() => setErrorImport(null)}
          acciones={
            <Button variant="secondary" size="xs" onClick={() => setErrorImport(null)}>
              Entendido
            </Button>
          }
        />
      </div>
    </Marco>
  );
}

/** Cabecera comun: titulo, vuelta al explorador y selector de almacen. */
function Marco({
  children,
  selector,
}: {
  children: React.ReactNode;
  selector?: React.ReactNode;
}) {
  return (
    <CanvasHost mode="immersive">
      <div className="flex h-[calc(100dvh-var(--topbar-height))] flex-col gap-3 px-[var(--canvas-pad-x)] pb-4 pt-2">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div className="flex items-center gap-3">
            <Link
              to="/spatial"
              className="flex items-center gap-1.5 text-[length:var(--text-xs)] text-[var(--text-faint)] transition-colors hover:text-[var(--text-primary)]"
            >
              <ArrowLeft strokeWidth={1.5} className="size-3.5" />
              Explorador
            </Link>
            <span aria-hidden className="h-4 w-px [background:var(--hairline)]" />
            <h1 className="text-[length:var(--text-lg)] font-[var(--weight-medium)] leading-tight tracking-[var(--tracking-tight)] text-[var(--text-primary)]">
              Editor de plano
            </h1>
            {/*
              Data Almacen: las medidas con las que este dibujo pasa de proporcionado a
              estar a escala. Va aqui, junto al titulo, porque es del mismo modulo y del
              mismo trabajo — levantar el almacen— y no una seccion aparte del menu.
            */}
            <span aria-hidden className="h-4 w-px [background:var(--hairline)]" />
            <Link
              to="/twin/datos"
              className="t-mono-xs text-[var(--text-accent)] hover:underline"
              title="Las medidas reales del almacen"
            >
              Data Almacen
            </Link>
            {/*
              El catalogo (racks, cuerpos, ubicaciones) es lo que este editor coloca sobre
              el plano — sin el, «Racks sin posicionar» esta siempre vacio. Junto a «Data
              Almacen» por el mismo motivo: mismo modulo, mismo trabajo de levantar el
              almacen.
            */}
            <Link
              to="/twin/catalogo"
              className="t-mono-xs text-[var(--text-accent)] hover:underline"
              title="Importar el catalogo del WMS"
            >
              Catálogo
            </Link>
          </div>
          {selector}
        </div>
        {children}
      </div>
    </CanvasHost>
  );
}

/**
 * Estado del borrador, con sus limites a la vista.
 *
 * Los dos avisos importantes: que esto vive solo en este navegador, y que si la
 * imagen no cupo se guardo la geometria sin ella. Un plano que «desaparece» al
 * recargar sin explicacion es peor que un plano que avisa de que no se pudo
 * guardar.
 */
function EstadoBorrador({
  estado,
  hayPlano,
  racksSituados,
  racksTotales,
  guardando,
  onDescartar,
}: {
  estado: LayoutStatus | null;
  hayPlano: boolean;
  racksSituados: number;
  racksTotales: number | null;
  guardando: boolean;
  onDescartar: () => void;
}) {
  return (
    <div className="flex flex-col gap-3 border-t border-[var(--hairline-strong)] pt-4">
      <div className="flex items-baseline justify-between gap-2">
        <span className="t-label">Borrador</span>
        {/* Decirlo mientras pasa: un guardado silencioso es indistinguible de no
            guardar, y de eso venia la desconfianza. */}
        <span
          className={cn(
            't-mono-xs transition-opacity',
            guardando ? 'text-[var(--text-accent)]' : 'text-[var(--text-faint)] opacity-70',
          )}
        >
          {guardando ? 'guardando…' : 'guardado automatico'}
        </span>
      </div>

      <div className="flex flex-col gap-1">
        <Linea
          k="guardado"
          v={estado?.exists ? formatFecha(estado.updatedAt) : 'sin guardar'}
        />
        <Linea
          k="racks situados"
          v={racksTotales != null ? `${racksSituados} de ${racksTotales}` : String(racksSituados)}
        />
        <Linea k="calibrado" v={estado?.calibrated ? 'si' : 'no — las medidas son pixeles'} />
        <Linea
          k="imagen"
          v={!hayPlano ? 'sin plano' : estado?.imageStored ? 'guardada' : 'no guardada'}
        />
      </div>

      {estado?.storageError && (
        <p className="t-mono-xs text-[var(--text-warning,var(--text-faint))]">
          {estado.storageError}
        </p>
      )}

      <p className="t-mono-xs flex gap-1.5 text-[var(--text-faint)]">
        <Info strokeWidth={1.5} className="mt-0.5 size-3 shrink-0" />
        <span>
          Local a este navegador. No es el levantamiento metrico: el backend sigue sin
          coordenadas en metros y otro usuario no vera este plano.
        </span>
      </p>

      <div className="flex gap-2">
        <Button variant="ghost" size="xs" onClick={onDescartar} disabled={!estado?.exists}>
          <Trash2 strokeWidth={1.5} className="size-3" />
          Descartar
        </Button>
        {!hayPlano && (
          <span className="t-mono-xs flex items-center gap-1 text-[var(--text-faint)]">
            <HardDriveDownload strokeWidth={1.5} className="size-3" />
            carga un SVG, PNG o JPG
          </span>
        )}
      </div>
    </div>
  );
}

/**
 * Columna colapsada: una tira vertical con su boton.
 *
 * Ocupa 32 px en lugar de desaparecer porque una columna que se va sin dejar rastro es
 * exactamente el defecto que se estaba arreglando. El titulo dice si la cerro el
 * operador o la falta de sitio: son dos situaciones distintas y la segunda se resuelve
 * agrandando la ventana.
 */
function BotonColumna({
  lado,
  etiqueta,
  forzado,
  onClick,
}: {
  lado: 'izquierda' | 'derecha';
  etiqueta: string;
  forzado: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      title={forzado ? `${etiqueta} · colapsado porque no cabe: la ventana es estrecha` : etiqueta}
      aria-label={`Abrir ${etiqueta}`}
      className={cn(
        'flex w-8 shrink-0 flex-col items-center justify-start gap-2 rounded-[var(--radius-sm)] py-2',
        'text-[var(--icon-muted)] transition-colors hover:text-[var(--icon-accent)]',
        '[background:var(--glass-1)] hover:[background:var(--glass-2)]',
      )}
    >
      {lado === 'izquierda' ? (
        <PanelLeftOpen strokeWidth={1.5} className="size-3.5" />
      ) : (
        <PanelRightOpen strokeWidth={1.5} className="size-3.5" />
      )}
      {forzado && (
        <span aria-hidden className="size-1 rounded-full [background:var(--state-alert)]" />
      )}
    </button>
  );
}

function Linea({ k, v }: { k: string; v: string }) {
  return (
    <div className="flex items-baseline justify-between gap-3">
      <span className="t-mono-xs text-[var(--text-faint)]">{k}</span>
      <span className="t-mono-xs text-right text-[var(--text-muted)]">{v}</span>
    </div>
  );
}

function formatFecha(iso: string | null): string {
  if (!iso) return 'sin guardar';
  try {
    return new Intl.DateTimeFormat('es', {
      day: '2-digit',
      month: 'short',
      hour: '2-digit',
      minute: '2-digit',
    }).format(new Date(iso));
  } catch {
    return iso;
  }
}
