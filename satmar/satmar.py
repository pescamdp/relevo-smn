#!/usr/bin/env python3
"""
Temperatura del agua y clorofila del Mar Argentino por satélite, para Pesca Mar del Plata (prueba oculta).

- Temperatura: MUR (GHRSST L4 MUR v4.1, de la NASA/JPL, distribuido por PO.DAAC): la temperatura de la superficie del mar
  de cada día en una grilla de 0,01° (alrededor de 1 km), con un día de demora. Junta varios satélites, así que no tiene
  huecos por nubes. Con ella se buscan los FRENTES TÉRMICOS: donde la temperatura cambia rápido en poca distancia (desde
  0,05 °C por km; fuertes desde 0,1 °C por km), que es donde suele juntarse el pescado.
- Clorofila: VIIRS de los satélites NOAA-20, NOAA-21 y Suomi-NPP (OB.DAAC de la NASA, versión casi en tiempo real, 4 km).
  Las nubes la tapan, así que se arma un mosaico de los últimos 3 días: en cada punto, el dato más nuevo que haya.
  Mucha clorofila = agua verde, con plancton; poca = agua azul y clara.
- Diferencia con lo normal (27/12): el mismo archivo de MUR trae cuánto más cálida o fría está el agua que lo normal para
  la fecha (sst_anomaly); se manda en la misma grilla de 0,05°.
- Transparencia (27/12): Kd490 de los mismos satélites VIIRS (cuánto se apaga la luz al bajar en el agua: más bajo, más clara),
  con el mismo mosaico de 3 días. Sirve para decir si el agua está clara o turbia y para saber cuándo la clorofila es confiable
  (con agua turbia, el satélite confunde la arena en suspensión con plancton).
- Hora de la pasada (27/12): en la clorofila y la transparencia, para cada zona de 0,25° se busca a qué pasada del satélite
  pertenece el dato (por los datos de los archivos de cada pasada, el nivel 2, sin bajarlos) y se manda su hora.
- Hace falta la cuenta gratuita de NASA Earthdata (EARTHDATA_USERNAME y EARTHDATA_PASSWORD, las mismas del viento en el mar).
- Para cada cosa arma: una imagen para el mapa (PNG en la proyección del mapa), una grilla de 0,05° para consultar el valor
  en cualquier lugar y, en la temperatura, la imagen y la lista de los frentes. Lo manda firmado al worker
  (/api/interno/marsat). Le pregunta antes qué tiene, para no mandar dos veces lo mismo.
- Para probar sin mandar nada: SATMAR_SIN_ENVIO=1 (guarda en SATMAR_SALIDA); con SATMAR_TEMP=archivo.nc o
  SATMAR_CHL=archivo1.nc,archivo2.nc procesa archivos locales en vez de bajar.
"""
import os, sys, re, json, time, hmac, hashlib, math, zlib, struct, base64, tempfile, datetime, calendar
import urllib.request, urllib.error

import numpy as np

SECRET = os.environ.get("RELEVO_SECRET", "")
WORKER = os.environ.get("WORKER_URL", "").rstrip("/")
SIN_ENVIO = os.environ.get("SATMAR_SIN_ENVIO") == "1"
SALIDA = os.environ.get("SATMAR_SALIDA", "salida-satmar")
LOCAL_T = os.environ.get("SATMAR_TEMP", "")
LOCAL_C = [x for x in os.environ.get("SATMAR_CHL", "").split(",") if x]
LOCAL_K = [x for x in os.environ.get("SATMAR_KD", "").split(",") if x]
UA = {"User-Agent": "PescaMDP-satmar/1.0 (+https://pescamardelplata.app)"}

LAT_S, LAT_N, LON_O, LON_E = -56.0, -30.0, -70.0, -40.0
GRILLA = 0.05                    # grados, la grilla para consultar por lugar
PASO_T, PASO_C = 0.02, 0.04      # grados por píxel de las imágenes
FRENTE, FRENTE_FUERTE = 0.05, 0.10   # °C por km
T_MIN, T_MAX, T_PASO = 4.0, 28.0, 0.5
C_LOG_MIN, C_LOG_MAX, C_NIV = math.log10(0.05), math.log10(20.0), 32
MUR = "MUR-JPL-L4-GLOB-v4.1"
CHL = [("VIIRSJ1_L3m_CHL_NRT", "NOAA-20"), ("VIIRSJ2_L3m_CHL_NRT", "NOAA-21"), ("VIIRSN_L3m_CHL_NRT", "Suomi-NPP")]
KD = [("VIIRSJ1_L3m_KD_NRT", "NOAA-20"), ("VIIRSJ2_L3m_KD_NRT", "NOAA-21"), ("VIIRSN_L3m_KD_NRT", "Suomi-NPP")]
L2 = {"NOAA-20": "VIIRSJ1_L2_OC_NRT", "NOAA-21": "VIIRSJ2_L2_OC_NRT", "Suomi-NPP": "VIIRSN_L2_OC_NRT"}   # las pasadas (solo sus datos)
K_LOG_MIN, K_LOG_MAX = math.log10(0.02), math.log10(6.0)   # Kd490 en m^-1
PASO_H = 0.25                    # grados, la grilla de la hora de la pasada
COLOR = {   # tipo: (variable, mín válido, máx válido, log mín, log máx)
    "clorofila": ("chlor_a", 0.001, 200.0, C_LOG_MIN, C_LOG_MAX),
    "transparencia": ("Kd_490", 0.01, 10.0, K_LOG_MIN, K_LOG_MAX),
}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def aviso(t):
    print("::warning::" + t, flush=True)


# ---------------------------------------------------------------- colores (el rojo queda para las alertas del SMN)
def degrade(puntos, n):
    """n colores interpolados entre los puntos [(posición 0..1, '#rrggbb'), ...]"""
    out = []
    for k in range(n):
        x = k / max(1, n - 1)
        for (a, ca), (b, cb) in zip(puntos, puntos[1:]):
            if a <= x <= b:
                f = (x - a) / (b - a) if b > a else 0
                c1 = [int(ca[i:i + 2], 16) for i in (1, 3, 5)]
                c2 = [int(cb[i:i + 2], 16) for i in (1, 3, 5)]
                out.append("#" + "".join("%02X" % round(c1[i] + (c2[i] - c1[i]) * f) for i in range(3)))
                break
    return out


N_T = int(round((T_MAX - T_MIN) / T_PASO)) + 1
COL_T = degrade([(0, "#2B1B6E"), (0.2, "#2C5CC5"), (0.4, "#27A7D6"), (0.55, "#3CC6A0"), (0.7, "#9BD54A"), (0.85, "#F2D13B"), (1, "#E07B1E")], N_T)
COL_C = degrade([(0, "#1C2E8C"), (0.3, "#1F78B4"), (0.5, "#1FAE9A"), (0.7, "#7CC84A"), (0.88, "#C9C23A"), (1, "#7A5A1E")], C_NIV)
COL_K = degrade([(0, "#0B3D91"), (0.3, "#2A7FBF"), (0.5, "#5FB3B0"), (0.7, "#B9B37A"), (0.85, "#9C7A43"), (1, "#5E4426")], C_NIV)   # clara (azul) a turbia (marrón)


def png_paleta(idx, colores, alfas=None):
    """PNG de 8 bits con paleta: índice 0 transparente; alfas opcional (0-255) por color."""
    h, w = idx.shape
    crudo = np.hstack([np.zeros((h, 1), dtype="uint8"), idx.astype("uint8")]).tobytes()

    def trozo(tipo, datos):
        return struct.pack(">I", len(datos)) + tipo + datos + struct.pack(">I", zlib.crc32(tipo + datos) & 0xFFFFFFFF)
    pal = b"\x00\x00\x00" + b"".join(bytes.fromhex(c[1:]) for c in colores)
    transp = bytes([0] + (alfas or [255] * len(colores)))
    return (b"\x89PNG\r\n\x1a\n" + trozo(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 3, 0, 0, 0)) + trozo(b"PLTE", pal) +
            trozo(b"tRNS", transp) + trozo(b"IDAT", zlib.compress(crudo, 9)) + trozo(b"IEND", b""))


# ---------------------------------------------------------------- grillas
def merc(lat):
    return math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))


def idx_cercano(eje, valores):
    """índice del valor más cercano de 'eje' (1D, creciente o decreciente) para cada valor"""
    eje = np.asarray(eje, dtype="float64")
    al_reves = eje[0] > eje[-1]
    e = eje[::-1] if al_reves else eje
    i = np.clip(np.searchsorted(e, valores), 1, len(e) - 1)
    i = np.where(np.abs(valores - e[i - 1]) <= np.abs(valores - e[i]), i - 1, i)
    return (len(e) - 1 - i) if al_reves else i


def a_mercator(campo, lat, lon, paso):
    """el campo (filas = lat, columnas = lon) en la proyección del mapa, de norte a sur"""
    ancho = int(round((LON_E - LON_O) / paso))
    yN, yS = merc(LAT_N), merc(LAT_S)
    alto = int(round((yN - yS) / math.radians(paso)))
    ys = yN - (np.arange(alto) + 0.5) * (yN - yS) / alto
    lats = np.degrees(2 * np.arctan(np.exp(ys)) - math.pi / 2)
    lons = LON_O + (np.arange(ancho) + 0.5) * paso
    return campo[np.ix_(idx_cercano(lat, lats), idx_cercano(lon, lons))]


def a_grilla(campo, lat, lon, paso=GRILLA):
    """grilla regular de 'paso' grados, de norte a sur, promediando lo que cae en cada celda (sin contar los huecos)"""
    nj, ni = int(round((LAT_N - LAT_S) / paso)), int(round((LON_E - LON_O) / paso))
    jj = np.floor((LAT_N - np.asarray(lat)) / paso).astype(int)
    ii = np.floor((np.asarray(lon) - LON_O) / paso).astype(int)
    okj, oki = (jj >= 0) & (jj < nj), (ii >= 0) & (ii < ni)
    s = np.zeros((nj, ni)); n = np.zeros((nj, ni))
    v = np.asarray(campo, dtype="float64")
    sub = v[np.ix_(okj, oki)]
    J, I = np.meshgrid(jj[okj], ii[oki], indexing="ij")
    bien = np.isfinite(sub)
    np.add.at(s, (J[bien], I[bien]), sub[bien])
    np.add.at(n, (J[bien], I[bien]), 1)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(n > 0, s / np.maximum(n, 1), np.nan)


def suavizar(a):
    """promedio de 3 x 3 sin contar los huecos"""
    v = np.where(np.isfinite(a), a, 0.0)
    n = np.isfinite(a).astype("float64")
    pv = np.pad(v, 1); pn = np.pad(n, 1)
    s = sum(pv[1 + dy:pv.shape[0] - 1 + dy, 1 + dx:pv.shape[1] - 1 + dx] for dy in (-1, 0, 1) for dx in (-1, 0, 1))
    c = sum(pn[1 + dy:pn.shape[0] - 1 + dy, 1 + dx:pn.shape[1] - 1 + dx] for dy in (-1, 0, 1) for dx in (-1, 0, 1))
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where((c >= 5) & np.isfinite(a), s / np.maximum(c, 1), np.nan)


def recortar(lat, lon, margen=0.1):
    lat, lon = np.asarray(lat), np.asarray(lon)
    lon = np.where(lon > 180, lon - 360, lon)
    j = np.where((lat >= LAT_S - margen) & (lat <= LAT_N + margen))[0]
    i = np.where((lon >= LON_O - margen) & (lon <= LON_E + margen))[0]
    return j, i, lat[j], lon[i]


def abrir(ruta):
    import netCDF4
    ds = netCDF4.Dataset(ruta)
    ds.set_auto_maskandscale(True)
    return ds


def var_2d(ds, nombre, j, i):
    v = ds.variables[nombre]
    if v.ndim == 3:
        x = v[0, j[0]:j[-1] + 1, i[0]:i[-1] + 1]
    else:
        x = v[j[0]:j[-1] + 1, i[0]:i[-1] + 1]
    x = np.ma.filled(np.ma.asarray(x).astype("float64"), np.nan)
    return x[np.ix_(j - j[0], i - i[0])]


def b64_i16(a):
    return base64.b64encode(np.asarray(a, dtype="<i2").tobytes()).decode("ascii")


def b64_u8(a):
    return base64.b64encode(np.asarray(a, dtype="uint8").tobytes()).decode("ascii")


# ---------------------------------------------------------------- temperatura y frentes
def procesar_temperatura(ruta, granulo):
    ds = abrir(ruta)
    try:
        lat0, lon0 = ds.variables["lat"][:], ds.variables["lon"][:]
        j, i, lat, lon = recortar(np.ma.filled(lat0, np.nan), np.ma.filled(lon0, np.nan))
        if not len(j) or not len(i):
            raise RuntimeError("el archivo no cubre la zona")
        k = var_2d(ds, "analysed_sst", j, i)
        unid = str(getattr(ds.variables["analysed_sst"], "units", "kelvin")).lower()
        if "mask" in ds.variables:
            m = var_2d(ds, "mask", j, i)
            k = np.where(np.isfinite(m) & (np.mod(m, 2) == 1), k, np.nan)   # 1: agua (los demás bits: tierra, hielo, lago)
        if "sea_ice_fraction" in ds.variables:
            hi = var_2d(ds, "sea_ice_fraction", j, i)
            k = np.where(np.isfinite(hi) & (hi > 0.15), np.nan, k)
        # diferencia con lo normal para la fecha (27/12): MUR la trae en el mismo archivo (sst_anomaly, en kelvin = °C)
        an = var_2d(ds, "sst_anomaly", j, i) if "sst_anomaly" in ds.variables else None
        if an is not None:
            an = np.where(np.isfinite(k) & (an > -15) & (an < 15), an, np.nan)
        fecha = None
        if "time" in ds.variables:
            tv = ds.variables["time"]
            mm = re.search(r"since\s+(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2}):(\d{2}))?", str(getattr(tv, "units", "")))
            if mm:
                base = calendar.timegm(tuple(int(x or 0) for x in mm.groups()))
                fecha = time.strftime("%Y-%m-%d", time.gmtime(base + float(np.ma.filled(tv[:], 0).ravel()[0])))
    finally:
        ds.close()
    if not fecha:
        mm = re.search(r"(\d{4})(\d{2})(\d{2})\d{6}", granulo)
        fecha = "%s-%s-%s" % mm.groups() if mm else time.strftime("%Y-%m-%d")
    t = k - 273.15 if "k" in unid else k
    t = np.where((t > -3) & (t < 40), t, np.nan)
    if np.isfinite(t).sum() < 1000:
        raise RuntimeError("casi sin datos de temperatura en la zona")
    # orden norte -> sur, para trabajar más cómodo
    if lat[0] < lat[-1]:
        t, lat = t[::-1], lat[::-1]
        if an is not None:
            an = an[::-1]
    # frentes, en una grilla de 0,02° (alcanza para ver los frentes y es más rápida)
    f = max(1, int(round(PASO_T / max(1e-6, abs(float(lat[0] - lat[1]))))))
    t2, la2, lo2 = t[::f, ::f], lat[::f], lon[::f]
    s = suavizar(t2)
    dy = abs(float(la2[0] - la2[1])) * 111.2
    dx = abs(float(lo2[1] - lo2[0])) * 111.2 * np.cos(np.radians(la2))[:, None]
    gy, gx = np.gradient(s)
    grad = np.sqrt((gy / dy) ** 2 + (gx / dx) ** 2)
    frente = np.where(np.isfinite(grad), np.where(grad >= FRENTE_FUERTE, 2, np.where(grad >= FRENTE, 1, 0)), 0).astype("uint8")
    # imágenes
    niv = np.where(np.isfinite(t2), np.clip(np.round((t2 - T_MIN) / T_PASO), 0, N_T - 1) + 1, 0).astype("uint8")
    img = png_paleta(a_mercator(niv, la2, lo2, PASO_T), COL_T)
    imgf = png_paleta(a_mercator(frente, la2, lo2, PASO_T), ["#141414", "#000000"], [110, 235])   # frente: gris; fuerte: negro
    # grilla y frentes por celda de 0,05°
    g = a_grilla(t, lat, lon)
    gf = a_grilla(np.where(frente > 0, frente, np.nan).astype("float64"), la2, lo2)
    celdas_f = []
    nj, ni = g.shape
    for jj, ii in zip(*np.where(np.isfinite(gf))):
        celdas_f.append([int(round((LAT_N - (jj + 0.5) * GRILLA) * 100)), int(round((LON_O + (ii + 0.5) * GRILLA) * 100)), 2 if gf[jj, ii] >= 1.5 else 1])
    datos = np.where(np.isfinite(g), np.round(g * 100), -32768)
    ga = a_grilla(an, lat, lon) if an is not None else None
    vale = t[np.isfinite(t)]
    log("Temperatura %s: %.1f a %.1f °C, %d celdas de frente (%d fuertes), imagen %d KB, frentes %d KB" %
        (fecha, float(vale.min()), float(vale.max()), len(celdas_f), sum(1 for c in celdas_f if c[2] == 2), len(img) // 1024, len(imgf) // 1024))
    return {"tipo": "temperatura", "fecha": fecha, "granulo": granulo[:160], "fuente": "MUR (GHRSST, NASA/JPL, PO.DAAC)",
            "b": [LAT_S, LON_O, LAT_N, LON_E], "img": {"paso": PASO_T, "png": base64.b64encode(img).decode("ascii")},
            "frentes": {"png": base64.b64encode(imgf).decode("ascii"), "celdas": celdas_f, "umbral": [FRENTE, FRENTE_FUERTE]},
            "grilla": {"paso": GRILLA, "n": LAT_N, "o": LON_O, "ni": int(ni), "nj": int(nj), "escala": 0.01, "datos": b64_i16(datos)},
            "anomalia": ({"escala": 0.01, "datos": b64_i16(np.where(np.isfinite(ga), np.round(ga * 100), -32768))} if ga is not None else None),
            "escala": {"min": T_MIN, "max": T_MAX, "paso": T_PASO, "colores": COL_T},
            "stats": {"min": round(float(vale.min()), 1), "max": round(float(vale.max()), 1)}}


# ---------------------------------------------------------------- clorofila y transparencia (color del agua)
def leer_color(ruta, tipo):
    var, vmin, vmax = COLOR[tipo][:3]
    ds = abrir(ruta)
    try:
        lat0 = ds.variables["lat"][:] if "lat" in ds.variables else ds.variables["latitude"][:]
        lon0 = ds.variables["lon"][:] if "lon" in ds.variables else ds.variables["longitude"][:]
        j, i, lat, lon = recortar(np.ma.filled(lat0, np.nan), np.ma.filled(lon0, np.nan))
        if not len(j) or not len(i):
            return None
        c = var_2d(ds, var, j, i)
    finally:
        ds.close()
    c = np.where((c > vmin) & (c < vmax), c, np.nan)
    if lat[0] < lat[-1]:
        c, lat = c[::-1], lat[::-1]
    return c, lat, lon


def dentro(poli, la, lo):
    """¿el punto está dentro del polígono [(lat, lon), ...]? (ray casting)"""
    d = False
    n = len(poli)
    for k in range(n):
        a1, o1 = poli[k]; a2, o2 = poli[(k + 1) % n]
        if (o1 > lo) != (o2 > lo) and la < (a2 - a1) * (lo - o1) / ((o2 - o1) or 1e-12) + a1:
            d = not d
    return d


def pasadas_de(gran):
    """[(inicio, fin, forma)] de la lista de pasadas (nivel 2) que devuelve la búsqueda; forma = ("p", polígono) o ("r", caja)"""
    out = []
    for g in gran:
        try:
            u = g["umm"]; te = u.get("TemporalExtent", {}).get("RangeDateTime", {})
            t0 = calendar.timegm(time.strptime(te["BeginningDateTime"][:19], "%Y-%m-%dT%H:%M:%S"))
            t1 = calendar.timegm(time.strptime(te.get("EndingDateTime", te["BeginningDateTime"])[:19], "%Y-%m-%dT%H:%M:%S"))
            geo = u.get("SpatialExtent", {}).get("HorizontalSpatialDomain", {}).get("Geometry", {})
            for p in geo.get("GPolygons", []) or []:
                pts = [(q["Latitude"], q["Longitude"]) for q in p["Boundary"]["Points"]]
                if len(pts) >= 3:
                    out.append((t0, t1, ("p", pts)))
            for r in geo.get("BoundingRectangles", []) or []:
                out.append((t0, t1, ("r", (r["SouthBoundingCoordinate"], r["WestBoundingCoordinate"], r["NorthBoundingCoordinate"], r["EastBoundingCoordinate"]))))
        except Exception as e:
            log("  Pasada sin datos de lugar u hora:", e)
    return out


def hora_en(pasadas, la, lo):
    """la hora (mitad de la pasada) de la pasada que cubre el punto; si hay más de una, la de polígono antes que la de caja"""
    mejor = None
    for t0, t1, (k, f) in pasadas:
        if k == "p":
            ok = dentro(f, la, lo)
        else:
            s_, w, n_, e = f
            ok = s_ <= la <= n_ and (w <= lo <= e if w <= e else (lo >= w or lo <= e))
        if ok and (mejor is None or (mejor[1] == "r" and k == "p")):
            mejor = ((t0 + t1) // 2, k)
    return mejor[0] if mejor else 0


def grilla_horas(src, blat, blon, archivos, pasadas):
    """minutos (desde 1970) de la pasada que dio el dato, en celdas de PASO_H grados; 0 = sin dato o sin hora"""
    nj, ni = int(round((LAT_N - LAT_S) / PASO_H)), int(round((LON_E - LON_O) / PASO_H))
    out = np.zeros((nj, ni), dtype="<u4")
    if not pasadas:
        return out, 0
    jj = idx_cercano(blat, LAT_N - (np.arange(nj) + 0.5) * PASO_H)
    ii = idx_cercano(blon, LON_O + (np.arange(ni) + 0.5) * PASO_H)
    blat, blon = np.asarray(blat, dtype="float64"), np.asarray(blon, dtype="float64")
    hechas = 0
    for a, j in enumerate(jj):
        la_n = LAT_N - a * PASO_H
        filas = np.nonzero((blat <= la_n) & (blat > la_n - PASO_H))[0]
        for b, i in enumerate(ii):
            k = int(src[j, i])
            la, lo = LAT_N - (a + 0.5) * PASO_H, LON_O + (b + 0.5) * PASO_H
            if k < 0:
                # 27/12: si el centro de la celda no tiene dato (cae en tierra, en la costa, o tiene nubes), se usa el
                # archivo que dio más datos dentro de la celda y el centro de esos datos (antes las celdas de la costa
                # quedaban sin hora y la app no podía mostrar la foto de la pasada)
                if not len(filas):
                    continue
                lo_o = LON_O + b * PASO_H
                cols = np.nonzero((blon >= lo_o) & (blon < lo_o + PASO_H))[0]
                if not len(cols):
                    continue
                v = src[filas[0]:filas[-1] + 1, cols[0]:cols[-1] + 1]
                ok = v >= 0
                if not ok.any():
                    continue
                k = int(np.bincount(v[ok].astype("int64")).argmax())
                rr, cc = np.nonzero(v == k)
                la, lo = float(blat[filas[0] + rr].mean()), float(blon[cols[0] + cc].mean())
            fecha, sat = archivos[k][1], archivos[k][2]
            t = hora_en(pasadas.get((sat, fecha), []), la, lo)
            if t:
                out[a, b] = t // 60; hechas += 1
    return out, hechas


def procesar_color(archivos, tipo, pasadas=None):
    """archivos: [(ruta, fecha, satélite)] del más nuevo al más viejo; en cada punto queda el dato más nuevo (y se anota de cuál)"""
    lmin, lmax = COLOR[tipo][3], COLOR[tipo][4]
    base = None; fechas = []; sats = set(); src = None
    for k, (ruta, fecha, sat) in enumerate(archivos):
        r = leer_color(ruta, tipo)
        if r is None:
            continue
        c, lat, lon = r
        if base is None:
            base, blat, blon = c.copy(), lat, lon
            src = np.where(np.isfinite(c), k, -1).astype("int16")
        else:
            if c.shape != base.shape:
                c = c[np.ix_(idx_cercano(lat, blat), idx_cercano(lon, blon))]
            nuevo = ~np.isfinite(base) & np.isfinite(c)
            base = np.where(nuevo, c, base); src = np.where(nuevo, k, src)
        if np.isfinite(c).any():
            fechas.append(fecha); sats.add(sat)
    if base is None or np.isfinite(base).sum() < 500:
        raise RuntimeError("casi sin datos de %s en la zona (muchas nubes)" % tipo)
    lg = np.log10(base)
    niv = np.where(np.isfinite(lg), np.clip(np.round((lg - lmin) / (lmax - lmin) * (C_NIV - 1)), 0, C_NIV - 1) + 1, 0).astype("uint8")
    colores = COL_C if tipo == "clorofila" else COL_K
    img = png_paleta(a_mercator(niv, blat, blon, PASO_C), colores)
    g = a_grilla(lg, blat, blon)
    gi = np.where(np.isfinite(g), np.clip(np.round((g - lmin) / (lmax - lmin) * 254), 0, 254) + 1, 0)
    cubre = float(np.isfinite(base).mean())
    hs, hechas = grilla_horas(src, blat, blon, archivos, pasadas or {})
    log("%s %s a %s (%s): %.0f %% de la zona con dato, imagen %d KB, %d zonas con hora de pasada" % (tipo.capitalize(), min(fechas), max(fechas), ", ".join(sorted(sats)), cubre * 100, len(img) // 1024, hechas))
    nj, ni = g.shape
    paq = {"tipo": tipo, "fecha": max(fechas), "desde": min(fechas), "satelites": sorted(sats), "cubre": round(cubre, 3),
           "granulo": "|".join(sorted({os.path.basename(a[0]) for a in archivos}))[:900], "fuente": "VIIRS (NASA OB.DAAC)",
           "b": [LAT_S, LON_O, LAT_N, LON_E], "img": {"paso": PASO_C, "png": base64.b64encode(img).decode("ascii")},
           "grilla": {"paso": GRILLA, "n": LAT_N, "o": LON_O, "ni": int(ni), "nj": int(nj), "escala": "log",
                      "log_min": lmin, "log_max": lmax, "datos": b64_u8(gi)},
           "escala": {"log_min": lmin, "log_max": lmax, "colores": colores}}
    if hechas:
        hj, hi = hs.shape
        paq["horas"] = {"paso": PASO_H, "n": LAT_N, "o": LON_O, "ni": int(hi), "nj": int(hj), "unidad": "minutos desde 1970",
                        "datos": base64.b64encode(hs.tobytes()).decode("ascii")}
    return paq


def procesar_clorofila(archivos, pasadas=None):
    return procesar_color(archivos, "clorofila", pasadas)


# ---------------------------------------------------------------- envío
def pedir_json(url):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:
        log("No pude leer", url, "-", e)
        return None


def mandar(paq):
    cuerpo = json.dumps(paq, separators=(",", ":")).encode("utf-8")
    if SIN_ENVIO:
        os.makedirs(SALIDA, exist_ok=True)
        with open(os.path.join(SALIDA, paq["tipo"] + ".json"), "wb") as f:
            f.write(cuerpo)
        for k, sub in (("img", "img"), ("frentes", "frentes")):
            if sub in paq:
                with open(os.path.join(SALIDA, paq["tipo"] + "-" + k + ".png"), "wb") as f:
                    f.write(base64.b64decode(paq[sub]["png"]))
        log("Prueba: guardado (%d KB), no se mandó" % (len(cuerpo) // 1024))
        return True
    if len(cuerpo) > 5_000_000:
        aviso("El paquete de %s quedó demasiado grande (%d KB)." % (paq["tipo"], len(cuerpo) // 1024))
        return False
    firma = hmac.new(SECRET.encode("utf-8"), cuerpo, hashlib.sha256).hexdigest()
    req = urllib.request.Request(WORKER + "/api/interno/marsat", data=cuerpo, method="POST",
                                 headers={"Content-Type": "application/json", "X-Firma": firma, **UA})
    try:
        with urllib.request.urlopen(req, timeout=90) as rr:
            log("Worker:", rr.status, rr.read().decode("utf-8")[:200])
            return True
    except urllib.error.HTTPError as e:
        log("Worker respondió", e.code, e.read().decode("utf-8", "replace")[:300])
        if e.code == 401:
            aviso("El worker rechazó la firma: revisá RELEVO_SECRET.")
            sys.exit(1)
        return False


def fecha_de(nombre):
    m = re.search(r"(20\d{2})(\d{2})(\d{2})", nombre)
    return "%s-%s-%s" % m.groups() if m else None


def main():
    if LOCAL_T or LOCAL_C or LOCAL_K:
        if LOCAL_T:
            mandar(procesar_temperatura(LOCAL_T, os.path.basename(LOCAL_T)))
        if LOCAL_C:
            mandar(procesar_color([(r, fecha_de(os.path.basename(r)) or "?", "prueba") for r in LOCAL_C], "clorofila"))
        if LOCAL_K:
            mandar(procesar_color([(r, fecha_de(os.path.basename(r)) or "?", "prueba") for r in LOCAL_K], "transparencia"))
        return
    if not SIN_ENVIO and (not SECRET or not WORKER):
        aviso("Faltan RELEVO_SECRET o WORKER_URL.")
        sys.exit(1)
    if not os.environ.get("EARTHDATA_USERNAME") or not os.environ.get("EARTHDATA_PASSWORD"):
        aviso("Faltan EARTHDATA_USERNAME y EARTHDATA_PASSWORD (la cuenta gratuita de NASA Earthdata).")
        return
    import earthaccess
    try:
        earthaccess.login(strategy="environment")
    except Exception as e:
        aviso("No pude entrar a NASA Earthdata (revisá el usuario y la clave): %s" % e)
        return
    tiene = (pedir_json(WORKER + "/api/clima/marsat?meta=1") or {}) if WORKER else {}
    ahora = datetime.datetime.now(datetime.timezone.utc)
    caja = (LON_O, LAT_S, LON_E, LAT_N)
    tmp = tempfile.mkdtemp(prefix="satmar-")
    # 1) temperatura: el día más nuevo
    try:
        res = earthaccess.search_data(short_name=MUR, temporal=((ahora - datetime.timedelta(days=4)).strftime("%Y-%m-%d"), ahora.strftime("%Y-%m-%dT%H:%M:%SZ")), count=10)
        res = sorted(res, key=lambda g: g["umm"]["GranuleUR"], reverse=True)
        if not res:
            log("No encontré días nuevos de MUR.")
        else:
            g = res[0]; gid = g["umm"]["GranuleUR"]
            if (tiene.get("temperatura") or {}).get("granulo") == gid[:160]:
                log("La temperatura del", fecha_de(gid), "ya está en el worker.")
            else:
                log("Bajando", gid, "(es un archivo grande, del mundo entero)")
                rutas = [str(x) for x in earthaccess.download([g], local_path=tmp)]
                rutas = [x for x in rutas if x.endswith(".nc")]
                if rutas:
                    mandar(procesar_temperatura(rutas[0], gid))
                    for x in rutas:
                        os.remove(x)
                else:
                    log("La descarga no trajo el archivo (si dice 401, entrá a Earthdata y aceptá el acceso de PO.DAAC).")
    except Exception as e:
        log("Temperatura: no pude completarla -", e)
    # 2) clorofila y transparencia: mosaico de los últimos 3 días, de todos los satélites que haya, con la hora de cada pasada
    pasadas = {}

    def pasadas_para(sat, fecha):
        k = (sat, fecha)
        if k not in pasadas:
            try:
                g = earthaccess.search_data(short_name=L2[sat], temporal=(fecha + "T00:00:00Z", fecha + "T23:59:59Z"),
                                            bounding_box=caja, count=200)
                pasadas[k] = pasadas_de(g)
                log("  Pasadas de %s del %s sobre la zona: %d" % (sat, fecha, len(pasadas[k])))
            except Exception as e:
                log("  No pude buscar las pasadas de", sat, fecha, "-", e)
                pasadas[k] = []
        return pasadas[k]

    for tipo, lista, patron, marca in (("clorofila", CHL, "*DAY*chlor_a.4km*", "chlor_a"), ("transparencia", KD, "*DAY*Kd_490.4km*", "Kd_490")):
        try:
            archivos = []
            for corto, sat in lista:
                try:
                    res = earthaccess.search_data(short_name=corto, temporal=((ahora - datetime.timedelta(days=3)).strftime("%Y-%m-%d"), ahora.strftime("%Y-%m-%dT%H:%M:%SZ")),
                                                  granule_name=patron, count=10)
                except Exception as e:
                    log("No pude buscar", corto, "-", e)
                    continue
                for g in res:
                    gid = g["umm"]["GranuleUR"]
                    if ".DAY." in gid and "4km" in gid and marca in gid:
                        archivos.append((fecha_de(gid) or "", sat, g, gid))
                log(corto, ":", len(res), "días")
            archivos.sort(key=lambda x: x[0], reverse=True)
            clave = "|".join(sorted(os.path.basename(a[3]) for a in archivos))[:900]
            if not archivos:
                log("No encontré %s nueva." % tipo)
            elif (tiene.get(tipo) or {}).get("granulo") == clave and (tiene.get(tipo) or {}).get("horas"):
                log("La %s ya está al día en el worker." % tipo)
            else:
                locales = []
                for fecha, sat, g, gid in archivos[:9]:
                    try:
                        rr = [str(x) for x in earthaccess.download([g], local_path=tmp) if str(x).endswith(".nc")]
                        if rr:
                            locales.append((rr[0], fecha, sat))
                    except Exception as e:
                        log("  No pude bajar", gid, "-", e)
                if locales:
                    for _, fecha, sat in locales:
                        pasadas_para(sat, fecha)
                    paq = procesar_color(locales, tipo, pasadas)
                    paq["granulo"] = clave
                    mandar(paq)
                    for r, _, _ in locales:
                        try:
                            os.remove(r)
                        except Exception:
                            pass
        except Exception as e:
            log("%s: no pude completarla - %s" % (tipo.capitalize(), e))

if __name__ == "__main__":
    main()
