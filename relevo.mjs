import { createHmac } from "node:crypto";

const RSS = ["https://ssl.smn.gob.ar/CAP/AR.php", "https://ssl.smn.gob.ar/feeds/CAP/avisocortoplazo/rss_acpCAP.xml"];
const UA = { "User-Agent": "PescaMDP-relevo/1.0 (+https://pescamardelplata.app)", Accept: "application/rss+xml, application/xml, text/xml, */*" };
const SECRET = process.env.RELEVO_SECRET, WORKER = (process.env.WORKER_URL || "").replace(/\/$/, "");
if (!SECRET || !WORKER) { console.error("Faltan RELEVO_SECRET o WORKER_URL"); process.exit(1); }

const dec = (t) => String(t || "").replace(/<!\[CDATA\[([\s\S]*?)\]\]>/g, "$1").replace(/&amp;/g, "&").trim();
function enlaces(rss) {
  const out = [];
  for (const it of rss.match(/<item[\s\S]*?<\/item>/gi) || []) {
    const cand = (it.match(/https?:\/\/[^\s<>"']+/g) || []).map(dec);
    const u = cand.find((x) => /\.xml(\?|$)/i.test(x) && !/\.xsl/i.test(x)) || cand.find((x) => /cap/i.test(x) && !/AR\.php$/i.test(x));
    if (u && !out.includes(u)) out.push(u);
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

const urls = [];
for (const lista of RSS) {
  try { for (const u of enlaces(await leer(lista))) if (!urls.includes(u)) urls.push(u); }
  catch (e) { console.warn("Lista no disponible:", String(e.message || e)); }
}
console.log("Documentos en las listas:", urls.length);
if (!urls.length) { console.error("No se pudo leer ninguna lista del SMN."); process.exit(1); }

const docs = []; let fallos = 0;
for (const u of urls.slice(0, 120)) {
  try { docs.push({ url: u, xml: await leer(u) }); } catch (e) { fallos++; console.warn(String(e.message || e)); if (/^429/.test(String(e.message))) break; }
  await pausa(300);
}
console.log("Leídos:", docs.length, "· con error:", fallos);
if (!docs.length) process.exit(1);

const cuerpo = JSON.stringify({ docs });
const firma = createHmac("sha256", SECRET).update(cuerpo).digest("hex");
const r = await fetch(WORKER + "/api/interno/cap-relevo", { method: "POST", headers: { "Content-Type": "application/json", "X-Firma": firma }, body: cuerpo });
console.log("Respuesta del worker:", r.status, (await r.text()).slice(0, 200));
if (!r.ok) process.exit(1);
