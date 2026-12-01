#!/usr/bin/env python3
"""
Rayos para el mapa de Pesca Mar del Plata.

- Fuente: el sensor de rayos GLM del satélite GOES-Este (GOES-19), datos abiertos de NOAA en
  https://noaa-goes19.s3.amazonaws.com (producto GLM-L2-LCFA: un archivo cada 20 segundos con cada destello
  detectado: latitud, longitud y calidad). Detecta rayos dentro de la nube, entre nubes y de nube a tierra,
  sin diferenciarlos.
- Cada vez que corre (cada 10 minutos) le pregunta al worker hasta qué minuto ya tiene datos, baja los archivos
  de los minutos que faltan (como mucho 40 minutos), se queda con los destellos de buena calidad dentro de la
  zona del mapa, los agrupa por celda de 0,1° y por minuto, y se los manda firmados al worker
  (/api/interno/rayos). El worker guarda los últimos 40 minutos.
- Si un archivo no se pudo bajar (NOAA lento o se acabó el tiempo), se manda solo hasta el minuto anterior a ese
  archivo: la corrida siguiente vuelve a pedir desde ahí, así no quedan huecos sin rayos.
- Sin claves en el código: RELEVO_SECRET y WORKER_URL las carga GitHub (las mismas del relevo del SMN).
- Para probar sin mandar nada: RAYOS_SIN_ENVIO=1 (guarda el resultado en salida-rayos.json).
"""
import os, sys, re, json, time, hmac, hashlib, datetime, io
import urllib.request, urllib.error
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import h5py

SECRET = os.environ.get("RELEVO_SECRET", "")
WORKER = os.environ.get("WORKER_URL", "").rstrip("/")
SIN_ENVIO = os.environ.get("RAYOS_SIN_ENVIO") == "1"
GLM_URL = os.environ.get("GLM_URL", "https://noaa-goes19.s3.amazonaws.com").rstrip("/")
PRODUCTO = "GLM-L2-LCFA"
UA = {"User-Agent": "PescaMDP-rayos/1.0 (+https://pescamardelplata.app)"}

# Zona del mapa: media Sudamérica y el mar argentino
LAT_N, LAT_S, LON_O, LON_E = -15.0, -58.0, -82.0, -38.0
CELDA = 0.1                 # grados
MAX_MIN = 40                # minutos hacia atrás como mucho
DEMORA = 90                 # segundos: los archivos tardan un poco en aparecer en NOAA
TIEMPO_MAX = 150            # segundos para bajar archivos; lo que falte lo pide la corrida siguiente
REINTENTAR = "reintentar"
_limite = [time.time() + TIEMPO_MAX]


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def pedir(url, cabeza=False, intentos=3, espera=20):
    for k in range(intentos):
        try:
            req = urllib.request.Request(url, headers=UA, method="HEAD" if cabeza else "GET")
            with urllib.request.urlopen(req, timeout=espera) as r:
                return r.read() if not cabeza else True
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


def inicio_archivo(nombre):
    """OR_GLM-L2-LCFA_G19_s20263342300000_e..._c....nc -> segundos UTC del inicio."""
    m = re.search(r"_s(\d{4})(\d{3})(\d{2})(\d{2})(\d{2})(\d)", nombre)
    if not m:
        return None
    a, dj, h, mi, s, d = (int(x) for x in m.groups())
    t = datetime.datetime(a, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(days=dj - 1, hours=h, minutes=mi, seconds=s + d / 10)
    return t.timestamp()


def listar(hora_dt):
    """Archivos de una hora (carpeta AÑO/DÍA_DEL_AÑO/HORA) del depósito público de NOAA."""
    prefijo = "%s/%04d/%03d/%02d/" % (PRODUCTO, hora_dt.year, hora_dt.timetuple().tm_yday, hora_dt.hour)
    claves, token = [], None
    for _ in range(10):
        url = GLM_URL + "/?list-type=2&prefix=" + prefijo + ("&continuation-token=" + urllib.request.quote(token, safe="") if token else "")
        x = pedir(url)
        if not x:
            break
        raiz = ET.fromstring(x)
        ns = {"s": raiz.tag.split("}")[0].strip("{")} if raiz.tag.startswith("{") else {}
        q = (lambda t: "s:" + t) if ns else (lambda t: t)
        for c in raiz.findall(q("Contents"), ns):
            k = c.find(q("Key"), ns)
            if k is not None and k.text.endswith(".nc"):
                claves.append(k.text)
        trunc = raiz.find(q("IsTruncated"), ns)
        nt = raiz.find(q("NextContinuationToken"), ns)
        if trunc is not None and trunc.text == "true" and nt is not None:
            token = nt.text
        else:
            break
    return claves


def variable(f, nombre):
    """Lee una variable del NetCDF (HDF5) aplicando _Unsigned, escala, desplazamiento y valor de relleno."""
    if nombre not in f:
        return None
    ds = f[nombre]
    a = ds[()]
    a = np.asarray(a)
    if a.size == 0:
        return np.zeros(0)
    at = ds.attrs
    uns = at.get("_Unsigned")
    if uns is not None and (uns == b"true" or uns == "true" or (hasattr(uns, "__len__") and len(uns) and uns[0] in (b"true", "true"))):
        if a.dtype.kind == "i":
            a = a.view(a.dtype.str.replace("i", "u"))
    relleno = at.get("_FillValue")
    sin_signo = a.dtype.kind == "u"
    a = a.astype("float64")
    if relleno is not None:
        ra = np.asarray(relleno).ravel()
        rv = ra[0].item()
        if sin_signo and ra.dtype.kind == "i" and rv < 0:
            rv = rv + 2 ** (8 * ra.dtype.itemsize)       # el relleno también va sin signo
        a[a == float(rv)] = np.nan
    esc = at.get("scale_factor")
    off = at.get("add_offset")
    if esc is not None:
        a = a * float(np.asarray(esc).ravel()[0])
    if off is not None:
        a = a + float(np.asarray(off).ravel()[0])
    return a


def leer_archivo(clave):
    """Devuelve (inicio, lat[], lon[]) de los destellos de buena calidad dentro de la zona;
    REINTENTAR si no se pudo bajar (se vuelve a pedir en la corrida siguiente) o None si el archivo está roto."""
    t0 = inicio_archivo(clave)
    if t0 is None:
        return None
    if time.time() > _limite[0]:
        return REINTENTAR
    b = pedir(GLM_URL + "/" + clave, intentos=2, espera=15)
    if not b:
        return REINTENTAR
    try:
        with h5py.File(io.BytesIO(b), "r") as f:
            la = variable(f, "flash_lat")
            lo = variable(f, "flash_lon")
            cal = variable(f, "flash_quality_flag")
    except Exception as e:
        log("Archivo ilegible", clave.rsplit("/", 1)[-1], e)
        return None
    if la is None or lo is None or la.size == 0:
        return (t0, np.zeros(0), np.zeros(0))
    ok = np.isfinite(la) & np.isfinite(lo) & (la <= LAT_N) & (la >= LAT_S) & (lo >= LON_O) & (lo <= LON_E)
    if cal is not None and cal.size == la.size:
        ok &= (cal == 0)
    return (t0, la[ok], lo[ok])


def ultimo_del_worker():
    """Hasta qué minuto (segundos UTC) tiene datos el worker."""
    if SIN_ENVIO or not WORKER:
        return None
    x = pedir(WORKER + "/api/clima/rayos?meta=1")
    try:
        d = json.loads(x) if x else None
        return int(d["hasta"]) if d and d.get("hasta") else None
    except Exception:
        return None


def main():
    if not SIN_ENVIO and (not SECRET or not WORKER):
        log("Faltan RELEVO_SECRET o WORKER_URL")
        sys.exit(1)
    ahora = time.time()
    _limite[0] = ahora + TIEMPO_MAX
    hasta = int((ahora - DEMORA) // 60 * 60)                   # minuto completo
    previo = ultimo_del_worker()
    desde = max(hasta - MAX_MIN * 60, previo if previo else hasta - 30 * 60)
    if desde >= hasta:
        log("Nada nuevo: el worker ya tiene hasta", time.strftime("%H:%M", time.gmtime(previo)), "UTC")
        return
    log("Rayos de %s a %s UTC (%d min)" % (time.strftime("%H:%M", time.gmtime(desde)), time.strftime("%H:%M", time.gmtime(hasta)), (hasta - desde) // 60))

    horas = sorted({datetime.datetime.fromtimestamp(t, datetime.timezone.utc).replace(minute=0, second=0, microsecond=0)
                    for t in range(desde - 60, hasta + 60, 600)})
    claves = []
    for h in horas:
        claves += listar(h)
    claves = sorted({c for c in claves if (inicio_archivo(c) or 0) >= desde and (inicio_archivo(c) or 0) < hasta})
    log("Archivos del GLM:", len(claves))
    if not claves:
        log("No hay archivos para esos minutos (¿cambió el satélite o NOAA está demorado?)")
        sys.exit(1 if not previo or hasta - previo > 30 * 60 else 0)

    celdas = {}
    total, leidos, faltan = 0, 0, []
    with ThreadPoolExecutor(8) as pool:
        for c, r in zip(claves, pool.map(leer_archivo, claves)):
            if r is REINTENTAR:
                faltan.append(inicio_archivo(c))
                continue
            if r is None:
                continue
            leidos += 1
            t0, la, lo = r
            minuto = int(t0 // 60)
            total += la.size
            if not la.size:
                continue
            ci = np.round(la / CELDA).astype(int)
            cj = np.round(lo / CELDA).astype(int)
            for a, b in zip(ci.tolist(), cj.tolist()):
                k = (a, b, minuto)
                celdas[k] = celdas.get(k, 0) + 1
    log("Archivos leídos: %d de %d · destellos en la zona: %d · celdas: %d" % (leidos, len(claves), total, len(celdas)))
    if faltan:
        corte = int(min(faltan) // 60 * 60)
        log("No se pudieron bajar %d archivos: se manda hasta las %s UTC y el resto lo pide la corrida siguiente"
            % (len(faltan), time.strftime("%H:%M", time.gmtime(corte))))
        if corte <= desde:
            log("No hay ningún minuto completo para mandar.")
            sys.exit(1 if not previo or hasta - previo > 30 * 60 else 0)
        hasta = corte
        celdas = {k: n for k, n in celdas.items() if k[2] * 60 < hasta}
    # [lat ×100, lon ×100, minuto UTC (desde 1970), cantidad]
    rayos = [[int(round(a * CELDA * 100)), int(round(b * CELDA * 100)), m, n] for (a, b, m), n in sorted(celdas.items(), key=lambda x: x[0][2])]
    cuerpo = json.dumps({"fuente": "GOES-19 GLM", "desde": desde, "hasta": hasta, "celda": CELDA, "archivos": leidos,
                         "rayos": rayos}, separators=(",", ":")).encode("utf-8")
    if SIN_ENVIO:
        with open(os.environ.get("RAYOS_SALIDA", "salida-rayos.json"), "wb") as f:
            f.write(cuerpo)
        log("Prueba: guardado (%d KB), no se mandó" % (len(cuerpo) // 1024))
        return
    firma = hmac.new(SECRET.encode("utf-8"), cuerpo, hashlib.sha256).hexdigest()
    req = urllib.request.Request(WORKER + "/api/interno/rayos", data=cuerpo, method="POST",
                                 headers={"Content-Type": "application/json", "X-Firma": firma, **UA})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            log("Respuesta del worker:", r.status, r.read()[:200].decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        log("Respuesta del worker:", e.code, e.read()[:200])
        sys.exit(1)


if __name__ == "__main__":
    main()
