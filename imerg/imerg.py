#!/usr/bin/env python3
"""
Lluvia caída medida por satélites (IMERG Early de la NASA), para Pesca Mar del Plata (prueba oculta).

- IMERG junta los satélites de microondas (que "ven" la lluvia) con los infrarrojos: da la lluvia de cada media hora en una
  grilla de 0,1° (unos 10 km), con unas 4 horas de demora. Producto GPM_3IMERGHHE (versión 07) de GES DISC.
- A diferencia del GOES (que muestra dónde llueve ahora, estimado por las nubes), sirve para saber CUÁNTO llovió: el
  worker suma las medias horas y da lo caído en las últimas 3 y 24 horas en cualquier lugar, también en el campo y el mar.
- Hace falta la cuenta gratuita de NASA Earthdata (EARTHDATA_USERNAME y EARTHDATA_PASSWORD). La primera vez, en
  Earthdata hay que autorizar «NASA GESDISC DATA ARCHIVE» (Applications → Authorized Apps); si no, la descarga da 401.
- Cada corrida le pregunta al worker qué medias horas ya tiene, baja las que faltan de las últimas 12 horas (como mucho
  MAX_POR_CORRIDA), recorta la Argentina y el mar y manda, firmadas, las celdas con lluvia: [lat ×100, lon ×100, mm/h ×10].
- Para probar sin mandar nada: IMERG_SIN_ENVIO=1; con IMERG_ARCHIVO=ruta.HDF5 procesa ese archivo local.
"""
import os, sys, re, json, time, hmac, hashlib, tempfile, datetime, calendar
import urllib.request, urllib.error

import numpy as np

SECRET = os.environ.get("RELEVO_SECRET", "")
WORKER = os.environ.get("WORKER_URL", "").rstrip("/")
SIN_ENVIO = os.environ.get("IMERG_SIN_ENVIO") == "1"
SALIDA = os.environ.get("IMERG_SALIDA", "salida-imerg")
ARCHIVO_LOCAL = os.environ.get("IMERG_ARCHIVO", "")
UA = {"User-Agent": "PescaMDP-imerg/1.0 (+https://pescamardelplata.app)"}

CORTO, VERSION = "GPM_3IMERGHHE", "07"
LAT_N, LAT_S, LON_O, LON_E = -15.0, -58.0, -82.0, -38.0   # la misma zona de la lluvia del GOES
UMBRAL = 0.1        # mm/h: desde ahí se manda la celda
VENTANA_H = 12
MAX_POR_CORRIDA = 8
TIEMPO_MAX = 240


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def aviso(t):
    print("::warning::" + t, flush=True)


def hora_de(nombre):
    """3B-HHR-E.MS.MRG.3IMERG.20261226-S120000-E122959.0720.V07B.HDF5 -> segundos UNIX del comienzo"""
    m = re.search(r"\.(\d{8})-S(\d{6})-E\d{6}\.", nombre)
    if not m:
        return None
    d, h = m.groups()
    return calendar.timegm((int(d[:4]), int(d[4:6]), int(d[6:8]), int(h[:2]), int(h[2:4]), int(h[4:6])))


def procesar(ruta, nombre):
    import h5py
    with h5py.File(ruta, "r") as f:
        g = f["Grid"] if "Grid" in f else f
        var = "precipitation" if "precipitation" in g else "precipitationCal"
        P = g[var]
        lat, lon = g["lat"][:], g["lon"][:]
        fill = P.attrs.get("_FillValue", -9999.9)
        fill = float(np.ravel(fill)[0]) if fill is not None else -9999.9
        dims = [d.decode() if isinstance(d, bytes) else str(d) for d in np.ravel(P.attrs.get("DimensionNames", b""))]
        j = np.where((lat >= LAT_S) & (lat <= LAT_N))[0]
        i = np.where((lon >= LON_O) & (lon <= LON_E))[0]
        datos = P[0] if P.ndim == 3 else P[()]
        # en IMERG la grilla viene (lon, lat); por las dudas se mira la forma
        if datos.shape == (len(lon), len(lat)):
            sub = datos[i[0]:i[-1] + 1, j[0]:j[-1] + 1].T
        else:
            sub = datos[j[0]:j[-1] + 1, i[0]:i[-1] + 1]
        t = hora_de(nombre)
        if t is None and "time" in g:
            t = int(np.ravel(g["time"][()])[0])
    sub = np.where((sub == fill) | (sub < 0) | ~np.isfinite(sub), np.nan, sub.astype("float64"))
    la, lo = lat[j], lon[i]
    jj, ii = np.where(sub >= UMBRAL)
    celdas = [[int(round(la[a] * 100)), int(round(lo[b] * 100)), int(round(min(sub[a, b], 300) * 10))] for a, b in zip(jj, ii)]
    validos = int(np.isfinite(sub).sum())
    mx = float(np.nanmax(sub)) if validos else 0.0
    log("  %s: %d celdas con lluvia (de %d con dato), máx %.1f mm/h" % (time.strftime("%d/%m %H:%M", time.gmtime(t)) + " UTC" if t else nombre, len(celdas), validos, mx))
    return {"id": nombre[:160], "t": t, "celdas": celdas, "validos": validos, "max": round(mx, 1), "fuente": "IMERG Early (NASA GPM)", "celda": 0.1}


def mandar(paq):
    cuerpo = json.dumps(paq, separators=(",", ":")).encode("utf-8")
    if SIN_ENVIO:
        os.makedirs(SALIDA, exist_ok=True)
        with open(os.path.join(SALIDA, "%s.json" % paq.get("t")), "wb") as f:
            f.write(cuerpo)
        log("  Prueba: guardada (%d KB), no se mandó" % (len(cuerpo) // 1024))
        return True
    firma = hmac.new(SECRET.encode("utf-8"), cuerpo, hashlib.sha256).hexdigest()
    req = urllib.request.Request(WORKER + "/api/interno/imerg", data=cuerpo, method="POST",
                                 headers={"Content-Type": "application/json", "X-Firma": firma, **UA})
    try:
        with urllib.request.urlopen(req, timeout=60) as rr:
            log("  Worker:", rr.status, rr.read().decode("utf-8")[:160])
            return True
    except urllib.error.HTTPError as e:
        log("  Worker respondió", e.code, e.read().decode("utf-8", "replace")[:300])
        if e.code == 401:
            aviso("El worker rechazó la firma: revisá RELEVO_SECRET.")
            sys.exit(1)
        return False


def main():
    t_ini = time.time()
    if ARCHIVO_LOCAL:
        mandar(procesar(ARCHIVO_LOCAL, os.path.basename(ARCHIVO_LOCAL)))
        return
    if not SIN_ENVIO and (not SECRET or not WORKER):
        aviso("Faltan RELEVO_SECRET o WORKER_URL.")
        sys.exit(1)
    if not os.environ.get("EARTHDATA_USERNAME") or not os.environ.get("EARTHDATA_PASSWORD"):
        aviso("Faltan EARTHDATA_USERNAME y EARTHDATA_PASSWORD (la cuenta gratuita de NASA Earthdata).")
        return
    import earthaccess
    ya = set()
    if WORKER:
        try:
            with urllib.request.urlopen(urllib.request.Request(WORKER + "/api/clima/imerg?meta=1", headers=UA), timeout=30) as r:
                ya = set(json.loads(r.read().decode("utf-8")).get("ids") or [])
        except Exception as e:
            log("No pude preguntarle al worker qué tiene:", e)
    try:
        earthaccess.login(strategy="environment")
    except Exception as e:
        aviso("No pude entrar a NASA Earthdata (revisá el usuario y la clave): %s" % e)
        return
    fin = datetime.datetime.now(datetime.timezone.utc)
    ini = fin - datetime.timedelta(hours=VENTANA_H)
    try:
        res = earthaccess.search_data(short_name=CORTO, version=VERSION, temporal=(ini.strftime("%Y-%m-%dT%H:%M:%SZ"), fin.strftime("%Y-%m-%dT%H:%M:%SZ")), count=40)
    except Exception as e:
        aviso("No pude buscar las medias horas de IMERG: %s" % e)
        return
    nuevas = []
    for g in res:
        try:
            gid = g["umm"]["GranuleUR"]
        except Exception:
            continue
        nombre = gid.split(":")[-1]
        if nombre[:160] not in ya and hora_de(nombre):
            nuevas.append((hora_de(nombre), nombre, g))
    log(len(res), "medias horas en las últimas", VENTANA_H, "h ·", len(nuevas), "nuevas")
    nuevas.sort(reverse=True)
    tmp = tempfile.mkdtemp(prefix="imerg-")
    hechas = 0
    for t, nombre, g in nuevas[:MAX_POR_CORRIDA]:
        if time.time() - t_ini > TIEMPO_MAX:
            log("Se acabó el tiempo de esta corrida; sigue la próxima.")
            break
        try:
            rutas = [str(x) for x in earthaccess.download([g], local_path=tmp)]
        except Exception as e:
            log("  No pude bajar", nombre, "-", e)
            continue
        rutas = [x for x in rutas if re.search(r"\.(HDF5|h5|nc4?)$", x, re.I)]
        if not rutas:
            log("  La descarga no trajo el archivo. Si dice 401: en Earthdata autorizá «NASA GESDISC DATA ARCHIVE».")
            continue
        try:
            paq = procesar(rutas[0], nombre)
        except Exception as e:
            log("  No pude leer", nombre, "-", e)
            continue
        finally:
            for x in rutas:
                try:
                    os.remove(x)
                except Exception:
                    pass
        if mandar(paq):
            hechas += 1
    log("Listo: %d medias horas mandadas en %.0f s" % (hechas, time.time() - t_ini))


if __name__ == "__main__":
    main()
