#!/usr/bin/env python3
"""
ECMWF para Pesca MDP (página de prueba del clima, /clima/nuevo/).

- Fuente: datos abiertos del Centro Europeo (ECMWF), licencia CC BY 4.0, publicados en Amazon sin cuenta
  (bucket ecmwf-forecasts). Se baja:
    IFS  (modelo físico, 0,25°): viento, ráfagas, temperatura, punto de rocío, presión, nubosidad, lluvia y energía para tormentas,
         cada 3 horas hasta 5 días, de las corridas de 00 y 12 UTC.
    AIFS (modelo con inteligencia artificial del ECMWF): lo mismo que tenga, cada 6 horas hasta 5 días.
    Olas (WAM del ECMWF): altura, dirección y período, en el punto de mar de cada localidad costera.
- Igual que el GFS: pide por "rango de bytes" solo los campos que se usan, leyendo el índice de cada archivo.
- Puntos: los mismos del GFS (localidades costeras + aeropuertos con METAR).
- Lo manda firmado al worker (/api/interno/modelo2) con las claves del relevo (RELEVO_SECRET y WORKER_URL).
- Para probar sin mandar: ECMWF_SIN_ENVIO=1 (guarda salida-ecmwf-IFS.json y salida-ecmwf-AIFS.json).
Atribución obligatoria: "Datos del ECMWF (CC BY 4.0)".
"""
import concurrent.futures as cf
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

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, AQUI)
import modelos as M  # noqa: E402  (Grilla, cargar_puntos, pedir, log, r1)

BASE = os.environ.get("ECMWF_BASE", "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com").rstrip("/")
SIN_ENVIO = os.environ.get("ECMWF_SIN_ENVIO") == "1"
SECRET = os.environ.get("RELEVO_SECRET", "")
WORKER = os.environ.get("WORKER_URL", "").rstrip("/")
UA = {"User-Agent": "PescaMDP-ecmwf/1.0 (+https://pescamardelplata.app)"}

ATM = ["10u", "10v", "2t", "2d", "msl", "tp", "tcc", "10fg", "mucape"]   # mucape: energía para tormentas (si no está publicada, se omite)
OLAS = ["swh", "mwd", "mwp", "pp1d"]
MODELOS = {
    "IFS": {"rutas": ["ifs"], "pasos": list(range(0, 121, 3))},
    "AIFS": {"rutas": ["aifs-single", "aifs"], "pasos": list(range(0, 121, 6))},   # la carpeta cambió de nombre en 2025
}


def pedir(u, rango=None, cabeza=False, intentos=3, timeout=30):
    """Como M.pedir pero con menos espera por intento y diciendo en el log por qué falló."""
    h = dict(UA)
    if rango:
        h["Range"] = "bytes=%d-%d" % rango
    ultimo = None
    for k in range(intentos):
        try:
            req = urllib.request.Request(u, headers=h, method="HEAD" if cabeza else "GET")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return True if cabeza else r.read()
        except urllib.error.HTTPError as e:
            ultimo = "HTTP %d" % e.code
            if e.code in (403, 404):
                break
        except Exception as e:
            ultimo = type(e).__name__ + ": " + str(e)[:80]
        time.sleep(2 * (k + 1))
    M.log("sin respuesta (%s): %s" % (ultimo, u.rsplit("/", 1)[-1]))
    return None


def url(fecha, hh, ruta, stream, paso):
    return "%s/%s/%02dz/%s/0p25/%s/%s%02d0000-%dh-%s-fc.grib2" % (BASE, fecha, hh, ruta, stream, fecha, hh, paso, stream)


def indice(u):
    """El índice del ECMWF es una línea JSON por campo: param, levtype, _offset y _length."""
    t = pedir(u[:-6] + ".index")
    if not t:
        return None
    out = {}
    for linea in t.decode("utf-8", "replace").splitlines():
        try:
            x = json.loads(linea)
        except Exception:
            continue
        p = x.get("param")
        if p and p not in out and x.get("levtype", "sfc") == "sfc":
            out[p] = (int(x["_offset"]), int(x["_length"]))
    return out


def bajar(u, params):
    idx = indice(u)
    if not idx:
        M.log("sin índice:", u.rsplit("/", 1)[-1])
        return None
    res = {}
    for p in params:
        if p in idx:
            o, n = idx[p]
            b = pedir(u, (o, o + n - 1))
            if b:
                res[p] = M.Grilla(b)
            else:
                M.log("campo sin bajar:", p, u.rsplit("/", 1)[-1])
    return res


def corrida(rutas, stream, ultimo):
    """La corrida más nueva de 00 o 12 UTC que ya tiene el último paso publicado (y en qué carpeta está)."""
    ahora = dt.datetime.now(dt.timezone.utc)
    for k in range(0, 4):
        c = (ahora - dt.timedelta(hours=12 * k)).replace(minute=0, second=0, microsecond=0)
        c = c.replace(hour=0 if c.hour < 12 else 12)
        if c > ahora - dt.timedelta(hours=6):
            continue
        f = c.strftime("%Y%m%d")
        for ruta in rutas:
            if pedir(url(f, c.hour, ruta, stream, ultimo)[:-6] + ".index", cabeza=True):
                return c, ruta
    return None, None


def hr_de(t, td):
    """Humedad relativa a partir de temperatura y punto de rocío (°C), fórmula de Magnus."""
    if t is None or td is None:
        return None
    a, b = 17.625, 243.04
    return max(0.0, min(100.0, 100.0 * math.exp(a * td / (b + td) - a * t / (b + t))))


def procesar(nombre, cfg, puntos):
    pasos = cfg["pasos"]
    c, ruta = corrida(cfg["rutas"], "oper", pasos[-1])
    if not c:
        M.log(nombre + ": no hay una corrida completa publicada todavía.")
        return None
    fecha, hh = c.strftime("%Y%m%d"), c.hour
    M.log(nombre + ": corrida", fecha, "%02dz" % hh)
    olas = nombre == "IFS" and bool(pedir(url(fecha, hh, "ifs", "wave", pasos[-1])[:-6] + ".index", cabeza=True))
    if nombre == "IFS":
        M.log("Olas del ECMWF:", "sí" if olas else "no disponibles en esta corrida")

    def paso(fh):
        g = bajar(url(fecha, hh, ruta, "oper", fh), ATM) or {}
        go = bajar(url(fecha, hh, "ifs", "wave", fh), OLAS) if olas else {}
        filas = []
        for p in puntos:
            la, lo = p["lat"], p["lon"]
            v = lambda k: g[k].valor(la, lo) if k in g else None
            u, w = v("10u"), v("10v")
            t, td = v("2t"), v("2d")
            t = t - 273.15 if t is not None else None
            td = td - 273.15 if td is not None else None
            nub = v("tcc")
            fila = {
                "viento": M.r1(math.hypot(u, w) * 3.6, 0) if u is not None and w is not None else None,
                "dir": M.r1((270.0 - math.degrees(math.atan2(w, u))) % 360.0, 0) if u is not None and w is not None else None,
                "racha": M.r1(v("10fg") * 3.6, 0) if v("10fg") is not None else None,
                "temp": M.r1(t), "hr": M.r1(hr_de(t, td), 0),
                "presion": M.r1(v("msl") / 100.0) if v("msl") is not None else None,
                "nubes": None if nub is None else M.r1(nub * 100.0 if nub <= 1.0001 else nub, 0),
                "cape": M.r1(v("mucape"), 0),
                "_tp": v("tp"),
            }
            if p.get("mar") and go:
                mla, mlo = p["mar"]
                for k, cl, d in (("swh", "o_hs", 2), ("mwd", "o_dir", 0), ("pp1d", "o_per", 1), ("mwp", "o_mper", 1)):
                    x = go[k].valor(mla, mlo) if k in go else None
                    fila[cl] = M.r1(x, d)
            filas.append(fila)
        return fh, filas, sorted(g.keys()), sorted((go or {}).keys())

    res, va, vo = {}, set(), set()
    with cf.ThreadPoolExecutor(max_workers=4) as pool:
        for f in cf.as_completed([pool.submit(paso, fh) for fh in pasos]):
            try:
                fh, filas, a, o = f.result()
                if "10u" in a:
                    res[fh] = filas
                va.update(a); vo.update(o)
            except Exception as e:
                M.log(nombre + ": error en un paso:", e)
    M.log(nombre + ": pasos leídos", len(res), "de", len(pasos), "· variables", sorted(va), "· olas", sorted(vo))
    if len(res) < len(pasos) * 0.8:
        M.log(nombre + ": faltan demasiados pasos, no se manda nada.")
        return None
    ok = [fh for fh in pasos if fh in res]
    hora = lambda fh: (c + dt.timedelta(hours=fh) - dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:00")
    salida = []
    for k, p in enumerate(puntos):
        serie = {}
        for cl in res[ok[0]][k].keys():
            if cl != "_tp":
                serie[cl] = [res[fh][k].get(cl) for fh in ok]
        # la lluvia del ECMWF viene acumulada desde el inicio (en metros): se pasa a mm por hora de cada tramo
        tp = [res[fh][k].get("_tp") for fh in ok]
        ll = []
        for i, fh in enumerate(ok):
            if i == 0 or tp[i] is None or tp[i - 1] is None:
                ll.append(None if i else 0.0)
            else:
                ll.append(M.r1(max(0.0, (tp[i] - tp[i - 1]) * 1000.0 / (fh - ok[i - 1])), 2))
        serie["lluvia"] = ll
        if not any(x is not None for x in serie.get("viento", [])):
            continue
        salida.append({"id": p["id"], "nombre": p["nombre"], "lat": p["lat"], "lon": p["lon"], "tipo": p["tipo"],
                       "datos": {"horas": [hora(fh) for fh in ok], "paso": cfg["pasos"][1] - cfg["pasos"][0], "serie": serie, "mar": p.get("mar")}})
    M.log(nombre + ": puntos con datos", len(salida))
    return {"modelo": nombre, "corrida": c.strftime("%Y%m%d%H"), "puntos": salida, "olas": bool(vo)}


def enviar(paquete):
    ok = True
    pts = paquete["puntos"]
    for i in range(0, len(pts), 40):
        cuerpo = json.dumps({"modelo": paquete["modelo"], "corrida": paquete["corrida"], "puntos": pts[i:i + 40], "total": len(pts),
                             "olas": paquete.get("olas", False)}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        firma = hmac.new(SECRET.encode("utf-8"), cuerpo, hashlib.sha256).hexdigest()
        enviado = False
        for intento in range(3):
            req = urllib.request.Request(WORKER + "/api/interno/modelo2", data=cuerpo, method="POST",
                                         headers={"Content-Type": "application/json", "X-Firma": firma, **UA})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    M.log("Respuesta del worker (%s):" % paquete["modelo"], r.status, r.read()[:120])
                enviado = True
                break
            except urllib.error.HTTPError as e:
                M.log("Respuesta del worker (%s) intento %d:" % (paquete["modelo"], intento + 1), e.code, e.read()[:200])
                if e.code < 500:      # 4xx: reintentar no sirve
                    break
            except Exception as e:
                M.log("No se pudo enviar (intento %d):" % (intento + 1), e)
            time.sleep(5 * (intento + 1))
        ok = ok and enviado
    return ok


def main():
    if not SIN_ENVIO and (not SECRET or not WORKER):
        M.log("Faltan RELEVO_SECRET o WORKER_URL")
        sys.exit(1)
    puntos = M.cargar_puntos()
    M.log("Puntos:", len(puntos))
    algun = False
    todo_ok = True
    for nombre in (os.environ.get("ECMWF_MODELOS") or "IFS,AIFS").split(","):
        nombre = nombre.strip().upper()
        if nombre not in MODELOS:
            continue
        paq = procesar(nombre, MODELOS[nombre], puntos)
        if not paq:
            continue
        algun = True
        if SIN_ENVIO:
            with open("salida-ecmwf-%s.json" % nombre, "w", encoding="utf-8") as f:
                json.dump(paq, f, ensure_ascii=False)
            M.log("Guardado salida-ecmwf-%s.json" % nombre)
        else:
            todo_ok = enviar(paq) and todo_ok
    if not algun:
        M.log("FALLO: ningún modelo generó datos.")
        sys.exit(1)
    if not todo_ok:
        M.log("FALLO: al menos un envío al worker no se completó.")
        sys.exit(1)


if __name__ == "__main__":
    main()
