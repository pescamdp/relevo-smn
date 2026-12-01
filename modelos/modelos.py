#!/usr/bin/env python3
"""
Modelos propios de Pesca MDP: baja el pronóstico GFS 0.25° y el de olas GFS-Wave (NOAA, datos abiertos
publicados en Amazon) para los puntos de la app y se los manda firmados al worker.

- Solo baja las variables que se usan: con el índice (.idx) de cada archivo pide por "rango de bytes"
  únicamente esos campos, no el archivo entero.
- Puntos: las localidades costeras (puntos.json, con hacia dónde mira la costa) + las estaciones de
  aeropuerto de Argentina que publican METAR (se leen en el momento, así las coordenadas son las oficiales).
- Sin claves en el código: RELEVO_SECRET y WORKER_URL las carga GitHub (las mismas del relevo del SMN).
- Mapa del tiempo de la app: además arma una grilla regular de 0,2° (viento, ráfagas y temperatura) para las horas
  que van de 2 h antes a 30 h después de ahora y la sube al worker (/api/interno/grilla), una hora por envío.
  Es la misma grilla que arma el repositorio del WRF: la app usa el WRF donde lo hay y el GFS en el resto.
"""
import concurrent.futures as cf
import datetime as dt
import hashlib
import hmac
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request

import numpy as np
import eccodes as ec

BASE = os.environ.get("MODELOS_BASE", "https://noaa-gfs-bdp-pds.s3.amazonaws.com").rstrip("/")
METAR_URL = os.environ.get("MODELOS_METAR_URL", "https://aviationweather.gov/api/data/metar?bbox=-56,-76,-21,-53&format=json&hours=6")
SECRET = os.environ.get("RELEVO_SECRET", "")
WORKER = os.environ.get("WORKER_URL", "").rstrip("/")
SIN_ENVIO = os.environ.get("MODELOS_SIN_ENVIO") == "1"        # para probar: guarda el resultado en un archivo y no lo manda
SALIDA_PRUEBA = os.environ.get("MODELOS_SALIDA", "salida-modelos.json")
AQUI = os.path.dirname(os.path.abspath(__file__))

HORAS = list(range(0, 49)) + list(range(51, 121, 3))            # cada hora hasta 48 h, después cada 3 h hasta 5 días
ULTIMA = HORAS[-1]
UA = {"User-Agent": "PescaMDP-modelos/1.0 (+https://pescamardelplata.app)"}
# Grilla del mapa (la misma que el repositorio del WRF): de norte a sur y de oeste a este.
G_N, G_S, G_O, G_E, G_D = -19.0, -57.0, -76.0, -46.0, 0.2
G_NJ = int(round((G_N - G_S) / G_D)) + 1
G_NI = int(round((G_E - G_O) / G_D)) + 1
GRILLA_ANTES, GRILLA_DESPUES = 2, 30

# (variable, nivel en el .idx, clave de salida)
ATM = [
    ("UGRD", "10 m above ground", "u"), ("VGRD", "10 m above ground", "v"), ("GUST", "surface", "racha"),
    ("TMP", "2 m above ground", "temp"), ("RH", "2 m above ground", "hr"), ("PRMSL", "mean sea level", "presion"),
    ("TCDC", "entire atmosphere", "nubes"), ("PRATE", "surface", "lluvia"), ("VIS", "surface", "visib"),
]
OLA = [
    ("HTSGW", "surface", "hs"), ("PERPW", "surface", "per"), ("DIRPW", "surface", "dir"),
    ("WVHGT", "surface", "mv_h"), ("WVPER", "surface", "mv_per"), ("WVDIR", "surface", "mv_dir"),
    ("SWELL", "1 in sequence", "sw_h"), ("SWPER", "1 in sequence", "sw_per"), ("SWDIR", "1 in sequence", "sw_dir"),
]


def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------- red
def pedir(url, rango=None, intentos=4, cabeza=False):
    h = dict(UA)
    if rango:
        h["Range"] = "bytes=%d-%s" % (rango[0], "" if rango[1] is None else rango[1])
    for k in range(intentos):
        try:
            req = urllib.request.Request(url, headers=h, method="HEAD" if cabeza else "GET")
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read() if not cabeza else True
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                return None
            time.sleep(2 + 3 * k)
        except Exception:
            time.sleep(2 + 3 * k)
    return None


def url_atm(fecha, ciclo, fh):
    return "%s/gfs.%s/%s/atmos/gfs.t%sz.pgrb2.0p25.f%03d" % (BASE, fecha, ciclo, ciclo, fh)


def url_ola(fecha, ciclo, fh):
    return "%s/gfs.%s/%s/wave/gridded/gfswave.t%sz.global.0p25.f%03d.grib2" % (BASE, fecha, ciclo, ciclo, fh)


def corrida_disponible():
    """La corrida más nueva que ya tenga publicado el último plazo (f120) de la atmósfera."""
    ahora = dt.datetime.now(dt.timezone.utc)
    base = ahora.replace(minute=0, second=0, microsecond=0, hour=(ahora.hour // 6) * 6)
    for k in range(0, 6):
        c = base - dt.timedelta(hours=6 * k)
        fecha, ciclo = c.strftime("%Y%m%d"), c.strftime("%H")
        if pedir(url_atm(fecha, ciclo, ULTIMA) + ".idx", cabeza=True):
            return c, fecha, ciclo
    return None, None, None


# ---------------------------------------------------------------- índice y descarga parcial
def leer_idx(texto):
    """Líneas tipo '12:345678:d=2026112812:UGRD:10 m above ground:3 hour fcst:' -> [(inicio, fin, var, nivel, plazo)]"""
    filas = []
    for ln in texto.splitlines():
        p = ln.split(":")
        if len(p) < 5 or not p[1].isdigit():
            continue
        filas.append([int(p[1]), None, p[3], p[4], p[5] if len(p) > 5 else ""])
    for i in range(len(filas) - 1):
        filas[i][1] = filas[i + 1][0] - 1
    return filas


# NOAA publica la lluvia (y a veces la nubosidad) como promedio de un período: "0-6 hour ave", "6-7 hour ave"...
# Para la lluvia se toma ese promedio y después se calcula la de cada hora; para el resto se prefiere el dato del momento.
PROMEDIO_PREFERIDO = {"lluvia"}
RE_VENTANA = re.compile(r"^(\d+)-(\d+) hour ave")


def bajar_campos(url, pedidos):
    """Devuelve ({clave: bytes del mensaje GRIB}, {clave: (desde, hasta) si el dato es un promedio de ese período})."""
    t = pedir(url + ".idx")
    if not t:
        return {}, {}
    filas = leer_idx(t.decode("utf-8", "replace"))
    out, ventanas = {}, {}
    for var, nivel, clave in pedidos:
        cands = [x for x in filas if x[2] == var and x[3] == nivel]
        if not cands:
            continue
        prom = [x for x in cands if RE_VENTANA.match(x[4])]
        inst = [x for x in cands if not RE_VENTANA.match(x[4])]
        f = (prom or inst)[0] if clave in PROMEDIO_PREFERIDO else (inst or prom)[0]
        b = pedir(url, rango=(f[0], f[1]))
        if b:
            out[clave] = b
            m = RE_VENTANA.match(f[4])
            if m:
                ventanas[clave] = (int(m.group(1)), int(m.group(2)))
    return out, ventanas


# ---------------------------------------------------------------- lectura de la grilla
class Grilla:
    def __init__(self, msg):
        h = ec.codes_new_from_message(msg)
        try:
            ec.codes_set(h, "missingValue", 1e20)
            self.ni = ec.codes_get(h, "Ni")
            self.nj = ec.codes_get(h, "Nj")
            self.lat0 = ec.codes_get(h, "latitudeOfFirstGridPointInDegrees")
            self.lon0 = ec.codes_get(h, "longitudeOfFirstGridPointInDegrees")
            self.di = ec.codes_get(h, "iDirectionIncrementInDegrees")
            self.dj = ec.codes_get(h, "jDirectionIncrementInDegrees")
            self.jpos = ec.codes_get(h, "jScansPositively") == 1
            v = np.array(ec.codes_get_values(h), dtype="float64")
        finally:
            ec.codes_release(h)
        v[v > 1e19] = np.nan
        self.v = v.reshape(self.nj, self.ni)

    def region(self, lats, lons):
        """Bilineal sobre toda la grilla del mapa de una sola vez (lats y lons: vectores)."""
        LA, LO = np.meshgrid(lats, lons, indexing="ij")
        fi = ((LO - self.lon0) % 360.0) / self.di
        fj = ((LA - self.lat0) / self.dj) * (1 if self.jpos else -1)
        i0 = np.floor(fi).astype(np.int64); j0 = np.floor(fj).astype(np.int64)
        ti = fi - i0; tj = fj - j0
        j0 = np.clip(j0, 0, self.nj - 2)
        a = self.v[j0, i0 % self.ni]; b = self.v[j0, (i0 + 1) % self.ni]
        c = self.v[j0 + 1, i0 % self.ni]; d = self.v[j0 + 1, (i0 + 1) % self.ni]
        return a * (1 - ti) * (1 - tj) + b * ti * (1 - tj) + c * (1 - ti) * tj + d * ti * tj

    def _ij(self, lat, lon):
        fi = ((lon - self.lon0) % 360.0) / self.di
        fj = ((lat - self.lat0) / self.dj) * (1 if self.jpos else -1)
        return fi, fj

    def valor(self, lat, lon):
        """Bilineal; si alguna esquina no tiene dato (tierra en el modelo de olas) promedia las que sí;
        si ninguna tiene, busca el dato más cercano a una o dos celdas."""
        fi, fj = self._ij(lat, lon)
        i0, j0 = int(math.floor(fi)), int(math.floor(fj))
        if j0 < 0 or j0 + 1 >= self.nj:
            return None
        ti, tj = fi - i0, fj - j0
        esq = []
        for dj_, wj in ((0, 1 - tj), (1, tj)):
            for di_, wi in ((0, 1 - ti), (1, ti)):
                x = self.v[j0 + dj_, (i0 + di_) % self.ni]
                esq.append((x, wi * wj))
        ok = [(x, w) for x, w in esq if not math.isnan(x)]
        if len(ok) == 4:
            return float(sum(x * w for x, w in ok))
        if ok:
            sw = sum(w for _, w in ok)
            return float(sum(x * w for x, w in ok) / sw) if sw > 0 else float(np.mean([x for x, _ in ok]))
        for r in (1, 2):
            mejor = None
            for dj_ in range(-r, r + 2):
                for di_ in range(-r, r + 2):
                    jj = j0 + dj_
                    if 0 <= jj < self.nj:
                        x = self.v[jj, (i0 + di_) % self.ni]
                        if not math.isnan(x):
                            d = (jj - fj) ** 2 + (i0 + di_ - fi) ** 2
                            if mejor is None or d < mejor[0]:
                                mejor = (d, float(x))
            if mejor:
                return mejor[1]
        return None


# ---------------------------------------------------------------- puntos
def destino(lat, lon, az, km):
    R = 6371.0
    d, a, la, lo = km / R, math.radians(az), math.radians(lat), math.radians(lon)
    la2 = math.asin(math.sin(la) * math.cos(d) + math.cos(la) * math.sin(d) * math.cos(a))
    lo2 = lo + math.atan2(math.sin(a) * math.sin(d) * math.cos(la), math.cos(d) - math.sin(la) * math.sin(la2))
    return math.degrees(la2), math.degrees(lo2)


def cargar_puntos():
    pts = []
    with open(os.path.join(AQUI, "puntos.json"), encoding="utf-8") as f:
        for p in json.load(f):
            q = dict(p)
            q["tipo"] = "costa"
            if p.get("mira") is not None and not p.get("reparado"):
                q["mar"] = destino(p["lat"], p["lon"], p["mira"], 15)   # el dato de olas se toma 15 km mar adentro
            pts.append(q)
    try:
        t = pedir(METAR_URL)
        est = json.loads(t.decode("utf-8")) if t else []
        vistos = set()
        for e in est:
            icao = str(e.get("icaoId") or "")
            la, lo = e.get("lat"), e.get("lon")
            if not icao.startswith("SA") or icao in vistos or la is None or lo is None:
                continue
            vistos.add(icao)
            nombre = re.sub(r",\s*[A-Z]{1,2}\s*,\s*[A-Z]{2}$", "", str(e.get("name") or icao))
            pts.append({"id": icao, "nombre": nombre, "lat": float(la), "lon": float(lo), "tipo": "aeropuerto"})
        log("Estaciones de aeropuerto:", len(vistos))
    except Exception as e:
        log("No se pudo leer la lista de aeropuertos:", e)
    return pts


# ---------------------------------------------------------------- armado
def r1(x, d=1):
    return None if x is None or (isinstance(x, float) and math.isnan(x)) else round(x, d)


G_LATS = np.array([G_N - j * G_D for j in range(G_NJ)])
G_LONS = np.array([G_O + i * G_D for i in range(G_NI)])


def enteros(a, fac=10.0):
    return [None if not np.isfinite(x) else int(round(float(x) * fac)) for x in np.asarray(a).ravel()]


def grilla_mapa(g, go=None):
    """Viento (u, v en m/s), ráfagas (m/s), temperatura (°C) y olas del GFS-Wave (altura en m, dirección de donde
    vienen en grados, período en s) en la grilla del mapa. En tierra las olas quedan sin dato."""
    out = {}
    if go and "hs" in go and "dir" in go:
        hs = go["hs"].region(G_LATS, G_LONS)
        hs[(hs < 0) | (hs > 25)] = np.nan
        out["o"] = enteros(hs)
        # la dirección se promedia como vector para no mezclar 350° con 10°
        rad = np.radians(go["dir"].v)
        cs, sn = Grilla.__new__(Grilla), Grilla.__new__(Grilla)
        for x, val in ((cs, np.cos(rad)), (sn, np.sin(rad))):
            x.__dict__.update({k: getattr(go["dir"], k) for k in ("ni", "nj", "lat0", "lon0", "di", "dj", "jpos")}); x.v = val
        d = (np.degrees(np.arctan2(sn.region(G_LATS, G_LONS), cs.region(G_LATS, G_LONS))) + 360.0) % 360.0
        d[~np.isfinite(hs)] = np.nan
        out["w"] = enteros(d, 1.0)
        if "per" in go:
            pe = go["per"].region(G_LATS, G_LONS)
            pe[~np.isfinite(hs) | (pe < 0) | (pe > 30)] = np.nan
            out["p"] = enteros(pe, 1.0)
    if "u" in g and "v" in g:
        out["u"] = enteros(g["u"].region(G_LATS, G_LONS))
        out["v"] = enteros(g["v"].region(G_LATS, G_LONS))
    if "racha" in g:
        out["g"] = enteros(np.clip(g["racha"].region(G_LATS, G_LONS), 0, 90))
    if "temp" in g:
        out["t"] = enteros(g["temp"].region(G_LATS, G_LONS) - 273.15)
    return out


def procesar_paso(fecha, ciclo, fh, puntos, con_olas, con_grilla=False):
    atm, ventanas = bajar_campos(url_atm(fecha, ciclo, fh), ATM)
    ola = bajar_campos(url_ola(fecha, ciclo, fh), OLA)[0] if con_olas else {}
    g = {k: Grilla(b) for k, b in atm.items()}
    go = {k: Grilla(b) for k, b in ola.items()}
    mapa = None
    if con_grilla:
        try:
            mapa = grilla_mapa(g, go)
        except Exception as e:
            log("No se pudo armar la grilla del plazo", fh, e)
    filas = []
    for p in puntos:
        la, lo = p["lat"], p["lon"]
        val = lambda k: g[k].valor(la, lo) if k in g else None
        u, v = val("u"), val("v")
        vel = math.hypot(u, v) * 3.6 if u is not None and v is not None else None
        dire = (270.0 - math.degrees(math.atan2(v, u))) % 360.0 if u is not None and v is not None else None
        t = val("temp")
        fila = {
            "viento": r1(vel, 0), "dir": r1(dire, 0), "racha": r1(val("racha") * 3.6 if val("racha") is not None else None, 0),
            "temp": r1(t - 273.15 if t is not None else None), "hr": r1(val("hr"), 0),
            "presion": r1(val("presion") / 100.0 if val("presion") is not None else None),
            # sin redondear: si vienen como promedio de un período, se desarman después (ver por_hora)
            "nubes": val("nubes"), "lluvia": val("lluvia") * 3600.0 if val("lluvia") is not None else None,
            "visib": r1(val("visib") / 1000.0 if val("visib") is not None else None, 1),
        }
        if p.get("mar") and go:
            mla, mlo = p["mar"]
            for clave in ("hs", "per", "dir", "mv_h", "mv_per", "mv_dir", "sw_h", "sw_per", "sw_dir"):
                x = go[clave].valor(mla, mlo) if clave in go else None
                fila["o_" + clave] = r1(x, 2 if clave.endswith("h") or clave == "hs" else 0 if "dir" in clave else 1)
        filas.append(fila)
    return fh, filas, sorted(atm.keys()), sorted(ola.keys()), ventanas, mapa


def por_hora(horas, valores, ventanas):
    """Pasa de "promedio desde el inicio del período" al valor del tramo entre un plazo y el anterior.
    Si el plazo anterior está en el mismo período (mismo inicio), se descuenta lo que ya estaba promediado:
    v = (prom_actual * (h - a) - prom_anterior * (h_ant - a)) / (h - h_ant)."""
    out, ant = [], None
    for h, v in zip(horas, valores):
        w = ventanas.get(h)
        r = v
        if v is not None and w and w[1] == h and ant is not None:
            ha, va, wa = ant
            if wa and wa[0] == w[0] and ha > w[0] and va is not None and h > ha:
                r = (v * (h - w[0]) - va * (ha - w[0])) / (h - ha)
        out.append(r)
        ant = (h, v, w)
    return out


def main():
    if not SIN_ENVIO and (not SECRET or not WORKER):
        log("Faltan RELEVO_SECRET o WORKER_URL")
        sys.exit(1)
    c, fecha, ciclo = corrida_disponible()
    if not c:
        log("No hay una corrida completa disponible todavía.")
        sys.exit(1)
    log("Corrida GFS:", fecha, ciclo + "z")
    puntos = cargar_puntos()
    log("Puntos:", len(puntos))
    con_olas = bool(pedir(url_ola(fecha, ciclo, 0) + ".idx", cabeza=True))
    log("Olas (GFS-Wave):", "sí" if con_olas else "no disponible en esta corrida")

    res, faltan, vars_atm, vars_ola, vent = {}, [], set(), set(), {}
    ahora = dt.datetime.now(dt.timezone.utc)
    en_mapa = lambda fh: ahora - dt.timedelta(hours=GRILLA_ANTES) <= c + dt.timedelta(hours=fh) <= ahora + dt.timedelta(hours=GRILLA_DESPUES)
    mapas = {}
    with cf.ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(procesar_paso, fecha, ciclo, fh, puntos, con_olas, en_mapa(fh)) for fh in HORAS]
        for f in cf.as_completed(futs):
            try:
                fh, filas, va, vo, vv, mp = f.result()
                if mp:
                    mapas[(c + dt.timedelta(hours=fh)).strftime("%Y-%m-%dT%H")] = mp
                res[fh] = filas
                vent[fh] = vv
                vars_atm.update(va); vars_ola.update(vo)
                if "u" not in va:
                    faltan.append(fh)
            except Exception as e:
                log("Error en un plazo:", e)
    log("Plazos leídos:", len(res), "de", len(HORAS), "· sin viento:", sorted(faltan)[:10])
    log("Variables atmósfera:", sorted(vars_atm)); log("Variables olas:", sorted(vars_ola))
    ej = vent.get(7) or vent.get(min(vent)) if vent else {}
    log("Datos promediados por período (ej. plazo 7):", ej or "ninguno")
    if len(res) < len(HORAS) * 0.8:
        log("Faltan demasiados plazos: no se manda nada.")
        sys.exit(1)

    horas_ok = [fh for fh in HORAS if fh in res]
    arg = lambda fh: (c + dt.timedelta(hours=fh) - dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:00")
    salida = []
    for k, p in enumerate(puntos):
        serie = {}
        claves = list(res[horas_ok[0]][k].keys())
        for cl in claves:
            serie[cl] = [res[fh][k].get(cl) for fh in horas_ok]
        for cl, lim in (("lluvia", None), ("nubes", 100.0)):
            if cl in serie:
                v = por_hora(horas_ok, serie[cl], {fh: vent.get(fh, {}).get(cl) for fh in horas_ok})
                v = [None if x is None else max(0.0, x if lim is None else min(lim, x)) for x in v]
                serie[cl] = [r1(x, 1 if cl == "lluvia" else 0) for x in v]
        if not any(x is not None for x in serie.get("viento", [])):
            continue
        salida.append({"id": p["id"], "nombre": p["nombre"], "lat": p["lat"], "lon": p["lon"], "tipo": p["tipo"],
                       "datos": {"horas": [arg(fh) for fh in horas_ok], "serie": serie, "mar": p.get("mar")}})
    corrida = fecha + ciclo
    log("Puntos con datos:", len(salida))

    if SIN_ENVIO:
        with open(SALIDA_PRUEBA, "w", encoding="utf-8") as f:
            json.dump({"modelo": "GFS", "corrida": corrida, "puntos": salida}, f, ensure_ascii=False)
        log("Guardado en", SALIDA_PRUEBA)
        enviar_grillas(corrida, mapas)
        return

    ok = True
    for i in range(0, len(salida), 40):
        tanda = salida[i:i + 40]
        cuerpo = json.dumps({"modelo": "GFS", "corrida": corrida, "puntos": tanda, "total": len(salida), "olas": con_olas},
                            ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        firma = hmac.new(SECRET.encode("utf-8"), cuerpo, hashlib.sha256).hexdigest()
        req = urllib.request.Request(WORKER + "/api/interno/modelos", data=cuerpo, method="POST",
                                     headers={"Content-Type": "application/json", "X-Firma": firma, **UA})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                log("Respuesta del worker:", r.status, "(%d puntos)" % len(tanda), r.read()[:120])
        except urllib.error.HTTPError as e:
            ok = False
            log("Respuesta del worker:", e.code, e.read()[:200])
        except Exception as e:
            ok = False
            log("No se pudo enviar:", e)
    try:
        enviar_grillas(corrida, mapas)
    except Exception as e:
        log("No se pudieron mandar las grillas del mapa:", e)
    if not ok:
        sys.exit(1)


def enviar_grillas(corrida, mapas):
    enviadas, tam = 0, 0
    for h in sorted(mapas):
        if "u" not in mapas[h]:
            continue
        b = json.dumps({"modelo": "gfs", "corrida": corrida, "hora": h,
                        "grilla": {"n": G_N, "o": G_O, "d": G_D, "ni": G_NI, "nj": G_NJ}, "vars": mapas[h]},
                       separators=(",", ":")).encode("utf-8")
        tam = len(b)
        if SIN_ENVIO:
            with open("grilla-gfs-%s.json" % h, "wb") as f:
                f.write(b)
            enviadas += 1
            continue
        firma = hmac.new(SECRET.encode("utf-8"), b, hashlib.sha256).hexdigest()
        req = urllib.request.Request(WORKER + "/api/interno/grilla", data=b, method="POST",
                                     headers={"Content-Type": "application/json", "X-Firma": firma, **UA})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                r.read()
                enviadas += 1
        except urllib.error.HTTPError as e:
            log("Grilla %s: respuesta del worker %s %s" % (h, e.code, e.read()[:150]))
        except Exception as e:
            log("Grilla %s: no se pudo enviar (%s)" % (h, e))
    log("Grillas del mapa enviadas: %d de %d (%.0f KB cada una aprox.)" % (enviadas, len(mapas), tam / 1024))


if __name__ == "__main__":
    main()
