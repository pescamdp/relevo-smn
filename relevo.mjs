// Relevo del SMN: lee el feed CAP de alertas desde GitHub y se lo manda firmado al worker de Pesca.
// Secretos (los carga GitHub, no están en el código): RELEVO_SECRET y WORKER_URL.
//
// POR PARTES (24/12): cada corrida lee solo los documentos NUEVOS de la lista del SMN, como mucho LOTE por vez,
// y recuerda en un archivo (que GitHub guarda entre corridas) cuáles ya mandó. Lo que no entra queda para la corrida
// siguiente (10 minutos después). Así se le hacen muchos menos pedidos al SMN y el relevo no se traba.
// - Cada pedido tiene un tope de tiempo y toda la lectura tiene un tope total: nunca se queda colgado.
// - Si el SMN pide esperar (429) o no deja pasar, se corta, se manda lo que ya se leyó y se termina SIN marcar
//   la tarea como fallida (el worker ya avisa a los administradores si pasa más de una hora sin datos).
// - Un documento ya mandado se vuelve a leer recién a las 36 h (para que el worker no lo borre si la alerta sigue).
import { createHmac } from "node:crypto";
import fs from "node:fs";
import path from "node:path";

const RSS = process.env.RSS_PRUEBA ? process.env.RSS_PRUEBA.split(",") : ["https://ssl.smn.gob.ar/CAP/AR.php", "https://ssl.smn.gob.ar/feeds/CAP/avisocortoplazo/rss_acpCAP.xml"];
const UA = { "User-Agent": "PescaMDP-relevo/1.1 (+https://pescamardelplata.app)", Accept: "application/rss+xml, application/xml, text/xml, */*" };
const SECRET = process.env.RELEVO_SECRET, WORKER = (process.env.WORKER_URL || "").replace(/\/$/, "");
const VISTOS = process.env.VISTOS || ".cache-relevo/vistos.json";
const LOTE = Number(process.env.LOTE || 40);          // documentos nuevos por corrida, como mucho
const PAUSA_MS = Number(process.env.PAUSA_MS || 800);                                  // entre pedido y pedido al SMN
const TOPE_PEDIDO_MS = Number(process.env.TOPE_PEDIDO_MS || 20000);                          // un pedido que tarda más se abandona
const TOPE_TOTAL_MS = 150000;                          // toda la lectura (el paso tiene 4 minutos)
const RELEER_S = 36 * 3600;
if (!SECRET || !WORKER) { console.error("Faltan RELEVO_SECRET o WORKER_URL"); process.exit(1); }

const inicio = Date.now(), ahora = Math.floor(inicio / 1000);
const aviso = (t) => console.log("::warning::" + t);
const dec = (t) => String(t || "").replace(/<!\[CDATA\[([\s\S]*?)\]\]>/g, "$1").replace(/&amp;/g, "&").trim();
const pausa = (ms) => new Promise((r) => setTimeout(r, ms));

/* PRIORIDAD: primero las alertas más graves y las de la zona costera, así si el SMN corta lo importante ya llegó. */
const NIVEL = [[/\broj[ao]\b/i, 100], [/\bnaranja\b/i, 60], [/\bamarill[ao]\b/i, 30]];
const COSTA = /(mar del plata|general pueyrred[oó]n|costa atl[aá]ntica|la costa|partido de la costa|villa gesell|pinamar|necochea|miramar|mar chiquita|lober[ií]a|san cayetano|tres arroyos|coronel dorrego|monte hermoso|bah[ií]a blanca|r[ií]o de la plata|mar argentino|atl[aá]ntico|zona costera|costero|costeras|mar[ií]tim|buenos aires)/i;
function puntaje(texto) {
  let p = 0;
  for (const [re, v] of NIVEL) if (re.test(texto)) { p += v; break; }
  if (COSTA.test(texto)) p += 40;
  return p;
}
function enlaces(rss) {
  const out = [];
  for (const it of rss.match(/<item[\s\S]*?<\/item>/gi) || []) {
    const cand = (it.match(/https?:\/\/[^\s<>"']+/g) || []).map(dec);
    const u = cand.find((x) => /\.xml(\?|$)/i.test(x) && !/\.xsl/i.test(x)) || cand.find((x) => /cap/i.test(x) && !/AR\.php$/i.test(x));
    if (u && !out.some((o) => o.url === u)) out.push({ url: u, p: puntaje(dec(it.replace(/<[^>]+>/g, " ")) + " " + u) });
  }
  return out;
}

class Limite extends Error {}
async function leer(u) {
  let r;
  try { r = await fetch(u, { headers: UA, signal: AbortSignal.timeout(TOPE_PEDIDO_MS) }); }
  catch (e) { throw new Error((e && e.name === "TimeoutError" ? "sin respuesta en " + TOPE_PEDIDO_MS / 1000 + " s" : String(e.message || e)) + " " + u); }
  if (r.status === 429) throw new Limite("el SMN pidió esperar (429)");
  if (r.status === 403 || r.status === 503) throw new Limite("el SMN no dejó pasar el pedido (HTTP " + r.status + ")");
  if (!r.ok) throw new Error("HTTP " + r.status + " " + u);
  const t = await r.text();
  if (/<html[\s>]/i.test(t.slice(0, 2000)) && !/<(rss|alert|feed)[\s>]/i.test(t)) throw new Limite("el SMN respondió una página en lugar de datos");
  return t;
}

/* ---- lo ya mandado en corridas anteriores ---- */
let vistos = {};
try { vistos = JSON.parse(fs.readFileSync(VISTOS, "utf8")) || {}; } catch (e) { vistos = {}; }
const guardarVistos = () => {
  try { fs.mkdirSync(path.dirname(VISTOS), { recursive: true }); fs.writeFileSync(VISTOS, JSON.stringify(vistos)); }
  catch (e) { aviso("No se pudo guardar la lista de documentos ya mandados: " + (e.message || e)); }
};
guardarVistos();   // que exista aunque la corrida se corte

/* ---- 1) las listas del SMN (con un reintento) ---- */
const items = [];
let listasOk = 0, limite = "";
for (const lista of RSS) {
  for (let intento = 0; intento < 2 && !limite; intento++) {
    try {
      for (const it of enlaces(await leer(lista))) if (!items.some((x) => x.url === it.url)) items.push(it);
      listasOk++;
      break;
    } catch (e) {
      if (e instanceof Limite) { limite = e.message; break; }
      console.log("Lista no disponible (" + (intento ? "segundo intento" : "primer intento") + "): " + (e.message || e));
      if (!intento) await pausa(15000);
    }
  }
  if (limite) break;
}
if (!listasOk) {
  aviso("No se pudo leer ninguna lista del SMN" + (limite ? ": " + limite : "") + ". Se reintenta en la próxima corrida.");
  process.exit(0);
}

/* ---- 2) qué falta leer ---- */
const enLista = new Set(items.map((x) => x.url));
for (const u of Object.keys(vistos))   // la lista no crece sin fin (solo se poda si se leyeron las dos listas)
  if ((listasOk === RSS.length && !enLista.has(u)) || ahora - vistos[u] > 7 * 86400) delete vistos[u];
items.sort((a, b) => b.p - a.p);   // orden estable: a igual puntaje se mantiene el de la lista
const faltan = items.filter((x) => !vistos[x.url] || ahora - vistos[x.url] > RELEER_S);
console.log("Documentos en las listas:", items.length, "· ya mandados:", items.length - faltan.length, "· por leer:", faltan.length,
  "(en esta corrida hasta " + LOTE + ")");

/* ---- 3) leer y mandar por tandas ---- */
async function enviar(docs) {
  const cuerpo = JSON.stringify({ docs, lista: items.length });
  const firma = createHmac("sha256", SECRET).update(cuerpo).digest("hex");
  try {
    const r = await fetch(WORKER + "/api/interno/cap-relevo", { method: "POST", headers: { "Content-Type": "application/json", "X-Firma": firma }, body: cuerpo, signal: AbortSignal.timeout(30000) });
    console.log("Respuesta del worker:", r.status, "(" + docs.length + " docs)", (await r.text()).slice(0, 120));
    if (r.status === 401 || r.status === 503) { console.error("El worker rechazó el relevo: revisar RELEVO_SECRET / WORKER_URL."); return "config"; }
    return r.ok ? "ok" : "error";
  } catch (e) { console.log("El worker no respondió: " + (e.message || e)); return "error"; }
}
let tanda = [], leidos = 0, fallos = 0, enviados = 0, malConfig = false, corte = "";
async function vaciar() {
  if (!tanda.length) return;
  const r = await enviar(tanda);
  if (r === "ok") { for (const d of tanda) vistos[d.url] = ahora; enviados += tanda.length; guardarVistos(); }
  if (r === "config") malConfig = true;
  tanda = [];
}
for (const it of faltan.slice(0, LOTE)) {
  if (Date.now() - inicio > TOPE_TOTAL_MS) { corte = "se terminó el tiempo de esta corrida"; break; }
  try { tanda.push({ url: it.url, xml: await leer(it.url) }); leidos++; }
  catch (e) {
    if (e instanceof Limite) { corte = e.message; break; }
    fallos++; console.log(String(e.message || e));
  }
  if (tanda.length >= (enviados === 0 ? 20 : 40)) await vaciar();
  if (malConfig) break;
  await pausa(PAUSA_MS);
}
await vaciar();
/* Aunque no haya nada nuevo, se avisa al worker que el relevo está vivo y al día (si no, empieza a leer el SMN él solo). */
if (!enviados && !malConfig) { const r = await enviar([]); if (r === "config") malConfig = true; }
guardarVistos();
const quedan = Math.max(0, faltan.length - leidos - fallos);
console.log("Leídos:", leidos, "· con error:", fallos, "· enviados:", enviados, "· quedan para la próxima:", quedan, corte ? "· corte: " + corte : "");
if (corte) aviso("Relevo cortado (" + corte + "); lo que faltó se lee en la próxima corrida.");
if (malConfig) process.exit(1);   // esto sí lo tiene que arreglar una persona
