// Pronóstico de lluvia de Pablo en cada estación (26/12), para cotejarlo en Administración con el satélite y con lo medido.
// Cada 3 horas: baja el motor publicado del sitio (siempre la versión que ve la gente), arma el pronóstico de Pablo en cada
// estación de medición (aeropuertos y SMN) con los mismos datos que la app, SIN las correcciones por lo medido (así se ve
// cómo pronostica Pablo, no cómo corrige), y manda al worker la posibilidad de lluvia de las próximas 12 horas.
// El worker guarda, para cada hora, el pronóstico hecho unas 4 horas antes.
// Secretos (los carga GitHub): RELEVO_SECRET y WORKER_URL, los mismos del relevo del SMN.
import { createHmac } from "node:crypto";

const SITIO = process.env.PABLO_SITIO || "https://pescamardelplata.app";
const CLIMA = (process.env.CLIMA_API || "https://clima-api.eugeboato.workers.dev").replace(/\/$/, "");
const WORKER = (process.env.WORKER_URL || "").replace(/\/$/, ""), SECRETO = process.env.RELEVO_SECRET || "";
const PIZ = (process.env.PIZARRON_LECTURA || WORKER || "https://pizarron-api.eugeboato.workers.dev").replace(/\/$/, "");
const SIN_ENVIO = process.env.PRONLLUVIA_SIN_ENVIO === "1";
const HORAS = 12, H = 3600;
const aviso = (t) => console.log("::warning::" + t);
if (!SIN_ENVIO && (!WORKER || !SECRETO)) { console.error("Faltan WORKER_URL o RELEVO_SECRET"); process.exit(1); }

async function traer(url, ms = 25000, json = true) {
  for (let i = 0; i < 2; i++) {
    try {
      const r = await fetch(url, { headers: { "User-Agent": "PescaMDP-pronlluvia/1.0 (+https://pescamardelplata.app)" }, signal: AbortSignal.timeout(ms) });
      if (r.ok) return json ? await r.json() : await r.text();
      if (r.status < 500) return null;
    } catch (e) { /* se reintenta una vez */ }
    await new Promise((r) => setTimeout(r, 3000));
  }
  return null;
}

/* 1) el motor publicado */
const fuente = process.env.PRONLLUVIA_MOTOR ? (await import("node:fs")).readFileSync(process.env.PRONLLUVIA_MOTOR, "utf8")
  : await traer(SITIO + "/clima/nuevo/motor.js?v=" + Date.now(), 30000, false);
if (!fuente || !/calcular/.test(fuente)) { aviso("No se pudo bajar el motor del sitio (" + SITIO + "). Se reintenta en la próxima corrida."); process.exit(0); }
const mod = { exports: {} };
new Function("module", "exports", "window", fuente)(mod, mod.exports, undefined);
const M = mod.exports;
if (typeof M.calcular !== "function") { aviso("El motor bajado no trae la función de cálculo."); process.exit(0); }

/* 2) las estaciones (las mismas que se cotejan con el satélite): solo las de la Argentina y alrededores */
const lista = ((await traer(PIZ + "/api/clima/estaciones")) || {}).estaciones || [];
const est = lista.filter((e) => e && e.id && e.lat != null && e.lng != null && e.lat >= -56 && e.lat <= -21.5 && e.lng >= -74 && e.lng <= -53);
if (!est.length) { aviso("No se pudo leer la lista de estaciones."); process.exit(0); }

const ahora = Math.floor(Date.now() / 1000), emision = ahora;
const h0 = Math.floor(ahora / H) * H;

/* 3) Pablo en cada lugar (de a 3 a la vez; los lugares repetidos se calculan una vez) */
const hechos = new Map();
async function pabloEn(e) {
  const la3 = Number(e.lat).toFixed(3), lo3 = Number(e.lng).toFixed(3), k = la3 + "," + lo3;
  if (!hechos.has(k)) hechos.set(k, (async () => {
    const [punto, cercano, smn, verifViejo, verifNuevo] = await Promise.all([
      traer(CLIMA + "/v1/punto?lat=" + la3 + "&lng=" + lo3, 30000),
      traer(PIZ + "/api/clima/cercano?lat=" + la3 + "&lng=" + lo3),
      traer(PIZ + "/api/clima/smn-pron?lat=" + la3 + "&lng=" + lo3),
      traer(PIZ + "/api/clima/verif?lat=" + la3 + "&lng=" + lo3),
      traer(CLIMA + "/v1/verif?lat=" + la3 + "&lng=" + lo3),
    ]);
    if (!punto || !punto.ok) return null;
    const E = { ahora, lugar: { lat: Number(e.lat), lng: Number(e.lng), nombre: e.nombre, mira: null }, punto, sinMedido: true,
      cercano: cercano && cercano.ok ? cercano : null, smn: smn && smn.ok ? smn : null, alertas: { alertas: [] }, mareas: null, rayos: null,
      verif: { lista: [verifNuevo && verifNuevo.ok && verifNuevo.hay ? verifNuevo : null, verifViejo && verifViejo.ok && verifViejo.hay ? verifViejo : null] } };
    let R; try { R = M.calcular(E); } catch (x) { console.log("Error del motor en", e.id, String((x && x.message) || x)); return null; }
    const h = [];
    for (const c of R.horas || []) {
      if (c.ts <= h0 || c.ts > h0 + HORAS * H || !c.n) continue;
      const p = c.pLluvia == null ? null : Math.round(Math.max(0, Math.min(1, c.pLluvia)) * 100);
      if (p == null) continue;
      h.push([c.ts, p, Math.round(Math.max(0, Math.min(300, c.mm || 0)) * 10)]);
    }
    return h.length ? h : null;
  })());
  const h = await hechos.get(k);
  return h ? { id: e.id, h } : null;
}
const puntos = [];
let i = 0, fallas = 0;
await Promise.all(Array.from({ length: 3 }, async () => {
  while (i < est.length) { const e = est[i++]; const p = await pabloEn(e).catch(() => null); if (p) puntos.push(p); else fallas++; }
}));
console.log("Pronóstico de lluvia armado en", puntos.length, "de", est.length, "estaciones", fallas ? "(" + fallas + " sin datos)" : "");
if (!puntos.length) { aviso("No se pudo armar el pronóstico en ninguna estación."); process.exit(0); }
const conLluvia = puntos.filter((p) => p.h.some((x) => x[1] >= 30)).length;
console.log("Estaciones con posibilidad de lluvia media o alta en las próximas", HORAS, "horas:", conLluvia);

/* 4) al worker, firmado */
const cuerpo = JSON.stringify({ emision, puntos });
if (SIN_ENVIO) { (await import("node:fs")).writeFileSync(process.env.PRONLLUVIA_SALIDA || "pronlluvia.json", cuerpo); console.log("Prueba: guardado, no se mandó (" + Math.round(cuerpo.length / 1024) + " KB)"); process.exit(0); }
const firma = createHmac("sha256", SECRETO).update(cuerpo).digest("hex");
const r = await fetch(WORKER + "/api/interno/pronlluvia", { method: "POST", headers: { "Content-Type": "application/json", "X-Firma": firma }, body: cuerpo, signal: AbortSignal.timeout(60000) });
console.log("Worker:", r.status, (await r.text()).slice(0, 200));
if (r.status === 401) process.exit(1);   // clave mal cargada: lo tiene que arreglar una persona
