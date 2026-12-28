"""Corrientes del mar para el mapa de la app Pesca Mar del Plata (28/12).

Baja de Copernicus Marine la corriente de la superficie total, hora por hora, desde la hora anterior hasta 48 horas
adelante, en la misma zona que el satélite del mar (de 56° S a 30° S y de 70° O a 40° O), cada 1/12° (unos 9 km):
  conjunto cmems_mod_glo_phy_anfc_merged-uv_PT1H-i (SMOC), variables utotal y vtotal
  = la corriente general + la que empujan las olas + la de la marea (lo que arrastra algo que flota).

Cada hora va al worker (/api/interno/corrientes) como una grilla de norte a sur y de oeste a este, con u (hacia el este)
y v (hacia el norte) en un byte con signo cada una, en pasos de 2 cm/s (-128 = tierra o sin dato), comprimida con zlib.
Se manda en partes de 6 horas y al final un pedido «cerrar» con el índice: recién ahí el worker pasa a la corrida nueva.

Claves en GitHub (las mismas que usa cmems.py): COPERNICUSMARINE_SERVICE_USERNAME / PASSWORD, RELEVO_SECRET, WORKER_URL.
Para probar sin mandar: CORR_SIN_ENVIO=1 (guarda los archivos en salida-corrientes/). CORR_FALSO=archivo.nc usa uno local.
"""
import base64
import datetime as dt
import hashlib
import hmac
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
import zlib

import numpy as np

DS = "cmems_mod_glo_phy_anfc_merged-uv_PT1H-i"
SUR, NORTE, OESTE, ESTE = -56.0, -30.0, -70.0, -40.0
HORAS = 48
ESCALA = 0.02            # m/s por unidad: de -2,54 a 2,54 m/s (más que eso se recorta)
POR_PEDIDO = 6
SIN_ENVIO = os.environ.get("CORR_SIN_ENVIO") == "1"
FALSO = os.environ.get("CORR_FALSO", "")
SECRET = os.environ.get("RELEVO_SECRET", "")
WORKER = os.environ.get("WORKER_URL", "").rstrip("/")
UA = {"User-Agent": "PescaMDP-corrientes/1.0 (+https://pescamardelplata.app)"}
SALIDA = "salida-corrientes"
# puntos para revisar en el registro que los valores tengan sentido
CONTROL = [("Mar del Plata, 5 km mar adentro", -38.03, -57.47), ("Necochea", -38.62, -58.70), ("San Clemente", -36.35, -56.62),
           ("Golfo San Matías", -41.5, -64.5), ("Corriente de Malvinas", -45.0, -59.5)]


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def abrir(desde, hasta):
    if FALSO:
        import xarray as xr
        return xr.open_dataset(FALSO)
    import copernicusmarine as cm
    return cm.open_dataset(dataset_id=DS, variables=["utotal", "vtotal"], minimum_latitude=SUR, maximum_latitude=NORTE,
                           minimum_longitude=OESTE, maximum_longitude=ESTE, start_datetime=desde, end_datetime=hasta,
                           minimum_depth=0, maximum_depth=1)


def mandar(cuerpo_obj):
    cuerpo = json.dumps(cuerpo_obj, separators=(",", ":")).encode("utf-8")
    firma = hmac.new(SECRET.encode("utf-8"), cuerpo, hashlib.sha256).hexdigest()
    req = urllib.request.Request(WORKER + "/api/interno/corrientes", data=cuerpo, method="POST",
                                 headers={"Content-Type": "application/json", "X-Firma": firma, **UA})
    for intento in range(3):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return True, r.read().decode("utf-8", "replace")[:200]
        except urllib.error.HTTPError as e:
            txt = e.read().decode("utf-8", "replace")[:300]
            if e.code in (400, 401, 409, 413):
                return False, "%d %s" % (e.code, txt)
            log("El worker respondió", e.code, txt, "- reintento")
        except Exception as e:
            log("No se pudo mandar:", e, "- reintento")
        time.sleep(5 * (intento + 1))
    return False, "sin respuesta"


def main():
    if not FALSO and not (os.environ.get("COPERNICUSMARINE_SERVICE_USERNAME") and os.environ.get("COPERNICUSMARINE_SERVICE_PASSWORD")):
        log("Faltan las claves COPERNICUSMARINE_SERVICE_USERNAME / PASSWORD en GitHub. No se baja nada (no es un error).")
        return
    if not SIN_ENVIO and (not SECRET or not WORKER):
        log("Faltan RELEVO_SECRET o WORKER_URL")
        sys.exit(1)
    ahora = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    desde, hasta = ahora - dt.timedelta(hours=1), ahora + dt.timedelta(hours=HORAS)
    log("Copernicus corrientes: de", desde, "a", hasta, "UTC")
    ds = abrir(desde, hasta)
    u, v = ds["utotal"], ds["vtotal"]
    if "depth" in u.dims:
        u, v = u.isel(depth=0), v.isel(depth=0)
    lat = np.asarray(ds["latitude"].values, dtype="float64")
    lon = np.asarray(ds["longitude"].values, dtype="float64")
    tiempos = [int(np.datetime64(t, "s").astype("int64")) for t in ds["time"].values]
    U = np.asarray(u.values, dtype="float32")
    V = np.asarray(v.values, dtype="float32")
    if lat[0] < lat[-1]:                 # de norte a sur
        lat, U, V = lat[::-1], U[:, ::-1, :], V[:, ::-1, :]
    h, w = len(lat), len(lon)
    d_la, d_lo = abs(float(lat[1] - lat[0])), abs(float(lon[1] - lon[0]))
    bordes = [round(float(lat[-1]) - d_la / 2, 5), round(float(lon[0]) - d_lo / 2, 5), round(float(lat[0]) + d_la / 2, 5), round(float(lon[-1]) + d_lo / 2, 5)]
    mar = np.isfinite(U[0]) & np.isfinite(V[0])
    rap = np.hypot(U, V)
    log("Grilla %d x %d (cada %.4f°), %d horas, %.0f%% de agua; corriente más fuerte %.2f m/s (%.1f km/h), mediana %.2f m/s"
        % (w, h, d_la, len(tiempos), 100 * mar.mean(), float(np.nanmax(rap)), float(np.nanmax(rap)) * 3.6, float(np.nanmedian(rap))))
    recortes = float((rap > 127 * ESCALA).sum()) / max(1, np.isfinite(rap).sum())
    if recortes:
        log("Celdas que pasan de %.2f m/s (se recortan): %.3f%%" % (127 * ESCALA, 100 * recortes))
    for nom, la, lo in CONTROL:
        j, i = int(np.abs(lat - la).argmin()), int(np.abs(lon - lo).argmin())
        if not np.isfinite(U[0, j, i]):
            log("  %s: tierra o sin dato en esa celda" % nom)
            continue
        txt = []
        for k in range(0, len(tiempos), 6):
            vel = math.hypot(U[k, j, i], V[k, j, i]) * 3.6
            rumbo = (math.degrees(math.atan2(U[k, j, i], V[k, j, i])) + 360) % 360
            txt.append("%s %.1f km/h hacia %03.0f°" % (dt.datetime.fromtimestamp(tiempos[k] - 3 * 3600, dt.timezone.utc).strftime("%d %Hh"), vel, rumbo))
        log("  %s: %s" % (nom, " · ".join(txt)))

    def cuadro(k):
        qu = np.where(np.isfinite(U[k]), np.clip(np.round(U[k] / ESCALA), -127, 127), -128).astype("int8")
        qv = np.where(np.isfinite(V[k]), np.clip(np.round(V[k] / ESCALA), -127, 127), -128).astype("int8")
        return zlib.compress(qu.tobytes() + qv.tobytes(), 9)

    corrida = ahora.strftime("%Y%m%d%H")
    if SIN_ENVIO:
        os.makedirs(SALIDA, exist_ok=True)
        tam = 0
        for k, t in enumerate(tiempos):
            z = cuadro(k); tam += len(z)
            with open(os.path.join(SALIDA, "%d.bin" % t), "wb") as f:
                f.write(z)
        with open(os.path.join(SALIDA, "indice.json"), "w") as f:
            json.dump({"corrida": corrida, "b": bordes, "w": w, "h": h, "escala": ESCALA, "horas": tiempos}, f)
        log("Prueba: guardadas %d horas (%d KB en total), no se mandó" % (len(tiempos), tam // 1024))
        return
    tam = 0
    for i in range(0, len(tiempos), POR_PEDIDO):
        cuadros = []
        for k in range(i, min(i + POR_PEDIDO, len(tiempos))):
            z = cuadro(k); tam += len(z)
            cuadros.append({"t": tiempos[k], "z": base64.b64encode(z).decode("ascii")})
        ok, r = mandar({"corrida": corrida, "cuadros": cuadros})
        if not ok:
            log("El worker no aceptó las horas", i, "a", i + len(cuadros) - 1, ":", r)
            sys.exit(1)
    ok, r = mandar({"corrida": corrida, "cerrar": True, "b": bordes, "w": w, "h": h, "escala": ESCALA, "horas": tiempos})
    log("Mandadas %d horas (%d KB comprimidas). Cierre:" % (len(tiempos), tam // 1024), r)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
