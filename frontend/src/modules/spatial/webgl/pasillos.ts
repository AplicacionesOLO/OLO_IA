/**
 * PASILLOS AMPLIOS: separa las filas de racks SOLO al mostrarlas en 3D+.
 *
 * Con las medidas reales, la cámara no cabe entre dos filas y no se puede mirar de cerca
 * cada cara. Esto abre cada pasillo `extra` metros y deja juntos los dobles fondos (dos
 * racks espalda con espalda, sin hueco entre ellos).
 *
 * Es una TRANSFORMACIÓN DE VISTA: no toca el modelo guardado. Por eso el editor la apaga
 * mientras se edita: arrastrar un rack desplazado guardaría una posición falsa.
 *
 * Cómo funciona:
 *   1. Los racks se agrupan por orientación (cada fila se ensancha a lo ancho de su cara).
 *   2. En cada grupo, cada rack ocupa un intervalo sobre el eje perpendicular a su cara larga.
 *   3. Los intervalos que se tocan (doble fondo, racks seguidos) forman un bloque.
 *   4. Cada hueco entre bloques mayor que `umbral` es un pasillo y recibe `extra` metros; los
 *      bloques se desplazan acumulando esos metros, centrados en el conjunto.
 */

import type { RackEnEscena } from '../cluster3d/escena';

export interface OpcionesPasillos {
  /** Metros que se añaden a cada pasillo. */
  extra: number;
  /** Un hueco menor que esto no es pasillo (doble fondo, holgura de dibujo). */
  umbral?: number;
}

const rad = (g: number) => (g * Math.PI) / 180;

export function ampliarPasillos(
  escena: readonly RackEnEscena[],
  { extra, umbral = 0.4 }: OpcionesPasillos,
): RackEnEscena[] {
  if (extra <= 0 || escena.length < 2) return [...escena];

  // Normal a la cara larga de cada rack, y su grupo por orientación (cada 5°, módulo 180°).
  const grupos = new Map<number, { r: RackEnEscena; nx: number; ny: number; c: number; m: number }[]>();
  for (const r of escena) {
    const cos = Math.cos(rad(r.rotacion));
    const sen = Math.sin(rad(r.rotacion));
    // El lado delgado es el fondo del rack; la normal va en su dirección.
    const anchoEsFondo = r.ancho <= r.largo;
    let nx = anchoEsFondo ? cos : -sen;
    let ny = anchoEsFondo ? sen : cos;
    // Sentido canónico para que 0° y 180° caigan en el mismo grupo.
    if (nx < -1e-6 || (Math.abs(nx) <= 1e-6 && ny < 0)) {
      nx = -nx;
      ny = -ny;
    }
    const angulo = Math.round(((Math.atan2(ny, nx) * 180) / Math.PI + 360) % 180 / 5) % 36;
    const fondo = Math.min(r.ancho, r.largo);
    const lista = grupos.get(angulo) ?? [];
    lista.push({ r, nx, ny, c: r.x * nx + r.y * ny, m: fondo / 2 });
    grupos.set(angulo, lista);
  }

  const desplazado = new Map<string, { x: number; y: number }>();
  for (const lista of grupos.values()) {
    const orden = [...lista].sort((a, b) => a.c - a.m - (b.c - b.m));
    // Desplazamiento acumulado de cada rack sobre la normal.
    const corrimiento: number[] = [];
    let acumulado = 0;
    let finBloque = -Infinity;
    for (const e of orden) {
      const inicio = e.c - e.m;
      if (finBloque !== -Infinity && inicio - finBloque > umbral) acumulado += extra;
      corrimiento.push(acumulado);
      finBloque = Math.max(finBloque, e.c + e.m);
    }
    // Centrado: el conjunto crece hacia los dos lados y la vista no se va de lado.
    const mitad = acumulado / 2;
    orden.forEach((e, i) => {
      const d = corrimiento[i]! - mitad;
      desplazado.set(e.r.layoutId, { x: e.r.x + e.nx * d, y: e.r.y + e.ny * d });
    });
  }

  return escena.map((r) => {
    const p = desplazado.get(r.layoutId);
    return p ? { ...r, x: p.x, y: p.y } : r;
  });
}
