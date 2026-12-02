import { describe, expect, it } from 'vitest';

import type { RackEnEscena } from '../cluster3d/escena';
import { ampliarPasillos } from './pasillos';

const rack = (id: string, x: number, y = 0): RackEnEscena => ({
  layoutId: id, rackCode: id, rackId: null, x, y, rotacion: 0,
  ancho: 1.15, largo: 30, alto: 6, color: '#888', cuerpos: 0, niveles: 0,
  ubicaciones: 0, frente: null, grupo: 'g', bloqueado: false,
});

describe('ampliarPasillos', () => {
  // Dos dobles fondos (49-50 y 51-52) con un pasillo de 3 m entre 50 y 51.
  const escena = [rack('49', 0), rack('50', 1.15), rack('51', 1.15 + 1.15 / 2 + 3 + 1.15 / 2), rack('52', 5.3 + 1.15)];

  it('abre el pasillo y deja juntos los dobles fondos', () => {
    const r = ampliarPasillos(escena, { extra: 2 });
    const x = Object.fromEntries(r.map((e) => [e.layoutId, e.x]));
    expect(x['50']! - x['49']!).toBeCloseTo(1.15);
    expect(x['52']! - x['51']!).toBeCloseTo(1.15);
    expect(x['51']! - x['50']!).toBeCloseTo(4.15 + 2);
    // Centrado: el conjunto crece por igual a los dos lados.
    expect(x['49']).toBeCloseTo(-1);
  });

  it('no mueve racks seguidos a lo largo de la fila', () => {
    const r = ampliarPasillos([rack('a', 0, 0), rack('b', 0, 31)], { extra: 2 });
    expect(r.map((e) => e.x)).toEqual([0, 0]);
  });

  it('con extra 0 deja la escena igual', () => {
    expect(ampliarPasillos(escena, { extra: 0 })).toEqual(escena);
  });
});
