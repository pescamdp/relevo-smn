#!/usr/bin/env python3
"""
Viento medido sobre el mar por satélite para Pesca Mar del Plata (prueba oculta).

- Fuente: ASCAT de los satélites Metop-B y Metop-C, producto "costero" de 12,5 km del OSI SAF de EUMETSAT, hecho por
  KNMI y distribuido por PO.DAAC (NASA): ASCATB-L2-Coastal y ASCATC-L2-Coastal. Es el viento a 10 m medido sobre el mar
  (no un pronóstico), hasta unos 15 km de la costa. Cada satélite pasa por la zona unas dos veces por día (a la mañana
  y a la noche) y el archivo sale unas 2 horas después de la pasada. Datos libres: "copyright EUMETSAT".
- Hace falta una cuenta gratuita de NASA Earthdata: EARTHDATA_USERNAME y EARTHDATA_PASSWORD (las carga GitHub).
- Cada corrida le pregunta al worker qué pasadas ya tiene, busca las de las últimas 12 horas que cruzan el Mar Argentino,
  baja las nuevas (como mucho MAX_POR_CORRIDA), descarta las celdas que el control de calidad de KNMI marca como malas,
  marca las que tienen lluvia (la lluvia ensucia la medición) y las agrupa en celdas de 0,25°:
    [lat ×1000, lon ×1000, viento km/h ×10, de dónde viene (grados), viento del ECMWF km/h ×10, su dirección, minuto UTC
     desde 1970, lluvia (0/1), cantidad de mediciones]
  El ECMWF viene en el mismo archivo (es el pronóstico que KNMI usa de referencia): sirve para comparar.
  Lo manda firmado al worker (/api/interno/vientomar), una pasada por pedido. Las pasadas que no tocan la zona también
  se avisan (vacías), así no se vuelven a bajar.
- La dirección del archivo va "hacia dónde sopla" (convención oceanográfica, la de KNMI): acá se pasa a "de dónde viene",
  como se usa en la app. Si el archivo dice otra cosa en sus atributos, se respeta y queda escrito en el registro.
- Sin claves en el código. Para probar sin mandar nada: VIENTOMAR_SIN_ENVIO=1 (guarda los JSON en VIENTOMAR_SALIDA);
  con VIENTOMAR_ARCHIVO=ruta.nc (o .nc.gz) procesa ese archivo local en vez de bajar.
"""
import os, sys, re, json, time, hmac, hashlib, gzip, shutil, tempfile, datetime, calendar
import urllib.request, urllib.error

import numpy as np

SECRET = os.environ.get("RELEVO_SECRET", "")
WORKER = os.environ.get("WORKER_URL", "").rstrip("/")
SIN_ENVIO = os.environ.get("VIENTOMAR_SIN_ENVIO") == "1"
SALIDA = os.environ.get("VIENTOMAR_SALIDA", "salida-vientomar")
ARCHIVO_LOCAL = os.environ.get("VIENTOMAR_ARCHIVO", "")
UA = {"User-Agent": "PescaMDP-vientomar/1.0 (+https://pescamardelplata.app)"}

PRODUCTOS = [("ASCATB-L2-Coastal", "Metop-B"), ("ASCATC-L2-Coastal", "Metop-C")]
# Zona: el Mar Argentino y el Atlántico sur cercano (de donde llegan los frentes y las tormentas)
LAT_N, LAT_S, LON_O, LON_E = -30.0, -56.0, -70.0, -40.0
CELDA = 0.25
VENTANA_H = 12
MAX_POR_CORRIDA = 4
TIEMPO_MAX = 240
MIN_CELDAS = 20
# Bits del control de calidad de KNMI (por si el archivo no trae los nombres): se usan si faltan flag_masks/flag_meanings
BITS_MALOS = {13: "wind_inversion_not_successful", 14: "some_portion_of_wvc_is_over_ice", 16: "variational_quality_control_fails",
              17: "knmi_quality_control_fails", 22: "not_enough_good_sigma0_for_wind_retrieval"}
BIT_LLUVIA = 9
MALOS = ("knmi_quality_control_fails", "variational_quality_control_fails", "wind_inversion_not_successful",
         "some_portion_of_wvc_is_over_ice", "not_enough_good_sigma0")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def aviso(t):
    print("::warning::" + t, flush=True)


def pedir_json(url):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:
        log("No pude leer", url, "-", e)
        return None


def segundos_desde(unidades):
    """'seconds since 1990-01-01 00:00:00' -> segundos UNIX de esa fecha"""
    m = re.search(r"since\s+(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?", unidades or "")
    if not m:
        return None
    y, mo, d, h, mi, s = [int(x) if x else 0 for x in m.groups()]
    return calendar.timegm((y, mo, d, h, mi, s))


def abrir(ruta):
    import netCDF4
    if ruta.endswith(".gz"):
        tmp = tempfile.NamedTemporaryFile(suffix=".nc", delete=False)
        with gzip.open(ruta, "rb") as f:
            shutil.copyfileobj(f, tmp)
        tmp.close()
        ruta = tmp.name
    ds = netCDF4.Dataset(ruta)
    ds.set_auto_maskandscale(True)
    return ds


def leer_var(ds, nombre):
    if nombre not in ds.variables:
        return None
    x = ds.variables[nombre][:]
    if np.ma.isMaskedArray(x):
        x = np.ma.filled(x.astype("float64"), np.nan)
    return np.asarray(x, dtype="float64")


def mascaras_calidad(ds):
    v = ds.variables.get("wvc_quality_flag")
    if v is None:
        return None, None, "sin control de calidad en el archivo"
    fl = v[:]
    falta = np.ma.getmaskarray(fl) if np.ma.isMaskedArray(fl) else np.zeros(fl.shape, bool)
    fl = np.ma.filled(fl, 0).astype("int64")
    masks = getattr(v, "flag_masks", None)
    nombres = str(getattr(v, "flag_meanings", "") or "").split()
    malo = np.zeros(fl.shape, bool)
    lluvia = np.zeros(fl.shape, bool)
    if masks is not None and len(nombres) == len(np.atleast_1d(masks)):
        usados = []
        for m, n in zip(np.atleast_1d(masks), nombres):
            m = int(m)
            if any(n.startswith(x) for x in MALOS):
                malo |= (fl & m) != 0
                usados.append(n)
            if n == "rain_detected":
                lluvia |= (fl & m) != 0
        como = "con los nombres del archivo (" + ", ".join(usados) + ")"
    else:
        for b in BITS_MALOS:
            malo |= (fl & (1 << b)) != 0
        lluvia |= (fl & (1 << BIT_LLUVIA)) != 0
        como = "con los bits del manual de KNMI (el archivo no trae los nombres)"
    return malo | falta, lluvia, como


def convencion(ds):
    v = ds.variables.get("wind_dir")
    txt = " ".join(str(getattr(v, a, "")) for a in ("long_name", "comment", "standard_name", "convention")).lower() if v is not None else ""
    txt += " " + " ".join(str(getattr(ds, a, "")) for a in ("comment", "wind_direction_convention")).lower()
    if re.search(r"meteorolog|blowing from|coming from|from_direction", txt):
        return False, "meteorológica (de dónde viene), según el archivo"
    if re.search(r"oceanograph|blowing to|going to|to_direction", txt):
        return True, "oceanográfica (hacia dónde va), según el archivo"
    return True, "oceanográfica (hacia dónde va), la de KNMI; el archivo no lo aclara"


def procesar(ruta, sat, gid):
    ds = abrir(ruta)
    try:
        lat, lon = leer_var(ds, "lat"), leer_var(ds, "lon")
        ws, wd = leer_var(ds, "wind_speed"), leer_var(ds, "wind_dir")
        if lat is None or lon is None or ws is None or wd is None:
            raise RuntimeError("faltan variables: " + ", ".join(sorted(ds.variables.keys()))[:300])
        ms, md = leer_var(ds, "model_speed"), leer_var(ds, "model_dir")
        tv = ds.variables.get("time")
        t = leer_var(ds, "time")
        base = segundos_desde(getattr(tv, "units", "")) if tv is not None else None
        if t is None or base is None:
            raise RuntimeError("no entiendo el tiempo del archivo")
        if t.shape != lat.shape:
            t = np.broadcast_to(t.reshape(-1, 1) if t.ndim == 1 else t, lat.shape)
        t = t + base
        malo, lluvia, como = mascaras_calidad(ds)
        oceano, conv = convencion(ds)
    finally:
        ds.close()
    lon = np.where(lon > 180, lon - 360, lon)
    ok = np.isfinite(lat) & np.isfinite(lon) & np.isfinite(ws) & np.isfinite(wd) & np.isfinite(t)
    ok &= (lat >= LAT_S) & (lat < LAT_N) & (lon >= LON_O) & (lon < LON_E) & (ws >= 0) & (ws < 60)
    total = int(ok.sum())
    if malo is not None:
        ok &= ~malo
    n_ok = int(ok.sum())
    log("  %s: %d mediciones en la zona, %d pasan el control de calidad (%s). Dirección: %s" % (sat, total, n_ok, como, conv))
    if n_ok == 0:
        return {"id": gid, "sat": sat, "vacia": True}
    la, lo, v, d, tt = lat[ok], lon[ok], ws[ok] * 3.6, wd[ok], t[ok]
    if oceano:
        d = (d + 180.0) % 360.0
    ll = lluvia[ok] if lluvia is not None else np.zeros(la.shape, bool)
    mv = ms[ok] * 3.6 if ms is not None else np.full(la.shape, np.nan)
    mdd = md[ok] if md is not None else np.full(la.shape, np.nan)
    if md is not None and oceano:
        mdd = (mdd + 180.0) % 360.0
    i = np.floor((la - LAT_S) / CELDA).astype(int)
    j = np.floor((lo - LON_O) / CELDA).astype(int)
    nj = int(round((LON_E - LON_O) / CELDA))
    k = i * nj + j
    r = np.radians(d)
    u, w = -v * np.sin(r), -v * np.cos(r)
    rm = np.radians(np.nan_to_num(mdd))
    mu, mw = -np.nan_to_num(mv) * np.sin(rm), -np.nan_to_num(mv) * np.cos(rm)
    hay_m = np.isfinite(mv) & np.isfinite(mdd)
    celdas = []
    orden = np.argsort(k, kind="stable")
    ks = k[orden]
    cortes = np.flatnonzero(np.diff(ks)) + 1
    for g in np.split(orden, cortes):
        if not len(g):
            continue
        kk = int(k[g[0]])
        ci, cj = kk // nj, kk % nj
        cla = LAT_S + (ci + 0.5) * CELDA
        clo = LON_O + (cj + 0.5) * CELDA
        uu, ww = u[g].mean(), w[g].mean()
        dirc = (np.degrees(np.arctan2(-uu, -ww)) + 360.0) % 360.0
        vel = float(v[g].mean())
        hm = hay_m[g]
        if hm.any():
            mvel = float(mv[g][hm].mean())
            mdir = (np.degrees(np.arctan2(-mu[g][hm].mean(), -mw[g][hm].mean())) + 360.0) % 360.0
            mvel_i, mdir_i = int(round(mvel * 10)), int(round(mdir)) % 360
        else:
            mvel_i, mdir_i = -1, -1
        celdas.append([int(round(cla * 1000)), int(round(clo * 1000)), int(round(vel * 10)), int(round(dirc)) % 360,
                       mvel_i, mdir_i, int(tt[g].mean() // 60), int(ll[g].mean() >= 0.5), int(len(g))])
    if len(celdas) < MIN_CELDAS:
        log("  %s: apenas %d celdas en la zona, se avisa como vacía" % (sat, len(celdas)))
        return {"id": gid, "sat": sat, "vacia": True}
    vmax = max(c[2] for c in celdas) / 10
    log("  %s: %d celdas de %.2f°, viento máximo %.0f km/h, %d con lluvia" % (sat, len(celdas), CELDA, vmax, sum(c[7] for c in celdas)))
    return {"id": gid, "sat": sat, "t0": int(tt.min()), "t1": int(tt.max()), "celda": CELDA, "celdas": celdas,
            "b": [LAT_S, LON_O, LAT_N, LON_E], "conv": conv}


def mandar(paq):
    paq = dict(paq, fuente="ASCAT %s · EUMETSAT OSI SAF / KNMI (PO.DAAC)" % paq.get("sat", ""))
    cuerpo = json.dumps(paq, separators=(",", ":")).encode("utf-8")
    if SIN_ENVIO:
        os.makedirs(SALIDA, exist_ok=True)
        nombre = re.sub(r"[^A-Za-z0-9_.-]", "_", paq["id"])[:120] + ".json"
        with open(os.path.join(SALIDA, nombre), "wb") as f:
            f.write(cuerpo)
        log("  Prueba: guardada en", os.path.join(SALIDA, nombre), "(%d KB), no se mandó" % (len(cuerpo) // 1024))
        return True
    firma = hmac.new(SECRET.encode("utf-8"), cuerpo, hashlib.sha256).hexdigest()
    req = urllib.request.Request(WORKER + "/api/interno/vientomar", data=cuerpo, method="POST",
                                 headers={"Content-Type": "application/json", "X-Firma": firma, **UA})
    try:
        with urllib.request.urlopen(req, timeout=60) as rr:
            log("  Worker:", rr.status, rr.read().decode("utf-8")[:200])
            return True
    except urllib.error.HTTPError as e:
        log("  Worker respondió", e.code, e.read().decode("utf-8", "replace")[:300])
        if e.code == 401:
            aviso("El worker rechazó la firma: revisá RELEVO_SECRET.")
            sys.exit(1)
        return False
    except Exception as e:
        log("  No pude mandar:", e)
        return False


def main():
    t_ini = time.time()
    if ARCHIVO_LOCAL:
        sat = "Metop-C" if "metopc" in ARCHIVO_LOCAL.lower() else "Metop-B" if "metopb" in ARCHIVO_LOCAL.lower() else "Metop"
        paq = procesar(ARCHIVO_LOCAL, sat, os.path.basename(ARCHIVO_LOCAL))
        mandar(paq)
        return
    if not SIN_ENVIO and (not SECRET or not WORKER):
        aviso("Faltan RELEVO_SECRET o WORKER_URL.")
        sys.exit(1)
    if not os.environ.get("EARTHDATA_USERNAME") or not os.environ.get("EARTHDATA_PASSWORD"):
        aviso("Faltan EARTHDATA_USERNAME y EARTHDATA_PASSWORD (la cuenta gratuita de NASA Earthdata). Sin eso no se puede bajar el viento del satélite.")
        return
    import earthaccess
    ya = set()
    if WORKER:
        m = pedir_json(WORKER + "/api/clima/vientomar?meta=1")
        if m and m.get("ok"):
            ya = set(m.get("pasadas") or [])
    log("El worker ya tiene", len(ya), "pasadas")
    try:
        earthaccess.login(strategy="environment")
    except Exception as e:
        aviso("No pude entrar a NASA Earthdata (revisá el usuario y la clave): %s" % e)
        return
    fin = datetime.datetime.now(datetime.timezone.utc)
    ini = fin - datetime.timedelta(hours=VENTANA_H)
    nuevas = []
    for corto, sat in PRODUCTOS:
        try:
            res = earthaccess.search_data(short_name=corto, temporal=(ini.strftime("%Y-%m-%dT%H:%M:%SZ"), fin.strftime("%Y-%m-%dT%H:%M:%SZ")),
                                          bounding_box=(LON_O, LAT_S, LON_E, LAT_N), count=40)
        except Exception as e:
            log("No pude buscar", corto, "-", e)
            continue
        for g in res:
            try:
                gid = g["umm"]["GranuleUR"]
            except Exception:
                continue
            if gid in ya:
                continue
            nuevas.append((gid, sat, g))
        log(corto, ":", len(res), "pasadas en las últimas", VENTANA_H, "h que cruzan la zona")
    nuevas.sort(key=lambda x: x[0], reverse=True)   # el nombre lleva la fecha: las más nuevas primero
    if not nuevas:
        log("No hay pasadas nuevas.")
        return
    tmp = tempfile.mkdtemp(prefix="vientomar-")
    hechas = 0
    for gid, sat, g in nuevas[:MAX_POR_CORRIDA]:
        if time.time() - t_ini > TIEMPO_MAX:
            log("Se acabó el tiempo de esta corrida; sigue la próxima.")
            break
        log("Bajando", gid)
        try:
            rutas = earthaccess.download([g], local_path=tmp)
        except Exception as e:
            log("  No pude bajar:", e)
            continue
        rutas = [str(x) for x in (rutas or []) if re.search(r"\.nc(\.gz)?$", str(x))]
        if not rutas:
            log("  La descarga no trajo un archivo .nc (si dice 401, entrá a Earthdata y aprobá el acceso de PO.DAAC).")
            continue
        try:
            paq = procesar(rutas[0], sat, gid)
        except Exception as e:
            log("  No pude leer el archivo:", e)
            continue
        finally:
            for x in rutas:
                try:
                    os.remove(x)
                except Exception:
                    pass
        if mandar(paq):
            hechas += 1
    log("Listo: %d pasadas mandadas en %.0f s" % (hechas, time.time() - t_ini))


if __name__ == "__main__":
    main()
