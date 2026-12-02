import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { App } from './App';

// Fuentes locales: cero peticiones a CDN en runtime. Se importan aqui y no en
// el CSS porque Tailwind v4 no resuelve especificadores de paquete en @import.
import '@fontsource-variable/inter';
import '@fontsource-variable/jetbrains-mono';

import './styles/index.css';
import { vigilarDeploys, vigilarVersionNueva } from './lib/recargaTrasDeploy';

//  Una pestaña abierta desde antes de un deploy se recupera sola. Ver el modulo.
vigilarDeploys();

//  Version nueva publicada: un aviso fijo con «Actualizar». Sin React a proposito: tiene
//  que funcionar aunque la app este en un estado raro, que es justo cuando hace falta.
vigilarVersionNueva(() => {
  const aviso = document.createElement('div');
  aviso.setAttribute('role', 'status');
  aviso.style.cssText =
    'position:fixed;bottom:16px;left:50%;transform:translateX(-50%);z-index:9999;' +
    'background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:10px;' +
    'padding:10px 14px;font:13px system-ui,sans-serif;display:flex;gap:12px;align-items:center;' +
    'box-shadow:0 8px 24px rgba(0,0,0,.35)';
  aviso.textContent = 'Hay una versión nueva de OLO IA.';
  const boton = document.createElement('button');
  boton.textContent = 'Actualizar';
  boton.style.cssText =
    'background:#22d3ee;color:#0f172a;border:0;border-radius:6px;padding:5px 10px;' +
    'font-weight:600;cursor:pointer';
  boton.onclick = () => window.location.reload();
  aviso.appendChild(boton);
  document.body.appendChild(aviso);
});

const container = document.getElementById('root');
if (!container) {
  throw new Error('[OLO] No se encontro #root en index.html');
}

createRoot(container).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
