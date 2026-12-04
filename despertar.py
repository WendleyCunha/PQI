"""
despertar.py — o PQI e o DEV (wendleyservice) se acordam no plano Free do Render.

Quem manda na configuração (ligado, dias, horário, intervalo) é o DEV: Configurações › Sistema.
  • O DEV visita GET /ping?de=dev&l=1&d=012345&i=08:00&f=18:00&n=13  → o PQI guarda e segue.
  • O PQI visita o DEV (/ping) no mesmo horário e lê a configuração da resposta.
  • A resposta do /ping do PQI leva as horas acordado no mês e o consumo de hoje do Firestore,
    para o painel do DEV mostrar (nada sensível: só números).
Sem banco na hora do /ping: tudo vem da memória.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
import urllib.error
import urllib.request

from fastapi import APIRouter, Request

router = APIRouter()

BRT = dt.timezone(dt.timedelta(hours=-3))
DEV_URL = os.environ.get("DEV_URL", "https://wendleyservice.onrender.com").rstrip("/")
BATIDA_MIN = 5
_cfg = {"ligado": True, "dias": [0, 1, 2, 3, 4, 5], "inicio": "08:00", "fim": "18:00", "intervalo": 13}
_est = {"iniciado": False, "uso_min": None, "mes": "", "fb": None, "fb_em": 0.0, "ultimo_ping": "", "ultimo_ok": None}


def _hm(s) -> int:
    h, m = (str(s or "0:0") + ":0").split(":")[:2]
    return max(0, min(1440, int(h) * 60 + int(m)))


def no_horario(c: dict, agora: dt.datetime | None = None) -> bool:
    a = (agora or dt.datetime.now(BRT)).astimezone(BRT)
    if not c.get("ligado") or a.weekday() not in (c.get("dias") or []):
        return False
    m, ini, fim = a.hour * 60 + a.minute, _hm(c.get("inicio")), _hm(c.get("fim"))
    return ini <= m < fim if ini <= fim else (m >= ini or m < fim)


def aplicar(c: dict):
    """Configuração vinda do DEV (resposta do /ping dele ou parâmetros da visita)."""
    try:
        novo = {"ligado": bool(int(c["ligado"])) if not isinstance(c["ligado"], bool) else c["ligado"],
                "dias": sorted({int(x) for x in c["dias"] if 0 <= int(x) <= 6}),
                "inicio": str(c["inicio"])[:5], "fim": str(c["fim"])[:5],
                "intervalo": max(5, min(14, int(c["intervalo"])))}
        _hm(novo["inicio"]), _hm(novo["fim"])
        _cfg.update(novo)
    except Exception:  # noqa: BLE001
        pass


# ─── horas acordado (pqi_sistema/uso_AAAA-MM no banco do PQI) ─────────────────
def _mes() -> str:
    return dt.datetime.now(BRT).strftime("%Y-%m")


def _bater():
    import db_diario as db
    from google.cloud import firestore
    m = _mes()
    ref = db.get_db().collection("pqi_sistema").document("uso_" + m)
    if _est["mes"] != m or _est["uso_min"] is None:
        s = ref.get(timeout=15)
        _est.update(mes=m, uso_min=int(((s.to_dict() or {}) if s.exists else {}).get("min", 0)))
    ref.set({"min": firestore.Increment(BATIDA_MIN), "atualizado_em": dt.datetime.now(dt.timezone.utc).isoformat()}, merge=True)
    _est["uso_min"] += BATIDA_MIN


# ─── consumo do Firestore de hoje (Cloud Monitoring — papel "Monitoring Viewer") ─
def _info_chave() -> dict | None:
    import db_diario as db
    var = "FIRESTORE_KEY_JSON_NOVO" if db.pqi_no_banco_novo() else "FIRESTORE_KEY_JSON"
    bruto = os.environ.get(var, "").strip()
    return json.loads(bruto, strict=False) if bruto else None


def _uso_firestore() -> dict:
    from urllib.parse import urlencode
    from google.auth.transport.requests import Request as GReq
    from google.oauth2 import service_account
    info = _info_chave()
    if not info:
        return {"erro": "sem chave"}
    out = {"projeto": info.get("project_id", "")}
    try:
        cred = service_account.Credentials.from_service_account_info(info, scopes=["https://www.googleapis.com/auth/monitoring.read"])
        cred.refresh(GReq())
        agora = dt.datetime.now(dt.timezone.utc)
        ini = agora.astimezone(dt.timezone(dt.timedelta(hours=-8))).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(dt.timezone.utc)
        f = "%Y-%m-%dT%H:%M:%SZ"
        seg = max(60, int((agora - ini).total_seconds()))
        for nome, met in (("leituras", "read_count"), ("gravacoes", "write_count"), ("exclusoes", "delete_count")):
            q = urlencode({"filter": f'metric.type="firestore.googleapis.com/document/{met}"',
                           "interval.startTime": ini.strftime(f), "interval.endTime": agora.strftime(f),
                           "aggregation.alignmentPeriod": f"{seg}s", "aggregation.perSeriesAligner": "ALIGN_SUM",
                           "aggregation.crossSeriesReducer": "REDUCE_SUM"})
            req = urllib.request.Request(f"https://monitoring.googleapis.com/v3/projects/{out['projeto']}/timeSeries?{q}",
                                         headers={"Authorization": f"Bearer {cred.token}"})
            with urllib.request.urlopen(req, timeout=20) as r:
                dados = json.loads(r.read() or b"{}")
            total = 0
            for serie in dados.get("timeSeries", []):
                for p in serie.get("points", []):
                    v = p.get("value", {})
                    total += int(v.get("int64Value") or v.get("doubleValue") or 0)
            out[nome] = total
    except urllib.error.HTTPError as e:
        corpo = e.read().decode("utf-8", "replace") if hasattr(e, "read") else ""
        erro = ("faturamento" if "billing" in corpo.lower() else "api_desligada" if "SERVICE_DISABLED" in corpo or "has not been used" in corpo else "permissao") if e.code == 403 else f"HTTP {e.code}"
        out.update(erro=erro, conta=info.get("client_email", ""))
    except Exception as e:  # noqa: BLE001
        out["erro"] = f"{type(e).__name__}: {str(e)[:120]}"
    return out


# ─── o laço (só no Render) ────────────────────────────────────────────────────
def pingar_dev() -> bool:
    _est["ultimo_ping"] = dt.datetime.now(BRT).isoformat(timespec="minutes")
    try:
        with urllib.request.urlopen(urllib.request.Request(DEV_URL + "/ping", headers={"User-Agent": "PQI-despertar"}), timeout=60) as r:
            d = json.loads(r.read() or b"{}")
        if isinstance(d.get("cfg"), dict):
            aplicar(d["cfg"])
        _est["ultimo_ok"] = True
        return True
    except Exception:  # noqa: BLE001
        _est["ultimo_ok"] = False
        return False


def _laco():
    prox_ping, prox_batida, prox_fb = 0.0, time.time() + 60, time.time() + 90
    while True:
        try:
            agora = time.time()
            if agora >= prox_batida:
                prox_batida = agora + BATIDA_MIN * 60
                try:
                    _bater()
                except Exception:  # noqa: BLE001
                    pass
            if agora >= prox_fb:
                prox_fb = agora + 600
                _est.update(fb=_uso_firestore(), fb_em=agora)
            if no_horario(_cfg) and agora >= prox_ping:
                pingar_dev()
                prox_ping = agora + int(_cfg["intervalo"]) * 60
        except Exception:  # noqa: BLE001
            pass
        time.sleep(30)


def iniciar():
    if _est["iniciado"] or not (os.environ.get("RENDER") or os.environ.get("DESPERTAR_LOCAL")):
        return
    _est["iniciado"] = True
    threading.Thread(target=_laco, daemon=True, name="despertar").start()


@router.get("/ping", include_in_schema=False)
def ping(request: Request):
    q = request.query_params
    if q.get("de") == "dev" and q.get("fb") == "1" and time.time() - _est["fb_em"] > 60:
        _est.update(fb=_uso_firestore(), fb_em=time.time())
    if q.get("de") == "dev" and all(k in q for k in ("l", "d", "i", "f", "n")):
        aplicar({"ligado": q["l"], "dias": [c for c in q["d"] if c.isdigit()], "inicio": q["i"], "fim": q["f"], "intervalo": q["n"]})
    return {"ok": True, "s": "pqi", "cfg": dict(_cfg), "uso_min": _est["uso_min"], "mes": _est["mes"],
            "firebase": _est["fb"], "ultimo_ping": _est["ultimo_ping"], "ultimo_ok": _est["ultimo_ok"]}
