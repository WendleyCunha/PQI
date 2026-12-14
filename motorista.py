"""
motorista.py — APP DO MOTORISTA e PAINEL AO VIVO (parte do módulo Qualidade)

O que entra aqui
  · App do motorista (/motorista/ — instalável no Android): login pela PLACA,
    o motorista escolhe o próprio nome, vê as cargas VALIDADAS da placa e dá baixa
    em cada pedido na porta do cliente: ENTREGUE, RETORNO ou PARCIAL (com motivo e
    foto). Ao terminar, avisa "Cheguei no CD". O GPS vai junto enquanto o app está
    aberto.
  · Palavra da entrega: cada pedido ganha uma palavra. Ligada POR MOTORISTA, ela é
    exigida para registrar ENTREGUE. Errou N vezes → trava e o motorista pede
    liberação ao PCL. A palavra NUNCA sai nas rotas do app (só o servidor confere).
  · Painel ao vivo (aba "Ao vivo" da Qualidade): cargas na rua, desfecho de cada
    pedido na hora, liberações, baixa da entrega no ERP (o PCL marca), retornos
    informados × recebidos no CD e a posição do caminhão.
  · Motoristas e app (aba "Motoristas e app"): quem dirige cada placa, palavra
    liga/desliga por motorista, senha da placa (reset volta para a inicial).

O que NÃO muda
  · O status da carga (validada → em_retorno → retorno_concluido → baixada) continua
    sendo do CD. O que o motorista informa fica em c["rua"] e é a EXPECTATIVA: a peça
    só entra no estoque quando o Retorno recebe no CD (fluxo que já existe).

Login do app
  · Placa + senha. A senha inicial vem de MOTORISTA_SENHA_INICIAL (padrão King@2026)
    e precisa ser trocada no 1º acesso. Resetar (aba Motoristas e app) volta para a
    inicial e derruba quem estiver logado naquela placa.
  · Cookie próprio (pqi_motorista) — não dá acesso a nada do PQI.

Firestore (gasta pouco do plano grátis)
  qld_cadastros/app_motorista   placas (senha) · motoristas (nome, placas, palavra) · cfg
  qld_cargas/<n>.rua            palavras · saída · pedidos (desfecho) · chegada · trilha GPS
  qld_fotos/<id>                fotos do retorno (comprimidas no celular)
  A posição AO VIVO fica só na memória; a trilha grava 1 ponto a cada 3 min.
"""
import base64
import json
import math
import os
import re
import secrets
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

import qualidade as qld
import raspagem as rsp
import seguranca as seg

SENHA_INICIAL = os.environ.get("MOTORISTA_SENHA_INICIAL") or "King@2026"
COOKIE = "pqi_motorista"
DURACAO_SESSAO = 30 * 86400          # [v8.23] o celular fica logado 30 dias (trocar/resetar a senha derruba antes)
LOGIN_LOG: list = []                 # [v8.23] últimas tentativas de login no app (só em memória) — para o PCL ver por que não entrou
DOC_APP = "app_motorista"
MOTIVOS_CHAT = ("Ausente", "Avaria", "Escadas")   # [v5.5] padrão; o PQI muda em Motoristas e app
CHAT_MAX_MSGS = 300
CHAT_MINUTOS = 15   # [v5.6] contagem regressiva do atendimento (ajustável em Motoristas e app)
COL_FOTOS = "qld_fotos"
STATUS_RUA = ("validada", "em_retorno")   # cargas que o motorista vê e pode baixar
DIAS_APP = 4                               # o app mostra cargas com Mapa de até 4 dias atrás
DESFAZER_MIN = 15                          # o motorista corrige o próprio registro em até 15 min
TRILHA_SEG = 180                           # 1 ponto gravado da trilha a cada 3 min
FOTO_MAX = 450_000                         # bytes (base64) de cada foto
RAIO_CHEGADA_M = 250                       # [v6.1] dentro deste raio do endereço o pedido vira CHEGOU (ajustável: cfg.raio_chegada_m)
GEO_UA = "PQI-KingStar/6.1 (app do motorista; entregas King Star)"

api = APIRouter(prefix="/api/motorista")          # app (rota pública: o login é a placa)
painel_api = APIRouter(prefix="/api/routerking")   # [v5.9] PQI — módulo RouterKing (permissão por aba)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


qld.H["cotacao_cfg"] = lambda: app_cfg()["cfg"].get("cotacao")   # [v5.11] regra de COTAÇÃO editável no RouterKing


def ligar(app) -> None:
    ligar_vigia()   # [v8.40] baixa sistêmica
    app.include_router(api)
    app.include_router(painel_api)
    app.include_router(entrega_api)   # [v6.6] link de acompanhamento do cliente
    app.add_api_route("/entrega/{token}", _servir("entrega.html", "text/html"), methods=["GET", "HEAD"], include_in_schema=False)
    for rota, arq, tipo in (("/motorista/", "motorista.html", "text/html"),
                            ("/motorista/sw.js", "motorista-sw.js", "application/javascript"),
                            ("/motorista/manifest.webmanifest", "motorista.webmanifest", "application/manifest+json"),
                            ("/motorista/icone-192.png", "motorista-192.png", "image/png"),
                            ("/motorista/icone-512.png", "motorista-512.png", "image/png")):
        app.add_api_route(rota, _servir(arq, tipo), methods=["GET", "HEAD"], include_in_schema=False)
    app.add_api_route("/motorista", lambda: RedirectResponse("/motorista/", status_code=307), methods=["GET", "HEAD"], include_in_schema=False)
    # [v5.9] RouterKing: a mesma tela-base da Qualidade, com o menu e a permissão do sistema RouterKing
    app.add_api_route("/routerking", _pagina_rk, methods=["GET", "HEAD"], include_in_schema=False)
    # a foto do motorista também abre na Qualidade (Retorno/GAP), com a permissão de lá
    app.add_api_route("/api/qualidade/foto/{fid}", _foto_qualidade, methods=["GET"], include_in_schema=False)


TEMA_RK = ('<script>(function(){var r=document.documentElement;function t(x){if(x==="light"||x==="dark")r.setAttribute("data-theme",x);}'
           'try{t(localStorage.getItem("pqi_tema"));}catch(_){}'
           'addEventListener("message",function(e){if(e.origin===location.origin&&e.data&&e.data.pqi==="tema-painel")t(e.data.tema);});'
           'addEventListener("storage",function(e){if(e.key==="pqi_tema")t(e.newValue);});})();</script>\n')


def _pagina_rk():
    html = open(os.path.join(BASE_DIR, "qualidade.html"), encoding="utf-8").read()
    html = html.replace('data-modulo="qualidade"', 'data-modulo="routerking"', 1)
    html = re.sub(r"<title>.*?</title>", "<title>RouterKing — Entregas · King Star</title>", html, count=1)
    html = html.replace('href="/qualidade-app/manifest.webmanifest"', 'href="/pqi-app/manifest.webmanifest"', 1)
    # [v8.8] visual próprio do RouterKing (escuro por padrão; a Qualidade não muda) + fontes do DEV
    html = html.replace('<html lang="pt-BR">', '<html lang="pt-BR" class="rk">', 1)
    html = html.replace('family=IBM+Plex+Sans+Condensed', 'family=Space+Grotesk:wght@500;600;700&family=Inter:wght@400;500;600;700&family=IBM+Plex+Sans+Condensed', 1)
    html = html.replace('<meta name="theme-color" content="#2E4A7A">', '<meta name="theme-color" content="#070A12">', 1)
    # [v8.9] o tema segue o do Painel de Sistemas (túnel): o que está guardado, e muda junto quando trocam lá
    html = html.replace('<html lang="pt-BR" class="rk">', '<html lang="pt-BR" class="rk" data-theme="dark">', 1)
    html = html.replace("</head>", TEMA_RK + "</head>", 1)
    return Response(html, media_type="text/html", headers={"Cache-Control": "no-cache"})


def _foto_qualidade(fid: str, request: Request):
    qld.exigir(request, ["retorno", "gap", "pcl"], 1, "Ver foto")
    return _foto(fid)


def _foto(fid: str):
    if not re.fullmatch(r"[0-9a-f]{16}", fid):
        raise HTTPException(404, "Foto não encontrada.")
    d = _fs_get(COL_FOTOS, fid)
    if not d:
        raise HTTPException(404, "Foto não encontrada.")
    return Response(base64.b64decode(d["b64"]), media_type=f"image/{d.get('tipo') or 'jpeg'}", headers={"Cache-Control": "private, max-age=86400"})


def _servir(arq: str, tipo: str):
    def servir():
        cab = {"Cache-Control": "no-cache"}
        if arq.endswith("sw.js"):
            cab["Service-Worker-Allowed"] = "/motorista/"
        return FileResponse(os.path.join(BASE_DIR, arq), media_type=tipo, headers=cab)
    return servir


# rotas que o porteiro do main.py deixa passar sem o login do PQI
ROTAS_PUBLICAS = {"/motorista", "/motorista/", "/motorista/sw.js", "/motorista/manifest.webmanifest",
                  "/motorista/icone-192.png", "/motorista/icone-512.png"}
PREFIXO_PUBLICO = "/api/motorista/"
PREFIXOS_CLIENTE = ("/entrega/", "/api/entrega/")   # [v6.6] link do cliente: público, o código do link é a chave


# ══════════════════════════════════════════════════════════════════════════
# Persistência (trocável nos testes)
# ══════════════════════════════════════════════════════════════════════════
def _fs_get(col: str, doc_id: str) -> Optional[dict]:
    return qld._fs_get(col, doc_id)


def _fs_set(col: str, doc_id: str, dados: dict) -> None:
    qld._fs_set(col, doc_id, dados)


TRAVA = qld.TRAVA


# ══════════════════════════════════════════════════════════════════════════
# [v8.8] BASE DO ROUTERKING = Ativo › Cargas do dia (raspagem.py) + cargas da Qualidade (Mapa)
#   rk_todas / rk_carga / rk_gravar: todo o RouterKing lê e grava por aqui. Carga do Concierge mora em rk_cargas;
#   carga com Mapa importado mora em qld_cargas e manda (é mais completa). Nada do Concierge entra na Qualidade.
# ══════════════════════════════════════════════════════════════════════════
def _n(numero) -> str:
    return str(numero or "").lstrip("0")


def rk_todas() -> list:
    qld._carregar()
    out = list(qld.CARGAS.values())
    tem = {_n(c.get("numero")) for c in out}
    out += [c for c in rsp.cargas_rk().values() if _n(c.get("numero")) not in tem]
    return out


def rk_carga(numero) -> dict:
    numero = str(numero or "")
    qld._carregar()
    if numero in qld.CARGAS:
        return qld.carga(numero)
    v = rsp.cargas_rk().get(numero)
    if v is not None:
        return v
    return qld.carga(numero)   # procura no banco da Qualidade (404 se não existir)


VERSAO = [0]   # [v8.15] muda a cada gravação de carga: o Ao vivo guardado deixa de valer na hora


def rk_gravar(c: dict) -> None:
    VERSAO[0] += 1
    if c.get("fonte") == "concierge":
        rsp.gravar_carga(c)
    else:
        qld.gravar(c)


def base_do_dia(c: dict, dia: str) -> bool:
    """Carga do Concierge: entra o que está na base de ontem/hoje (ou que ainda está na rua sem ter voltado)."""
    if c.get("fonte") != "concierge":
        return True
    r = c.get("rua") or {}
    return (c.get("data_iso") or "") >= rsp.dia_util_anterior(dia) or bool(r.get("saida") and not r.get("chegada"))
MODULO_RK = "routerking"   # [v5.9] Ao vivo, Histórico de entregas e Motoristas e app ficam no sistema RouterKing


def rk_exigir(request: Request, abas, minimo: int, acao: str) -> None:
    qld.exigir_mod(request, MODULO_RK, abas, minimo, acao)


def rk_nivel(request: Request, aba: str) -> int:
    return qld.nivel(request, aba, MODULO_RK)
APP: dict = {"dados": None}


def app_cfg() -> dict:
    if APP["dados"] is None:
        d = _fs_get(qld.COL_CAD, DOC_APP) or {}
        APP["dados"] = {"placas": d.get("placas") or {}, "motoristas": d.get("motoristas") or {}, "excluidos": d.get("excluidos") or {},
                        "cfg": {"tentativas": 5, "motivos_chat": list(MOTIVOS_CHAT), "chat_minutos": CHAT_MINUTOS,
                                "cotacao": json.loads(json.dumps(qld.COTACAO_PADRAO)), **(d.get("cfg") or {})}}
        if _padronizar(APP["dados"]):
            app_salvar()
    return APP["dados"]


def _padronizar(A: dict) -> bool:
    """Placas gravadas com traço (FIB-3J44) → sem traço (FIB3J44), nas senhas e nos motoristas."""
    mudou = False
    novas: dict = {}
    for k, v in A["placas"].items():
        pl = norm_placa(k)
        if pl != k:
            mudou = True
        if pl and (pl not in novas or str((v or {}).get("em") or "") > str(novas[pl].get("em") or "")):
            novas[pl] = v
    A["placas"] = novas
    for m in A["motoristas"].values():
        lp = sorted({norm_placa(x) for x in m.get("placas") or [] if norm_placa(x)})
        if lp != (m.get("placas") or []):
            m["placas"], mudou = lp, True
    return mudou


def app_salvar() -> None:
    VERSAO[0] += 1   # [v8.15] motoristas/placas/configuração mudaram: o Ao vivo guardado não vale mais
    _fs_set(qld.COL_CAD, DOC_APP, app_cfg())


def agora() -> str:
    return datetime.now().isoformat(timespec="seconds")


def norm(s) -> str:
    s = unicodedata.normalize("NFD", str(s or ""))
    return re.sub(r"[^A-Z0-9]", "", "".join(c for c in s if unicodedata.category(c) != "Mn").upper())


def norm_placa(p) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(p or "").upper())[:8]


def _min_desde(iso: str) -> float:
    try:
        return (datetime.now() - datetime.fromisoformat(iso)).total_seconds() / 60
    except (TypeError, ValueError):
        return 1e9


# ══════════════════════════════════════════════════════════════════════════
# PALAVRA DA ENTREGA
# ══════════════════════════════════════════════════════════════════════════
# Curtas, fáceis de falar ao telefone, sem acento obrigatório e sem duplo sentido.
PALAVRAS = """ABACATE ABACAXI ACEROLA AMORA ANIS ARARA AREIA AVELA AZALEIA BAMBU BANANA BAUNILHA BEIJAFLOR BEMTEVI BRISA
CACAU CAJU CAMELO CANARIO CANELA CANOA CAQUI CARAMBOLA CASTANHA CEREJA CIPO COCO COMETA CORAL CORUJA CRAVO CRISTAL
DAMASCO DIAMANTE ESMERALDA ESTRELA FAROL FIGO FLAUTA GAIVOTA GALAXIA GIRASSOL GOIABA GRAMA GRAVIOLA HORTELA IPE JABUTI
JACA JASMIM JUJUBA KIWI LAGO LARANJA LAVANDA LIMAO LIRIO LOBO LONTRA LUA MACA MAGNOLIA MANACA MANGA MARACUJA MARE
MELANCIA MELAO MEXERICA MOCHILA NEBLINA NUVEM OLIVEIRA ORVALHO OSTRA PAINEIRA PANDA PAPAGAIO PERA PEROLA PIANO
PINHAO PIPOCA PITANGA PITAYA PLANETA POMBA QUINDIM RIACHO ROMA ROSA RUBI SABIA SAFIRA SALVIA SEREIA SERRA SORVETE
TAMARINDO TANGERINA TATU TOPAZIO TROVAO TUCANO TULIPA UVA VAGALUME VENTO VIOLA VIOLETA ZEBRA""".split()


def chave_pv(pv) -> str:
    return qld.num_chave(pv)


def rua(c: dict) -> dict:
    r = c.get("rua")
    if not isinstance(r, dict):
        r = c["rua"] = {}
    r.setdefault("palavras", {})
    r.setdefault("pedidos", {})
    r.setdefault("trilha", [])
    return r


# ══════════════════════════════════════════════════════════════════════════
# [v6.1] ENDEREÇO → LATITUDE/LONGITUDE (para conferir a CHEGADA no cliente)
#   Gratuito: OpenStreetMap (Nominatim, 1 consulta por segundo) e, se não achar, o CEP (BrasilAPI).
#   Cada pedido é consultado UMA vez e fica guardado em rua.geo[pv]; roda em segundo plano.
# ══════════════════════════════════════════════════════════════════════════
GEO_FILA: list = []
GEO_ESTADO = {"rodando": False}


def _http_json_get(url: str, timeout: int = 12):
    req = urllib.request.Request(url, headers={"User-Agent": GEO_UA, "Accept": "application/json", "Accept-Language": "pt-BR"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _so_digitos(x) -> str:
    return re.sub(r"\D", "", str(x or ""))


def geocodificar(p: dict) -> Optional[dict]:
    """{lat, lng, fonte} do endereço de entrega, ou None se ninguém achou."""
    rua_txt = str(p.get("endereco") or "").strip()
    cidade = str(p.get("cidade") or "").strip()
    cep = _so_digitos(p.get("cep"))
    tentativas = []
    if rua_txt and cidade:
        tentativas.append({"street": rua_txt, "city": cidade, "country": "Brasil", **({"postalcode": cep} if len(cep) == 8 else {})})
        tentativas.append({"q": ", ".join(x for x in (rua_txt, p.get("bairro"), cidade, "Brasil") if x)})
    for t in tentativas:
        try:
            r = _http_json_get("https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode({**t, "format": "json", "limit": 1, "countrycodes": "br"}))
            time.sleep(1.1)   # política de uso do OpenStreetMap: no máximo 1 consulta por segundo
            if r:
                return {"lat": round(float(r[0]["lat"]), 6), "lng": round(float(r[0]["lon"]), 6), "fonte": "endereço"}
        except Exception:
            time.sleep(1.1)
    if len(cep) == 8:
        try:
            r = _http_json_get(f"https://brasilapi.com.br/api/cep/v2/{cep}")
            co = ((r or {}).get("location") or {}).get("coordinates") or {}
            if co.get("latitude") and co.get("longitude"):
                return {"lat": round(float(co["latitude"]), 6), "lng": round(float(co["longitude"]), 6), "fonte": "CEP"}
        except Exception:
            pass
    return None


def _geo_trabalhar() -> None:
    while True:
        with TRAVA:
            if not GEO_FILA:
                GEO_ESTADO["rodando"] = False
                return
            numero, k = GEO_FILA.pop(0)
            try:
                c = rk_carga(numero)
            except Exception:
                continue
            p = next((x for x in c.get("pedidos") or [] if chave_pv(x.get("pv")) == k), None)
            if not p or k in rua(c).setdefault("geo", {}):
                continue
            alvo = dict(p)
        achou = geocodificar(alvo)
        with TRAVA:
            try:
                c = rk_carga(numero)
            except Exception:
                continue
            rua(c).setdefault("geo", {})[k] = ({**achou, "em": agora()} if achou else {"falhou": True, "em": agora()})
            rk_gravar(c)


def pedir_geo(c: dict) -> None:
    """Põe na fila os pedidos da carga que ainda não têm coordenada (chamado dentro da TRAVA)."""
    geo = rua(c).setdefault("geo", {})
    for p in c.get("pedidos") or []:
        k = chave_pv(p.get("pv"))
        if k and k not in geo and (c["numero"], k) not in GEO_FILA:
            GEO_FILA.append((c["numero"], k))
    if GEO_FILA and not GEO_ESTADO["rodando"] and os.environ.get("MOTORISTA_GEO", "1") != "0":
        GEO_ESTADO["rodando"] = True
        threading.Thread(target=_geo_trabalhar, daemon=True).start()


def destino(c: dict, p: dict) -> Optional[dict]:
    g = ((c.get("rua") or {}).get("geo") or {}).get(chave_pv(p.get("pv"))) or {}
    if g.get("lat") is not None:
        return {"lat": g["lat"], "lng": g["lng"], "fonte": g.get("fonte")}
    try:   # [v8.21] ainda sem coordenada do endereço: a do ponto no SimpliRoute (só leitura)
        v = rsp.visita_do_pedido(c, p)
        if v and v.get("lat") is not None and v.get("lng") is not None:
            return {"lat": float(v["lat"]), "lng": float(v["lng"]), "fonte": "simpli"}
    except Exception:
        pass
    return None


def distancia_m(a_lat, a_lng, b_lat, b_lng) -> int:
    r = 6371000.0
    f1, f2 = math.radians(a_lat), math.radians(b_lat)
    df, dl = math.radians(b_lat - a_lat), math.radians(b_lng - a_lng)
    h = math.sin(df / 2) ** 2 + math.cos(f1) * math.cos(f2) * math.sin(dl / 2) ** 2
    return int(round(2 * r * math.asin(math.sqrt(h))))


def raio_chegada() -> int:
    try:
        return max(50, min(int(app_cfg()["cfg"].get("raio_chegada_m") or RAIO_CHEGADA_M), 2000))
    except (TypeError, ValueError):
        return RAIO_CHEGADA_M


def garantir_palavras(c: dict) -> bool:
    """Dá uma palavra a cada pedido que ainda não tem (sem repetir na carga). True = mudou."""
    r = rua(c)
    usadas = set(r["palavras"].values())
    mudou = False
    for p in c.get("pedidos") or []:
        k = chave_pv(p.get("pv"))
        if k and k not in r["palavras"]:
            livres = [w for w in PALAVRAS if w not in usadas] or PALAVRAS
            w = secrets.choice(livres)
            r["palavras"][k] = w
            usadas.add(w)
            mudou = True
    return mudou


# ══════════════════════════════════════════════════════════════════════════
# MOTORISTAS (quem dirige cada placa)
# ══════════════════════════════════════════════════════════════════════════
def placas_conhecidas() -> dict:
    """{placa: transportadora/motorista do cadastro} — cadastro da Qualidade + placas com acesso ao app."""
    out = {pl: {"motorista": (v or {}).get("motorista") or ""} for pl, v in qld.placas().items()}
    for pl in app_cfg()["placas"]:
        out.setdefault(pl, {"motorista": ""})
    for c in rsp.cargas_rk().values():   # [v8.8] toda placa das cargas do Concierge (ontem/hoje e anteriores)
        pl = norm_placa(c.get("placa"))
        if len(pl) >= 5:
            out.setdefault(pl, {"motorista": c.get("motorista") or "", "transportadora": c.get("transportadora") or ""})
            if not out[pl].get("transportadora"):
                out[pl]["transportadora"] = c.get("transportadora") or ""
    for m in app_cfg()["motoristas"].values():   # placa só no cadastro de motoristas do app também entra
        if m.get("ativo", True):
            for pl in m.get("placas") or []:
                out.setdefault(norm_placa(pl), {"motorista": m.get("nome") or ""})
    return out


def _placa_no_pdf_depois(pl: str, desde: str) -> bool:
    qld._carregar()
    return any(norm_placa(c.get("placa")) == pl and not c.get("avulsa") and
               max([str(v.get("em") or "") for v in c.get("versoes") or []] or [""]) > desde for c in qld.CARGAS.values())


def semear_motoristas() -> bool:
    """O nome cadastrado em Cadastros → placa vira um motorista do app (palavra desligada)."""
    A = app_cfg()
    nomes = {(norm(m.get("nome")), pl) for m in A["motoristas"].values() for pl in m.get("placas") or []}
    mudou = False
    exc = A.setdefault("excluidos", {})
    for pl, v in qld.placas().items():
        nome = str((v or {}).get("motorista") or "").strip()
        e = exc.get(f"{norm(nome)}|{pl}")
        if e:   # [v5.6] excluído no PQI: só volta quando a placa aparecer de novo num PDF importado depois da exclusão
            if not _placa_no_pdf_depois(pl, e.get("em") or ""):
                continue
            exc.pop(f"{norm(nome)}|{pl}", None)
            mudou = True
        if nome and (norm(nome), pl) not in nomes:
            existente = next((m for m in A["motoristas"].values() if norm(m.get("nome")) == norm(nome)), None)
            if existente:
                existente["placas"] = sorted(set(existente.get("placas") or []) | {pl})
            else:
                A["motoristas"]["m" + uuid.uuid4().hex[:8]] = {"nome": nome[:120], "placas": [pl], "palavra": False, "ativo": True,
                                                              "em": agora(), "por": "cadastro da placa"}
            nomes.add((norm(nome), pl))
            mudou = True
    return mudou


def mid_da_placa(pl: str) -> str:
    """O motorista ligado à placa em Motoristas e app (ativo; se houver mais de um, o cadastrado/alterado por último)."""
    ms = [(str(m.get("em") or ""), k) for k, m in app_cfg()["motoristas"].items() if m.get("ativo", True) and pl in (m.get("placas") or [])]
    return max(ms)[1] if ms else ""


def motoristas_da_placa(pl: str) -> list:
    return sorted([{"id": k, "nome": m["nome"]} for k, m in app_cfg()["motoristas"].items()
                   if m.get("ativo", True) and pl in (m.get("placas") or [])], key=lambda x: x["nome"])


def nome_motorista(c: dict) -> str:
    """[v8.17] Quem dirige a carga: quem saiu pelo app → o informado na carga → o cadastrado para a placa (Configurações)."""
    r = c.get("rua") or {}
    nome = (r.get("saida") or {}).get("nome") or c.get("motorista") or ""
    if nome:
        return nome
    pl = norm_placa(c.get("placa"))
    if not pl:
        return ""
    ms = motoristas_da_placa(pl)
    return ms[0]["nome"] if ms else ((qld.placas().get(pl) or {}).get("motorista") or "")


def palavra_ligada(mid: Optional[str]) -> bool:
    return bool(mid and (app_cfg()["motoristas"].get(mid) or {}).get("palavra"))


# ══════════════════════════════════════════════════════════════════════════
# SESSÃO DO APP (cookie próprio — não abre nada do PQI)
# ══════════════════════════════════════════════════════════════════════════
def _token(pl: str, mid: str, versao: int) -> str:
    return seg.criar_token(f"mot:{pl}:{mid}", versao, DURACAO_SESSAO)


def _gravar_cookie(resp: Response, pl: str, mid: str, versao: int) -> None:
    resp.set_cookie(COOKIE, _token(pl, mid, versao), max_age=DURACAO_SESSAO, httponly=True, samesite="lax",
                    secure=os.environ.get("RENDER") is not None, path="/")


def sessao(request: Request, precisa_motorista: bool = True) -> dict:
    d = seg.ler_token(request.cookies.get(COOKIE)) or {}
    m = re.fullmatch(r"mot:([A-Z0-9]{5,8}):(m[0-9a-f]{8})?", str(d.get("e") or ""))
    if not m:
        raise HTTPException(401, "Entre de novo com a placa e a senha.")
    pl, mid = m.group(1), m.group(2) or ""
    reg = app_cfg()["placas"].get(pl)
    if not reg or int(reg.get("versao", 1)) != int(d.get("v", -1)):
        raise HTTPException(401, "A senha desta placa mudou. Entre de novo.")
    mot = app_cfg()["motoristas"].get(mid)
    if not mid or not mot or not mot.get("ativo", True) or pl not in (mot.get("placas") or []):
        mid = mid_da_placa(pl)   # [v5.6] logou com a placa = é o motorista ligado a ela no PQI (sem tela de escolha)
    if precisa_motorista:
        if reg.get("trocar"):
            raise HTTPException(403, "Troque a senha inicial antes de continuar.")
        if not mid:
            raise HTTPException(403, "Esta placa não tem motorista cadastrado no PQI. Peça ao PCL (Motoristas e app).")
    return {"placa": pl, "mid": mid, "reg": reg, "nome": (app_cfg()["motoristas"].get(mid) or {}).get("nome", "")}


def _ultimo_acesso(pl: str) -> None:
    reg = app_cfg()["placas"].get(pl)
    if reg and _min_desde(reg.get("ultimo_acesso") or "") > 30:
        reg["ultimo_acesso"] = agora()
        app_salvar()


class Login(BaseModel):
    placa: str
    senha: str


class NovaSenha(BaseModel):
    nova: str
    repetir: str


class Quem(BaseModel):
    id: Optional[str] = ""
    nome_novo: Optional[str] = ""


def _placa_existe(pl: str) -> bool:
    if pl in placas_conhecidas():
        return True
    qld._carregar()
    limite = (datetime.now() - timedelta(days=15)).strftime("%Y-%m-%d")
    return any(norm_placa(c.get("placa")) == pl and (c.get("data_iso") or "") >= limite for c in rk_todas())


def _log_login(pl: str, ok: bool, motivo: str) -> None:
    LOGIN_LOG.insert(0, {"placa": pl, "ok": ok, "motivo": motivo, "em": agora()})
    del LOGIN_LOG[40:]


@api.post("/login")
def rota_login(payload: Login, request: Request):
    pl = norm_placa(payload.placa)
    chave = f"placa:{pl}"
    if seg.bloqueado_ate(chave):
        _log_login(pl, False, "placa bloqueada por tentativas")
        raise HTTPException(429, "Muitas tentativas erradas. Espere alguns minutos ou peça ao PCL para liberar.")
    with TRAVA:
        A = app_cfg()
        reg = A["placas"].get(pl)
        motivo = ""
        if reg:
            ok = seg.conferir_senha(payload.senha, reg.get("hash"))
            if not ok:
                motivo = "senha não confere (a placa já tem senha própria)" if not reg.get("trocar") else "senha não confere (a placa está com a senha inicial)"
        else:
            existe = len(pl) >= 5 and _placa_existe(pl)
            ok = existe and secrets.compare_digest(payload.senha.encode(), SENHA_INICIAL.encode())
            if not ok:
                motivo = "placa sem carga nos últimos 15 dias e sem cadastro" if not existe else "não é a senha inicial (1º acesso desta placa)"
        if not ok:
            seg.registrar_falha(chave, "email")
            _log_login(pl, False, motivo)
            raise HTTPException(401, "Placa ou senha não conferem.")
        seg.limpar_falhas(chave)
        _log_login(pl, True, "entrou")
        if not reg:
            reg = A["placas"][pl] = {"hash": seg.gerar_hash(SENHA_INICIAL), "trocar": True, "versao": 1, "em": agora(), "por": "1º acesso"}
        semear_motoristas()
        reg["ultimo_acesso"] = agora()
        app_salvar()
        r = JSONResponse({"placa": pl, "trocar_senha": bool(reg.get("trocar")), "motoristas": motoristas_da_placa(pl)})
        _gravar_cookie(r, pl, "", int(reg.get("versao", 1)))
        return r


@api.post("/senha")
def rota_senha(payload: NovaSenha, request: Request):
    s = sessao(request, precisa_motorista=False)
    n = payload.nova or ""
    if n != payload.repetir:
        raise HTTPException(400, "As duas senhas não são iguais.")
    if len(n) < 6 or n.strip() != n:
        raise HTTPException(400, "A senha precisa ter pelo menos 6 caracteres, sem espaço no começo ou no fim.")
    if n == SENHA_INICIAL:
        raise HTTPException(400, "Use uma senha diferente da inicial.")
    with TRAVA:
        reg = app_cfg()["placas"][s["placa"]]
        reg.update(hash=seg.gerar_hash(n), trocar=False, versao=int(reg.get("versao", 1)) + 1, senha_em=agora())
        app_salvar()
        r = JSONResponse({"ok": True, "motoristas": motoristas_da_placa(s["placa"])})
        _gravar_cookie(r, s["placa"], "", reg["versao"])
        return r


@api.post("/quem")
def rota_quem(payload: Quem, request: Request):
    s = sessao(request, precisa_motorista=False)
    if s["reg"].get("trocar"):
        raise HTTPException(403, "Troque a senha inicial antes de continuar.")
    with TRAVA:
        A = app_cfg()
        mid = str(payload.id or "")
        if mid:
            m = A["motoristas"].get(mid)
            if not m or not m.get("ativo", True) or s["placa"] not in (m.get("placas") or []):
                raise HTTPException(404, "Motorista não encontrado nesta placa.")
        else:   # [v5.6] o app não cadastra nome: a placa já vem ligada ao motorista no PQI
            raise HTTPException(403, "O motorista desta placa é cadastrado pelo PQI (Motoristas e app). Peça ao PCL.")
        r = JSONResponse({"ok": True, "motorista": {"id": mid, "nome": A["motoristas"][mid]["nome"]}})
        _gravar_cookie(r, s["placa"], mid, int(s["reg"].get("versao", 1)))
        return r


@api.get("/me")
def rota_me(request: Request):
    try:
        s = sessao(request, precisa_motorista=False)
    except HTTPException:
        return {"logado": False}
    return {"logado": True, "placa": s["placa"], "trocar_senha": bool(s["reg"].get("trocar")),
            "motorista": {"id": s["mid"], "nome": s["nome"]} if s["nome"] else None,
            "motoristas": motoristas_da_placa(s["placa"])}


@api.post("/sair")
def rota_sair():
    r = JSONResponse({"ok": True})
    r.delete_cookie(COOKIE, path="/")
    return r


# ══════════════════════════════════════════════════════════════════════════
# CARGAS DO MOTORISTA
# ══════════════════════════════════════════════════════════════════════════
def cargas_da_placa(pl: str) -> list:
    qld._carregar()
    limite = (datetime.now() - timedelta(days=DIAS_APP)).strftime("%Y-%m-%d")
    out = []
    for c in rk_todas():
        if norm_placa(c.get("placa")) != pl or (c.get("data_iso") or "") < limite or not base_do_dia(c, qld.hoje()):
            continue
        r = c.get("rua") or {}
        chegou_hoje = (r.get("chegada") or {}).get("em", "")[:10] == datetime.now().strftime("%Y-%m-%d")
        if (c.get("status") in STATUS_RUA and not r.get("chegada")) or chegou_hoje:
            out.append(c)
    return sorted(out, key=lambda c: (c.get("data_iso") or "", c.get("numero") or ""))


def _pedido_app(c: dict, p: dict, mid: str) -> dict:
    """O pedido como o app vê — SEM a palavra."""
    k = chave_pv(p.get("pv"))
    ev = (rua(c)["pedidos"].get(k) or {})
    tent = int(ev.get("tentativas") or 0)
    lib = ev.get("liberacao") or {}
    return {"seq": p.get("seq"), "pv": p.get("pv"), "nome": p.get("nome"), "endereco": p.get("endereco"), "compl": p.get("compl"),
            "bairro": p.get("bairro"), "cidade": p.get("cidade"), "cep": p.get("cep"), "troca": bool(p.get("troca")),
            "itens": [{"i": i, "desc": it.get("desc"), "qtd": int(it.get("qtd") or 0)} for i, it in enumerate(p.get("entregar") or [])],
            "retirar": [{"desc": it.get("desc"), "qtd": int(it.get("qtd") or 0)} for it in (p.get("col2") or [])] if p.get("troca") else [],
            "desfecho": ev.get("desfecho") or "", "motivo": ev.get("motivo") or "", "em": ev.get("em") or "", "por": ev.get("por") or "",
            "palavra_conferida": bool(ev.get("palavra_ok")), "liberacao": lib.get("status") or "",
            "tentativas": tent, "pode_desfazer": bool(ev.get("desfecho")) and ev.get("mid") == mid and _min_desde(ev.get("em")) <= DESFAZER_MIN
                                                and not ev.get("baixa_erp"),
            "chat": _chat_resumo(c, p, "motorista"), "motivo_chat": motivo_do_chat(c, p),
            "nf": p.get("nf"), "cliente": p.get("cliente"), "obs": p.get("obs") or [], "cotacao": qld.cotacao(p),
            "validar_palavra": (ev.get("validar_palavra") or {}).get("status") or "",
            "destino": destino(c, p), "chegou": ev.get("chegou"),   # [v6.1] conferir a chegada pelo GPS
            "vizinho": ({"numero": (ev.get("vizinho") or {}).get("numero") or "", "tel": (ev.get("vizinho") or {}).get("tel") or "",
                         "sem_palavra": not str((ev.get("vizinho") or {}).get("nome") or "").strip()} if ev.get("vizinho") else None)}   # [v6.6] o NOME é a palavra: não vai para o app


def carga_app(c: dict, mid: str) -> dict:
    r = rua(c)
    todos = [_pedido_app(c, p, mid) for p in c.get("pedidos") or []]
    sist = {k for k, ev in (r.get("pedidos") or {}).items() if ev.get("sistemica") and ev.get("desfecho")}   # [v8.40] baixa sistêmica some do app
    vis = [pp for p, pp in zip(c.get("pedidos") or [], todos) if chave_pv(p.get("pv")) not in sist]
    peds = vis if r.get("saida") else []   # [v6.6] os dados das entregas só descem para o celular no "Iniciar rota"
    return {"numero": c["numero"], "data_iso": c.get("data_iso"), "transportadora": c.get("transportadora"), "status": c.get("status"),
            "saida": r.get("saida"), "chegada": r.get("chegada"), "pedidos": peds,
            "feitos": sum(1 for p in todos if p["desfecho"]), "total": len(todos),
            "palavra_ligada": palavra_ligada(mid), "tentativas_max": int(app_cfg()["cfg"].get("tentativas") or 5),
            "motivos": motivos_chat(), "motivos_chat": motivos_chat(),   # [v5.7] retorno/parcial usam os MESMOS motivos do chat
            "raio_chegada_m": raio_chegada(), "sistemicas": len(sist)}


@api.get("/cargas")
def rota_cargas(request: Request):
    s = sessao(request)
    _ultimo_acesso(s["placa"])
    with TRAVA:
        cs = cargas_da_placa(s["placa"])
        for c in cs:
            if garantir_palavras(c):
                rk_gravar(c)
            pedir_geo(c)   # [v6.1] coordenadas do endereço, em segundo plano
        return {"placa": s["placa"], "motorista": {"id": s["mid"], "nome": s["nome"]}, "cargas": [carga_app(c, s["mid"]) for c in cs],
                "servidor": agora()}


def _carga_do_motorista(s: dict, numero: str) -> dict:
    c = rk_carga(numero)
    if norm_placa(c.get("placa")) != s["placa"]:
        raise HTTPException(404, "Esta carga não é da sua placa.")
    if c.get("status") not in STATUS_RUA:
        raise HTTPException(409, "Esta carga não está liberada para entrega (ou já foi fechada no CD).")
    if (c.get("rua") or {}).get("chegada"):
        raise HTTPException(409, "Você já avisou a chegada no CD. Correções agora só pelo PCL.")
    return c


def _ped_da_carga(c: dict, pv: str) -> dict:
    p = next((x for x in c.get("pedidos") or [] if chave_pv(x.get("pv")) == chave_pv(pv)), None)
    if not p:
        raise HTTPException(404, "Pedido não encontrado nesta carga.")
    return p


def _hist(c: dict, s: dict, acao: str, det: str = "") -> None:
    qld.hist(c, {"por": f"{s['nome']} (motorista · {s['placa']})", "email": f"motorista:{s['placa']}"}, acao, det)


class Posicao(BaseModel):
    lat: Optional[float] = None
    lng: Optional[float] = None
    prec: Optional[float] = None
    fonte: Optional[str] = ""        # [v6.6] gps | rede (Wi-Fi/antenas, com o GPS do celular desligado)


class Desfecho(Posicao):
    cid: Optional[str] = ""          # id do registro gerado no celular (reenvio offline não duplica)
    desfecho: str                    # entregue | retorno | parcial
    palavra: Optional[str] = ""
    motivo: Optional[str] = ""
    linhas: list = []                # parcial: [{i, qtd}] que VOLTARAM
    obs: Optional[str] = ""
    foto: Optional[str] = ""         # data:image/jpeg;base64,...
    offline_em: Optional[str] = ""   # [v5.10] registrado no celular SEM SINAL (hora do celular); enviado quando a conexão voltou


class PedidoLib(BaseModel):
    motivo: Optional[str] = ""


FOTO_OBRIGATORIA = re.compile(r"AVARIA|RECUS|DIVERG|ERRAD", re.I)


@api.post("/cargas/{numero}/saida")
def rota_saida(numero: str, payload: Posicao, request: Request):
    s = sessao(request)
    with TRAVA:
        c = _carga_do_motorista(s, numero)
        r = rua(c)
        if not r.get("saida"):
            garantir_palavras(c)
            garantir_links(c)
            r["saida"] = {"em": agora(), "mid": s["mid"], "nome": s["nome"], "lat": payload.lat, "lng": payload.lng}
            _hist(c, s, "saiu para entrega (app)", f"{len(c.get('pedidos') or [])} pedido(s)")
            rk_gravar(c)
        return carga_app(c, s["mid"])


@api.post("/cargas/{numero}/pedido/{pv}")
def rota_desfecho(numero: str, pv: str, payload: Desfecho, request: Request):
    s = sessao(request)
    if payload.desfecho not in ("entregue", "retorno", "parcial"):
        raise HTTPException(400, "Escolha Entregue, Retorno ou Parcial.")
    with TRAVA:
        c = _carga_do_motorista(s, numero)
        p = _ped_da_carga(c, pv)
        r = rua(c)
        garantir_palavras(c)
        k = chave_pv(p.get("pv"))
        ev = r["pedidos"].setdefault(k, {})
        if ev.get("desfecho"):
            if payload.cid and ev.get("cid") == payload.cid:
                return {"resultado": "ok", "carga": carga_app(c, s["mid"])}   # reenvio do mesmo registro (estava sem sinal)
            raise HTTPException(409, "Este pedido já tem registro. Use Corrigir (até 15 min) ou fale com o PCL.")
        if not r.get("saida"):
            r["saida"] = {"em": agora(), "mid": s["mid"], "nome": s["nome"], "lat": payload.lat, "lng": payload.lng, "auto": True}
        maxt = int(app_cfg()["cfg"].get("tentativas") or 5)
        palavra_ok = None
        validar = None
        offline = bool(payload.offline_em)
        vz = ev.get("vizinho")
        if payload.desfecho in ("entregue", "parcial") and palavra_ligada(s["mid"]) and vz and not str(vz.get("nome") or "").strip():
            pass   # [v6.6] o cliente pediu entregar ao vizinho SEM nome: entrega sem palavra
        elif payload.desfecho in ("entregue", "parcial") and palavra_ligada(s["mid"]):
            lib = (ev.get("liberacao") or {}).get("status")
            if lib != "liberada":
                certa = palavra_confere(payload.palavra, palavra_efetiva(c, k), bool(vz))
                if offline and not certa:
                    # [v5.10] entregou SEM SINAL e a palavra não confere (ou não foi digitada): o registro vale,
                    # mas a FROTA precisa validar no Ao vivo
                    validar = {"status": "pendente", "digitada": str(payload.palavra or "")[:60], "em": agora(), "offline_em": payload.offline_em}
                elif int(ev.get("tentativas") or 0) >= maxt:
                    raise HTTPException(423, "Tentativas esgotadas. Peça a liberação ao PCL.")
                elif not str(payload.palavra or "").strip():
                    return {"resultado": "pede_palavra"}
                elif not certa:
                    ev["tentativas"] = int(ev.get("tentativas") or 0) + 1
                    ev["ultima_tentativa"] = agora()
                    _hist(c, s, "palavra da entrega incorreta", f"PV {p.get('pv')} · {ev['tentativas']}/{maxt}")
                    rk_gravar(c)
                    restam = maxt - ev["tentativas"]
                    return {"resultado": "palavra_errada", "restam": restam, "carga": carga_app(c, s["mid"])}
                else:
                    palavra_ok = True
            else:
                palavra_ok = False   # liberada pelo PCL sem palavra
        motivo = str(payload.motivo or "").strip()[:120]
        linhas = []
        if payload.desfecho in ("retorno", "parcial"):
            motivo = motivo or motivo_do_chat(c, p)[:120]
            if not motivo:
                raise HTTPException(400, "Escolha o motivo do retorno.")
            if not payload.foto:   # [v5.7] foto obrigatória em todo retorno e parcial
                raise HTTPException(400, "Tire a foto da peça para registrar o retorno.")
        if payload.desfecho == "parcial":
            for ln in payload.linhas or []:
                try:
                    i, n = int(ln.get("i")), int(ln.get("qtd") or 0)
                except (TypeError, ValueError, AttributeError):
                    continue
                its = p.get("entregar") or []
                if 0 <= i < len(its) and 0 < n <= int(its[i].get("qtd") or 0):
                    linhas.append({"i": i, "qtd": n, "desc": its[i].get("desc")})
            if not linhas:
                raise HTTPException(400, "Marque quais peças voltaram.")
        foto_id = ""
        if payload.foto:
            foto_id = _salvar_foto(payload.foto, c["numero"], p.get("pv"))
        ev.update(cid=str(payload.cid or "")[:40], desfecho=payload.desfecho, motivo=motivo if payload.desfecho != "entregue" else "",
                  linhas=linhas, obs=str(payload.obs or "")[:300], foto=foto_id, em=agora(), mid=s["mid"], por=s["nome"],
                  lat=payload.lat, lng=payload.lng, palavra_ok=palavra_ok, validar_palavra=validar,
                  offline_em=str(payload.offline_em or "")[:40] or None)
        if payload.desfecho in ("retorno", "parcial"):
            _retorno_do_app(c, p, ev, s)
        rot = {"entregue": "ENTREGUE", "retorno": "RETORNO", "parcial": "ENTREGA PARCIAL"}[payload.desfecho]
        _hist(c, s, f"{rot} (app)", f"PV {p.get('pv')} · {p.get('nome')}" + (f" · {motivo}" if motivo and payload.desfecho != "entregue" else "")
              + (" · palavra conferida" if palavra_ok else (" · liberado pelo PCL" if palavra_ok is False else ""))
              + ((" · entregue ao VIZINHO (nº " + str(vz.get("numero") or "") + ")") if vz and payload.desfecho != "retorno" else "")
              + (f" · registrado SEM SINAL às {str(payload.offline_em)[11:16]}" if offline else "")
              + (" · PALAVRA NÃO CONFERIU: frota precisa validar" if validar else ""))
        rk_gravar(c)
        return {"resultado": "ok", "validar_palavra": bool(validar), "carga": carga_app(c, s["mid"])}


# ══════════════════════════════════════════════════════════════════════════
# [v5.7] O RETORNO SE ALIMENTA DO APP: retorno/parcial registrado na rua já entra na aba Retorno
# como "informado pelo motorista"; o CD só confirma que a peça chegou (estado e destino).
# ══════════════════════════════════════════════════════════════════════════
def _retorno_do_app(c: dict, p: dict, ev: dict, s: dict) -> int:
    ret = c.get("retorno") or {"inicio": agora(), "por": "app do motorista", "email": "", "itens": [], "fim": None}
    c["retorno"] = ret
    linhas = ev.get("linhas") if ev.get("desfecho") == "parcial" else [{"i": i, "qtd": int(it.get("qtd") or 0)} for i, it in enumerate(p.get("entregar") or [])]
    its = p.get("entregar") or []
    avaria = bool(re.search(r"AVARI", ev.get("motivo") or "", re.I))
    n = 0
    for ln in linhas or []:
        i = int(ln.get("i"))
        if not 0 <= i < len(its):
            continue
        for _ in range(int(ln.get("qtd") or 0)):
            ret["itens"].append({"id": uuid.uuid4().hex[:8], "pv": p.get("pv"), "seq": p.get("seq"), "i": i, "sku": its[i].get("sku"), "desc": its[i].get("desc"),
                                 "nome": p.get("nome"), "origem": "nao_entregue", "motivo": ev.get("motivo") or "", "estado": "avariada" if avaria else "",
                                 "avaria": "", "destino": "", "obs": ev.get("obs") or "", "modo": "app", "fonte": "app", "recebido": False,
                                 "foto": ev.get("foto") or "", "app_cid": ev.get("cid") or "", "codigo": "", "lote": "",
                                 "por": s["nome"], "email": f"motorista:{s['placa']}", "em": agora(), "tabulacao": None})
            n += 1
    if c.get("status") == "validada" and n:
        c["status"] = "em_retorno"
    return n


def _tirar_retorno_do_app(c: dict, p: dict) -> int:
    """Registro do motorista desfeito/reaberto: sai do Retorno o que ainda não foi recebido no CD."""
    ret = c.get("retorno") or {}
    antes = len(ret.get("itens") or [])
    ret["itens"] = [x for x in ret.get("itens") or [] if not (x.get("fonte") == "app" and not x.get("recebido") and chave_pv(x.get("pv")) == chave_pv(p.get("pv")))]
    if ret and not ret["itens"] and c.get("status") == "em_retorno":
        c["status"] = "validada"
    return antes - len(ret.get("itens") or [])


@api.post("/cargas/{numero}/pedido/{pv}/desfazer")
def rota_desfazer(numero: str, pv: str, request: Request):
    s = sessao(request)
    with TRAVA:
        c = _carga_do_motorista(s, numero)
        p = _ped_da_carga(c, pv)
        ev = rua(c)["pedidos"].get(chave_pv(p.get("pv"))) or {}
        if not ev.get("desfecho"):
            raise HTTPException(404, "Não há registro para corrigir.")
        if ev.get("mid") != s["mid"] or _min_desde(ev.get("em")) > DESFAZER_MIN or ev.get("baixa_erp"):
            raise HTTPException(409, f"Só dá para corrigir o próprio registro em até {DESFAZER_MIN} minutos. Fale com o PCL.")
        ant = {k: ev.get(k) for k in ("desfecho", "motivo", "em")}
        _tirar_retorno_do_app(c, p)
        for k in ("cid", "desfecho", "motivo", "linhas", "obs", "foto", "em", "mid", "por", "lat", "lng", "palavra_ok"):
            ev.pop(k, None)
        ev.setdefault("corrigidos", []).append({**ant, "desfeito_em": agora()})
        _hist(c, s, "registro corrigido pelo motorista", f"PV {p.get('pv')} · era {ant['desfecho']}")
        rk_gravar(c)
        return carga_app(c, s["mid"])


class Chegou(BaseModel):
    lat: Optional[float] = None
    lng: Optional[float] = None
    prec: Optional[float] = None
    auto: bool = False


@api.post("/cargas/{numero}/pedido/{pv}/chegou")
def rota_chegou(numero: str, pv: str, payload: Chegou, request: Request):
    """[v6.1] Pendente → CHEGOU. Automático quando o GPS entra no raio do endereço; manual pelo botão 📍 Cheguei.
    Confere a distância até o endereço (latitude/longitude). Manual longe do endereço fica registrado como NÃO conferido."""
    s = sessao(request)
    if payload.lat is None or payload.lng is None or not (-90 <= payload.lat <= 90 and -180 <= payload.lng <= 180):
        raise HTTPException(400, "Sem a sua localização. Ligue o GPS do celular e tente de novo.")
    with TRAVA:
        c = _carga_do_motorista(s, numero)
        p = _ped_da_carga(c, pv)
        r = rua(c)
        ev = r["pedidos"].setdefault(chave_pv(p.get("pv")), {})
        if ev.get("chegou") or ev.get("desfecho"):
            return {"chegou": ev.get("chegou"), "carga": carga_app(c, s["mid"])}
        dest = destino(c, p)
        dist = distancia_m(payload.lat, payload.lng, dest["lat"], dest["lng"]) if dest else None
        folga = min(int(payload.prec or 0), 150)          # imprecisão do GPS (até 150 m) entra a favor do motorista
        conferido = dist is not None and dist <= raio_chegada() + folga
        if payload.auto and not conferido:
            raise HTTPException(409, "Ainda longe do endereço.")
        if not r.get("saida"):
            r["saida"] = {"em": agora(), "mid": s["mid"], "nome": s["nome"], "lat": payload.lat, "lng": payload.lng, "auto": True}
        ev["chegou"] = {"em": agora(), "lat": round(payload.lat, 6), "lng": round(payload.lng, 6), "prec": round(payload.prec or 0),
                        "dist_m": dist, "conferido": conferido, "sem_endereco": dest is None, "auto": bool(payload.auto),
                        "mid": s["mid"], "nome": s["nome"]}
        if conferido:
            ev["presenca"] = {"desde": agora(), "t": time.time()}   # [v8.40] começa a contar a permanência no local
        det = (f"no endereço ({dist} m)" if conferido else (f"LONGE do endereço ({dist} m)" if dist is not None else "endereço sem coordenada"))
        _hist(c, s, "chegou no cliente", f"PV {p.get('pv')} · {p.get('nome')} · {det}{' · automático' if payload.auto else ''}")
        rk_gravar(c)
        return {"chegou": ev["chegou"], "carga": carga_app(c, s["mid"])}


@api.post("/cargas/{numero}/pedido/{pv}/liberacao")
def rota_pedir_liberacao(numero: str, pv: str, payload: PedidoLib, request: Request):
    s = sessao(request)
    with TRAVA:
        c = _carga_do_motorista(s, numero)
        p = _ped_da_carga(c, pv)
        ev = rua(c)["pedidos"].setdefault(chave_pv(p.get("pv")), {})
        if ev.get("desfecho"):
            raise HTTPException(409, "Este pedido já tem registro.")
        if (ev.get("liberacao") or {}).get("status") in ("pendente", "liberada"):
            return carga_app(c, s["mid"])
        ev["liberacao"] = {"status": "pendente", "pedido_em": agora(), "pedido_por": s["nome"], "mid": s["mid"],
                           "motivo": str(payload.motivo or "Cliente não tem a palavra")[:200]}
        _hist(c, s, "pediu liberação sem palavra", f"PV {p.get('pv')} · {ev['liberacao']['motivo']}")
        rk_gravar(c)
        return carga_app(c, s["mid"])


@api.post("/cargas/{numero}/chegada")
def rota_chegada(numero: str, payload: Posicao, request: Request):
    s = sessao(request)
    with TRAVA:
        c = _carga_do_motorista(s, numero)
        r = rua(c)
        faltam = [p.get("nome") for p in c.get("pedidos") or [] if not (r["pedidos"].get(chave_pv(p.get("pv"))) or {}).get("desfecho")]
        if faltam:
            raise HTTPException(409, f"Ainda falta registrar {len(faltam)} pedido(s): {', '.join(str(x) for x in faltam[:3])}.")
        r["chegada"] = {"em": agora(), "mid": s["mid"], "nome": s["nome"], "lat": payload.lat, "lng": payload.lng}
        voltam = sum(1 for e in r["pedidos"].values() if e.get("desfecho") in ("retorno", "parcial"))
        _hist(c, s, "chegou no CD (app)", f"{voltam} pedido(s) com peça voltando")
        rk_gravar(c)
        return carga_app(c, s["mid"])


# ── GPS ───────────────────────────────────────────────────────────────────
GPS: dict = {}   # placa → última posição (memória: ao vivo)


@api.post("/gps")
def rota_gps(payload: Posicao, request: Request):
    s = sessao(request)
    if payload.lat is None or payload.lng is None or not (-90 <= payload.lat <= 90 and -180 <= payload.lng <= 180):
        raise HTTPException(400, "Posição inválida.")
    fonte = "rede" if payload.fonte == "rede" else "gps"
    pos = {"lat": round(payload.lat, 6), "lng": round(payload.lng, 6), "prec": round(payload.prec or 0), "em": agora(),
           "t": time.time(), "nome": s["nome"], "fonte": fonte}
    ant = GPS.get(s["placa"])   # [v8.21] para onde o caminhão aponta (o triângulo do mapa do cliente gira)
    if ant and distancia_m(ant["lat"], ant["lng"], pos["lat"], pos["lng"]) >= 15:
        f1, f2, dl = math.radians(ant["lat"]), math.radians(pos["lat"]), math.radians(pos["lng"] - ant["lng"])
        pos["rumo"] = round((math.degrees(math.atan2(math.sin(dl) * math.cos(f2), math.cos(f1) * math.sin(f2) - math.sin(f1) * math.cos(f2) * math.cos(dl))) + 360) % 360)
    elif ant and ant.get("rumo") is not None:
        pos["rumo"] = ant["rumo"]
    GPS[s["placa"]] = pos
    SINAL[s["placa"]] = {"t": time.time(), "gps": "ativo" if fonte == "gps" else "rede"}
    with TRAVA:
        for c in cargas_da_placa(s["placa"]):
            r = rua(c)
            if r.get("saida") and not r.get("chegada") and fonte == "gps" and presenca_no_cliente(c, pos, s):
                rk_gravar(c)   # [v8.40] CHEGOU / 15 min no local medidos pelo servidor
            if r.get("saida") and not r.get("chegada"):
                ult = r["trilha"][-1] if r["trilha"] else None
                if not ult or time.time() - float(ult[3] if len(ult) > 3 else 0) >= TRILHA_SEG:
                    r["trilha"].append([pos["lat"], pos["lng"], pos["em"][11:16], round(time.time())])
                    r["trilha"] = r["trilha"][-400:]
                    r["gps"] = {k: pos[k] for k in ("lat", "lng", "prec", "em", "fonte")}
                    rk_gravar(c)
    return {"ok": True}


# ══════════════════════════════════════════════════════════════════════════
# [v8.40] BAIXA SISTÊMICA — nativa do RouterKing
#   · O SERVIDOR acompanha cada posição de GPS: entrou no raio do endereço → CHEGOU (mesmo sem a tela do app);
#     ficou no raio pelo tempo da PERMANÊNCIA (= "prazo do atendimento" de Motoristas e app, padrão 15 min) → presença confirmada.
#   · Passou BAIXA_SISTEMICA_MIN (padrão 60 min) desde o CHEGOU, com presença confirmada e SEM baixa no app →
#     o pedido vira ENTREGUE com a marca "baixa sistêmica": some da tela do app e fica para VALIDAR (Confirmar ou ✎ Corrigir).
#   · Não lança nada no ERP/Concierge. Relatório por placa, motorista e transportadora em /api/routerking/sistemicas.
# ══════════════════════════════════════════════════════════════════════════
BAIXA_SISTEMICA_MIN = 60
SISTEMA_RK = {"nome": "RouterKing", "placa": "baixa sistêmica"}


def permanencia_min() -> int:
    return chat_minutos()


def baixa_sistemica_min() -> int:
    try:
        return max(15, min(int(app_cfg()["cfg"].get("baixa_sistemica_min") or BAIXA_SISTEMICA_MIN), 480))
    except Exception:  # noqa: BLE001
        return BAIXA_SISTEMICA_MIN


def baixa_sistemica_ligada() -> bool:
    try:
        return app_cfg()["cfg"].get("baixa_sistemica", True) is not False
    except Exception:  # noqa: BLE001
        return True


def _min_desde(iso) -> float:
    try:
        return (datetime.fromisoformat(agora()) - datetime.fromisoformat(str(iso)[:19])).total_seconds() / 60
    except (TypeError, ValueError):
        return 0.0


def presenca_no_cliente(c: dict, pos: dict, s: dict) -> bool:
    """Chamado a cada posição de GPS da placa (dentro da TRAVA). Devolve True se mudou algo para gravar."""
    r = rua(c)
    raio, folga, perm = raio_chegada(), min(int(pos.get("prec") or 0), 150), permanencia_min()
    mud = False
    for p in c.get("pedidos") or []:
        k = chave_pv(p.get("pv"))
        ev0 = r["pedidos"].get(k) or {}
        if ev0.get("desfecho"):
            continue
        dest = destino(c, p)
        if not dest:
            continue
        dist = distancia_m(pos["lat"], pos["lng"], dest["lat"], dest["lng"])
        dentro = dist <= raio + folga
        if not dentro:
            pr = ev0.get("presenca")
            if pr and not pr.get("ok") and not pr.get("saiu"):
                pr["saiu"] = agora()   # saiu antes do tempo: na próxima entrada conta de novo
                mud = True
            continue
        ev = r["pedidos"].setdefault(k, {})
        if not ev.get("chegou"):
            ev["chegou"] = {"em": agora(), "lat": pos["lat"], "lng": pos["lng"], "prec": pos.get("prec") or 0, "dist_m": dist, "conferido": True,
                            "sem_endereco": False, "auto": True, "servidor": True, "mid": (r.get("saida") or {}).get("mid"), "nome": s.get("nome")}
            _hist(c, s, "chegou no cliente", f"PV {p.get('pv')} · {p.get('nome')} · no endereço ({dist} m) · pelo GPS (servidor)")
            mud = True
        pr = ev.get("presenca")
        if not pr or pr.get("saiu"):
            ev["presenca"] = {"desde": agora(), "t": time.time()}
            mud = True
        elif not pr.get("ok") and time.time() - float(pr.get("t") or time.time()) >= perm * 60:
            pr.update(ok=True, ok_em=agora(), min=perm)
            _hist(c, s, "presença no cliente confirmada", f"PV {p.get('pv')} · {perm} min no local")
            mud = True
    return mud


def baixas_sistemicas(agora_iso: Optional[str] = None) -> int:
    """Gera a baixa sistêmica nas cargas na rua. Chamado pelo vigia (a cada minuto) e pelo Ao vivo. Devolve quantas fez."""
    if not baixa_sistemica_ligada():
        return 0
    lim = baixa_sistemica_min()
    feitas = 0
    with TRAVA:
        for c in rk_todas():
            r = c.get("rua") or {}
            if c.get("avulsa") or not r.get("saida") or r.get("chegada") or c.get("status") not in STATUS_RUA:
                continue
            mud = False
            for p in c.get("pedidos") or []:
                k = chave_pv(p.get("pv"))
                ev = (r.get("pedidos") or {}).get(k) or {}
                ch, pr = ev.get("chegou") or {}, ev.get("presenca") or {}
                if ev.get("desfecho") or not ch.get("conferido") or not pr.get("ok") or _min_desde(ch.get("em")) < lim:
                    continue
                apos = round(_min_desde(ch.get("em")))
                ev.update(desfecho="entregue", motivo="", obs="", em=agora(), por="RouterKing · baixa sistêmica", fonte="sistema",
                          mid=ch.get("mid"), lat=ch.get("lat"), lng=ch.get("lng"), palavra_ok=None,
                          sistemica={"em": agora(), "chegou_em": ch.get("em"), "permanencia_min": pr.get("min") or permanencia_min(),
                                     "apos_min": apos, "placa": c.get("placa") or "", "motorista": nome_motorista(c),
                                     "transportadora": c.get("transportadora") or "", "validada": None})
                qld.hist(c, {"por": "RouterKing (baixa sistêmica)", "email": "sistema"}, "BAIXA SISTÊMICA (entregue)",
                         f"PV {p.get('pv')} · {p.get('nome')} · no local às {str(ch.get('em'))[11:16]}, {pr.get('min') or permanencia_min()} min parado, "
                         f"sem baixa no app em {apos} min — validar")
                mud = True
                feitas += 1
            if mud:
                rk_gravar(c)
    return feitas


_VIGIA = {"ligado": False}


def _vigia_sistemica():
    time.sleep(30)
    while True:
        try:
            baixas_sistemicas()
        except Exception as ex:  # noqa: BLE001
            print(f"[routerking] baixa sistêmica: {ex}")
        time.sleep(60)


def ligar_vigia() -> None:
    if _VIGIA["ligado"] or os.environ.get("RK_SISTEMICA_DESLIGADA"):
        return
    _VIGIA["ligado"] = True
    threading.Thread(target=_vigia_sistemica, daemon=True, name="rk-baixa-sistemica").start()


# ══════════════════════════════════════════════════════════════════════════
# [v6.6] LINK DO CLIENTE · ENTREGAR AO VIZINHO · DISTÂNCIA EM KM · POSIÇÃO SEM GPS
#   · Cada cliente da carga ganha um link próprio (/entrega/<código>). Mesmo cliente com o MESMO CEP = um link
#     só (com os pedidos dele); CEP diferente = outro link. O link mostra a palavra-chave (se o motorista usa
#     palavra), a situação e, depois do "Iniciar rota", a distância em km (linha reta) até o endereço.
#   · Entregar ao vizinho: o cliente informa nome, telefone e número da casa. O NOME vira a palavra da entrega
#     (a original deixa de valer); nome em branco = entrega sem palavra.
#   · Posição: GPS do app → localização pela rede (Wi-Fi/antenas, quando o GPS do celular está desligado) →
#     ESTIMADA pelo último cliente atendido (o app continua avisando que está com internet). Sempre com a fonte.
# ══════════════════════════════════════════════════════════════════════════
KM_LARANJA = 7.0     # abaixo disso: laranja
KM_VERMELHO = 2.0    # abaixo disso: vermelho
LINK_DIAS = 7        # o link abre até 7 dias depois da data do Mapa
SINAL: dict = {}     # placa → {"t", "gps": ativo|rede|negado|erro|desligado} — o app avisa que está com internet


def _grupo_link(p: dict) -> str:
    quem = norm(p.get("cliente")) or norm(p.get("nome"))
    return f"{quem}|{_so_digitos(p.get('cep'))}"


def garantir_links(c: dict) -> bool:
    """Um código por cliente + CEP da carga (sem repetir). True = mudou."""
    r = rua(c)
    links = r.setdefault("links", {})
    por_grupo = {v.get("grupo"): t for t, v in links.items()}
    mudou = False
    for p in c.get("pedidos") or []:
        k = chave_pv(p.get("pv"))
        if not k:
            continue
        g = _grupo_link(p)
        t = por_grupo.get(g)
        if not t:
            t = secrets.token_urlsafe(9)
            links[t] = {"grupo": g, "pvs": [], "em": agora()}
            por_grupo[g] = t
            mudou = True
        if k not in links[t]["pvs"]:
            for v in links.values():   # pedido que mudou de cliente/CEP sai do link antigo
                if k in v["pvs"]:
                    v["pvs"].remove(k)
            links[t]["pvs"].append(k)
            mudou = True
    return mudou


def link_do_pedido(c: dict, p: dict) -> str:
    k = chave_pv(p.get("pv"))
    return next((t for t, v in ((c.get("rua") or {}).get("links") or {}).items() if k in (v.get("pvs") or [])), "")


def palavra_efetiva(c: dict, k: str) -> str:
    """A palavra que vale para o pedido: a do sistema ou, se o cliente pediu para entregar ao vizinho, o NOME do vizinho."""
    r = rua(c)
    vz = (r["pedidos"].get(k) or {}).get("vizinho")
    if vz:
        return str(vz.get("nome") or "")
    return r["palavras"].get(k, "")


def palavra_confere(digitada, certa: str, vizinho: bool) -> bool:
    d = norm(digitada)
    if not d or not certa:
        return False
    if d == norm(certa):
        return True
    return vizinho and d == norm(str(certa).split()[0])   # vizinho: o primeiro nome também vale


def _ts(iso) -> float:
    try:
        return datetime.fromisoformat(str(iso)).timestamp()
    except (TypeError, ValueError):
        return 0.0


def posicao_atual(c: dict) -> Optional[dict]:
    """Onde o caminhão está (o mais recente entre GPS, rede e o último cliente atendido). None antes do Iniciar rota."""
    r = rua(c)
    if r.get("chegada") or not r.get("saida"):
        return None
    cands = []
    g = GPS.get(norm_placa(c.get("placa")))
    if g:
        cands.append({"lat": g["lat"], "lng": g["lng"], "prec": g.get("prec") or 0, "em": g["em"], "t": g["t"], "fonte": g.get("fonte") or "gps", "rumo": g.get("rumo")})
    elif r.get("gps"):
        x = r["gps"]
        cands.append({"lat": x["lat"], "lng": x["lng"], "prec": x.get("prec") or 0, "em": x["em"], "t": _ts(x["em"]), "fonte": x.get("fonte") or "gps"})
    s = r.get("saida") or {}
    if s.get("lat") is not None:
        cands.append({"lat": s["lat"], "lng": s["lng"], "prec": 0, "em": s["em"], "t": _ts(s["em"]), "fonte": "gps"})
    for p in c.get("pedidos") or []:
        ev = r["pedidos"].get(chave_pv(p.get("pv"))) or {}
        dest = destino(c, p)
        for marco, em, la, ln in (("chegou", (ev.get("chegou") or {}).get("em"), (ev.get("chegou") or {}).get("lat"), (ev.get("chegou") or {}).get("lng")),
                                  ("atendeu", ev.get("em") if ev.get("desfecho") else None, ev.get("lat"), ev.get("lng"))):
            if not em:
                continue
            if la is not None and ln is not None:
                cands.append({"lat": la, "lng": ln, "prec": 0, "em": em, "t": _ts(em), "fonte": "gps"})
            elif dest:   # registrou sem GPS: estava no endereço do cliente
                cands.append({"lat": dest["lat"], "lng": dest["lng"], "prec": 0, "em": em, "t": _ts(em), "fonte": "estimada",
                              "ref": f"{p.get('nome') or 'cliente'} ({marco} às {str(em)[11:16]})"})
    if not cands:
        return None
    best = max(cands, key=lambda x: x["t"])
    out = {k: best.get(k) for k in ("lat", "lng", "prec", "em", "fonte", "ref", "rumo")}
    out["ha_seg"] = int(max(0, time.time() - best["t"])) if best["t"] else None
    out["aprox"] = best["fonte"] != "gps" or (best.get("prec") or 0) > 1000
    return out


def km_ate(pos: Optional[dict], dest: Optional[dict]) -> Optional[float]:
    if not pos or not dest:
        return None
    return round(distancia_m(pos["lat"], pos["lng"], dest["lat"], dest["lng"]) / 1000, 1)


def km_faixas() -> tuple:
    """[v8.20] (laranja, vermelho) em km — ajustável em Configurações › Regras do app (padrão 7 e 2)."""
    try:
        cf = app_cfg()["cfg"]
        return float(cf.get("km_laranja") or KM_LARANJA), float(cf.get("km_vermelho") or KM_VERMELHO)
    except Exception:
        return KM_LARANJA, KM_VERMELHO


def cor_km(km: Optional[float]) -> str:
    if km is None:
        return ""
    lar, ver = km_faixas()
    return "vermelho" if km < ver else "laranja" if km < lar else "normal"


def sinal_pub(placa) -> Optional[dict]:
    s = SINAL.get(norm_placa(placa))
    return {"ha_seg": int(time.time() - s["t"]), "gps": s.get("gps") or ""} if s else None


def _distancia_pedido(c: dict, p: dict, pos: Optional[dict]) -> dict:
    ev = rua(c)["pedidos"].get(chave_pv(p.get("pv"))) or {}
    if ev.get("desfecho") or not pos:
        return {"km": None, "km_cor": ""}
    km = km_ate(pos, destino(c, p))
    return {"km": km, "km_cor": cor_km(km), "km_aprox": bool(pos.get("aprox")) if km is not None else False}


def url_publica(request: Request) -> str:
    base = os.environ.get("PQI_URL_PUBLICA", "").strip().rstrip("/")
    if base:
        return base
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "https").split(",")[0].strip()
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}"


class Sinal(BaseModel):
    gps: Optional[str] = ""


@api.post("/sinal")
def rota_sinal(payload: Sinal, request: Request):
    """O app está com internet (mesmo com o GPS desligado): o PCL vê e a posição passa a ser estimada."""
    s = sessao(request)
    SINAL[s["placa"]] = {"t": time.time(), "gps": str(payload.gps or "")[:12]}
    return {"ok": True}


# ── página e API do CLIENTE (públicas: o código do link é a chave) ────────
def _carga_do_link(token: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,20}", str(token or "")):
        raise HTTPException(404, "Link não encontrado.")
    for c in rk_todas():
        v = ((c.get("rua") or {}).get("links") or {}).get(token)
        if v:
            if (c.get("data_iso") or "") < (datetime.now() - timedelta(days=LINK_DIAS)).strftime("%Y-%m-%d"):
                raise HTTPException(410, "Este link de acompanhamento expirou.")
            peds = [p for p in c.get("pedidos") or [] if chave_pv(p.get("pv")) in v["pvs"]]
            if peds:
                return c, peds
    raise HTTPException(404, "Link não encontrado.")


def _mid_carga(c: dict) -> str:
    return (rua(c).get("saida") or {}).get("mid") or mid_da_placa(norm_placa(c.get("placa")))


def entrega_pub(c: dict, peds: list) -> dict:
    r = rua(c)
    pos = posicao_atual(c)
    exige = palavra_ligada(_mid_carga(c))
    fase = "cd" if r.get("chegada") else ("rua" if r.get("saida") else "aguardando")
    if c.get("status") not in STATUS_RUA and not r.get("saida"):
        fase = "preparando"
    itens = []
    for p in peds:
        k = chave_pv(p.get("pv"))
        ev = r["pedidos"].get(k) or {}
        vz = ev.get("vizinho")
        dist = _distancia_pedido(c, p, pos)
        itens.append({"pv": p.get("pv"), "desfecho": ev.get("desfecho") or "", "em": ev.get("em") or "",
                      "chegou": (ev.get("chegou") or {}).get("em") if ev.get("chegou") and not ev.get("desfecho") else "",
                      "pecas": [{"desc": it.get("desc"), "qtd": int(it.get("qtd") or 0)} for it in p.get("entregar") or []],
                      "palavra": (palavra_efetiva(c, k) if not vz else "") if exige and not ev.get("desfecho") else "",
                      "vizinho": {"nome": vz.get("nome") or "", "tel": vz.get("tel") or "", "numero": vz.get("numero") or "", "em": vz.get("em")} if vz else None,
                      **dist})
    pend = [x for x in itens if not x["desfecho"]]
    kms = [x["km"] for x in pend if x["km"] is not None]
    km = min(kms) if kms else None
    p0 = peds[0]
    return {"nome": str(p0.get("nome") or "").split(" ")[0].title(), "endereco": ", ".join(x for x in (p0.get("endereco"), p0.get("compl"), p0.get("bairro"), p0.get("cidade")) if x),
            "cep": p0.get("cep") or "", "data_iso": c.get("data_iso"), "fase": fase, "exige_palavra": exige,
            "km": km if fase == "rua" else None, "km_cor": cor_km(km) if fase == "rua" else "",
            "km_aprox": bool(pos and pos.get("aprox")) and km is not None, "pos_ha_seg": pos.get("ha_seg") if pos and fase == "rua" else None,
            "pode_vizinho": bool(pend) and fase in ("preparando", "aguardando", "rua"), "pedidos": itens, "servidor": agora(),
            "mapa": _mapa_cliente(c, peds, pend, pos, km, fase)}


def _mapa_cliente(c: dict, peds: list, pend: list, pos: Optional[dict], km: Optional[float], fase: str) -> Optional[dict]:
    """[v8.21] Como no WROUTER: o cliente vê o mapa (triângulo do motorista + o endereço) quando o motorista entra na
    faixa laranja/vermelha. A rota pelas ruas é desenhada na página (OSRM público e gratuito)."""
    if fase != "rua" or not pend or not pos or km is None or cor_km(km) not in ("laranja", "vermelho"):
        return None
    if not app_cfg()["cfg"].get("cliente_mapa", True):
        return None
    alvo = next((p for p in peds if chave_pv(p.get("pv")) in {chave_pv(x["pv"]) for x in pend}), None)
    dest = destino(c, alvo) if alvo else None
    if not dest:
        return None
    return {"motorista": {"lat": pos["lat"], "lng": pos["lng"], "rumo": pos.get("rumo"), "aprox": bool(pos.get("aprox"))},
            "destino": {"lat": dest["lat"], "lng": dest["lng"]}}


entrega_api = APIRouter(prefix="/api/entrega")


@entrega_api.get("/{token}")
def rota_entrega(token: str):
    with TRAVA:
        c, peds = _carga_do_link(token)
        if garantir_palavras(c):
            rk_gravar(c)
        return entrega_pub(c, peds)


class Vizinho(BaseModel):
    nome: Optional[str] = ""
    tel: Optional[str] = ""
    numero: Optional[str] = ""
    cancelar: bool = False


@entrega_api.post("/{token}/vizinho")
def rota_vizinho(token: str, payload: Vizinho):
    with TRAVA:
        c, peds = _carga_do_link(token)
        r = rua(c)
        if r.get("chegada"):
            raise HTTPException(409, "Esta entrega já foi encerrada.")
        abertos = [p for p in peds if not (r["pedidos"].get(chave_pv(p.get("pv"))) or {}).get("desfecho")]
        if not abertos:
            raise HTTPException(409, "A entrega já foi registrada pelo motorista.")
        nome = re.sub(r"\s+", " ", str(payload.nome or "")).strip()[:60]
        tel = _so_digitos(payload.tel)[:13]
        numero = re.sub(r"\s+", " ", str(payload.numero or "")).strip()[:30]
        q = {"por": "Cliente (link de acompanhamento)", "email": "cliente:link"}
        for p in abertos:
            ev = r["pedidos"].setdefault(chave_pv(p.get("pv")), {})
            if payload.cancelar:
                if ev.pop("vizinho", None):
                    ev.setdefault("vizinho_hist", []).append({"cancelado": True, "em": agora()})
                continue
            if not numero:
                raise HTTPException(400, "Informe o número da casa (ou apartamento) do vizinho.")
            if len(ev.get("vizinho_hist") or []) >= 10:
                raise HTTPException(429, "Muitas alterações. Fale com a central de atendimento.")
            ev["vizinho"] = {"nome": nome, "tel": tel, "numero": numero, "em": agora()}
            ev.setdefault("vizinho_hist", []).append(dict(ev["vizinho"]))
        qld.hist(c, q, "cliente cancelou a entrega ao vizinho" if payload.cancelar else "cliente pediu entregar ao vizinho",
                 f"PV {', '.join(str(p.get('pv')) for p in abertos)}" + ("" if payload.cancelar else
                 f" · nº {numero}{' · tel ' + tel if tel else ''} · {'com nome (vira a palavra)' if nome else 'SEM nome: entrega sem palavra'}"))
        rk_gravar(c)
        return entrega_pub(c, peds)


# ── FOTOS ─────────────────────────────────────────────────────────────────
def _salvar_foto(data_url: str, numero: str, pv) -> str:
    m = re.fullmatch(r"data:image/(jpeg|png|webp);base64,([A-Za-z0-9+/=]+)", str(data_url or ""))
    if not m or len(m.group(2)) > FOTO_MAX:
        raise HTTPException(413, "Foto grande demais ou inválida. Tire de novo.")
    try:
        base64.b64decode(m.group(2), validate=True)
    except Exception:
        raise HTTPException(400, "Foto inválida.")
    fid = uuid.uuid4().hex[:16]
    _fs_set(COL_FOTOS, fid, {"tipo": m.group(1), "b64": m.group(2), "carga": numero, "pv": str(pv or ""), "em": agora()})
    return fid


# ══════════════════════════════════════════════════════════════════════════
# PQI — PAINEL AO VIVO (aba "aovivo") e MOTORISTAS E APP (aba "motoristas")
# ══════════════════════════════════════════════════════════════════════════
def _ev_pub(c: dict, p: dict, com_palavra: bool) -> dict:
    r = rua(c)
    k = chave_pv(p.get("pv"))
    ev = r["pedidos"].get(k) or {}
    cd = [x for x in (c.get("retorno") or {}).get("itens") or [] if chave_pv(x.get("pv")) == k and x.get("origem") == "nao_entregue" and x.get("recebido") is not False]
    esperado = 0
    if ev.get("desfecho") == "retorno":
        esperado = sum(int(i.get("qtd") or 0) for i in p.get("entregar") or [])
    elif ev.get("desfecho") == "parcial":
        esperado = sum(int(x.get("qtd") or 0) for x in ev.get("linhas") or [])
    out = {"seq": p.get("seq"), "pv": p.get("pv"), "nome": p.get("nome"), "bairro": p.get("bairro"), "cidade": p.get("cidade"),
           "cliente": p.get("cliente"), "nf": p.get("nf"), "cotacao": qld.cotacao(p),
           "validar_palavra": ev.get("validar_palavra"), "offline_em": ev.get("offline_em"),
           "troca": bool(p.get("troca")), "pecas": sum(int(i.get("qtd") or 0) for i in p.get("entregar") or []),
           "desfecho": ev.get("desfecho") or "", "motivo": ev.get("motivo") or "", "obs": ev.get("obs") or "", "em": ev.get("em") or "",
           "por": ev.get("por") or "", "foto": ev.get("foto") or "", "lat": ev.get("lat"), "lng": ev.get("lng"),
           "linhas": ev.get("linhas") or [], "palavra_ok": ev.get("palavra_ok"), "tentativas": int(ev.get("tentativas") or 0),
           "liberacao": ev.get("liberacao"), "baixa_erp": ev.get("baixa_erp"), "corrigidos": len(ev.get("corrigidos") or []),
           "retorno_esperado": esperado, "retorno_recebido": len(cd), "chat": _chat_resumo(c, p, "frota"),
           "chegou": ev.get("chegou"), "destino": destino(c, p),   # [v6.1]
           "presenca": ev.get("presenca"), "sistemica": ev.get("sistemica"),   # [v8.40]
           "vizinho": ev.get("vizinho"), "link": link_do_pedido(c, p),   # [v6.6]
           "fonte": ev.get("fonte") or ("app" if ev.get("desfecho") else ""), "telefone": p.get("telefone") or ""}
    if com_palavra:
        out["palavra"] = palavra_efetiva(c, k)
        if ev.get("vizinho"):
            out["palavra_original"] = r["palavras"].get(k, "")
    return out


def com_simpli(c: dict, peds: list) -> int:
    """[v8.10] Pedido SEM registro do app/PQI ganha o andamento lido do SimpliRoute (só leitura; o app manda).
    Devolve quantos pedidos já têm desfecho vindo do SimpliRoute."""
    n = 0
    for pp, p in zip(peds, c.get("pedidos") or []):
        if pp.get("desfecho"):
            continue
        v = rsp.visita_do_pedido(c, p)
        if not v:
            continue
        pp["simpli"] = {"status": v["status"], "cod_cliente": v["cod_cliente"], "endereco": v["endereco"], "cep": v["cep"]}
        if v["desfecho"]:
            pp.update(desfecho=v["desfecho"], fonte="simpli", em=v["em"], por="SimpliRoute", motivo=v["motivo"])
            n += 1
    return n


def _carga_viva(c: dict, com_palavra: bool) -> dict:
    r = rua(c)
    pos_pub = posicao_atual(c)   # [v6.6] GPS → rede → estimada pelo último cliente atendido
    peds = [{**_ev_pub(c, p, com_palavra), **_distancia_pedido(c, p, pos_pub)} for p in c.get("pedidos") or []]
    simpli = com_simpli(c, peds)
    mot = nome_motorista(c)
    mid = (r.get("saida") or {}).get("mid")
    fase = "chegou" if r.get("chegada") else ("rua" if r.get("saida") or simpli else "aguardando")
    return {"numero": c["numero"], "data_iso": c.get("data_iso"), "placa": c.get("placa"), "transportadora": c.get("transportadora"),
            "fonte": c.get("fonte") or "mapa", "conc": c.get("conc") or None, "data_entrega": c.get("data_entrega") or "",
            "placa_editada": bool(c.get("placa_editada")), "placa_concierge": c.get("placa_concierge") or "",
            "placa_conferir": c.get("placa_conferir") or None,
            "motorista": mot, "palavra_ligada": palavra_ligada(mid) if mid else None, "status": c.get("status"), "fase": fase,
            "saida": r.get("saida"), "chegada": r.get("chegada"), "pos": pos_pub, "sinal": sinal_pub(c.get("placa")) if r.get("saida") and not r.get("chegada") else None,
            "trilha": [t[:3] for t in r.get("trilha") or []], "pedidos": peds,
            "cont": {"total": len(peds), "entregue": sum(1 for p in peds if p["desfecho"] == "entregue"),
                     "retorno": sum(1 for p in peds if p["desfecho"] == "retorno"), "parcial": sum(1 for p in peds if p["desfecho"] == "parcial"),
                     "pendente": sum(1 for p in peds if not p["desfecho"]),
                     "chegou": sum(1 for p in peds if not p["desfecho"] and p.get("chegou")),
                     "sem_baixa_erp": sum(1 for p in peds if p["desfecho"] in ("entregue", "parcial") and not p["baixa_erp"] and p.get("fonte") != "simpli"),
                     "simpli": simpli,
                     "sistemica": sum(1 for p in peds if p.get("sistemica") and p["desfecho"] == "entregue"),
                     "sistemica_validar": sum(1 for p in peds if p.get("sistemica") and not p["sistemica"].get("validada") and p["desfecho"] == "entregue"),
                     "liberacoes": sum(1 for p in peds if (p["liberacao"] or {}).get("status") == "pendente"),
                     "pecas_esperadas": sum(p["retorno_esperado"] for p in peds), "pecas_recebidas": sum(p["retorno_recebido"] for p in peds),
                     "chats_abertos": sum(1 for p in peds if p["chat"]["aberto"]), "chats_nao_lidos": sum(p["chat"]["nao_lidas"] for p in peds)}}


@painel_api.get("/ao-vivo")
def rota_ao_vivo(request: Request, data: str = ""):
    rk_exigir(request, ["aovivo"], 1, "Ver o painel ao vivo")
    geral = data == "geral"   # [v8.16] Conversas › Geral: hoje + toda carga com conversa nos últimos dias
    dia = qld.hoje() if geral else qld.iso_ok(data, qld.hoje())
    com_palavra = rk_nivel(request, "aovivo") >= 1
    chave = (dia, geral, com_palavra, VERSAO[0], rsp.VERSAO[0], (rsp.MEM.get("simpli", {}).get(dia) or {}).get("lida_em", ""))
    gu = AV_CACHE.get(chave)
    cache = "guardado"
    if not (gu and time.time() - gu[0] < AV_TTL):
        try:
            baixas_sistemicas()   # [v8.40] não espera o vigia se alguém está olhando
        except Exception as ex:  # noqa: BLE001
            print(f"[routerking] baixa sistêmica: {ex}")
        lista = _lista_ao_vivo(dia, com_palavra, geral)
        gu = (time.time(), lista, json.dumps(lista, ensure_ascii=False, default=str, separators=(",", ":")))
        for k in [k for k in AV_CACHE if time.time() - AV_CACHE[k][0] >= AV_TTL or k[3:] != chave[3:]]:
            AV_CACHE.pop(k, None)
        AV_CACHE[chave] = gu
        cache = "novo"
    # [v8.16] o pedaço grande (as cargas) já vai pronto em JSON; só o cabeçalho é montado por pessoa
    cab = _resp_ao_vivo(request, dia, gu[1])
    cab.pop("cargas", None)
    cab["geral"] = geral
    corpo = json.dumps(cab, ensure_ascii=False, default=str, separators=(",", ":"))[:-1] + ',"cargas":' + gu[2] + "}"
    return Response(corpo, media_type="application/json", headers={"X-RK-Cache": cache, "Cache-Control": "no-store"})


# [v8.15] o Ao vivo é a rota mais pedida (Ao vivo a cada 20 s, Conversas a cada 8 s, Transportadora, várias pessoas):
#   o cálculo fica guardado por alguns segundos e é refeito na hora quando qualquer carga é gravada.
AV_CACHE: dict = {}
AV_TTL = 8


DIAS_GERAL = 7


def _lista_ao_vivo(dia: str, com_palavra: bool, geral: bool = False) -> list:
    desde_geral = (datetime.fromisoformat(dia) - timedelta(days=DIAS_GERAL)).strftime("%Y-%m-%d")
    with TRAVA:
        qld._carregar()
        cs = []
        for c in rk_todas():
            r = c.get("rua") or {}
            if geral and not c.get("avulsa") and (c.get("data_iso") or "") >= desde_geral and any(
                    (x or {}).get("atendimentos") for x in (r.get("chats") or {}).values()):
                cs.append(c)   # Geral: carga com conversa nos últimos dias entra mesmo fora da base de hoje
                continue
            if c.get("avulsa") or not base_do_dia(c, dia):
                continue   # entrada avulsa no Retorno não sai para a rua · Concierge: só a base de ontem/hoje
            ativa = c.get("status") in STATUS_RUA and not r.get("chegada") and (c.get("data_iso") or "") >= (
                datetime.fromisoformat(dia) - timedelta(days=DIAS_APP)).strftime("%Y-%m-%d")
            do_dia = any(str((x or {}).get("em", ""))[:10] == dia for x in (r.get("saida"), r.get("chegada"))) or (c.get("data_iso") == dia)
            if (dia == qld.hoje() and ativa) or do_dia:
                if garantir_palavras(c) | garantir_links(c):
                    rk_gravar(c)
                if c.get("fonte") == "concierge" and any(p.get("endereco") for p in c.get("pedidos") or []):
                    pedir_geo(c)   # [v8.22] endereço completo do Concierge → ponto de entrega no mapa (em segundo plano, 1/s)
                cs.append(c)
        return [_carga_viva(c, com_palavra) for c in sorted(cs, key=lambda x: (x.get("data_iso") or "", x.get("numero") or ""))]


def _resp_ao_vivo(request: Request, dia: str, lista: list) -> dict:
    soma = lambda k: sum(x["cont"][k] for x in lista)
    q = qld.quem(request)
    return {"data": dia, "servidor": agora(), "pode_tratar": rk_nivel(request, "aovivo") >= 2, "km_laranja": km_faixas()[0], "km_vermelho": km_faixas()[1],
            "eu": {"por": q["por"], "email": str(q.get("email") or "").lower()}, "motivos": motivos_chat(), "motivo_frota": FROTA_MOTIVO,
            "kpi": {"na_rua": sum(1 for x in lista if x["fase"] == "rua"), "aguardando_saida": sum(1 for x in lista if x["fase"] == "aguardando"),
                    "chegaram": sum(1 for x in lista if x["fase"] == "chegou"), "entregues": soma("entregue"), "retornos": soma("retorno") + soma("parcial"),
                    "pendentes": soma("pendente"), "sem_baixa_erp": soma("sem_baixa_erp"), "liberacoes": soma("liberacoes"),
                    "sistemica": soma("sistemica"), "sistemica_validar": soma("sistemica_validar"),
                    "pecas_a_receber": max(0, soma("pecas_esperadas") - soma("pecas_recebidas")),
                    "chats_abertos": soma("chats_abertos"), "chats_nao_lidos": soma("chats_nao_lidos")},
            "cargas": lista}


# ══════════════════════════════════════════════════════════════════════════
# [v5.5] CHAT motorista ↔ frota (Ao vivo), por cliente da carga. Fica gravado na carga.
#   rua.chats[pv] = {"atual": id|None, "atendimentos": [{id, motivo, aberto_em, mid, nome,
#                    msgs:[{de: motorista|frota|sistema, nome, txt, em}], lido_frota, lido_motorista,
#                    fechado_em, fechado_por}]}
# ══════════════════════════════════════════════════════════════════════════
def motivos_chat() -> list:
    return list(app_cfg()["cfg"].get("motivos_chat") or MOTIVOS_CHAT)


def _chats(c: dict, p: dict) -> dict:
    r = rua(c)
    return r.setdefault("chats", {}).setdefault(chave_pv(p.get("pv")), {"atual": None, "atendimentos": []})


FROTA_MOTIVO = "Contato da frota"   # [v6.5] quando o atendente chama o motorista sem um motivo da lista


def motivo_do_chat(c: dict, p: dict) -> str:
    """O motivo escolhido no chat deste cliente (o atual ou o último) — vale para o Retorno/Parcial sem perguntar de novo.
    [v6.5] Conversa que a FROTA abriu sem motivo da lista ("Contato da frota") não vira motivo de retorno."""
    ch = ((c.get("rua") or {}).get("chats") or {}).get(chave_pv(p.get("pv"))) or {}
    ats = [a for a in ch.get("atendimentos") or [] if a.get("motivo") != FROTA_MOTIVO]
    return str(ats[-1].get("motivo") or "") if ats else ""


def _chat_atual(ch: dict) -> Optional[dict]:
    return next((a for a in ch["atendimentos"] if a["id"] == ch.get("atual")), None) if ch.get("atual") else None


def chat_minutos() -> int:
    return int(app_cfg()["cfg"].get("chat_minutos") or CHAT_MINUTOS)


def _restante(a: dict) -> Optional[int]:
    """Segundos até o fim do prazo do atendimento (negativo = estourou). Contado no servidor (o relógio do celular não manda)."""
    if not a or a.get("fechado_em") or not a.get("prazo_ts"):
        return None
    return int(float(a["prazo_ts"]) - time.time())


def _a_pub(a: Optional[dict]) -> Optional[dict]:
    return {**a, "restante_seg": _restante(a)} if a else None


# [v6.5] PRESENÇA — quem da frota está com a conversa aberta AGORA (memória; a tela renova a cada poucos segundos).
#   Mais de uma pessoa pode abrir a mesma conversa; as outras veem "X já está tratando este caso".
PRESENCA: dict = {}          # "carga|pv" → {email: {"por": nome, "t": time}}
PRESENCA_SEG = 25            # sem renovar por 25 s = saiu da conversa


def _pres_chave(numero, pv) -> str:
    return f"{numero}|{chave_pv(pv)}"


def presenca_marcar(numero, pv, q: dict, sair: bool = False) -> None:
    k = _pres_chave(numero, pv)
    em = str(q.get("email") or q.get("por") or "").lower()
    if not em:
        return
    if sair:
        (PRESENCA.get(k) or {}).pop(em, None)
    else:
        PRESENCA.setdefault(k, {})[em] = {"por": q.get("por") or em, "t": time.time()}


def presentes(numero, pv) -> list:
    k = _pres_chave(numero, pv)
    lim = time.time() - PRESENCA_SEG
    d = PRESENCA.get(k) or {}
    for em in [e for e, v in d.items() if v["t"] < lim]:
        d.pop(em, None)
    return [{"email": e, "por": v["por"]} for e, v in sorted(d.items(), key=lambda x: x[1]["t"])]


def _assumir(a: dict, q: dict) -> None:
    """[v6.5] A 1ª pessoa da frota que responde (ou que chama o motorista) fica como responsável pelo caso."""
    if a is not None and not a.get("assumido"):
        a["assumido"] = {"por": q.get("por"), "email": str(q.get("email") or "").lower(), "em": agora()}


def _ult(a: dict) -> dict:
    m = next((x for x in reversed(a.get("msgs") or []) if x.get("de") != "sistema"), None) or ((a.get("msgs") or [None])[-1]) or {}
    return {"ult_txt": ("📷 Foto" if m.get("foto") and (m.get("txt") or "") in ("", "📷 Foto") else str(m.get("txt") or ""))[:120],
            "ult_de": m.get("de") or "", "ult_nome": m.get("nome") or ""}


def _chat_resumo(c: dict, p: dict, lado: str) -> dict:
    ch = ((c.get("rua") or {}).get("chats") or {}).get(chave_pv(p.get("pv"))) or {"atual": None, "atendimentos": []}
    a = _chat_atual(ch)
    extra = {}
    if lado == "frota":   # [v6.5] prévia da última mensagem, responsável e quem está na conversa agora (tela estilo WhatsApp)
        extra = {"presenca": presentes(c.get("numero"), p.get("pv"))}
    if not a:
        ats = ch.get("atendimentos") or []
        if lado == "frota" and ats:
            u = ats[-1]
            extra.update(_ult(u), ult_em=(u["msgs"][-1]["em"] if u.get("msgs") else u.get("aberto_em")), ult_motivo=u.get("motivo"),
                         fechado_em=u.get("fechado_em"), fechado_por=u.get("fechado_por"), assumido=u.get("assumido"))
        return {"aberto": False, "motivo": "", "nao_lidas": 0, "ult_em": "", "atendimentos": len(ats), **extra}
    outro = "motorista" if lado == "frota" else "frota"
    lidas = int(a.get(f"lido_{lado}") or 0)
    if lado == "frota":
        extra.update(_ult(a), assumido=a.get("assumido"), aberto_por=a.get("aberto_por") or "motorista")
    return {"aberto": True, "motivo": a.get("motivo"), "ult_em": (a["msgs"][-1]["em"] if a["msgs"] else a.get("aberto_em")),
            "restante_seg": _restante(a), "prazo_min": a.get("prazo_min"),
            "nao_lidas": sum(1 for m in a["msgs"][lidas:] if m.get("de") == outro), "atendimentos": len(ch["atendimentos"]), **extra}


def _chat_pub(ch: dict, lado: str) -> dict:
    a = _chat_atual(ch)
    if a:
        a[f"lido_{lado}"] = len(a["msgs"])
    return {"atual": _a_pub(a), "atendimentos": ch["atendimentos"]}


def _msg(a: dict, de: str, nome: str, txt: str, foto: str = "") -> None:
    a["msgs"].append({"de": de, "nome": nome, "txt": txt[:500], "em": agora(), **({"foto": foto} if foto else {})})
    a["msgs"] = a["msgs"][-CHAT_MAX_MSGS:]


def _carga_chat_motorista(s: dict, numero: str) -> dict:
    c = rk_carga(numero)
    if norm_placa(c.get("placa")) != s["placa"]:
        raise HTTPException(404, "Esta carga não é da sua placa.")
    if c.get("status") not in STATUS_RUA:
        raise HTTPException(409, "Esta carga não está mais com você.")
    return c


@api.get("/foto/{fid}")
def rota_foto_app(fid: str, request: Request):
    """[v6.1] Foto do chat no app: só de carga da placa logada."""
    s = sessao(request)
    if not re.fullmatch(r"[0-9a-f]{16}", fid):
        raise HTTPException(404, "Foto não encontrada.")
    d = _fs_get(COL_FOTOS, fid)
    if not d:
        raise HTTPException(404, "Foto não encontrada.")
    try:
        c = rk_carga(d.get("carga"))
    except Exception:
        raise HTTPException(404, "Foto não encontrada.")
    if norm_placa(c.get("placa")) != s["placa"]:
        raise HTTPException(404, "Foto não encontrada.")
    return Response(base64.b64decode(d["b64"]), media_type=f"image/{d.get('tipo') or 'jpeg'}", headers={"Cache-Control": "private, max-age=86400"})


class ChatIn(BaseModel):
    motivo: Optional[str] = ""
    iniciar: Optional[bool] = False   # [v6.5] a frota chama o motorista (abre o atendimento pelo PQI)
    texto: Optional[str] = ""
    foto: Optional[str] = ""   # [v6.1] foto da câmera (com marca d'água), data URL


@api.get("/cargas/{numero}/pedido/{pv}/chat")
def rota_chat_app(numero: str, pv: str, request: Request):
    s = sessao(request)
    with TRAVA:
        c = _carga_chat_motorista(s, numero)
        ch = _chats(c, _ped_da_carga(c, pv))
        a = _chat_atual(ch)
        mudou = bool(a and a.get("lido_motorista") != len(a["msgs"]))
        out = {"atual": _chat_pub(ch, "motorista")["atual"], "motivos": motivos_chat()}
        if mudou:
            rk_gravar(c)
        return out


@api.post("/cargas/{numero}/pedido/{pv}/chat")
def rota_chat_app_enviar(numero: str, pv: str, payload: ChatIn, request: Request):
    """1ª vez: escolhe o motivo e abre o atendimento com a frota. Depois: manda mensagem."""
    s = sessao(request)
    txt = str(payload.texto or "").strip()
    with TRAVA:
        c = _carga_chat_motorista(s, numero)
        p = _ped_da_carga(c, pv)
        ch = _chats(c, p)
        a = _chat_atual(ch)
        if not a:
            motivo = str(payload.motivo or "").strip()
            if motivo not in motivos_chat():
                raise HTTPException(400, "Escolha o motivo para falar com a frota.")
            a = {"id": uuid.uuid4().hex[:8], "motivo": motivo, "aberto_em": agora(), "mid": s["mid"], "nome": s["nome"], "placa": s["placa"],
                 "msgs": [], "lido_frota": 0, "lido_motorista": 0, "fechado_em": None, "fechado_por": None,
                 "prazo_min": chat_minutos(), "prazo_ts": time.time() + chat_minutos() * 60}
            _msg(a, "sistema", "", f"{s['nome']} abriu o chat: {motivo}")
            ch["atendimentos"].append(a)
            ch["atual"] = a["id"]
            _hist(c, s, "chat com a frota aberto", f"PV {p.get('pv')} · {p.get('nome')} · {motivo}")
        if payload.foto:
            _msg(a, "motorista", s["nome"], txt or "📷 Foto", _salvar_foto(payload.foto, c["numero"], p.get("pv")))
        elif txt:
            _msg(a, "motorista", s["nome"], txt)
        a["lido_motorista"] = len(a["msgs"])
        rk_gravar(c)
        return {"atual": _a_pub(a), "motivos": motivos_chat()}


def _dados_cliente(c: dict, p: dict) -> dict:
    """Tudo do cliente para a frota: endereço, nota, peças, retirada, observações do Mapa e o que aconteceu na rua."""
    r = rua(c)
    k = chave_pv(p.get("pv"))
    return {"carga": c["numero"], "placa": c.get("placa"), "motorista": nome_motorista(c),
            "transportadora": c.get("transportadora"), "palavra": palavra_efetiva(c, k),
            "palavra_original": r["palavras"].get(k, ""), "vizinho": (r["pedidos"].get(k) or {}).get("vizinho"), "link": link_do_pedido(c, p),
            **{x: p.get(x) for x in ("seq", "tipo", "pv", "nf", "serie", "cliente", "nome", "telefone", "endereco", "compl", "bairro", "cidade", "cep",
                                     "despesas", "troca", "pv_retira", "nf_troca", "protocolo", "obs")},
            "itens": [{"desc": it.get("desc"), "sku": it.get("sku"), "qtd": int(it.get("qtd") or 0)} for it in p.get("entregar") or []],
            "retirar": [{"desc": it.get("desc"), "qtd": int(it.get("qtd") or 0)} for it in p.get("col2") or []],
            "evento": _ev_pub(c, p, True), "cotacao": qld.cotacao(p), "data_mapa": c.get("data_mapa"), "data_iso": c.get("data_iso"),
            "saida": r.get("saida"), "chegada": r.get("chegada"), "trocas_placa": c.get("trocas_placa") or [],
            "corrigidos": (r["pedidos"].get(k) or {}).get("corrigidos") or [],
            "retorno_itens": [x for x in (c.get("retorno") or {}).get("itens") or [] if chave_pv(x.get("pv")) == k],
            "historico": [h for h in c.get("historico") or [] if str(p.get("pv")) in str(h.get("det") or "") or k in str(h.get("det") or "")],
            **_completar_simpli(c, p)}


def _completar_simpli(c: dict, p: dict) -> dict:
    """[v8.10] Carga do Concierge não traz rua/número/CEP nem código do cliente: o SimpliRoute traz (só leitura)."""
    if p.get("endereco"):
        return {}
    v = rsp.visita_do_pedido(c, p)
    if not v:
        return {}
    out = {"endereco": v["endereco"], "cep": v["cep"], "simpli": {"status": v["status"], "em": v["em"], "motivo": v["motivo"]}}
    if not p.get("cliente"):
        out["cliente"] = v["cod_cliente"]
    if v["bairro"] and not p.get("bairro"):
        out["bairro"] = v["bairro"]
    ev = _ev_pub(c, p, True)
    if not ev.get("desfecho") and v["desfecho"]:
        out["evento"] = {**ev, "desfecho": v["desfecho"], "fonte": "simpli", "em": v["em"], "por": "SimpliRoute", "motivo": v["motivo"]}
    return out


@painel_api.get("/cargas/{numero}/pedido/{pv}")
def rota_cliente(numero: str, pv: str, request: Request, presenca: int = 1):
    """Ao vivo: o cliente completo + o chat com o motorista (abrir marca as mensagens como lidas pela frota)."""
    rk_exigir(request, ["aovivo"], 1, "Ver o cliente")
    with TRAVA:
        c = rk_carga(numero)
        p = _ped_da_carga(c, pv)
        ch = _chats(c, p)
        a = _chat_atual(ch)
        mudou = bool(a and a.get("lido_frota") != len(a["msgs"]))
        q = qld.quem(request)
        if presenca:   # o PDF do caso lê sem "entrar" na conversa
            presenca_marcar(c["numero"], p.get("pv"), q)   # [v6.5] quem abriu a conversa aparece para os outros atendentes
        out = {**_dados_cliente(c, p), "chat": _chat_pub(ch, "frota"), "pode_tratar": rk_nivel(request, "aovivo") >= 2,
               "motivos": motivos_chat(), "motivo_frota": FROTA_MOTIVO, "na_rua": c.get("status") in STATUS_RUA,
               "presenca": presentes(c["numero"], p.get("pv")), "eu": {"por": q["por"], "email": str(q.get("email") or "").lower()}}
        if mudou:
            rk_gravar(c)
        return out


class PresencaIn(BaseModel):
    sair: Optional[bool] = False


@painel_api.post("/cargas/{numero}/pedido/{pv}/presenca")
def rota_presenca(numero: str, pv: str, payload: PresencaIn, request: Request):
    """[v6.5] A tela da conversa avisa que entrou/continua (a cada poucos segundos) ou que saiu."""
    rk_exigir(request, ["aovivo"], 1, "Ver o cliente")
    presenca_marcar(numero, pv, qld.quem(request), bool(payload.sair))
    return {"presenca": presentes(numero, pv)}


@painel_api.post("/cargas/{numero}/pedido/{pv}/chat")
def rota_chat_frota(numero: str, pv: str, payload: ChatIn, request: Request):
    rk_exigir(request, ["aovivo"], 2, "Responder o motorista")
    q = qld.quem(request)
    txt = str(payload.texto or "").strip()
    if not txt:
        raise HTTPException(400, "Mensagem vazia.")
    with TRAVA:
        c = rk_carga(numero)
        p = _ped_da_carga(c, pv)
        ch = _chats(c, p)
        a = _chat_atual(ch)
        if not a and not payload.iniciar:
            raise HTTPException(409, "O motorista não tem chat aberto para este cliente.")
        if not a:   # [v6.5] a frota chama o motorista, dentro do cliente
            if c.get("status") not in STATUS_RUA:
                raise HTTPException(409, "Esta carga não está com o motorista (o app só mostra cargas validadas na rua).")
            motivo = str(payload.motivo or "").strip() or FROTA_MOTIVO
            if motivo != FROTA_MOTIVO and motivo not in motivos_chat():
                raise HTTPException(400, "Motivo inválido.")
            r = rua(c)
            a = {"id": uuid.uuid4().hex[:8], "motivo": motivo, "aberto_em": agora(), "mid": (r.get("saida") or {}).get("mid"),
                 "nome": (r.get("saida") or {}).get("nome") or c.get("motorista") or "", "placa": c.get("placa"), "aberto_por": "frota",
                 "msgs": [], "lido_frota": 0, "lido_motorista": 0, "fechado_em": None, "fechado_por": None,
                 "prazo_min": chat_minutos(), "prazo_ts": time.time() + chat_minutos() * 60}
            _msg(a, "sistema", "", f"{q['por']} (frota) abriu o chat: {motivo}")
            ch["atendimentos"].append(a)
            ch["atual"] = a["id"]
            qld.hist(c, q, "frota chamou o motorista no chat", f"PV {p.get('pv')} · {p.get('nome')} · {motivo}")
        _assumir(a, q)
        presenca_marcar(c["numero"], p.get("pv"), q)
        _msg(a, "frota", q["por"], txt)
        a["lido_frota"] = len(a["msgs"])
        rk_gravar(c)
        return _chat_pub(ch, "frota")


@painel_api.post("/cargas/{numero}/pedido/{pv}/chat/encerrar")
def rota_chat_encerrar(numero: str, pv: str, payload: ChatIn, request: Request):
    rk_exigir(request, ["aovivo"], 2, "Encerrar o atendimento")
    q = qld.quem(request)
    with TRAVA:
        c = rk_carga(numero)
        p = _ped_da_carga(c, pv)
        ch = _chats(c, p)
        a = _chat_atual(ch)
        if not a:
            raise HTTPException(409, "Não há atendimento aberto.")
        nota = str(payload.texto or "").strip()
        _msg(a, "sistema", "", f"{q['por']} encerrou o atendimento" + (f": {nota}" if nota else "."))
        a.update(fechado_em=agora(), fechado_por=q["por"], lido_frota=len(a["msgs"]))
        ch["atual"] = None
        qld.hist(c, q, "chat com o motorista encerrado", f"PV {p.get('pv')} · {p.get('nome')} · {a.get('motivo')} · {len(a['msgs'])} mensagem(ns)")
        rk_gravar(c)
        return _chat_pub(ch, "frota")


class ValidaPalavra(BaseModel):
    acao: str            # aceitar | reabrir
    nota: Optional[str] = ""


@painel_api.put("/cargas/{numero}/validar-palavra/{pv}")
def rota_validar_palavra(numero: str, pv: str, payload: ValidaPalavra, request: Request):
    """[v5.10] Entrega feita SEM SINAL com a palavra errada: a frota aceita (vale a entrega) ou reabre (o motorista registra de novo)."""
    rk_exigir(request, ["aovivo"], 2, "Validar entrega sem palavra")
    q = qld.quem(request)
    with TRAVA:
        c = rk_carga(numero)
        p = _ped_da_carga(c, pv)
        ev = rua(c)["pedidos"].get(chave_pv(p.get("pv"))) or {}
        v = ev.get("validar_palavra") or {}
        if v.get("status") != "pendente":
            raise HTTPException(409, "Não há palavra para validar neste pedido.")
        if payload.acao == "aceitar":
            v.update(status="aceita", por=q["por"], decidido_em=agora(), nota=str(payload.nota or "")[:200])
            ev["palavra_ok"] = False
            ev["liberacao"] = {"status": "liberada", "pedido_em": v.get("em"), "pedido_por": "app (sem sinal)", "decidido_por": q["por"],
                               "decidido_em": agora(), "nota": "entrega sem sinal validada pela frota" + (f": {payload.nota}" if payload.nota else "")}
            qld.hist(c, q, "entrega sem sinal VALIDADA pela frota", f"PV {p.get('pv')} · {p.get('nome')} · palavra digitada: {v.get('digitada') or '—'}")
        elif payload.acao == "reabrir":
            v.update(status="reaberta", por=q["por"], decidido_em=agora(), nota=str(payload.nota or "")[:200])
            ant = {kk: ev.get(kk) for kk in ("desfecho", "motivo", "em", "por")}
            _tirar_retorno_do_app(c, p)
            for kk in ("cid", "desfecho", "motivo", "linhas", "obs", "foto", "em", "mid", "por", "lat", "lng", "palavra_ok", "validar_palavra", "offline_em"):
                ev.pop(kk, None)
            ev.setdefault("corrigidos", []).append({**ant, "desfeito_em": agora(), "pelo_pcl": q["por"], "nota": "palavra não conferiu (sem sinal)"})
            qld.hist(c, q, "entrega sem sinal REABERTA pela frota", f"PV {p.get('pv')} · {p.get('nome')} · palavra digitada: {v.get('digitada') or '—'}")
        else:
            raise HTTPException(400, "Ação inválida.")
        rk_gravar(c)
        return {"ok": True, "status": v.get("status")}


@painel_api.put("/cargas/{numero}/placa")
def rota_trocar_placa_rk(numero: str, payload: qld.TrocaPlaca, request: Request):
    rk_exigir(request, ["aovivo"], 2, "Trocar a placa da carga")
    return trocar_placa_rk(numero, payload.placa, payload.motorista or "", payload.motivo or "", qld.quem(request))


def ligar_motorista_placa(nome: str, pl: str, por: str) -> None:
    """[v8.8] Nome informado (transportadora ou PQI) vira motorista do app naquela placa (palavra desligada)."""
    nome = str(nome or "").strip()[:120]
    if not nome or len(pl) < 3:
        return
    A = app_cfg()
    m = next((m for m in A["motoristas"].values() if norm(m.get("nome")) == norm(nome)), None)
    if m:
        if pl in (m.get("placas") or []) and m.get("ativo", True):
            return
        m["placas"] = sorted(set(m.get("placas") or []) | {pl})
        m["ativo"] = True
    else:
        A["motoristas"]["m" + uuid.uuid4().hex[:8]] = {"nome": nome, "placas": [pl], "palavra": False, "ativo": True, "em": agora(), "por": por}
    app_salvar()


def trocar_placa_rk(numero: str, placa: str, motorista: str, motivo: str, q: dict, conferir_nova: bool = False) -> dict:
    """Placa e motorista da carga — vale para a carga do Concierge e para a da Qualidade.
    [v8.10] conferir_nova (portal da transportadora): placa que não está no cadastro é aceita e fica para CONFERÊNCIA no PQI."""
    pl = norm_placa(placa)
    with TRAVA:
        nova = conferir_nova and len(pl) >= 5 and pl not in placas_conhecidas()
        r = _trocar_placa_rk(numero, pl, motorista, motivo, q)
        c = rk_carga(numero)
        if nova:
            c["placa_conferir"] = {"placa": pl, "motorista": r.get("motorista") or motorista, "por": q["por"], "em": agora()}
        else:
            c.pop("placa_conferir", None)
        rk_gravar(c)
        return {**r, "conferir": bool(nova)}


@painel_api.put("/cargas/{numero}/placa/conferida")
def rota_placa_conferida(numero: str, request: Request):
    """[v8.10] O PQI confere a placa nova que a transportadora digitou (fica no cadastro de placas do app)."""
    rk_exigir(request, ["aovivo", "motoristas"], 2, "Conferir placa")
    q = qld.quem(request)
    with TRAVA:
        c = rk_carga(numero)
        pc = c.pop("placa_conferir", None)
        if not pc:
            raise HTTPException(409, "Não há placa para conferir nesta carga.")
        qld.hist(c, q, "placa conferida", f"{pc.get('placa')} ({pc.get('motorista') or 'sem motorista'}) informada por {pc.get('por')}")
        rk_gravar(c)
        return {"ok": True, "placa": pc.get("placa")}


def _trocar_placa_rk(numero: str, pl: str, motorista: str, motivo: str, q: dict) -> dict:
    with TRAVA:
        c = rk_carga(numero)
        if c.get("fonte") != "concierge":
            r = qld.trocar_placa(numero, qld.TrocaPlaca(placa=pl, motorista=motorista, motivo=motivo), q)
            ligar_motorista_placa(motorista, pl, q["por"])
            return r
        if len(pl) < 5:
            raise HTTPException(400, "Placa inválida.")
        r = rua(c)
        if r.get("chegada"):
            raise HTTPException(409, "O motorista já registrou a chegada no CD. Não dá para trocar a placa.")
        de, mot_ant = c.get("placa") or "", (r.get("saida") or {}).get("nome") or c.get("motorista") or ""
        mot = str(motorista or "").strip()[:120] or (mot_ant if pl == de else "")
        if pl == de and mot == (c.get("motorista") or ""):
            raise HTTPException(400, "Nada mudou.")
        feitos = sum(1 for v in (r.get("pedidos") or {}).values() if (v or {}).get("desfecho"))
        c.setdefault("trocas_placa", []).append({"em": agora(), "por": q["por"], "email": q.get("email", ""), "de": de, "para": pl,
                                                 "motorista_de": mot_ant, "motorista_para": mot, "motivo": str(motivo or "")[:300]})
        c["placa"], c["motorista"], c["placa_editada"] = pl, mot, True
        if pl != de and r.get("saida"):
            r["saida"] = None
            r["gps"] = None
        qld.hist(c, q, "placa/motorista ajustados", f"{de or '—'} ({mot_ant or 'sem motorista'}) → {pl} ({mot or 'sem motorista'})"
                 + (f" · {str(motivo).strip()[:200]}" if str(motivo or "").strip() else ""))
        rk_gravar(c)
        ligar_motorista_placa(mot, pl, q["por"])
        return {"ok": True, "numero": c["numero"], "placa": pl, "motorista": mot, "registrados_antes": feitos,
                "pendentes": max(0, len(c.get("pedidos") or []) - feitos)}


@painel_api.post("/cargas/{numero}/pedido/{pv}/sistemica")
def rota_validar_sistemica(numero: str, pv: str, request: Request):
    """[v8.40] Confirma a baixa sistêmica como ENTREGUE. Para mudar o resultado, use ✎ Corrigir (também valida)."""
    rk_exigir(request, ["aovivo"], 2, "Validar a baixa sistêmica")
    q = qld.quem(request)
    with TRAVA:
        c = rk_carga(numero)
        p = _ped_da_carga(c, pv)
        ev = rua(c)["pedidos"].get(chave_pv(p.get("pv"))) or {}
        if not ev.get("sistemica") or ev.get("desfecho") != "entregue":
            raise HTTPException(409, "Este pedido não está com baixa sistêmica.")
        if not ev["sistemica"].get("validada"):
            ev["sistemica"]["validada"] = {"em": agora(), "por": q["por"], "resultado": "entregue", "confirmou": True}
            qld.hist(c, q, "baixa sistêmica confirmada", f"PV {p.get('pv')} · {p.get('nome')} · ENTREGUE")
            rk_gravar(c)
        return {"ok": True, "sistemica": ev["sistemica"]}


@painel_api.get("/sistemicas")
def rota_sistemicas(request: Request, de: str = "", ate: str = ""):
    """[v8.40] Relatório das baixas sistêmicas: cada uma e o resumo por placa, motorista e transportadora."""
    rk_exigir(request, ["aovivo", "historico"], 1, "Ver as baixas sistêmicas")
    ate = qld.iso_ok(ate, qld.hoje())
    de = qld.iso_ok(de, (datetime.fromisoformat(ate) - timedelta(days=30)).strftime("%Y-%m-%d"))
    itens = []
    with TRAVA:
        for c in rk_todas():
            for p in c.get("pedidos") or []:
                ev = ((c.get("rua") or {}).get("pedidos") or {}).get(chave_pv(p.get("pv"))) or {}
                sm = ev.get("sistemica")
                if not sm or not de <= str(sm.get("em") or "")[:10] <= ate:
                    continue
                v = sm.get("validada") or {}
                itens.append({"carga": c["numero"], "pv": p.get("pv"), "nome": p.get("nome"), "bairro": p.get("bairro"), "cidade": p.get("cidade"),
                              "placa": sm.get("placa") or c.get("placa"), "motorista": sm.get("motorista") or nome_motorista(c),
                              "transportadora": sm.get("transportadora") or c.get("transportadora") or "", "em": sm.get("em"),
                              "chegou_em": sm.get("chegou_em"), "apos_min": sm.get("apos_min"), "permanencia_min": sm.get("permanencia_min"),
                              "situacao": ("confirmada" if v.get("confirmou") else f"corrigida → {v.get('resultado')}") if v else "a validar",
                              "validada_por": v.get("por") or "", "desfecho_atual": ev.get("desfecho") or "pendente"})
    itens.sort(key=lambda x: x["em"] or "", reverse=True)

    def resumo(chave):
        out = {}
        for x in itens:
            r = out.setdefault(x[chave] or "—", {"nome": x[chave] or "—", "total": 0, "a_validar": 0, "confirmadas": 0, "corrigidas": 0})
            r["total"] += 1
            r["a_validar" if x["situacao"] == "a validar" else "confirmadas" if x["situacao"] == "confirmada" else "corrigidas"] += 1
        return sorted(out.values(), key=lambda r: -r["total"])
    return {"de": de, "ate": ate, "total": len(itens), "a_validar": sum(1 for x in itens if x["situacao"] == "a validar"), "itens": itens,
            "por_placa": resumo("placa"), "por_motorista": resumo("motorista"), "por_transportadora": resumo("transportadora")}


class DesfechoPQI(BaseModel):
    desfecho: str                 # entregue | retorno | parcial | pendente
    motivo: Optional[str] = ""
    obs: Optional[str] = ""
    pendencia: Optional[dict] = None   # [v8.13] {tipo, combinado, data} → abre pendência no portal da transportadora


@painel_api.put("/cargas/{numero}/pedido/{pv}/desfecho")
def rota_desfecho_pqi(numero: str, pv: str, payload: DesfechoPQI, request: Request):
    """[v8.8] O app do motorista é a 1ª fonte da verdade; quem tem acesso ao PQI corrige (fica registrado quem e o que era)."""
    rk_exigir(request, ["aovivo"], 2, "Corrigir a entrega")
    q = qld.quem(request)
    novo = payload.desfecho if payload.desfecho in ("entregue", "retorno", "parcial", "pendente") else None
    if not novo:
        raise HTTPException(400, "Escolha entregue, retorno, parcial ou pendente.")
    if novo in ("retorno", "parcial") and not str(payload.motivo or "").strip():
        raise HTTPException(400, "Retorno e parcial pedem o motivo.")
    pend = payload.pendencia if isinstance(payload.pendencia, dict) else None
    if pend is not None:
        import ocorrencias as oco
        if not str(pend.get("combinado") or "").strip():
            raise HTTPException(400, "Escreva o que a transportadora precisa fazer na pendência.")
        transp = oco.transp_de(rk_carga(numero).get("transportadora"))
        if not transp:
            raise HTTPException(400, "Esta carga não tem transportadora com acesso ao portal — a pendência não tem para quem ir.")
    with TRAVA:
        c = rk_carga(numero)
        p = _ped_da_carga(c, pv)
        k = chave_pv(p.get("pv"))
        ev = rua(c)["pedidos"].setdefault(k, {})
        if ev.get("baixa_erp") and novo != ev.get("desfecho"):
            raise HTTPException(409, "Este pedido já tem baixa no ERP. Desmarque a baixa antes de mudar a entrega.")
        ant = {x: ev.get(x) for x in ("desfecho", "motivo", "em", "por", "fonte")}
        if ant["desfecho"] in ("retorno", "parcial"):
            _tirar_retorno_do_app(c, p)
        if ant["desfecho"]:
            ev.setdefault("corrigidos", []).append({**ant, "corrigido_em": agora(), "corrigido_por": q["por"]})
        if ev.get("sistemica") and not ev["sistemica"].get("validada"):   # [v8.40] corrigir = validar com outro resultado
            ev["sistemica"]["validada"] = {"em": agora(), "por": q["por"], "resultado": novo, "confirmou": novo == "entregue"}
        if novo == "pendente":
            for x in ("desfecho", "motivo", "obs", "em", "por", "fonte", "linhas"):
                ev.pop(x, None)
        else:
            ev.update(desfecho=novo, motivo=str(payload.motivo or "").strip()[:200], obs=str(payload.obs or "").strip()[:500],
                      em=agora(), por=f"{q['por']} (PQI)", fonte="pqi")
        qld.hist(c, q, "entrega corrigida no PQI", f"PV {p.get('pv')} · {ant['desfecho'] or 'pendente'} → {novo}"
                 + (f" · {payload.motivo}" if payload.motivo else ""))
        rk_gravar(c)
        carga_info = {"carga": c["numero"], "transportadora": transp if pend is not None else "", "placa": c.get("placa"),
                      "motorista": nome_motorista(c),
                      "pedido": p.get("pv"), "cliente": p.get("nome"), "telefone": p.get("telefone"), "bairro": p.get("bairro")}
    oc = None
    if pend is not None:   # [v8.13] a correção pode (ou não) virar pendência no portal da transportadora — fora da trava das cargas
        import ocorrencias as oco
        with oco.TRAVA:
            de_para = f"{ant['desfecho'] or 'sem registro'} → {novo}"
            oc = oco.nova({**carga_info, "tipo": pend.get("tipo") if pend.get("tipo") in oco.TIPOS else "baixa_errada",
                           "combinado": str(pend.get("combinado") or "").strip(), "data_combinada": pend.get("data") or "",
                           "origem": "solto", "chave": f"corr:{numero}:{p.get('pv')}:{agora()}"}, "king", q["por"])
            oco.hist(oc, "king", q["por"], "Gerada na correção da entrega", f"PV {p.get('pv')} · {de_para}"
                     + (f" · {payload.motivo}" if payload.motivo else ""))
            oco.gravar(oc)
        with TRAVA:
            c = rk_carga(numero)
            ev = rua(c)["pedidos"].setdefault(k, {})
            if ev.get("corrigidos"):
                ev["corrigidos"][-1]["pendencia"] = oc["id"]
            ev["pendencia"] = oc["id"]
            rk_gravar(c)
    return {"ok": True, "pv": p.get("pv"), "desfecho": "" if novo == "pendente" else novo, "pendencia": oc["id"] if oc else ""}


class Decisao(BaseModel):
    acao: str                     # liberar | negar
    nota: Optional[str] = ""


@painel_api.put("/cargas/{numero}/liberacao/{pv}")
def rota_decidir(numero: str, pv: str, payload: Decisao, request: Request):
    rk_exigir(request, ["aovivo"], 2, "Liberar entrega sem palavra")
    q = qld.quem(request)
    if payload.acao not in ("liberar", "negar"):
        raise HTTPException(400, "Ação inválida.")
    with TRAVA:
        c = rk_carga(numero)
        qld.etapa_pessoa(c, "pcl", q)   # cada etapa por uma pessoa (o admin faz todas)
        p = _ped_da_carga(c, pv)
        ev = rua(c)["pedidos"].get(chave_pv(p.get("pv"))) or {}
        lib = ev.get("liberacao")
        if ev.get("desfecho"):
            raise HTTPException(409, "Este pedido já tem registro do motorista.")
        if not lib or lib.get("status") != "pendente":
            if payload.acao != "liberar":
                raise HTTPException(409, "Não há pedido de liberação aberto para este pedido.")
            # [v5.7] o PCL libera antes do motorista pedir (ex.: cliente avisou que não recebeu a palavra)
            lib = rua(c)["pedidos"].setdefault(chave_pv(p.get("pv")), {})["liberacao"] = {
                "status": "pendente", "pedido_em": agora(), "pedido_por": f"PCL ({q['por']})", "motivo": "liberado direto pelo PCL"}
        lib.update(status="liberada" if payload.acao == "liberar" else "negada", decidido_por=q["por"], decidido_email=q["email"],
                   decidido_em=agora(), nota=str(payload.nota or "")[:300])
        qld.hist(c, q, f"entrega sem palavra {'LIBERADA' if payload.acao == 'liberar' else 'negada'}", f"PV {p.get('pv')} · {payload.nota or ''}")
        rk_gravar(c)
        return _ev_pub(c, p, True)


class Baixa(BaseModel):
    feito: bool = True
    nota: Optional[str] = ""


@painel_api.put("/cargas/{numero}/baixa-erp/{pv}")
def rota_baixa_erp(numero: str, pv: str, payload: Baixa, request: Request):
    """O PCL lançou a baixa da entrega no Protheus (manual): fica marcado aqui."""
    rk_exigir(request, ["aovivo"], 2, "Marcar baixa no ERP")
    q = qld.quem(request)
    with TRAVA:
        c = rk_carga(numero)
        qld.etapa_pessoa(c, "pcl", q)   # cada etapa por uma pessoa (o admin faz todas)
        p = _ped_da_carga(c, pv)
        ev = rua(c)["pedidos"].get(chave_pv(p.get("pv")))
        if not ev or ev.get("desfecho") not in ("entregue", "parcial"):
            raise HTTPException(409, "Só pedido entregue (ou parcial) recebe baixa de entrega.")
        ev["baixa_erp"] = {"em": agora(), "por": q["por"], "email": q["email"], "nota": str(payload.nota or "")[:200]} if payload.feito else None
        qld.hist(c, q, "baixa da entrega no ERP" if payload.feito else "baixa no ERP desmarcada", f"PV {p.get('pv')}")
        rk_gravar(c)
        return _ev_pub(c, p, True)


class Correcao(BaseModel):
    nota: str


@painel_api.post("/cargas/{numero}/pedido/{pv}/reabrir")
def rota_pcl_reabrir(numero: str, pv: str, payload: Correcao, request: Request):
    """PCL apaga o registro do motorista (ex.: tocou errado) para ele registrar de novo."""
    rk_exigir(request, ["aovivo"], 3, "Reabrir registro do motorista")
    q = qld.quem(request)
    if not str(payload.nota or "").strip():
        raise HTTPException(400, "Diga o motivo.")
    with TRAVA:
        c = rk_carga(numero)
        qld.etapa_pessoa(c, "pcl", q)   # cada etapa por uma pessoa (o admin faz todas)
        p = _ped_da_carga(c, pv)
        ev = rua(c)["pedidos"].get(chave_pv(p.get("pv"))) or {}
        if not ev.get("desfecho"):
            raise HTTPException(404, "Não há registro para reabrir.")
        ant = {k: ev.get(k) for k in ("desfecho", "motivo", "em", "por")}
        _tirar_retorno_do_app(c, p)
        for k in ("cid", "desfecho", "motivo", "linhas", "obs", "foto", "em", "mid", "por", "lat", "lng", "palavra_ok", "baixa_erp"):
            ev.pop(k, None)
        ev.setdefault("corrigidos", []).append({**ant, "desfeito_em": agora(), "pelo_pcl": q["por"], "nota": payload.nota[:300]})
        qld.hist(c, q, "registro do motorista reaberto", f"PV {p.get('pv')} · era {ant['desfecho']} · {payload.nota}")
        rk_gravar(c)
        return _ev_pub(c, p, True)


@painel_api.get("/foto/{fid}")
def rota_foto(fid: str, request: Request):
    rk_exigir(request, ["aovivo", "historico"], 1, "Ver foto")
    return _foto(fid)


# ══════════════════════════════════════════════════════════════════════════
# [v5.9] HISTÓRICO DE ENTREGAS — todos os clientes do período, o que aconteceu e as conversas
# ══════════════════════════════════════════════════════════════════════════
@painel_api.get("/historico")
def rota_historico(request: Request, de: str = "", ate: str = "", busca: str = ""):
    rk_exigir(request, ["historico"], 1, "Ver o histórico de entregas")
    ate = qld.iso_ok(ate, qld.hoje())
    de = qld.iso_ok(de, (datetime.fromisoformat(ate) - timedelta(days=6)).strftime("%Y-%m-%d"))
    termo = norm(busca)
    out = []
    with TRAVA:
        tem = set()
        for c in qld.no_periodo(de, ate) + [x for x in rsp.cargas_rk().values() if de <= (x.get("data_iso") or "") <= ate]:
            if c.get("avulsa") or _n(c.get("numero")) in tem:
                continue
            tem.add(_n(c.get("numero")))
            r = c.get("rua") or {}
            mot = nome_motorista(c)
            for p in c.get("pedidos") or []:
                if termo and termo not in norm(" ".join(str(x or "") for x in (c["numero"], c.get("placa"), mot, p.get("pv"), p.get("nome"),
                                                                                 p.get("cliente"), p.get("nf"), p.get("bairro"), p.get("cidade")))):
                    continue
                ev = (r.get("pedidos") or {}).get(chave_pv(p.get("pv"))) or {}
                ch = (r.get("chats") or {}).get(chave_pv(p.get("pv"))) or {}
                out.append({"carga": c["numero"], "data_iso": c.get("data_iso"), "placa": c.get("placa"), "motorista": mot,
                            "pv": p.get("pv"), "nome": p.get("nome"), "cliente": p.get("cliente"), "nf": p.get("nf"),
                            "bairro": p.get("bairro"), "cidade": p.get("cidade"), "desfecho": ev.get("desfecho") or "", "motivo": ev.get("motivo") or "",
                            "em": ev.get("em") or "", "por": ev.get("por") or "", "foto": bool(ev.get("foto")), "palavra_ok": ev.get("palavra_ok"),
                            "chats": len(ch.get("atendimentos") or []), "chat_aberto": bool(ch.get("atual")),
                            "motivos_chat": [a.get("motivo") for a in ch.get("atendimentos") or []], "baixa_erp": bool(ev.get("baixa_erp")),
                            "status_carga": c.get("status"), "cotacao": qld.cotacao(p)})
    out.sort(key=lambda x: (x["data_iso"] or "", x["carga"], x["em"] or ""), reverse=True)
    return {"de": de, "ate": ate, "total": len(out), "itens": out[:2000]}


@painel_api.get("/palavras")
def rota_palavras(request: Request, data: str = ""):
    """Palavra de cada pedido das cargas do dia — para o ERP do Desenvolvimento (via ponte) avisar o cliente."""
    rk_exigir(request, ["aovivo"], 1, "Ver palavras da entrega")
    dia = qld.iso_ok(data, qld.hoje())
    out = []
    with TRAVA:
        for c in qld.no_periodo(dia, dia) + [x for x in rk_todas() if x.get("status") in STATUS_RUA and not (x.get("rua") or {}).get("chegada") and base_do_dia(x, dia)]:
            if garantir_palavras(c) | garantir_links(c):
                rk_gravar(c)
            base = url_publica(request)
            mids = {m for m, v in app_cfg()["motoristas"].items() if norm_placa(c.get("placa")) in (v.get("placas") or [])}
            for p in c.get("pedidos") or []:
                out.append({"carga": c["numero"], "data_iso": c.get("data_iso"), "placa": c.get("placa"), "pv": p.get("pv"), "cliente": p.get("cliente"),
                            "nome": p.get("nome"), "bairro": p.get("bairro"), "palavra": palavra_efetiva(c, chave_pv(p.get("pv"))),
                            "exigida": any(palavra_ligada(m) for m in mids),
                            "vizinho": bool((rua(c)["pedidos"].get(chave_pv(p.get("pv"))) or {}).get("vizinho")),
                            "link": f"{base}/entrega/{link_do_pedido(c, p)}" if link_do_pedido(c, p) else ""})   # [v6.6]
    vistos, unicos = set(), []
    for x in out:
        if (x["carga"], x["pv"]) not in vistos:
            vistos.add((x["carga"], x["pv"]))
            unicos.append(x)
    return unicos


# ── Motoristas e app ──────────────────────────────────────────────────────
@painel_api.get("/motoristas")
def rota_motoristas(request: Request):
    rk_exigir(request, ["motoristas", "aovivo"], 1, "Ver motoristas")
    with TRAVA:
        if semear_motoristas():
            app_salvar()
        A = app_cfg()
        bloq = {b["valor"]: b["ate"] for b in seg.bloqueios_ativos() if b["chave"].startswith("placa:")}
        placas = []
        for pl, v in sorted(placas_conhecidas().items()):
            reg = A["placas"].get(pl) or {}
            placas.append({"placa": pl, "cadastro": v.get("motorista") or "", "transportadora": v.get("transportadora") or "", "acesso": "sem" if not reg else ("inicial" if reg.get("trocar") else "propria"),
                           "ultimo_acesso": reg.get("ultimo_acesso") or "", "bloqueada": bool(bloq.get(f"placa:{pl}") or bloq.get(pl)),
                           "senha_por": reg.get("senha_por") or "", "senha_em": reg.get("senha_em") or ""})
        mots = sorted([{"id": k, **{x: m.get(x) for x in ("nome", "placas", "palavra", "ativo", "em", "por")}} for k, m in A["motoristas"].items()],
                      key=lambda m: (not m.get("ativo", True), m["nome"]))
        return {"motoristas": mots, "placas": placas, "app_url": "/motorista/", "tentativas_login": LOGIN_LOG[:20],
                "senha_inicial": SENHA_INICIAL if rk_nivel(request, "motoristas") >= 3 else "",
                "cfg": {**A["cfg"], "raio_chegada_m": raio_chegada(), "km_laranja": km_faixas()[0], "km_vermelho": km_faixas()[1], "cliente_mapa": app_cfg()["cfg"].get("cliente_mapa", True),
                "baixa_sistemica": baixa_sistemica_ligada(), "baixa_sistemica_min": baixa_sistemica_min(), "permanencia_min": permanencia_min()},
                "pode_editar": rk_nivel(request, "motoristas") >= 3}


class MotoristaIn(BaseModel):
    nome: str
    placas: list = []
    palavra: Optional[bool] = None
    ativo: Optional[bool] = None


def _limpa_placas(lst) -> list:
    return sorted({norm_placa(p) for p in lst or [] if len(norm_placa(p)) >= 5})


@painel_api.post("/motoristas")
def rota_motorista_novo(payload: MotoristaIn, request: Request):
    rk_exigir(request, "motoristas", 3, "Cadastrar motorista")
    q = qld.quem(request)
    nome = re.sub(r"\s+", " ", payload.nome).strip()[:120]
    if len(nome) < 3:
        raise HTTPException(400, "Escreva o nome do motorista.")
    with TRAVA:
        A = app_cfg()
        if any(norm(m.get("nome")) == norm(nome) for m in A["motoristas"].values()):
            raise HTTPException(409, "Já existe um motorista com esse nome.")
        mid = "m" + uuid.uuid4().hex[:8]
        A["motoristas"][mid] = {"nome": nome, "placas": _limpa_placas(payload.placas), "palavra": bool(payload.palavra), "ativo": True,
                                "em": agora(), "por": q["por"]}
        app_salvar()
        return {"id": mid, **A["motoristas"][mid]}


@painel_api.delete("/motoristas/{mid}")
def rota_motorista_excluir(mid: str, request: Request):
    """[v5.6] Exclui o motorista (o celular dele sai). Só volta se a placa aparecer de novo num PDF importado."""
    rk_exigir(request, "motoristas", 4, "Excluir motorista")
    q = qld.quem(request)
    with TRAVA:
        A = app_cfg()
        m = A["motoristas"].pop(mid, None)
        if not m:
            raise HTTPException(404, "Motorista não encontrado.")
        exc = A.setdefault("excluidos", {})
        for pl in m.get("placas") or []:
            exc[f"{norm(m.get('nome'))}|{pl}"] = {"nome": m.get("nome"), "placa": pl, "em": agora(), "por": q["por"]}
        app_salvar()
        return {"ok": True, "excluido": m.get("nome"), "placas": m.get("placas") or []}


@painel_api.put("/motoristas/{mid}")
def rota_motorista_editar(mid: str, payload: MotoristaIn, request: Request):
    rk_exigir(request, "motoristas", 3, "Editar motorista")
    q = qld.quem(request)
    with TRAVA:
        A = app_cfg()
        m = A["motoristas"].get(mid)
        if not m:
            raise HTTPException(404, "Motorista não encontrado.")
        antes = bool(m.get("palavra"))
        nome = re.sub(r"\s+", " ", payload.nome).strip()[:120]
        if len(nome) >= 3:
            m["nome"] = nome
        m["placas"] = _limpa_placas(payload.placas)
        if payload.palavra is not None:
            m["palavra"] = bool(payload.palavra)
        if payload.ativo is not None:
            m["ativo"] = bool(payload.ativo)
        m.setdefault("historico", []).append({"em": agora(), "por": q["por"], "palavra": m.get("palavra"), "ativo": m.get("ativo"),
                                             "placas": m["placas"]})
        m["historico"] = m["historico"][-50:]
        if antes != bool(m.get("palavra")):
            m["palavra_mudou_em"], m["palavra_mudou_por"] = agora(), q["por"]
        app_salvar()
        return {"id": mid, **{k: v for k, v in m.items() if k != "historico"}}


@painel_api.post("/placas/{placa}/resetar")
def rota_resetar(placa: str, request: Request):
    """Senha da placa volta para a inicial (troca obrigatória no próximo acesso) e derruba quem estiver logado."""
    rk_exigir(request, "motoristas", 3, "Resetar senha da placa")
    q = qld.quem(request)
    pl = norm_placa(placa)
    with TRAVA:
        A = app_cfg()
        reg = A["placas"].get(pl) or {}
        A["placas"][pl] = {**reg, "hash": seg.gerar_hash(SENHA_INICIAL), "trocar": True, "versao": int(reg.get("versao", 0)) + 1,
                           "reset_em": agora(), "reset_por": q["por"]}
        app_salvar()
    seg.limpar_falhas(f"placa:{pl}")
    return {"ok": True, "placa": pl}


class CfgIn(BaseModel):
    tentativas: Optional[int] = None
    chat_minutos: Optional[int] = None
    raio_chegada_m: Optional[int] = None      # [v8.20] regras do app como no WROUTER
    km_laranja: Optional[float] = None
    km_vermelho: Optional[float] = None
    cliente_mapa: Optional[bool] = None
    cotacao: Optional[dict] = None   # [v5.11] {"ufs_locais": ["SP"], "enderecos": [{"rua", "numero"}]}
    motivos_chat: Optional[list] = None
    baixa_sistemica: Optional[bool] = None       # [v8.40]
    baixa_sistemica_min: Optional[int] = None


@painel_api.put("/cfg")
def rota_cfg(payload: CfgIn, request: Request):
    rk_exigir(request, "motoristas", 3, "Mudar a configuração do app")
    if payload.tentativas is not None and not 3 <= payload.tentativas <= 10:
        raise HTTPException(400, "Tentativas entre 3 e 10.")
    if payload.chat_minutos is not None and not 1 <= payload.chat_minutos <= 120:
        raise HTTPException(400, "Prazo do atendimento entre 1 e 120 minutos.")
    if payload.raio_chegada_m is not None and not 50 <= payload.raio_chegada_m <= 2000:
        raise HTTPException(400, "Raio do 'Chegou no cliente' entre 50 e 2000 m.")
    if payload.baixa_sistemica_min is not None and not 15 <= payload.baixa_sistemica_min <= 480:
        raise HTTPException(400, "Baixa sistêmica entre 15 e 480 minutos depois do CHEGOU.")
    lar = payload.km_laranja if payload.km_laranja is not None else None
    ver = payload.km_vermelho if payload.km_vermelho is not None else None
    if lar is not None or ver is not None:
        l0, v0 = km_faixas()
        lar, ver = (lar if lar is not None else l0), (ver if ver is not None else v0)
        if not (0.1 <= ver < lar <= 100):
            raise HTTPException(400, "Distâncias: o 'bem perto' (vermelho) precisa ser menor que o 'se aproximando' (laranja), entre 0,1 e 100 km.")
    cot = None
    if payload.cotacao is not None:
        ufs = sorted({str(u).strip().upper()[:2] for u in payload.cotacao.get("ufs_locais") or [] if re.fullmatch(r"[A-Za-z]{2}", str(u).strip())})
        if not ufs:
            raise HTTPException(400, "Informe pelo menos uma UF de entrega direta (ex.: SP).")
        ends = []
        for e in payload.cotacao.get("enderecos") or []:
            rua = re.sub(r"\s+", " ", str((e or {}).get("rua") or "")).strip()[:120]
            num = re.sub(r"\D", "", str((e or {}).get("numero") or ""))[:8]
            if rua and qld.palavras_rua(rua):
                ends.append({"rua": rua.upper(), "numero": num})
        cot = {"ufs_locais": ufs, "enderecos": ends[:50]}
    mot = None
    if payload.motivos_chat is not None:
        mot = []
        for m in payload.motivos_chat:
            m = str(m or "").strip()[:60]
            if m and m.lower() not in [x.lower() for x in mot]:
                mot.append(m)
        if not mot:
            raise HTTPException(400, "Deixe pelo menos um motivo para o chat.")
    with TRAVA:
        if payload.tentativas is not None:
            app_cfg()["cfg"]["tentativas"] = int(payload.tentativas)
        if mot is not None:
            app_cfg()["cfg"]["motivos_chat"] = mot[:20]
        if payload.chat_minutos is not None:
            app_cfg()["cfg"]["chat_minutos"] = int(payload.chat_minutos)
        if cot is not None:
            app_cfg()["cfg"]["cotacao"] = cot
        if payload.raio_chegada_m is not None:
            app_cfg()["cfg"]["raio_chegada_m"] = int(payload.raio_chegada_m)
        if payload.baixa_sistemica is not None:
            app_cfg()["cfg"]["baixa_sistemica"] = bool(payload.baixa_sistemica)
        if payload.baixa_sistemica_min is not None:
            app_cfg()["cfg"]["baixa_sistemica_min"] = int(payload.baixa_sistemica_min)
        if payload.cliente_mapa is not None:
            app_cfg()["cfg"]["cliente_mapa"] = bool(payload.cliente_mapa)
        if lar is not None:
            app_cfg()["cfg"]["km_laranja"], app_cfg()["cfg"]["km_vermelho"] = round(float(lar), 2), round(float(ver), 2)
        app_salvar()
        return {**app_cfg()["cfg"], "raio_chegada_m": raio_chegada(), "km_laranja": km_faixas()[0], "km_vermelho": km_faixas()[1], "cliente_mapa": app_cfg()["cfg"].get("cliente_mapa", True),
                "baixa_sistemica": baixa_sistemica_ligada(), "baixa_sistemica_min": baixa_sistemica_min(), "permanencia_min": permanencia_min()}


class SenhaPlaca(BaseModel):
    senha: str
    trocar: Optional[bool] = False


@painel_api.put("/placas/{placa}/senha")
def rota_senha_placa(placa: str, payload: SenhaPlaca, request: Request):
    """[v8.20] O PQI define a senha da placa (como "Editar" do WROUTER). O celular logado sai e entra com a senha nova."""
    rk_exigir(request, "motoristas", 3, "Editar a senha da placa")
    q = qld.quem(request)
    pl = norm_placa(placa)
    senha = str(payload.senha or "")
    if len(pl) < 3:
        raise HTTPException(400, "Placa inválida.")
    if len(senha) < 6 or senha.strip() != senha:
        raise HTTPException(400, "A senha precisa de pelo menos 6 caracteres, sem espaço no começo ou no fim.")
    with TRAVA:
        A = app_cfg()
        reg = A["placas"].get(pl) or {}
        A["placas"][pl] = {**reg, "hash": seg.gerar_hash(senha), "trocar": bool(payload.trocar), "versao": int(reg.get("versao", 0)) + 1,
                           "senha_em": agora(), "senha_por": q["por"]}
        app_salvar()
    seg.limpar_falhas(f"placa:{pl}")
    return {"ok": True, "placa": pl, "trocar": bool(payload.trocar)}
