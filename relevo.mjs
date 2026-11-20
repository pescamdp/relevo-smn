// Relevo del SMN: lee el feed CAP de alertas desde GitHub y se lo manda firmado al worker de Pesca.
// Secretos (los carga GitHub, no están en el código): RELEVO_SECRET y WORKER_URL.
import { createHmac } from "node:crypto";

const RSS = ["https://ssl.smn.gob.ar/CAP/AR.php", "https://ssl.smn.gob.ar/feeds/CAP/avisocortoplazo/rss_acpCAP.xml"];
const UA = { "User-Agent": "PescaMDP-relevo/1.0 (+https://pescamardelplata.app)", Accept: "application/rss+xml, application/xml, text/xml, */*" };
const SECRET = process.env.RELEVO_SECRET, WORKER = (process.env.WORKER_URL || "").replace(/\/$/, "");
if (!SECRET || !WORKER) { console.error("Faltan RELEVO_SECRET o WORKER_URL"); process.exit(1); }

const dec = (t) => String(t || "").replace(/<!\[CDATA\[([\s\S]*?)\]\]>/g, "$1").replace(/&amp;/g, "&").trim();

/* PRIORIDAD: se leen primero las alertas más graves y las de la zona costera, así si el SMN corta o limita
   los pedidos (429) lo importante ya llegó. Se puntúa con el texto de cada ítem de la lista (título/descripción). */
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
const pausa = (ms) => new Promise((r) => setTimeout(r, ms));
async function leer(u) {
  const r = await fetch(u, { headers: UA });
  if (r.status === 429) throw new Error("429 " + u);
  if (!r.ok) throw new Error("HTTP " + r.status + " " + u);
  return r.text();
}

const items = [];
for (const lista of RSS) {
  try { for (const it of enlaces(await leer(lista))) if (!items.some((x) => x.url === it.url)) items.push(it); }
  catch (e) { console.warn("Lista no disponible:", String(e.message || e)); }
}
console.log("Documentos en las listas:", items.length);
if (!items.length) { console.error("No se pudo leer ninguna lista del SMN."); process.exit(1); }
items.sort((a, b) => b.p - a.p);   // orden estable: a igual puntaje se mantiene el de la lista
console.log("Con prioridad (graves o costeras):", items.filter((x) => x.p >= 40).length);

/* Se envía por tandas: la primera lleva lo prioritario, así llega aunque después se corte la lectura. */
async function enviar(docs) {
  const cuerpo = JSON.stringify({ docs });
  const firma = createHmac("sha256", SECRET).update(cuerpo).digest("hex");
  const r = await fetch(WORKER + "/api/interno/cap-relevo", { method: "POST", headers: { "Content-Type": "application/json", "X-Firma": firma }, body: cuerpo });
  console.log("Respuesta del worker:", r.status, "(" + docs.length + " docs)", (await r.text()).slice(0, 120));
  return r.ok;
}
let tanda = [], leidos = 0, fallos = 0, enviados = 0, ok = true, corte = false;
for (const it of items.slice(0, 120)) {
  try { tanda.push({ url: it.url, xml: await leer(it.url) }); leidos++; }
  catch (e) { fallos++; console.warn(String(e.message || e)); if (/^429/.test(String(e.message))) corte = true; }
  if (tanda.length >= (enviados === 0 ? 20 : 40) || (corte && tanda.length)) {
    ok = (await enviar(tanda)) && ok; enviados += tanda.length; tanda = [];
  }
  if (corte) break;
  await pausa(300);
}
if (tanda.length) { ok = (await enviar(tanda)) && ok; enviados += tanda.length; }
console.log("Leídos:", leidos, "· con error:", fallos, "· enviados:", enviados, corte ? "· corte por límite del SMN" : "");
if (!enviados || !ok) process.exit(1);
