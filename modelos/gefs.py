#!/usr/bin/env python3
"""
GEFS (conjunto de NOAA) para Pesca MDP — página de prueba del clima (/clima/nuevo/).

- Qué es: el mismo modelo GFS corrido 31 veces con pequeñas diferencias en el arranque. Si casi todos los escenarios
  dan lluvia, la probabilidad es alta; si se reparten, es incierto. Así la probabilidad deja de ser una regla armada
  a mano y pasa a salir del modelo.
- Fuente: NOAA, dominio público, en Amazon sin cuenta (bucket noaa-gefs-pds), resolución 0,5°.
- Por cada punto (los mismos del GFS) y cada 3 horas hasta 72 h (cada 6 h hasta 5 días) calcula:
    prob.ll  : chance de lluvia (0,2 mm por hora o más en el tramo)
    prob.llf : chance de lluvia fuerte (2 mm por hora o más)
    prob.v25 : chance de viento de 25 km/h o más;  prob.v40: de 40 km/h o más
    vel / temp : percentiles 10, 50 y 90 (el rango probable)
- Pide por "rango de bytes" solo lluvia, viento y temperatura. Lo manda al worker (/api/interno/modelo2) como modelo "GEFS".
- Para probar sin mandar: GEFS_SIN_ENVIO=1 (guarda salida-gefs.json).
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
import urllib.error
import urllib.request

import numpy as np

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, AQUI)
import modelos as M  # noqa: E402

BASE = os.environ.get("GEFS_BASE", "https://noaa-gefs-pds.s3.amazonaws.com").rstrip("/")
SIN_ENVIO = os.environ.get("GEFS_SIN_ENVIO") == "1"
SECRET = os.environ.get("RELEVO_SECRET", "")
WORKER = os.environ.get("WORKER_URL", "").rstrip("/")
UA = {"User-Agent": "PescaMDP-gefs/1.0 (+https://pescamardelplata.app)"}
MIEMBROS = ["gec00"] + ["gep%02d" % i for i in range(1, 31)]
PASOS = list(range(3, 73, 3)) + list(range(78, 121, 6))
PEDIDOS = [("APCP", "surface", "pp"), ("UGRD", "10 m above ground", "u"), ("VGRD", "10 m above ground", "v"), ("TMP", "2 m above ground", "t")]
RE_ACC = re.compile(r"^(\d+)-(\d+) hour acc")


def url(fecha, ciclo, miembro, fh):
    return "%s/gefs.%s/%s/atmos/pgrb2ap5/%s.t%sz.pgrb2a.0p50.f%03d" % (BASE, fecha, ciclo, miembro, ciclo, fh)


def corrida():
    ahora = dt.datetime.now(dt.timezone.utc)
    base = ahora.replace(minute=0, second=0, microsecond=0, hour=(ahora.hour // 6) * 6)
    for k in range(0, 6):
        c = base - dt.timedelta(hours=6 * k)
        f, ci = c.strftime("%Y%m%d"), c.strftime("%H")
        if M.pedir(url(f, ci, MIEMBROS[-1], PASOS[-1]) + ".idx", cabeza=True):
            return c
    return None


def bajar(u):
    """Devuelve ({clave: Grilla}, ventana de la lluvia (desde, hasta) o None)."""
    t = M.pedir(u + ".idx")
    if not t:
        return {}, None
    filas = M.leer_idx(t.decode("utf-8", "replace"))
    out, vent = {}, None
    for var, nivel, clave in PEDIDOS:
        cands = [x for x in filas if x[2] == var and x[3] == nivel]
        if not cands:
            continue
        f = cands[0]
        b = M.pedir(u, rango=(f[0], f[1]))
        if not b:
            continue
        out[clave] = M.Grilla(b)
        if clave == "pp":
            m = RE_ACC.match(f[4])
            if m:
                vent = (int(m.group(1)), int(m.group(2)))
    return out, vent


def main():
    if not SIN_ENVIO and (not SECRET or not WORKER):
        M.log("Faltan RELEVO_SECRET o WORKER_URL")
        sys.exit(1)
    c = corrida()
    if not c:
        M.log("GEFS: no hay una corrida completa publicada todavía.")
        sys.exit(1)
    fecha, ciclo = c.strftime("%Y%m%d"), c.strftime("%H")
    M.log("GEFS: corrida", fecha, ciclo + "z", "·", len(MIEMBROS), "escenarios ·", len(PASOS), "pasos")
    puntos = M.cargar_puntos()
    P = len(puntos)
    la = np.array([p["lat"] for p in puntos]); lo = np.array([p["lon"] for p in puntos])

    def tarea(mi, fh):
        g, vent = bajar(url(fecha, ciclo, MIEMBROS[mi], fh))
        if "u" not in g:
            return mi, fh, None
        v = lambda k: np.array([g[k].valor(a, b) if k in g else np.nan for a, b in zip(la, lo)], dtype="float64")
        u, w = v("u"), v("v")
        return mi, fh, {"vel": np.hypot(u, w) * 3.6, "t": v("t") - 273.15, "pp": v("pp"), "vent": vent}

    datos = {}
    with cf.ThreadPoolExecutor(max_workers=16) as pool:
        futs = [pool.submit(tarea, mi, fh) for mi in range(len(MIEMBROS)) for fh in PASOS]
        for f in cf.as_completed(futs):
            try:
                mi, fh, d = f.result()
                if d is not None:
                    datos[(mi, fh)] = d
            except Exception as e:
                M.log("GEFS: error en un archivo:", e)
    M.log("GEFS: archivos leídos", len(datos), "de", len(MIEMBROS) * len(PASOS))
    if len(datos) < len(MIEMBROS) * len(PASOS) * 0.7:
        M.log("GEFS: faltan demasiados archivos, no se manda nada.")
        sys.exit(1)

    # lluvia de cada tramo (mm por hora): NOAA la da acumulada desde el último múltiplo de 6 h ("0-3", "0-6"...)
    lluvia = {}
    for mi in range(len(MIEMBROS)):
        acc = {}
        ant = 0
        for fh in PASOS:
            d = datos.get((mi, fh))
            if d is None or d["vent"] is None:
                ant = fh
                continue
            a, b = d["vent"]
            if a == ant:
                inc = d["pp"]
            elif (a in acc) and acc[a][0] == ant:
                inc = d["pp"] - acc[a][1]
            else:
                inc = None
            acc[a] = (fh, d["pp"])
            if inc is not None:
                lluvia[(mi, fh)] = np.maximum(inc, 0) / (fh - ant)
            ant = fh

    hora = lambda fh: (c + dt.timedelta(hours=fh) - dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:00")
    pasos_ok = [fh for fh in PASOS if sum(1 for mi in range(len(MIEMBROS)) if (mi, fh) in datos) >= 20]
    salida = []
    for k, p in enumerate(puntos):
        prob = {"ll": [], "llf": [], "v25": [], "v40": []}
        vel = {"p10": [], "p50": [], "p90": []}; tem = {"p10": [], "p50": [], "p90": []}; mm = {"p50": [], "p90": []}
        for fh in pasos_ok:
            V = np.array([datos[(mi, fh)]["vel"][k] for mi in range(len(MIEMBROS)) if (mi, fh) in datos])
            T = np.array([datos[(mi, fh)]["t"][k] for mi in range(len(MIEMBROS)) if (mi, fh) in datos])
            L = np.array([lluvia[(mi, fh)][k] for mi in range(len(MIEMBROS)) if (mi, fh) in lluvia])
            V = V[np.isfinite(V)]; T = T[np.isfinite(T)]; L = L[np.isfinite(L)]
            pct = lambda a, q: None if not len(a) else round(float(np.percentile(a, q)), 1)
            frac = lambda a, x: None if not len(a) else round(float(np.mean(a >= x)), 2)
            prob["ll"].append(frac(L, 0.2)); prob["llf"].append(frac(L, 2.0))
            prob["v25"].append(frac(V, 25)); prob["v40"].append(frac(V, 40))
            for q, kq in ((10, "p10"), (50, "p50"), (90, "p90")):
                vel[kq].append(pct(V, q)); tem[kq].append(pct(T, q))
            mm["p50"].append(pct(L, 50)); mm["p90"].append(pct(L, 90))
        if not any(x is not None for x in vel["p50"]):
            continue
        salida.append({"id": p["id"], "nombre": p["nombre"], "lat": p["lat"], "lon": p["lon"], "tipo": p["tipo"],
                       "datos": {"horas": [hora(fh) for fh in pasos_ok], "miembros": len(MIEMBROS), "prob": prob, "vel": vel, "temp": tem, "mm": mm}})
    M.log("GEFS: puntos con datos", len(salida))
    paq = {"modelo": "GEFS", "corrida": fecha + ciclo, "puntos": salida}
    if SIN_ENVIO:
        with open("salida-gefs.json", "w", encoding="utf-8") as f:
            json.dump(paq, f, ensure_ascii=False)
        M.log("Guardado salida-gefs.json")
        return
    ok = True
    for i in range(0, len(salida), 40):
        cuerpo = json.dumps({"modelo": "GEFS", "corrida": paq["corrida"], "puntos": salida[i:i + 40], "total": len(salida)},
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
