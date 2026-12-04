/**
 * CONTENIDO DEL PALLET, SEGÚN EL WMS — bajo demanda.
 *
 * ─────────────────────────────────────────────────────────────────────────────
 * QUÉ ENSEÑA
 *
 * Lo que el WMS declara DENTRO del hueco: el/los pallet(s) y, por cada uno, sus
 * artículos con cantidad, lote y caducidad. Es la respuesta a «consultar el pallet»
 * sin salir del mapa.
 *
 * ── POR QUÉ CERRADO Y SIN CONSULTAR HASTA ABRIRLO ─────────────────────────────
 *
 * El detalle de un hueco no debe disparar una consulta de inventario cada vez que se
 * pulsa una celda —se navegan muchas—. El query va GATEADO: solo se pide al abrir
 * (`locationId` a `null` no dispara la petición), y arranca cerrado en cada carga.
 *
 * ── LO QUE NO ESTÁ, Y POR QUÉ ─────────────────────────────────────────────────
 *
 * Los MOVIMIENTOS (entradas/salidas con su fecha) no aparecen: la base del WMS no se
 * alcanza desde la nube —solo el worker de la red de la empresa la lee y sube FOTOS
 * del inventario—. Lo que hay aquí es la foto vigente, que sí trae artículos,
 * cantidades, lote y caducidad. Se dice, no se simula.
 */

import { ChevronRight, Package } from 'lucide-react';
import { useState } from 'react';

import { cn } from '../../../design/utils/cn';
import type { StockLineDto } from '../repositories/dto';
import { useContenidoDeUbicacion } from '../services/useSpatial';

function fechaCorta(iso: string): string {
  try {
    return new Intl.DateTimeFormat('es', { day: '2-digit', month: 'short', year: '2-digit' }).format(
      new Date(iso),
    );
  } catch {
    return iso;
  }
}

export function ContenidoPalletWms({
  warehouseId,
  locationId,
}: {
  warehouseId: string;
  locationId: string;
}) {
  const [abierto, setAbierto] = useState(false);
  //  `null` como locationId no dispara la petición: solo se consulta al abrir.
  const contenido = useContenidoDeUbicacion(warehouseId, abierto ? locationId : null);

  return (
    <div className="border-t border-[var(--hairline-strong)] pt-3">
      <button
        type="button"
        onClick={() => setAbierto((v) => !v)}
        aria-expanded={abierto}
        className="flex w-full items-center gap-2 text-left text-[var(--text-muted)] hover:text-[var(--text-primary)]"
      >
        <ChevronRight
          strokeWidth={1.5}
          className={cn('size-3.5 shrink-0 transition-transform', abierto && 'rotate-90')}
        />
        <Package strokeWidth={1.5} className="size-3.5 shrink-0 text-[var(--text-faint)]" />
        <span className="t-label">Contenido del pallet (WMS)</span>
        <span className="t-mono-xs text-[var(--text-faint)]">
          artículos · cantidades · caducidad
        </span>
      </button>

      {abierto && (
        <div className="flex flex-col gap-2 pt-3">
          {contenido.isLoading ? (
            <span className="t-mono-xs animate-pulse text-[var(--text-faint)]">
              Consultando el WMS…
            </span>
          ) : contenido.isError ? (
            <span className="t-mono-xs text-[var(--state-critical)]">
              No se pudo consultar el contenido. Vuelve a abrirlo para reintentar.
            </span>
          ) : !contenido.data || contenido.data.lines.length === 0 ? (
            <span className="t-mono-xs text-[var(--text-faint)]">
              El WMS no declara contenido en este hueco (vacío según la foto vigente).
            </span>
          ) : (
            <Lineas lines={contenido.data.lines} />
          )}

          <p className="t-mono-xs pt-1 text-[var(--text-faint)]">
            Foto vigente del WMS (solo lectura). Los movimientos —entradas y salidas con su
            fecha— no están en el espejo de la nube.
          </p>
        </div>
      )}
    </div>
  );
}

/** Agrupado por pallet: un hueco puede tener varios, y cada uno sus artículos. */
function Lineas({ lines }: { lines: StockLineDto[] }) {
  const porPallet = new Map<string, StockLineDto[]>();
  for (const l of lines) {
    const clave = l.pallet_code ?? '—';
    const lista = porPallet.get(clave);
    if (lista) lista.push(l);
    else porPallet.set(clave, [l]);
  }

  return (
    <div className="flex flex-col gap-2">
      {[...porPallet.entries()].map(([pallet, ls]) => (
        <div
          key={pallet}
          className="flex flex-col gap-2 rounded-[var(--radius-sm)] p-2 [background:var(--glass-1)]"
        >
          <div className="flex items-baseline gap-2">
            <span className="t-label text-[var(--text-secondary)]">pallet</span>
            <span className="t-mono-xs text-[var(--text-primary)]">
              {pallet === '—' ? 'sin código de pallet' : pallet}
            </span>
            <span className="t-mono-xs text-[var(--text-faint)]">· {ls.length} línea(s)</span>
          </div>

          {ls.map((l) => (
            <div
              key={l.id}
              className="flex flex-col gap-0.5 border-t border-[var(--hairline)] pt-1.5 first-of-type:border-0 first-of-type:pt-0"
            >
              <div className="flex items-baseline justify-between gap-3">
                <span className="t-mono-xs text-[var(--text-primary)]">{l.sku ?? 'sin SKU'}</span>
                <span className="t-mono-xs text-[var(--text-primary)]">
                  {/* `null` es «el reporte no lo dice»; `0` es una cantidad real. */}
                  {l.qty != null ? l.qty.toLocaleString('es') : '—'}
                  {l.uom ? ` ${l.uom}` : ''}
                </span>
              </div>
              {l.description && (
                <span className="t-mono-xs text-[var(--text-muted)]">{l.description}</span>
              )}
              {(l.lot || l.expires_at) && (
                <div className="flex flex-wrap gap-x-4 gap-y-0.5">
                  {l.lot && <span className="t-mono-xs text-[var(--text-faint)]">lote {l.lot}</span>}
                  {l.expires_at && (
                    <span className="t-mono-xs text-[var(--text-faint)]">
                      caduca {fechaCorta(l.expires_at)}
                    </span>
                  )}
                </div>
              )}
            </div>
          ))}
        </div>
      ))}
    </div>
  );
}
