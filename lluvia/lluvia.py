#!/usr/bin/env python3
"""
Lluvia estimada por satélite para el mapa de Pesca Mar del Plata (capa de prueba, oculta).

- Fuente: NOAA Enterprise Rain Rate del GOES-19 (el reemplazo oficial del RRQPE, que NOAA retiró el 2/11/2026),
  en el depósito público noaa-enterprise-rainrate-pds (prefijo G19/ABI-L2-FLDK-RainfallRate/). Es la tasa de lluvia
  instantánea en mm/h, de unos 2 km, cada 10 minutos, con 15 a 20 minutos de demora. Datos abiertos de NOAA: sin clave.
- El satélite no ve la lluvia: la calcula por la temperatura y las propiedades de las nubes. Anda bien con tormentas y
  chaparrones; la llovizna o la lluvia débil de nubes bajas puede no aparecer.
- Cada corrida le pregunta al worker qué imágenes ya tiene, baja las que faltan de las últimas 2 horas (las más nuevas
  primero, como mucho MAX_POR_CORRIDA), recorta la zona del mapa y arma:
    · un PNG con 6 niveles de intensidad, en la proyección del mapa (Mercator), listo para ponerlo encima;
    · la lista de celdas de 0,1° con lluvia: [lat ×100, lon ×100, mm/h ×10] (para el aviso de «se acerca lluvia»).
  Lo manda firmado al worker (/api/interno/lluvia), una imagen por pedido.
- No supone el formato del archivo: busca la variable de lluvia y la grilla (la del satélite con x/y, o lat/lon) y deja
  escrito en el registro lo que encontró. Si NOAA cambia algo, ese registro dice qué.
- Sin claves en el código: RELEVO_SECRET y WORKER_URL las carga GitHub (las mismas del relevo del SMN).
- Para probar sin mandar nada: LLUVIA_SIN_ENVIO=1 (guarda los PNG y JSON en la carpeta LLUVIA_SALIDA).
  Con LLUVIA_ARCHIVO=ruta.nc procesa ese archivo local en vez de bajar.
"""
import os, sys, re, json, time, hmac, hashlib, datetime, io, zlib, struct, base64
import urllib.request, urllib.error
import xml.etree.ElementTree as ET

import numpy as np
import h5py

SECRET = os.environ.get("RELEVO_SECRET", "")
WORKER = os.environ.get("WORKER_URL", "").rstrip("/")
SIN_ENVIO = os.environ.get("LLUVIA_SIN_ENVIO") == "1"
SALIDA = os.environ.get("LLUVIA_SALIDA", "salida-lluvia")
ARCHIVO_LOCAL = os.environ.get("LLUVIA_ARCHIVO", "")
BASE = os.environ.get("LLUVIA_URL", "https://noaa-enterprise-rainrate-pds.s3.amazonaws.com").rstrip("/")
PREFIJO = os.environ.get("LLUVIA_PREFIJO", "G19/ABI-L2-FLDK-RainfallRate/")
UA = {"User-Agent": "PescaMDP-lluvia/1.0 (+https://pescamardelplata.app)"}

# Zona del mapa (la misma de los rayos): media Sudamérica y el mar argentino
LAT_N, LAT_S, LON_O, LON_E = -15.0, -58.0, -82.0, -38.0
PASO = 0.05                  # grados por píxel (en longitud; en latitud, lo mismo en la escala de Mercator)
CELDA = 0.1                  # grados, para la lista de celdas
VENTANA = 2 * 3600 + 300     # segundos hacia atrás (las últimas 2 horas)
MAX_POR_CORRIDA = 4          # imágenes nuevas por corrida (la primera vez, el resto lo completan las siguientes)
TIEMPO_MAX = 200             # segundos de trabajo por corrida
MAX_CELDAS = 40000
# Cortes en mm/h: nivel 1 = desde 0,5; 2 = desde 2; 3 = desde 5; 4 = desde 10; 5 = desde 20; 6 = desde 40
CORTES = [0.5, 2.0, 5.0, 10.0, 20.0, 40.0]
# Colores de cada nivel (el rojo queda para las alertas del SMN). Índice 0 = transparente.
COLORES = ["#000000", "#9CCFF7", "#3F9DEB", "#39BC68", "#F3D23B", "#F28C28", "#C45BDB"]


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def pedir(url, intentos=3, espera=25):
    for k in range(intentos):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=espera) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if k == intentos - 1:
                log("Error", e.code, url)
        except Exception as e:
            if k == intentos - 1:
                log("No se pudo bajar", url, e)
        time.sleep(1.5 * (k + 1))
    return None


# ---------------------------------------------------------------- archivos en el depósito de NOAA
def listar(prefijo):
    """(subcarpetas, archivos) de una carpeta del depósito (con delimitador "/")."""
    subs, claves, token = [], [], None
    for _ in range(30):
        url = BASE + "/?list-type=2&delimiter=/&prefix=" + urllib.request.quote(prefijo, safe="/") + \
            ("&continuation-token=" + urllib.request.quote(token, safe="") if token else "")
        x = pedir(url)
        if not x:
            break
        raiz = ET.fromstring(x)
        ns = {"s": raiz.tag.split("}")[0].strip("{")} if raiz.tag.startswith("{") else {}
        q = (lambda t: "s:" + t) if ns else (lambda t: t)
        for c in raiz.findall(q("CommonPrefixes"), ns):
            p = c.find(q("Prefix"), ns)
            if p is not None and p.text:
                subs.append(p.text)
        for c in raiz.findall(q("Contents"), ns):
            k = c.find(q("Key"), ns)
            if k is not None and k.text and k.text.endswith(".nc"):
                claves.append(k.text)
        trunc = raiz.find(q("IsTruncated"), ns)
        nt = raiz.find(q("NextContinuationToken"), ns)
        if trunc is not None and trunc.text == "true" and nt is not None:
            token = nt.text
        else:
            break
    return sorted(subs), sorted(claves)


def archivos_recientes():
    """Baja por las carpetas (año/día/hora o la que sea) quedándose con las 3 más nuevas de cada nivel,
    hasta encontrar los archivos. Así no depende de cómo estén ordenadas."""
    nivel, claves = [PREFIJO], []
    for _ in range(6):
        nuevos = []
        for p in nivel:
            subs, cl = listar(p)
            claves += cl
            nuevos += subs
        if not nuevos:
            break
        nivel = sorted(nuevos)[-3:]
    return sorted(set(claves))


def _fecha_ok(a, mes, dia, h, mi, s):
    try:
        return datetime.datetime(a, mes, dia, h, mi, s, tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return None


def hora_nombre(nombre, cerca=None):
    """Hora de inicio (segundos UTC) que dice el nombre del archivo:
    _sAAAADDDHHMMSSd (formato GOES, 14 cifras) o _sAAAAMMDDHHMMSSd (formato Enterprise, 15 cifras).
    Si el nombre admite las dos lecturas, se queda con la más cercana a `cerca` (ahora)."""
    m = re.search(r"_s(\d{13,15})", nombre)
    if not m:
        return None
    d = m.group(1)
    opciones = []
    a = int(d[0:4])
    if len(d) >= 13:      # con día del año
        dj = int(d[4:7])
        if 1 <= dj <= 366:
            t = _fecha_ok(a, 1, 1, int(d[7:9]), int(d[9:11]), int(d[11:13]))
            if t is not None:
                opciones.append(t + (dj - 1) * 86400)
    if len(d) == 15:      # con mes y día
        t = _fecha_ok(a, int(d[4:6]), int(d[6:8]), int(d[8:10]), int(d[10:12]), int(d[12:14]))
        if t is not None:
            opciones.append(t)
    if not opciones:
        return None
    ref = cerca if cerca is not None else time.time()
    return min(opciones, key=lambda t: abs(t - ref))


# ---------------------------------------------------------------- lectura del NetCDF (HDF5)
def es_cierto(v):
    if v is None:
        return False
    if isinstance(v, (bytes, str)):
        return (v.decode() if isinstance(v, bytes) else v).lower() == "true"
    try:
        x = np.asarray(v).ravel()
        return len(x) > 0 and es_cierto(x[0].item() if hasattr(x[0], "item") else x[0])
    except Exception:
        return False


def num(v):
    try:
        return float(np.asarray(v).ravel()[0])
    except Exception:
        return None


def texto(v):
    if v is None:
        return ""
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    if isinstance(v, np.ndarray):
        return " ".join(texto(x) for x in v.ravel())
    return str(v)


def leer(ds, sl=()):
    """Lee (una parte de) una variable aplicando _Unsigned, relleno, escala y desplazamiento."""
    a = np.asarray(ds[sl] if sl != () else ds[()])
    at = ds.attrs
    if es_cierto(at.get("_Unsigned")) and a.dtype.kind == "i":
        a = a.view(a.dtype.str.replace("i", "u"))
    sin_signo = a.dtype.kind == "u"
    relleno = at.get("_FillValue")
    a = a.astype("float32")
    if relleno is not None:
        ra = np.asarray(relleno).ravel()
        if ra.size:
            rv = ra[0].item()
            if sin_signo and ra.dtype.kind == "i" and rv < 0:
                rv = rv + 2 ** (8 * ra.dtype.itemsize)
            a[a == np.float32(rv)] = np.nan
    esc, off = num(at.get("scale_factor")), num(at.get("add_offset"))
    if esc is not None:
        a = a * np.float32(esc)
    if off is not None:
        a = a + np.float32(off)
    return a


def conjuntos(f):
    """Todas las variables del archivo: {nombre: dataset}."""
    out = {}
    def ver(n, o):
        if isinstance(o, h5py.Dataset):
            out[n] = o
    f.visititems(ver)
    return out


def describir(f, V):
    """Una línea por variable (para el registro)."""
    partes = []
    for n, d in V.items():
        u = texto(d.attrs.get("units"))
        partes.append("%s%s %s%s" % (n, list(d.shape), d.dtype, (" [" + u + "]") if u else ""))
    return "; ".join(partes)


NOMBRES_LLUVIA = ["RRQPE", "RainRate", "rain_rate", "RainfallRate", "Rainfall_Rate", "rainfall_rate", "RR", "precipitation", "Precipitation", "QPE"]


def buscar_lluvia(V):
    for n in NOMBRES_LLUVIA:
        for k, d in V.items():
            if k.split("/")[-1] == n and len(d.shape) >= 2:
                return k
    for k, d in V.items():
        b = k.split("/")[-1].lower()
        if len(d.shape) >= 2 and d.dtype.kind in "iuf" and re.search(r"rain|rr|qpe|precip", b) and not re.search(r"dqf|flag|qual|lat|lon", b):
            return k
    return None


def buscar(V, nombres, dims=None):
    for n in nombres:
        for k, d in V.items():
            if k.split("/")[-1] == n and (dims is None or len(d.shape) == dims):
                return k
    return None


def proyeccion(f, V, var):
    """Atributos de la proyección del satélite (geoestacionaria), si los hay."""
    gm = texto(V[var].attrs.get("grid_mapping"))
    cand = [gm] if gm and gm in V else []
    cand += [k for k, d in V.items() if "perspective_point_height" in d.attrs]
    for k in cand:
        at = V[k].attrs
        if "perspective_point_height" in at:
            P = {x: num(at.get(x)) for x in ("perspective_point_height", "semi_major_axis", "semi_minor_axis", "longitude_of_projection_origin")}
            if all(v is not None for v in P.values()):
                P["sweep"] = texto(at.get("sweep_angle_axis")) or "x"
                return P
    if "perspective_point_height" in f.attrs:
        at = f.attrs
        P = {x: num(at.get(x)) for x in ("perspective_point_height", "semi_major_axis", "semi_minor_axis", "longitude_of_projection_origin")}
        if all(v is not None for v in P.values()):
            P["sweep"] = texto(at.get("sweep_angle_axis")) or "x"
            return P
    return None


# ---------------------------------------------------------------- la grilla de salida (Mercator, como el mapa)
def merc(lat):
    return np.degrees(np.log(np.tan(np.pi / 4 + np.radians(lat) / 2)))


def merc_inv(y):
    return np.degrees(2 * np.arctan(np.exp(np.radians(y))) - np.pi / 2)


def grilla_salida():
    w = int(round((LON_E - LON_O) / PASO))
    yN, yS = float(merc(LAT_N)), float(merc(LAT_S))
    h = int(round((yN - yS) / PASO))
    lon = LON_O + (np.arange(w) + 0.5) * (LON_E - LON_O) / w
    lat = merc_inv(yN - (np.arange(h) + 0.5) * (yN - yS) / h)
    LON, LAT = np.meshgrid(lon, lat)
    return LAT, LON


def a_satelite(lat, lon, P):
    """Latitud/longitud -> ángulos de barrido x, y (radianes) del satélite geoestacionario (barrido en x, como el GOES),
    y si el punto se ve desde el satélite."""
    a, b = P["semi_major_axis"], P["semi_minor_axis"]
    H = P["perspective_point_height"] + a
    l0 = np.radians(P["longitude_of_projection_origin"])
    phi, lam = np.radians(lat), np.radians(lon)
    phic = np.arctan((b * b) / (a * a) * np.tan(phi))
    e2 = (a * a - b * b) / (a * a)
    rc = b / np.sqrt(1 - e2 * np.cos(phic) ** 2)
    sx = H - rc * np.cos(phic) * np.cos(lam - l0)
    sy = -rc * np.cos(phic) * np.sin(lam - l0)
    sz = rc * np.sin(phic)
    visible = H * (H - sx) >= sy * sy + (a * a) / (b * b) * sz * sz
    if P.get("sweep", "x").strip().lower() == "y":
        x = np.arctan(-sy / sx)
        y = np.arcsin(sz / np.sqrt(sx * sx + sy * sy + sz * sz))
    else:
        x = np.arcsin(-sy / np.sqrt(sx * sx + sy * sy + sz * sz))
        y = np.arctan(sz / sx)
    return x, y, visible


def indices(eje, valores):
    """Índice más cercano de `valores` en un eje regular (creciente o decreciente); -1 si cae afuera."""
    eje = np.asarray(eje, dtype="float64")
    n = eje.size
    if n < 2:
        return np.full(valores.shape, -1)
    d = (eje[-1] - eje[0]) / (n - 1)
    i = np.rint((valores - eje[0]) / d)
    i[~np.isfinite(i)] = -1
    i = i.astype("int64")
    i[(i < 0) | (i >= n)] = -1
    return i


_mapa_cache = {}


def mapear(f, V, var, LAT, LON):
    """Para cada píxel de salida, el (fila, columna) del archivo, según su grilla. Devuelve (fil, col, descripción)."""
    d = V[var]
    forma = d.shape[-2:]
    P = proyeccion(f, V, var)
    kx, ky = buscar(V, ["x"], 1), buscar(V, ["y"], 1)
    if P and kx and ky:
        x, y = leer(V[kx]), leer(V[ky])
        clave = ("geo", round(float(x[0]), 8), round(float(y[0]), 8), x.size, y.size, tuple(sorted(P.items())))
        if clave not in _mapa_cache:
            sx, sy, vis = a_satelite(LAT, LON, P)
            col, fil = indices(x, sx), indices(y, sy)
            fil[~vis] = -1
            col[~vis] = -1
            _mapa_cache[clave] = (fil, col)
        fil, col = _mapa_cache[clave]
        if forma == (x.size, y.size) and forma != (y.size, x.size):
            fil, col = col, fil     # guardado al revés (x, y)
        return fil, col, "grilla del satélite (x/y, lon %.1f)" % P["longitude_of_projection_origin"]
    kla = buscar(V, ["lat", "latitude", "Latitude", "LAT", "Lat"], 1)
    klo = buscar(V, ["lon", "longitude", "Longitude", "LON", "Lon"], 1)
    if kla and klo:
        la, lo = leer(V[kla]), leer(V[klo])
        lon_obj = np.where(LON < 0, LON + 360, LON) if np.nanmax(lo) > 180 else LON
        clave = ("ll", float(la[0]), float(lo[0]), la.size, lo.size)
        if clave not in _mapa_cache:
            _mapa_cache[clave] = (indices(la, LAT), indices(lo, lon_obj))
        fil, col = _mapa_cache[clave]
        if forma == (lo.size, la.size) and forma != (la.size, lo.size):
            fil, col = col, fil
        return fil, col, "grilla lat/lon (%.3f°)" % abs(float(la[1] - la[0]))
    raise RuntimeError("No encontré la grilla (ni x/y con la proyección del satélite ni lat/lon de una dimensión)")


def calidad_ok(dqf):
    """Valores de calidad aceptables según flag_meanings (si no dice nada, solo el 0)."""
    at = dqf.attrs
    vals, sig = at.get("flag_values"), texto(at.get("flag_meanings")).split()
    if vals is not None and sig and len(np.asarray(vals).ravel()) == len(sig):
        ok = [int(v) for v, s in zip(np.asarray(vals).ravel(), sig)
              if re.search(r"good|degraded|ok\b", s, re.I) and not re.search(r"invalid|space|bad|no_?value|missing|fill", s, re.I)]
        if ok:
            return set(ok), " ".join(sig)
    return {0}, " ".join(sig)


def a_mm_h(a, unidades):
    u = (unidades or "").lower().replace(" ", "")
    if "in" in u and "mm" not in u:
        return a * 25.4, "pulgadas/h → mm/h"
    if "kgm-2s-1" in u or "kg/m2/s" in u or "mm/s" in u:
        return a * 3600, "por segundo → por hora"
    return a, "mm/h"


def procesar(b, nombre, LAT, LON, primera):
    """bytes del NetCDF -> dict con la imagen y las celdas, o None si no sirve."""
    with h5py.File(io.BytesIO(b), "r") as f:
        V = conjuntos(f)
        if primera:
            log("Variables del archivo:", describir(f, V)[:1500])
        var = buscar_lluvia(V)
        if not var:
            raise RuntimeError("No encontré la variable de lluvia")
        fil, col, como = mapear(f, V, var, LAT, LON)
        ok = (fil >= 0) & (col >= 0)
        if not ok.any():
            raise RuntimeError("La zona del mapa no cae dentro del archivo")
        r0, r1, c0, c1 = int(fil[ok].min()), int(fil[ok].max()) + 1, int(col[ok].min()), int(col[ok].max()) + 1
        d = V[var]
        pre = (0,) * (len(d.shape) - 2)      # si tiene una dimensión de tiempo adelante, la primera
        rec = leer(d, pre + (slice(r0, r1), slice(c0, c1)))
        unidades = texto(d.attrs.get("units"))
        rec, conv = a_mm_h(rec, unidades)
        kq = buscar(V, ["DQF", "dqf", "DQF_Overall", "quality_flag", "QC"])
        if kq and V[kq].shape[-2:] == d.shape[-2:]:
            q = np.asarray(V[kq][pre + (slice(r0, r1), slice(c0, c1))])
            buenos, sig = calidad_ok(V[kq])
            rec[~np.isin(q, list(buenos))] = np.nan
        else:
            buenos, sig, kq = None, "", None
        val = np.full(LAT.shape, np.nan, dtype="float32")
        val[ok] = rec[fil[ok] - r0, col[ok] - c0]
        t, s = None, texto(f.attrs.get("time_coverage_start")).strip()
        if s:
            try:
                dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
                t = (dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)).timestamp()
            except ValueError:
                t = None
        if primera:
            log("Lluvia en «%s» (%s, %s), %s; calidad: %s" % (var, unidades or "sin unidades", conv, como,
                ("«%s» acepta %s de: %s" % (kq, sorted(buenos), sig[:200])) if kq else "sin variable de calidad"))
    if t is None:
        t = hora_nombre(nombre)
    if t is None:
        raise RuntimeError("No sé de qué hora es el archivo")
    t = int(t // 60 * 60)
    v = np.nan_to_num(val, nan=0.0)
    nivel = np.digitize(v, CORTES).astype("uint8")      # 0 = sin lluvia, 1..6
    # celdas de 0,1° con el máximo de cada una
    ci = np.floor(LAT / CELDA).astype("int64")
    cj = np.floor(LON / CELDA).astype("int64")
    m = v >= CORTES[0]
    celdas = []
    if m.any():
        clave = ci[m] * 100000 + (cj[m] + 50000)
        orden = np.argsort(clave)
        cl, vv = clave[orden], v[m][orden]
        unicos, ini = np.unique(cl, return_index=True)
        maximos = np.maximum.reduceat(vv, ini)
        for u, mx in zip(unicos.tolist(), maximos.tolist()):
            a, bj = u // 100000, u % 100000 - 50000
            celdas.append([int(round((a + 0.5) * CELDA * 100)), int(round((bj + 0.5) * CELDA * 100)), int(round(min(mx, 300) * 10))])
        if len(celdas) > MAX_CELDAS:
            celdas.sort(key=lambda c: -c[2])
            celdas = celdas[:MAX_CELDAS]
    return {"t": t, "nivel": nivel, "max": float(v.max()), "px": int(m.sum()), "celdas": celdas,
            "validos": float(np.isfinite(val).mean())}


def png_paleta(idx):
    """PNG de 8 bits con paleta (índice 0 transparente), sin librerías extra."""
    h, w = idx.shape
    crudo = np.hstack([np.zeros((h, 1), dtype="uint8"), idx]).tobytes()
    def trozo(tipo, datos):
        return struct.pack(">I", len(datos)) + tipo + datos + struct.pack(">I", zlib.crc32(tipo + datos) & 0xFFFFFFFF)
    pal = b"".join(bytes.fromhex(c[1:]) for c in COLORES)
    transp = bytes([0] + [255] * (len(COLORES) - 1))
    return (b"\x89PNG\r\n\x1a\n" + trozo(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 3, 0, 0, 0)) + trozo(b"PLTE", pal) +
            trozo(b"tRNS", transp) + trozo(b"IDAT", zlib.compress(crudo, 9)) + trozo(b"IEND", b""))


# ---------------------------------------------------------------- envío
def lo_que_tiene_el_worker():
    if SIN_ENVIO or not WORKER:
        return set()
    x = pedir(WORKER + "/api/clima/lluvia?meta=1")
    try:
        d = json.loads(x) if x else None
        return {int(t) for t in (d or {}).get("tiene", [])}
    except Exception:
        return set()


def mandar(r, nombre):
    png = png_paleta(r["nivel"])
    cuerpo = json.dumps({"fuente": "NOAA Enterprise Rain Rate (GOES-19)", "t": r["t"], "archivo": nombre.rsplit("/", 1)[-1][:120],
                         "b": [LAT_S, LON_O, LAT_N, LON_E], "w": int(r["nivel"].shape[1]), "h": int(r["nivel"].shape[0]),
                         "png": base64.b64encode(png).decode("ascii"), "celda": CELDA, "celdas": r["celdas"],
                         "max": int(round(min(r["max"], 300) * 10)), "px": r["px"]}, separators=(",", ":")).encode("utf-8")
    hora = time.strftime("%H:%M", time.gmtime(r["t"]))
    if SIN_ENVIO:
        os.makedirs(SALIDA, exist_ok=True)
        with open(os.path.join(SALIDA, "%d.png" % r["t"]), "wb") as f:
            f.write(png)
        with open(os.path.join(SALIDA, "%d.json" % r["t"]), "wb") as f:
            f.write(cuerpo)
        log("Prueba: %s UTC guardada (imagen %d KB, %d celdas con lluvia, máx %.1f mm/h), no se mandó"
            % (hora, len(png) // 1024, len(r["celdas"]), r["max"]))
        return True
    firma = hmac.new(SECRET.encode("utf-8"), cuerpo, hashlib.sha256).hexdigest()
    req = urllib.request.Request(WORKER + "/api/interno/lluvia", data=cuerpo, method="POST",
                                 headers={"Content-Type": "application/json", "X-Firma": firma, **UA})
    try:
        with urllib.request.urlopen(req, timeout=60) as rr:
            log("%s UTC: imagen %d KB, %d celdas con lluvia, máx %.1f mm/h → worker %d %s"
                % (hora, len(png) // 1024, len(r["celdas"]), r["max"], rr.status, rr.read()[:120].decode("utf-8", "replace")))
            return True
    except urllib.error.HTTPError as e:
        log("%s UTC → worker respondió %d %s" % (hora, e.code, e.read()[:200]))
    except Exception as e:
        log("%s UTC → no se pudo mandar: %s" % (hora, e))
    return False


def main():
    if not SIN_ENVIO and (not SECRET or not WORKER):
        log("Faltan RELEVO_SECRET o WORKER_URL")
        sys.exit(1)
    limite = time.time() + TIEMPO_MAX
    LAT, LON = grilla_salida()
    log("Zona %g..%g / %g..%g, imagen de %dx%d" % (LAT_S, LAT_N, LON_O, LON_E, LAT.shape[1], LAT.shape[0]))
    if ARCHIVO_LOCAL:
        with open(ARCHIVO_LOCAL, "rb") as f:
            r = procesar(f.read(), os.path.basename(ARCHIVO_LOCAL), LAT, LON, True)
        log("Datos válidos en la zona: %d%%" % round(r["validos"] * 100))
        mandar(r, os.path.basename(ARCHIVO_LOCAL))
        return
    ahora = time.time()
    claves = archivos_recientes()
    if not claves:
        log("No encontré archivos en %s/%s (¿cambió el depósito de NOAA?)" % (BASE, PREFIJO))
        sys.exit(1)
    con_hora = [(hora_nombre(c, ahora), c) for c in claves]
    recientes = sorted([(t, c) for t, c in con_hora if t and ahora - VENTANA <= t <= ahora + 600], reverse=True)
    log("Archivos en el depósito: %d revisados, %d de las últimas 2 h (el más nuevo: %s)"
        % (len(claves), len(recientes), claves[-1].rsplit("/", 1)[-1]))
    if not recientes:
        ult = max((t for t, c in con_hora if t), default=None)
        log("No hay imágenes de las últimas 2 horas%s" % ((" (la última es de hace %d min)" % ((ahora - ult) // 60)) if ult else ""))
        sys.exit(1)
    tiene = lo_que_tiene_el_worker()
    faltan = [(t, c) for t, c in recientes if int(t // 60 * 60) not in tiene][:MAX_POR_CORRIDA]
    if not faltan:
        log("Nada nuevo: el worker ya tiene las %d imágenes" % len(tiene))
        return
    hechas, primera, fallas = 0, True, 0
    for t, c in faltan:
        if time.time() > limite:
            log("Se acabó el tiempo: el resto lo baja la corrida siguiente")
            break
        b = pedir(BASE + "/" + c, intentos=2, espera=40)
        if not b:
            fallas += 1
            continue
        try:
            r = procesar(b, c, LAT, LON, primera)
        except Exception as e:
            log("No pude leer", c.rsplit("/", 1)[-1], "→", e)
            fallas += 1
            if primera:
                with h5py.File(io.BytesIO(b), "r") as f:
                    log("Variables del archivo:", describir(f, conjuntos(f))[:2000])
                    log("Atributos generales:", "; ".join("%s=%s" % (k, texto(v)[:60]) for k, v in list(f.attrs.items())[:30]))
            primera = False
            continue
        if primera:
            log("Datos válidos en la zona: %d%%" % round(r["validos"] * 100))
        primera = False
        if mandar(r, c):
            hechas += 1
        else:
            fallas += 1
    log("Listo: %d imágenes nuevas%s" % (hechas, (", %d con problemas" % fallas) if fallas else ""))
    if not hechas and fallas:
        sys.exit(1)


if __name__ == "__main__":
    main()
