#!/usr/bin/env python3
"""
Copernicus Marine (servicio marino europeo) para Pesca MDP — página de prueba del clima (/clima/nuevo/).

- Olas: modelo global de olas a 1/12° (unos 9 km, el doble de detalle que el de NOAA), cada 3 horas hasta 5 días:
    altura total, dirección y período pico; mar de viento (altura, dirección, período) y mar de fondo principal.
- Temperatura del agua en superficie: modelo oceánico global a 1/12°, cada 6 horas.
- Se toma en el punto de mar de cada localidad costera (15 km mar adentro, igual que el GFS). Si ese punto cae en
  tierra para la grilla, se busca la celda de mar más cercana dentro de unos 20 km.
- Necesita una cuenta gratuita de Copernicus Marine y dos claves en GitHub:
    COPERNICUSMARINE_SERVICE_USERNAME y COPERNICUSMARINE_SERVICE_PASSWORD
  Si faltan, avisa y termina sin error (la página sigue andando con GFS y ECMWF).
- Lo manda firmado al worker (/api/interno/modelo2) como modelo "CMEMS".
- Para probar sin mandar: CMEMS_SIN_ENVIO=1 (guarda salida-cmems.json). CMEMS_FALSO=olas.nc,agua.nc usa archivos locales.
Atribución obligatoria: "Generado con información del Copernicus Marine Service".
"""
import datetime as dt
import hashlib
import hmac
import json
import math
import os
import sys
import urllib.error
import urllib.request

import numpy as np

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, AQUI)
import modelos as M  # noqa: E402

SIN_ENVIO = os.environ.get("CMEMS_SIN_ENVIO") == "1"
FALSO = os.environ.get("CMEMS_FALSO", "")
SECRET = os.environ.get("RELEVO_SECRET", "")
WORKER = os.environ.get("WORKER_URL", "").rstrip("/")
UA = {"User-Agent": "PescaMDP-cmems/1.0 (+https://pescamardelplata.app)"}

DS_OLAS = "cmems_mod_glo_wav_anfc_0.083deg_PT3H-i"
DS_AGUA = "cmems_mod_glo_phy-thetao_anfc_0.083deg_PT6H-i"
# variable de Copernicus -> nombre de la serie (los mismos que usa el GFS en la página)
V_OLAS = {"VHM0": ("o_hs", 2), "VMDR": ("o_dir", 0), "VTPK": ("o_per", 1),
          "VHM0_WW": ("o_mv_h", 2), "VMDR_WW": ("o_mv_dir", 0), "VTM01_WW": ("o_mv_per", 1),
          "VHM0_SW1": ("o_sw_h", 2), "VMDR_SW1": ("o_sw_dir", 0), "VTM01_SW1": ("o_sw_per", 1)}


def abrir(ds_id, variables, caja, desde, hasta, profundidad=False):
    if FALSO:
        import xarray as xr
        f = FALSO.split(",")[0 if ds_id == DS_OLAS else 1]
        return xr.open_dataset(f)
    import copernicusmarine as cm
    kw = dict(dataset_id=ds_id, variables=variables, minimum_latitude=caja[0], maximum_latitude=caja[1],
              minimum_longitude=caja[2], maximum_longitude=caja[3], start_datetime=desde, end_datetime=hasta)
    if profundidad:
        kw.update(minimum_depth=0, maximum_depth=1)
    return cm.open_dataset(**kw)


def celda(lats, lons, valido, la, lo, radio_km=20):
    """Índices (j, i) de la celda con dato más cercana al punto, o None si no hay mar dentro del radio."""
    j0 = int(np.argmin(np.abs(lats - la))); i0 = int(np.argmin(np.abs(lons - lo)))
    mejor, dmin = None, 1e9
    for j in range(max(0, j0 - 3), min(len(lats), j0 + 4)):
        for i in range(max(0, i0 - 3), min(len(lons), i0 + 4)):
            if not valido[j, i]:
                continue
            d = math.hypot((lats[j] - la) * 111.2, (lons[i] - lo) * 111.2 * math.cos(math.radians(la)))
            if d < dmin:
                mejor, dmin = (j, i), d
    return mejor if dmin <= radio_km else None


def horas_locales(tiempos):
    out = []
    for t in tiempos:
        t = np.datetime64(t, "s").astype("datetime64[s]").astype(dt.datetime).replace(tzinfo=dt.timezone.utc)
        out.append((t - dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:00"))
    return out


def main():
    if not FALSO and not (os.environ.get("COPERNICUSMARINE_SERVICE_USERNAME") and os.environ.get("COPERNICUSMARINE_SERVICE_PASSWORD")):
        M.log("Copernicus: faltan las claves COPERNICUSMARINE_SERVICE_USERNAME / PASSWORD en GitHub. No se baja nada (no es un error).")
        return
    if not SIN_ENVIO and (not SECRET or not WORKER):
        M.log("Faltan RELEVO_SECRET o WORKER_URL")
        sys.exit(1)
    puntos = [p for p in M.cargar_puntos() if p.get("mar")]
    M.log("Copernicus: puntos de mar", len(puntos))
    la = [p["mar"][0] for p in puntos]; lo = [p["mar"][1] for p in puntos]
    caja = (min(la) - 0.4, max(la) + 0.4, min(lo) - 0.4, max(lo) + 0.4)
    ahora = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    desde, hasta = ahora - dt.timedelta(hours=3), ahora + dt.timedelta(hours=120)

    res = {p["id"]: {"serie": {}, "agua": None} for p in puntos}
    horas_o, horas_a = [], []
    try:
        ds = abrir(DS_OLAS, list(V_OLAS.keys()), caja, desde, hasta)
        tiempos = ds["time"].values
        horas_o = horas_locales(tiempos)
        lats, lons = ds["latitude"].values, ds["longitude"].values
        cub = {v: ds[v].values for v in V_OLAS if v in ds}
        M.log("Copernicus olas:", len(horas_o), "horas · variables", sorted(cub.keys()))
        if "VHM0" in cub:
            valido = np.isfinite(cub["VHM0"][0])
            for p in puntos:
                c = celda(lats, lons, valido, p["mar"][0], p["mar"][1])
                if c is None:
                    continue
                for v, (cl, d) in V_OLAS.items():
                    if v in cub:
                        res[p["id"]]["serie"][cl] = [M.r1(float(x), d) for x in cub[v][:, c[0], c[1]]]
    except Exception as e:
        M.log("Copernicus: no se pudieron leer las olas:", e)
    try:
        ds = abrir(DS_AGUA, ["thetao"], caja, desde - dt.timedelta(hours=3), hasta, profundidad=True)
        th = ds["thetao"]
        if "depth" in th.dims:
            th = th.isel(depth=0)
        th = th.values
        horas_a = horas_locales(ds["time"].values)
        lats, lons = ds["latitude"].values, ds["longitude"].values
        valido = np.isfinite(th[0])
        for p in puntos:
            c = celda(lats, lons, valido, p["mar"][0], p["mar"][1])
            if c is not None:
                res[p["id"]]["agua"] = [M.r1(float(x)) for x in th[:, c[0], c[1]]]
        M.log("Copernicus agua:", len(horas_a), "horas")
    except Exception as e:
        M.log("Copernicus: no se pudo leer la temperatura del agua:", e)

    salida = []
    for p in puntos:
        r = res[p["id"]]
        if not r["serie"] and not r["agua"]:
            continue
        salida.append({"id": p["id"], "nombre": p["nombre"], "lat": p["lat"], "lon": p["lon"], "tipo": p["tipo"],
                       "datos": {"horas": horas_o, "serie": r["serie"], "agua": {"horas": horas_a, "temp": r["agua"]} if r["agua"] else None,
                                 "mar": p["mar"]}})
    M.log("Copernicus: puntos con datos", len(salida))
    if not salida:
        sys.exit(1)
    corrida = ahora.strftime("%Y%m%d%H")
    if SIN_ENVIO:
        with open("salida-cmems.json", "w", encoding="utf-8") as f:
            json.dump({"modelo": "CMEMS", "corrida": corrida, "puntos": salida}, f, ensure_ascii=False)
        M.log("Guardado salida-cmems.json")
        return
    ok = True
    for i in range(0, len(salida), 40):
        cuerpo = json.dumps({"modelo": "CMEMS", "corrida": corrida, "puntos": salida[i:i + 40], "total": len(salida)},
                            ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        firma = hmac.new(SECRET.encode("utf-8"), cuerpo, hashlib.sha256).hexdigest()
        req = urllib.request.Request(WORKER + "/api/interno/modelo2", data=cuerpo, method="POST",
                                     headers={"Content-Type": "application/json", "X-Firma": firma, **UA})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                M.log("Respuesta del worker:", r.status, r.read()[:120])
        except urllib.error.HTTPError as e:
            ok = False
            M.log("Respuesta del worker:", e.code, e.read()[:200])
        except Exception as e:
            ok = False
            M.log("No se pudo enviar:", e)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
