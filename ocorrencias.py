"""
ocorrencias.py — ROUTERKING · OCORRÊNCIAS (homologação) e PORTAL DA TRANSPORTADORA  [v8.6]

O problema que resolve
  Os combinados de entrega (reentrega, descumprimento, troca de motorista, recado do cliente) viviam
  no papel do motorista, no e-mail e na cabeça de alguém — e só voltavam quando dava errado de novo.
  Aqui cada combinado vira UMA ocorrência que a King e a transportadora enxergam ao mesmo tempo.

Ciclo
  notificada → ciente (a transportadora confirma que vai executar; ela NÃO pode recusar)
             → cumprida | descumprida  (só a King fecha: CX, ou validação do cliente pela conversa do ticket)
  Descumprida gera uma NOVA ocorrência ligada à anterior (reincidência = "descumprimento do descumprimento").
  Descumprimento, por ora, é só indicador (sem glosa).

Por onde os casos entram (UMA porta só)
  · POST /api/ocorrencias-receber  — máquina → PQI, com a chave RK_CHAVE_RECEBER no cabeçalho X-Chave.
    Hoje quem chama é a coleta (raspagem do Concierge, abaixo). Quando virar recurso do Concierge,
    o próprio Concierge chama a MESMA porta e nada muda aqui. Idempotente pela "chave" do caso.
  · "+ Caso solto" na aba Ocorrências (descoberto por acaso).
  · A transportadora sinaliza pelo portal (descumprimento ou baixa errada, já sugerindo a nova data).

Coleta do Concierge (raspagem, homologação)
  Liga sozinha só se existirem CONCIERGE_EMAIL e CONCIERGE_SENHA no Render (usuário de serviço, só leitura).
  A cada RK_COLETA_MIN minutos (padrão 30) lê Ativo › Cargas do dia (hoje e ontem): carga em "No chão" →
  cada pedido vira uma ocorrência de reentrega pela porta de cima. A data combinada é o próximo dia útil
  depois do aviso (a mesma que o Concierge sugere) e fica marcada "data sugerida — confira".

Portal da transportadora (/transportadora)
  Login próprio (cookie pqi_transp — não abre nada do PQI). Usuários de teste: kyodai e itiban.
  Senha inicial = RK_TRANSP_SENHA_INICIAL (padrão Mudar123), troca obrigatória no 1º acesso.
  Ela vê SÓ as ocorrências dela: dá ciente, troca motorista/placa, sinaliza descumprimento/baixa errada
  e manda recado para a King.

Firestore
  rk_ocorrencias/<id>                 uma ocorrência por documento
  qld_cadastros/rk_transportadoras    usuários do portal (hash da senha) e o que cada nome de transportadora casa
"""
import html as _html
import http.cookiejar
import os
import re
import secrets
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

import qualidade as qld
import seguranca as seg

MODULO_RK = "routerking"
ABA = "ocorrencias"
COL = "rk_ocorrencias"
DOC_TRANSP = "rk_transportadoras"
COOKIE = "pqi_transp"
DURACAO_SESSAO = 7 * 86400
SENHA_INICIAL = os.environ.get("RK_TRANSP_SENHA_INICIAL") or "Mudar123"
CHAVE_RECEBER = os.environ.get("RK_CHAVE_RECEBER") or ""
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

TIPOS = {"reentrega": "Reentrega combinada", "descumprimento": "Descumprimento", "baixa_errada": "Baixa errada no app",
         "troca_motorista": "Troca de carga/motorista", "info_cliente": "Recado do cliente", "outro": "Outro"}
STATUS = ("notificada", "ciente", "validada", "cumprida", "descumprida")
ABERTOS = ("notificada", "ciente", "validada")    # [v8.25] validada = a transportadora informou ENTREGUE; falta a King concluir
# [v8.25] GOVERNANÇA: cada ocorrência cai em UMA fase só — a soma das fases é sempre o total (100%)
FASES = ("aguardando", "confirmada", "validada", "vencida", "cumprida", "descumprida")
ORIGENS = ("ativo", "solto", "transportadora", "concierge")

# usuários do portal criados na 1ª leitura (senha inicial + troca obrigatória). "casa": pedaços do nome no ERP.
TRANSP_PADRAO = {"kyodai": {"nome": "KYODAI", "casa": ["KYODAI"]},
                 "itiban": {"nome": "ITIBAN", "casa": ["ITIBAN"]}}

painel_api = APIRouter(prefix="/api/routerking/ocorrencias")   # PQI (login do PQI + aba Ocorrências do RouterKing)
portal_api = APIRouter(prefix="/api/transportadora")            # portal da transportadora (login próprio)
receber_api = APIRouter()                                       # máquina → PQI (chave)

ROTAS_PUBLICAS = {"/transportadora", "/transportadora/", "/api/ocorrencias-receber"}
PREFIXO_PUBLICO = "/api/transportadora/"

TRAVA = threading.RLock()
MEM: dict = {"ocs": None}           # id → ocorrência (carregadas uma vez; toda gravação atualiza aqui também)
CFG: dict = {"dados": None}


def ligar(app) -> None:
    app.include_router(painel_api)
    app.include_router(portal_api)
    app.include_router(receber_api)
    pagina = lambda: FileResponse(os.path.join(BASE_DIR, "transportadora.html"), media_type="text/html", headers={"Cache-Control": "no-cache"})
    app.add_api_route("/transportadora/", pagina, methods=["GET", "HEAD"], include_in_schema=False)
    app.add_api_route("/transportadora", lambda: RedirectResponse("/transportadora/", status_code=307), methods=["GET", "HEAD"], include_in_schema=False)
    iniciar_coleta()


# ══════════════════════════════════════════════════════════════════════════
# Persistência (trocável nos testes)
# ══════════════════════════════════════════════════════════════════════════
def _fs_get(col: str, doc_id: str) -> Optional[dict]:
    return qld._fs_get(col, doc_id)


def _fs_set(col: str, doc_id: str, dados: dict) -> None:
    qld._fs_set(col, doc_id, dados)


def _fs_listar(col: str) -> list:
    return [d.to_dict() for d in qld.db.get_db().collection(col).stream(timeout=qld.db.TIMEOUT_FS)]


def ocs() -> dict:
    if MEM["ocs"] is None:
        MEM["ocs"] = {o["id"]: o for o in _fs_listar(COL) if o.get("id")}
    return MEM["ocs"]


def gravar(o: dict) -> None:
    o["atualizada_em"] = agora()
    _fs_set(COL, o["id"], o)
    ocs()[o["id"]] = o


def cfg() -> dict:
    if CFG["dados"] is None:
        d = _fs_get(qld.COL_CAD, DOC_TRANSP) or {}
        usuarios = d.get("usuarios") or {}
        mudou = False
        for u, info in TRANSP_PADRAO.items():
            if u not in usuarios:
                usuarios[u] = {**info, "hash": seg.gerar_hash(SENHA_INICIAL), "trocar": True, "versao": 1, "em": agora()}
                mudou = True
        CFG["dados"] = {"usuarios": usuarios, "pessoas": d.get("pessoas") or {}}   # [v8.26] pessoas = um acesso por pessoa da transportadora
        if mudou:
            cfg_salvar()
    return CFG["dados"]


def pessoas() -> dict:
    return cfg().setdefault("pessoas", {})


def login_pessoa(x) -> str:
    """[v8.26] Login de pessoa: e-mail ou usuário (minúsculo, sem espaço)."""
    x = str(x or "").strip().lower()
    return x if re.fullmatch(r"[a-z0-9._@+-]{3,80}", x) else ""


def transps_pessoa(p: dict) -> list:
    """[v8.27] Transportadoras de um acesso (uma ou mais)."""
    us = cfg()["usuarios"]
    lst = [t for t in (p.get("transportadoras") or [p.get("transportadora")]) if t in us]
    return list(dict.fromkeys(lst))


def quem_transp(s: dict, transp: str = "") -> str:
    """Nome que vai na linha do tempo: a pessoa + a transportadora DAQUELE caso."""
    if s.get("pessoa"):
        return f"{s['pessoa_nome']} ({nome_transp(transp or s['usuario'])})"
    return s["nome"]


def cfg_salvar() -> None:
    _fs_set(qld.COL_CAD, DOC_TRANSP, cfg())


# ══════════════════════════════════════════════════════════════════════════
# Utilitários
# ══════════════════════════════════════════════════════════════════════════
def agora() -> str:
    return datetime.now().isoformat(timespec="seconds")


def hoje() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def sem(s) -> str:
    s = unicodedata.normalize("NFD", str(s or ""))
    return re.sub(r"\s+", " ", "".join(c for c in s if unicodedata.category(c) != "Mn")).strip().upper()


def data_ok(s) -> str:
    """Aceita AAAA-MM-DD ou DD/MM/AAAA; devolve AAAA-MM-DD ou ''."""
    s = str(s or "").strip()
    m = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", s)
    if m:
        s = f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        return ""


def proximo_dia_util(iso: str) -> str:
    d = date.fromisoformat(iso) + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.isoformat()


def transp_de(nome) -> str:
    """Nome da transportadora no ERP/Concierge ('TRANSPORTADORA ITIBAN LTDA') → chave do portal ('itiban') ou ''."""
    n = sem(nome)
    for u, info in cfg()["usuarios"].items():
        if any(sem(x) in n for x in info.get("casa") or [info.get("nome") or u]):
            return u
    return ""


def nome_transp(chave: str) -> str:
    return (cfg()["usuarios"].get(chave) or {}).get("nome") or (chave or "").upper() or "Sem transportadora"


def hist(o: dict, lado: str, por: str, acao: str, det: str = "") -> None:
    o.setdefault("historico", []).append({"em": agora(), "lado": lado, "por": por, "acao": acao, "det": str(det or "")[:600]})
    if lado == "transp" and o.get("posicionamento"):   # [v8.32] respondeu: o pedido de posicionamento foi atendido
        o["posicionamento"]["respondido_em"] = agora()


def nova(dados: dict, lado: str, por: str) -> dict:
    tipo = dados.get("tipo") if dados.get("tipo") in TIPOS else "outro"
    o = {"id": "o" + uuid.uuid4().hex[:12], "criada_em": agora(), "criada_por": por, "lado_criou": lado,
         "origem": dados.get("origem") if dados.get("origem") in ORIGENS else "solto", "chave": str(dados.get("chave") or "")[:120],
         "tipo": tipo, "pedido": str(dados.get("pedido") or "").strip()[:20], "carga": str(dados.get("carga") or "").strip()[:20],
         "cliente": str(dados.get("cliente") or "").strip()[:120], "codigo_cliente": str(dados.get("codigo_cliente") or "").strip()[:20],
         "telefone": re.sub(r"\D", "", str(dados.get("telefone") or ""))[:15], "bairro": str(dados.get("bairro") or "").strip()[:120],
         "transportadora": dados.get("transportadora") or transp_de(dados.get("transportadora_nome")),
         "motorista": str(dados.get("motorista") or "").strip()[:120], "placa": qld.norm_placa(dados.get("placa")),
         "combinado": str(dados.get("combinado") or "").strip()[:1000], "data_combinada": data_ok(dados.get("data_combinada")),
         "data_sugerida": bool(dados.get("data_sugerida")), "status": "notificada", "anterior": dados.get("anterior") or "",
         "reincidencia": int(dados.get("reincidencia") or 0), "historico": []}
    hist(o, lado, por, "Abriu", f"{TIPOS[tipo]}{' · ' + o['combinado'] if o['combinado'] else ''}")
    return o


def data_br(iso: str) -> str:
    return f"{iso[8:10]}/{iso[5:7]}/{iso[:4]}" if iso and len(iso) >= 10 else str(iso or "")


def vencida(o: dict) -> bool:
    if (o.get("alinhamento") or {}).get("status") == "aguardando":
        return False   # [v8.14] ainda sem data: o cliente está alinhando com o atendimento
    return o["status"] in ("notificada", "ciente") and bool(o.get("data_combinada")) and o["data_combinada"] < hoje()


def fase(o: dict) -> str:
    """[v8.25] Fase única da governança (a soma de todas dá o total)."""
    st = o.get("status")
    if st in ("cumprida", "descumprida", "validada"):
        return st
    if vencida(o):
        return "vencida"
    return "confirmada" if st == "ciente" else "aguardando"


def respondida(o: dict) -> bool:
    """A transportadora deu retorno (ciente ou entregue)."""
    return bool(o.get("ciente_em") or o.get("validada_em")) or o.get("status") in ("ciente", "validada")


def aplicar_alinhamento(oid: str, al: dict) -> bool:
    """[v8.14] Data REAL lida do ticket do Concierge → ocorrência (só muda se mudou; fica no histórico)."""
    with TRAVA:
        o = ocs().get(oid)
        if not o:
            return False
        ant = o.get("alinhamento") or {}
        novo = {k: al.get(k) or "" for k in ("status", "data", "origem", "sugerida", "ticket")}
        if all(ant.get(k) == novo[k] for k in novo):
            return False
        novo["lido_em"] = agora()
        o["alinhamento"] = novo
        if novo["status"] == "combinada" and novo["data"]:
            if o.get("data_combinada") != novo["data"] or o.get("data_sugerida"):
                hist(o, "king", "Concierge", "Data combinada", f"{data_br(novo['data'])} · {novo['origem']} · ticket #{novo['ticket']}")
            o["data_combinada"], o["data_sugerida"] = novo["data"], False
        elif novo["status"] == "aguardando":
            if ant.get("status") != "aguardando":
                hist(o, "king", "Concierge", "Aguardando alinhamento", f"o cliente pediu para falar com a equipe · ticket #{novo['ticket']}")
            o["data_sugerida"] = True
        gravar(o)
        return True


def publica(o: dict) -> dict:
    p = {k: v for k, v in o.items()}
    p["tipo_nome"] = TIPOS.get(o["tipo"], o["tipo"])
    p["transportadora_nome"] = nome_transp(o.get("transportadora"))
    p["vencida"] = vencida(o)
    p["fase"] = fase(o)
    return p


def _achar(oid: str) -> dict:
    o = ocs().get(oid)
    if not o:
        raise HTTPException(404, "Ocorrência não encontrada.")
    return o


# ══════════════════════════════════════════════════════════════════════════
# Painéis (pendências King × terceiro · realinhados do dia · ranking)
# ══════════════════════════════════════════════════════════════════════════
def resumo(lista: list) -> dict:
    h, amanha = hoje(), proximo_dia_util(hoje())
    abertas = [o for o in lista if o["status"] in ABERTOS]
    rank: dict = {}
    for o in lista:
        for eixo, chave in (("transportadora", nome_transp(o.get("transportadora"))), ("motorista", o.get("motorista") or o.get("placa") or "—"),
                            ("tipo", TIPOS.get(o["tipo"], o["tipo"]))):
            r = rank.setdefault(eixo, {}).setdefault(chave, {"nome": chave, "total": 0, "descumpridas": 0, "reincidencias": 0, "abertas": 0})
            r["total"] += 1
            r["descumpridas"] += o["status"] == "descumprida" or o["tipo"] in ("descumprimento", "baixa_errada")
            r["reincidencias"] += o.get("reincidencia", 0) > 0
            r["abertas"] += o["status"] in ABERTOS
    ordena = lambda d: sorted(d.values(), key=lambda r: (-(r["descumpridas"] + r["reincidencias"]), -r["total"], r["nome"]))
    return {"hoje": h, "amanha": amanha,
            "aguardando_ciente": sum(o["status"] == "notificada" for o in lista),
            "em_execucao": sum(o["status"] == "ciente" for o in lista),
            "vencidas": sum(vencida(o) for o in lista),
            "cumpridas": sum(o["status"] == "cumprida" for o in lista),
            "descumpridas": sum(o["status"] == "descumprida" for o in lista),
            "abertas": len(abertas),
            "governanca": governanca(lista), "dias": dias(lista),
            "realinhados_hoje": sorted((publica(o) for o in abertas if o.get("data_combinada") == h), key=lambda x: x["pedido"]),
            "realinhados_amanha": sorted((publica(o) for o in abertas if o.get("data_combinada") == amanha), key=lambda x: x["pedido"]),
            "ranking": {k: ordena(v) for k, v in rank.items()}}


def governanca(lista: list) -> dict:
    g = {f: 0 for f in FASES}
    for o in lista:
        g[fase(o)] += 1
    g["total"] = len(lista)
    g["respondidas"] = sum(respondida(o) for o in lista)
    return g


def dias(lista: list) -> list:
    """[v8.25] Dias com combinado (14 dias para trás · 30 para frente): pendentes × feitas em cada um."""
    h = hoje()
    de = (date.fromisoformat(h) - timedelta(days=14)).isoformat()
    ate = (date.fromisoformat(h) + timedelta(days=30)).isoformat()
    out: dict = {}
    for o in lista:
        d = o.get("data_combinada") or ""
        if not (de <= d <= ate):
            continue
        x = out.setdefault(d, {"data": d, "total": 0, "pendentes": 0, "feitas": 0})
        x["total"] += 1
        x["pendentes" if fase(o) in ("aguardando", "confirmada", "vencida") else "feitas"] += 1
    return sorted(out.values(), key=lambda x: x["data"])


def filtrar(lista: list, status: str = "", transp: str = "", busca: str = "", dia: str = "") -> list:
    t = sem(busca)
    out = []
    for o in lista:
        if dia and o.get("data_combinada") != dia:
            continue
        if status in FASES and fase(o) != status:
            continue
        if status == "respondidas" and not respondida(o):
            continue
        if status == "abertas" and o["status"] not in ABERTOS:
            continue
        if status == "vencidas" and not vencida(o):
            continue
        if status in STATUS and status not in FASES and o["status"] != status:
            continue
        if transp and o.get("transportadora") != transp:
            continue
        if t and t not in sem(" ".join(str(o.get(k) or "") for k in ("pedido", "carga", "cliente", "codigo_cliente", "motorista", "placa", "combinado"))):
            continue
        out.append(o)
    return sorted(out, key=lambda o: (o["status"] not in ABERTOS, not vencida(o), o.get("data_combinada") or "9999", o["criada_em"]))


# ══════════════════════════════════════════════════════════════════════════
# PQI — aba Ocorrências do RouterKing
# ══════════════════════════════════════════════════════════════════════════
def exigir(request: Request, minimo: int, acao: str) -> None:
    qld.exigir_mod(request, MODULO_RK, [ABA], minimo, acao)


class CasoSolto(BaseModel):
    tipo: str = "reentrega"
    pedido: str
    carga: Optional[str] = ""
    cliente: Optional[str] = ""
    codigo_cliente: Optional[str] = ""
    telefone: Optional[str] = ""
    transportadora: str
    motorista: Optional[str] = ""
    placa: Optional[str] = ""
    combinado: Optional[str] = ""
    data_combinada: Optional[str] = ""


class Fechar(BaseModel):
    resultado: str            # cumprida | descumprida
    nota: Optional[str] = ""
    nova_data: Optional[str] = ""   # descumprida → a nova ocorrência nasce com esta data


class Nota(BaseModel):
    texto: str


@painel_api.get("")
def rota_listar(request: Request, status: str = "abertas", transp: str = "", busca: str = "", dia: str = ""):
    exigir(request, 1, "Ver ocorrências")
    with TRAVA:
        todas = list(ocs().values())
        base = [o for o in todas if not transp or o.get("transportadora") == transp]   # os números seguem o filtro de transportadora
        return {"ocorrencias": [publica(o) for o in filtrar(todas, status, transp, busca, data_ok(dia))][:500], "resumo": resumo(base),
                "tipos": TIPOS, "transportadoras": [{"id": k, "nome": v.get("nome") or k} for k, v in sorted(cfg()["usuarios"].items())],
                "pode_tratar": qld.nivel(request, ABA, MODULO_RK) >= 2, "coleta": estado_coleta(),
                "portal_url": "/transportadora/"}


@painel_api.get("/{oid}")
def rota_uma(oid: str, request: Request):
    exigir(request, 1, "Ver ocorrência")
    with TRAVA:
        o = _achar(oid)
        cadeia = []
        a = o.get("anterior")
        while a and a in ocs() and len(cadeia) < 20:
            cadeia.append(publica(ocs()[a]))
            a = ocs()[a].get("anterior")
        return {"ocorrencia": publica(o), "anteriores": cadeia}


@painel_api.post("")
def rota_caso_solto(payload: CasoSolto, request: Request):
    exigir(request, 2, "Abrir caso solto")
    if not str(payload.pedido or "").strip():
        raise HTTPException(400, "Informe o pedido.")
    if payload.transportadora not in cfg()["usuarios"]:
        raise HTTPException(400, "Escolha a transportadora.")
    q = qld.quem(request)
    with TRAVA:
        o = nova({**payload.model_dump(), "origem": "solto"}, "king", q["por"])
        gravar(o)
        return {"ok": True, "ocorrencia": publica(o)}


@painel_api.post("/{oid}/nota")
def rota_nota_king(oid: str, payload: Nota, request: Request):
    exigir(request, 2, "Notificar a transportadora")
    texto = str(payload.texto or "").strip()
    if not texto:
        raise HTTPException(400, "Escreva o recado.")
    q = qld.quem(request)
    with TRAVA:
        o = _achar(oid)
        hist(o, "king", q["por"], "Recado da King", texto)
        gravar(o)
        return {"ok": True, "ocorrencia": publica(o)}


@painel_api.post("/{oid}/fechar")
def rota_fechar(oid: str, payload: Fechar, request: Request):
    exigir(request, 2, "Fechar ocorrência")
    if payload.resultado not in ("cumprida", "descumprida"):
        raise HTTPException(400, "Resultado inválido.")
    q = qld.quem(request)
    with TRAVA:
        o = _achar(oid)
        if o["status"] not in ABERTOS:
            raise HTTPException(409, "Esta ocorrência já foi fechada.")
        nd = data_ok(payload.nova_data)
        if payload.resultado == "descumprida" and not nd:
            raise HTTPException(400, "Descumprida: informe a nova data de reentrega (a transportadora não pode recusar).")
        o.update(status=payload.resultado, fechada_em=agora(), fechada_por=q["por"])
        hist(o, "king", q["por"], "Cumprida" if payload.resultado == "cumprida" else "Descumprida", payload.nota or "")
        resposta = {"ok": True, "ocorrencia": publica(o)}
        if payload.resultado == "descumprida":
            n = nova({**{k: o.get(k) for k in ("pedido", "carga", "cliente", "codigo_cliente", "telefone", "bairro", "transportadora",
                                               "motorista", "placa", "origem")},
                      "tipo": "reentrega", "data_combinada": nd, "anterior": o["id"], "reincidencia": int(o.get("reincidencia", 0)) + 1,
                      "combinado": f"Reentrega após descumprimento ({int(o.get('reincidencia', 0)) + 1}ª reincidência). {payload.nota or ''}".strip()},
                     "king", q["por"])
            o["seguinte"] = n["id"]
            gravar(n)
            resposta["nova"] = publica(n)
        gravar(o)
        return resposta


class PessoaIn(BaseModel):
    nome: str
    login: str
    transportadora: Optional[str] = ""
    transportadoras: Optional[list] = None   # [v8.27] uma ou mais


class PessoaAlt(BaseModel):
    transportadoras: Optional[list] = None
    ativo: Optional[bool] = None
    resetar: Optional[bool] = False
    nome: Optional[str] = None


def _acessos() -> dict:
    us = cfg()["usuarios"]
    return {"transportadoras": [{"id": k, "nome": v.get("nome") or k.upper(), "ativo": v.get("ativo") is not False, "ultimo_acesso": v.get("ultimo_acesso") or ""}
                                for k, v in sorted(us.items())],
            "pessoas": sorted(({"login": k, "nome": v.get("nome") or k, "transportadoras": transps_pessoa(v),
                                "transportadora_nome": " · ".join(nome_transp(t) for t in transps_pessoa(v)), "ativo": v.get("ativo") is not False,
                                "trocar": bool(v.get("trocar")), "ultimo_acesso": v.get("ultimo_acesso") or "", "por": v.get("por") or "", "em": v.get("em") or ""}
                               for k, v in pessoas().items()), key=lambda x: (x["transportadora_nome"], x["nome"])),
            "senha_inicial": SENHA_INICIAL, "portal_url": "/transportadora/"}


@painel_api.get("/acessos/transportadora")
def rota_acessos(request: Request):
    exigir(request, 1, "Ver acessos do portal")
    with TRAVA:
        return {**_acessos(), "pode_editar": qld.nivel(request, ABA, MODULO_RK) >= 3}


@painel_api.post("/acessos/transportadora")
def rota_acesso_novo(payload: PessoaIn, request: Request):
    """[v8.26] Um acesso por PESSOA da transportadora: quem responde aparece com o próprio nome."""
    exigir(request, 3, "Criar acesso ao portal da transportadora")
    lp, nome = login_pessoa(payload.login), str(payload.nome or "").strip()[:80]
    if not nome:
        raise HTTPException(400, "Informe o nome da pessoa.")
    if not lp:
        raise HTTPException(400, "Login inválido: use o e-mail ou um usuário sem espaço (mín. 3 letras).")
    q = qld.quem(request)
    with TRAVA:
        ts = [t for t in dict.fromkeys(payload.transportadoras or [payload.transportadora]) if t in cfg()["usuarios"]]
        if not ts:
            raise HTTPException(400, "Marque pelo menos uma transportadora.")
        if lp in pessoas() or lp in cfg()["usuarios"]:
            raise HTTPException(409, "Este login já existe.")
        pessoas()[lp] = {"nome": nome, "transportadora": ts[0], "transportadoras": ts, "hash": seg.gerar_hash(SENHA_INICIAL), "trocar": True,
                         "versao": 1, "ativo": True, "em": agora(), "por": q["por"]}
        cfg_salvar()
        return {"ok": True, **_acessos()}


@painel_api.put("/acessos/transportadora/{login}")
def rota_acesso_alt(login: str, payload: PessoaAlt, request: Request):
    exigir(request, 3, "Alterar acesso ao portal da transportadora")
    lp = login_pessoa(login)
    with TRAVA:
        p = pessoas().get(lp)
        if not p:
            raise HTTPException(404, "Acesso não encontrado.")
        if payload.nome is not None and str(payload.nome).strip():
            p["nome"] = str(payload.nome).strip()[:80]
        if payload.transportadoras is not None:
            ts = [t for t in dict.fromkeys(payload.transportadoras) if t in cfg()["usuarios"]]
            if not ts:
                raise HTTPException(400, "Marque pelo menos uma transportadora.")
            p.update(transportadora=ts[0], transportadoras=ts)
        if payload.ativo is not None:
            p["ativo"] = bool(payload.ativo)
            p["versao"] = int(p.get("versao", 1)) + 1   # desligar derruba a sessão aberta
        if payload.resetar:
            p.update(hash=seg.gerar_hash(SENHA_INICIAL), trocar=True, versao=int(p.get("versao", 1)) + 1)
            seg.limpar_falhas(f"tpes:{lp}")
        cfg_salvar()
        return {"ok": True, **_acessos()}


@painel_api.put("/acessos/transportadora-geral/{tid}")
def rota_acesso_geral(tid: str, payload: PessoaAlt, request: Request):
    """Liga/desliga o login GERAL da transportadora (ex.: 'kyodai'), para valer só o acesso por pessoa."""
    exigir(request, 3, "Alterar acesso ao portal da transportadora")
    with TRAVA:
        u = cfg()["usuarios"].get(tid)
        if not u:
            raise HTTPException(404, "Transportadora não encontrada.")
        if payload.ativo is not None:
            u["ativo"] = bool(payload.ativo)
            u["versao"] = int(u.get("versao", 1)) + 1
        cfg_salvar()
        return {"ok": True, **_acessos()}


class Posicionamento(BaseModel):
    ids: list
    texto: Optional[str] = ""


@painel_api.post("/pedir-posicionamento")
def rota_posicionamento(payload: Posicionamento, request: Request):
    """[v8.32] Pede posicionamento de VÁRIAS ocorrências de uma vez: vira recado na linha do tempo de cada uma
    e um aviso "📣 A King pediu posicionamento" no portal da transportadora (some quando ela responder)."""
    exigir(request, 2, "Pedir posicionamento à transportadora")
    ids = [str(x) for x in (payload.ids or [])][:500]
    if not ids:
        raise HTTPException(400, "Marque pelo menos uma ocorrência.")
    texto = str(payload.texto or "").strip()[:600] or "Por favor, nos dê um posicionamento sobre esta entrega."
    q = qld.quem(request)
    feitas, por_transp = 0, {}
    with TRAVA:
        for oid in dict.fromkeys(ids):
            o = ocs().get(oid)
            if not o:
                continue
            o["posicionamento"] = {"em": agora(), "por": q["por"], "texto": texto}
            hist(o, "king", q["por"], "Pedido de posicionamento", texto)
            gravar(o)
            feitas += 1
            t = nome_transp(o.get("transportadora"))
            por_transp[t] = por_transp.get(t, 0) + 1
    return {"ok": True, "feitas": feitas, "por_transportadora": por_transp}


class NotaConcierge(BaseModel):
    texto: str
    acao: Optional[str] = ""        # Recado / Cumprida / Descumprida / Reaberta (só para o cabeçalho da nota)
    reabrir: Optional[bool] = False  # ticket encerrado: usa o Reabrir do próprio Concierge


@painel_api.post("/{oid}/concierge")
def rota_concierge(oid: str, payload: NotaConcierge, request: Request):
    """[v8.26] O que a King escreve vira NOTA INTERNA no ticket do cliente no Concierge (formulário que já existe lá)."""
    import raspagem as rsp
    exigir(request, 2, "Registrar no Concierge")
    texto = str(payload.texto or "").strip()
    if not texto:
        raise HTTPException(400, "Escreva o que vai para o Concierge.")
    q = qld.quem(request)
    with TRAVA:
        o = dict(_achar(oid))
    try:
        op = rsp.sessao_concierge()
        tk = (o.get("alinhamento") or {}).get("ticket") or o.get("ticket_concierge") or ""
        if not tk and o.get("carga") and o.get("pedido"):
            dc = (str(o.get("chave") or "").split(":") + [""] * 4)[3]
            datas = [(rsp.cargas_rk().get(o["carga"]) or {}).get("data_iso"), dc, rsp.dia_util_anterior(dc) if dc else "",
                     (o.get("criada_em") or "")[:10], rsp.dia_util_anterior((o.get("criada_em") or "")[:10]) if o.get("criada_em") else ""]
            tk = rsp.ticket_do_pedido(op, o["carga"], o["pedido"], datas)
        if not tk:
            raise HTTPException(404, "Não achei o ticket deste pedido no Concierge (só existe para cargas avisadas pelo Concierge).")
        cab = f"[PQI · Ocorrência{' · ' + payload.acao if payload.acao else ''}] {q['por']}"
        r = rsp.nota_concierge(tk, f"{cab}\n{texto}", bool(payload.reabrir), op)
    except HTTPException:
        raise
    except rsp.TicketEncerrado as e:
        raise HTTPException(409, f"{e}. Marque “reabrir o ticket” para registrar.")
    except Exception as e:
        raise HTTPException(502, f"Concierge: {e}")
    with TRAVA:
        o = _achar(oid)
        o["ticket_concierge"] = r["ticket"]
        sit = " (reaberto, gravado e concluído de novo)" if r.get("reconcluido") else " (reaberto — ficou aberto)" if r["reaberto"] else ""
        hist(o, "king", q["por"], "Registrado no Concierge", f"ticket #{r['ticket']}{sit} · {texto}")
        gravar(o)
        return {"ok": True, **r, "ocorrencia": publica(o)}


class Reabrir(BaseModel):
    nova_data: str
    nota: Optional[str] = ""


@painel_api.post("/{oid}/reabrir")
def rota_reabrir(oid: str, payload: Reabrir, request: Request):
    """[v8.25] Caso já finalizado volta para a transportadora: descumprimento do descumprimento + nova data (o processo recomeça)."""
    exigir(request, 2, "Reabrir ocorrência")
    nd = data_ok(payload.nova_data)
    if not nd:
        raise HTTPException(400, "Informe a nova data.")
    q = qld.quem(request)
    with TRAVA:
        o = _achar(oid)
        if o["status"] not in ("cumprida", "descumprida"):
            raise HTTPException(409, "Só um caso finalizado pode ser reaberto.")
        if o["status"] == "cumprida":   # a baixa estava errada: passa a contar como descumprida
            o.update(status="descumprida", fechada_em=agora(), fechada_por=q["por"])
        reinc = int(o.get("reincidencia", 0)) + 1
        hist(o, "king", q["por"], "Reaberta — descumprimento do descumprimento", f"nova data {data_br(nd)}" + (f" · {payload.nota}" if payload.nota else ""))
        n = nova({**{k: o.get(k) for k in ("pedido", "carga", "cliente", "codigo_cliente", "telefone", "bairro", "transportadora",
                                           "motorista", "placa", "origem")},
                  "tipo": "descumprimento", "data_combinada": nd, "anterior": o["id"], "reincidencia": reinc,
                  "combinado": f"Descumprimento do descumprimento ({reinc}ª reincidência). {payload.nota or ''}".strip()}, "king", q["por"])
        o["seguinte"] = n["id"]
        gravar(n)
        gravar(o)
        return {"ok": True, "ocorrencia": publica(o), "nova": publica(n)}


# ══════════════════════════════════════════════════════════════════════════
# PORTA ÚNICA — máquina → PQI (hoje a coleta; amanhã o Concierge direto)
# ══════════════════════════════════════════════════════════════════════════
class Receber(BaseModel):
    casos: list


def receber_casos(casos: list, por: str) -> dict:
    """Cria o que é novo (pela "chave" de cada caso); o que já existe não é duplicado nem sobrescrito."""
    criadas, repetidas, recusadas = 0, 0, []
    with TRAVA:
        existentes = {o.get("chave") for o in ocs().values() if o.get("chave")}
        for c in casos[:500]:
            if not isinstance(c, dict):
                recusadas.append("item inválido")
                continue
            chave = str(c.get("chave") or "").strip()
            if not chave or not str(c.get("pedido") or "").strip():
                recusadas.append(f"sem chave/pedido: {c.get('pedido') or '?'}")
                continue
            if chave in existentes:
                repetidas += 1
                continue
            o = nova({**c, "origem": c.get("origem") if c.get("origem") in ORIGENS else "concierge"}, "king", por)
            gravar(o)
            existentes.add(chave)
            criadas += 1
    return {"criadas": criadas, "repetidas": repetidas, "recusadas": recusadas}


@receber_api.post("/api/ocorrencias-receber")
def rota_receber(payload: Receber, request: Request):
    chave = request.headers.get("x-chave") or ""
    if not CHAVE_RECEBER or not secrets.compare_digest(chave.encode(), CHAVE_RECEBER.encode()):
        raise HTTPException(401, "Chave inválida.")
    return receber_casos(payload.casos, "Integração")


# ══════════════════════════════════════════════════════════════════════════
# PORTAL DA TRANSPORTADORA (login próprio)
# ══════════════════════════════════════════════════════════════════════════
class Login(BaseModel):
    usuario: str
    senha: str


class NovaSenha(BaseModel):
    nova: str
    repetir: str


class Sinalizar(BaseModel):
    transportadora: Optional[str] = ""   # [v8.27] acesso com mais de uma transportadora escolhe
    tipo: str                     # descumprimento | baixa_errada | info_cliente | outro
    pedido: str
    carga: Optional[str] = ""
    cliente: Optional[str] = ""
    motorista: Optional[str] = ""
    placa: Optional[str] = ""
    nova_data: Optional[str] = ""
    nota: Optional[str] = ""


class Troca(BaseModel):
    motorista: Optional[str] = ""
    placa: Optional[str] = ""
    nota: Optional[str] = ""


def _gravar_cookie(resp, usuario: str, versao: int, pessoa: str = "") -> None:
    resp.set_cookie(COOKIE, seg.criar_token(f"tpes:{pessoa}" if pessoa else f"transp:{usuario}", versao, DURACAO_SESSAO), max_age=DURACAO_SESSAO, httponly=True,
                    samesite="lax", secure=os.environ.get("RENDER") is not None, path="/")


def sessao(request: Request, exige_senha_trocada: bool = True) -> dict:
    d = seg.ler_token(request.cookies.get(COOKIE)) or {}
    mp = re.fullmatch(r"tpes:(.+)", str(d.get("e") or ""))
    if mp:   # [v8.26] acesso de uma PESSOA da transportadora: a resposta sai com o nome dela
        p = pessoas().get(mp.group(1))
        ts = transps_pessoa(p or {})
        if not p or not ts or p.get("ativo") is False or int(p.get("versao", 1)) != int(d.get("v", -1)):
            raise HTTPException(401, "A senha mudou ou o acesso foi desligado. Entre de novo.")
        if exige_senha_trocada and p.get("trocar"):
            raise HTTPException(403, "Troque a senha inicial antes de continuar.")
        pn = p.get("nome") or mp.group(1)
        return {"usuario": ts[0], "transps": ts, "nome": f"{pn} ({' · '.join(nome_transp(t) for t in ts)})", "reg": p,
                "pessoa": mp.group(1), "pessoa_nome": pn}
    m = re.fullmatch(r"transp:([a-z0-9_]{2,30})", str(d.get("e") or ""))
    if not m:
        raise HTTPException(401, "Entre de novo com o usuário e a senha.")
    u = cfg()["usuarios"].get(m.group(1))
    if not u or u.get("ativo") is False or int(u.get("versao", 1)) != int(d.get("v", -1)):
        raise HTTPException(401, "A senha mudou. Entre de novo.")
    if exige_senha_trocada and u.get("trocar"):
        raise HTTPException(403, "Troque a senha inicial antes de continuar.")
    return {"usuario": m.group(1), "transps": [m.group(1)], "nome": u.get("nome") or m.group(1).upper(), "reg": u}


def _da_transp(oid: str, s: dict) -> dict:
    o = _achar(oid)
    if o.get("transportadora") not in s["transps"]:
        raise HTTPException(404, "Ocorrência não encontrada.")
    return o


@portal_api.post("/login")
def rota_login(payload: Login):
    lp = login_pessoa(payload.usuario)
    with TRAVA:
        p = pessoas().get(lp) if lp else None
    if p:   # [v8.26] acesso individual
        chave = f"tpes:{lp}"
        if seg.bloqueado_ate(chave):
            raise HTTPException(429, "Muitas tentativas erradas. Espere alguns minutos.")
        with TRAVA:
            if p.get("ativo") is False or not transps_pessoa(p) or not seg.conferir_senha(payload.senha, p.get("hash")):
                seg.registrar_falha(chave, "email")
                raise HTTPException(401, "Usuário ou senha não conferem.")
            seg.limpar_falhas(chave)
            p["ultimo_acesso"] = agora()
            cfg_salvar()
            r = JSONResponse({"usuario": transps_pessoa(p)[0], "nome": p.get("nome"), "trocar_senha": bool(p.get("trocar"))})
            _gravar_cookie(r, transps_pessoa(p)[0], int(p.get("versao", 1)), lp)
            return r
    usuario = sem(payload.usuario).lower().replace(" ", "")
    chave = f"transp:{usuario}"
    if seg.bloqueado_ate(chave):
        raise HTTPException(429, "Muitas tentativas erradas. Espere alguns minutos.")
    with TRAVA:
        u = cfg()["usuarios"].get(usuario)
        if not u or u.get("ativo") is False or not seg.conferir_senha(payload.senha, u.get("hash")):
            seg.registrar_falha(chave, "email")
            raise HTTPException(401, "Usuário ou senha não conferem.")
        seg.limpar_falhas(chave)
        u["ultimo_acesso"] = agora()
        cfg_salvar()
        r = JSONResponse({"usuario": usuario, "nome": u.get("nome"), "trocar_senha": bool(u.get("trocar"))})
        _gravar_cookie(r, usuario, int(u.get("versao", 1)))
        return r


@portal_api.post("/senha")
def rota_senha(payload: NovaSenha, request: Request):
    s = sessao(request, exige_senha_trocada=False)
    n = payload.nova or ""
    if n != payload.repetir:
        raise HTTPException(400, "As duas senhas não são iguais.")
    if len(n) < 6 or n.strip() != n:
        raise HTTPException(400, "A senha precisa ter pelo menos 6 caracteres, sem espaço no começo ou no fim.")
    if n == SENHA_INICIAL:
        raise HTTPException(400, "Use uma senha diferente da inicial.")
    with TRAVA:
        u = pessoas()[s["pessoa"]] if s.get("pessoa") else cfg()["usuarios"][s["usuario"]]
        u.update(hash=seg.gerar_hash(n), trocar=False, versao=int(u.get("versao", 1)) + 1, senha_em=agora())
        cfg_salvar()
        r = JSONResponse({"ok": True})
        _gravar_cookie(r, s["usuario"], u["versao"], s.get("pessoa") or "")
        return r


@portal_api.get("/me")
def rota_me(request: Request):
    try:
        s = sessao(request, exige_senha_trocada=False)
    except HTTPException:
        return {"logado": False}
    return {"logado": True, "usuario": s["usuario"], "nome": s["nome"], "trocar_senha": bool(s["reg"].get("trocar")),
            "transportadoras": [{"id": t, "nome": nome_transp(t)} for t in s["transps"]]}


@portal_api.post("/sair")
def rota_sair():
    r = JSONResponse({"ok": True})
    r.delete_cookie(COOKIE, path="/")
    return r


@portal_api.get("/ocorrencias")
def rota_portal_listar(request: Request, status: str = "abertas", busca: str = ""):
    s = sessao(request)
    with TRAVA:
        minhas = [o for o in ocs().values() if o.get("transportadora") in s["transps"]]
        r = resumo(minhas)
        r.pop("ranking", None)
        return {"nome": s["nome"], "ocorrencias": [publica(o) for o in filtrar(minhas, status, "", busca)][:300], "resumo": r,
                "transportadoras": [{"id": t, "nome": nome_transp(t)} for t in s["transps"]],
                "tipos": {k: v for k, v in TIPOS.items() if k in ("descumprimento", "baixa_errada", "info_cliente", "outro")}}


# ── [v8.8] ENTREGAS: a transportadora vê 100% das entregas dela (base Ativo › Cargas do dia, ontem e hoje)
#    e ajusta a PLACA e o NOME DO MOTORISTA de cada carga. O desfecho vem do app do motorista (o PQI corrige).
def _entregas_da_transp(s: dict) -> list:
    import motorista as mtr
    import raspagem as rsp  # noqa: F811
    desde = rsp.dia_util_anterior(hoje())
    out = []
    for c in mtr.rk_todas():
        if c.get("avulsa") or transp_de(c.get("transportadora")) not in s["transps"] or (c.get("data_iso") or "") < desde:
            continue
        r = c.get("rua") or {}
        evs = r.get("pedidos") or {}
        peds = []
        for p in c.get("pedidos") or []:
            ev = dict(evs.get(qld.num_chave(p.get("pv"))) or {})
            if not ev.get("desfecho"):   # [v8.10] sem registro do app: o andamento lido do SimpliRoute (só leitura)
                v = rsp.visita_do_pedido(c, p)
                if v and v["desfecho"]:
                    ev.update(desfecho=v["desfecho"], motivo=v["motivo"], em=v["em"])
            peds.append({"seq": p.get("seq"), "pv": p.get("pv"), "nf": p.get("nf"), "nome": p.get("nome"), "bairro": p.get("bairro"),
                         "cidade": p.get("cidade"), "desfecho": ev.get("desfecho") or "", "motivo": ev.get("motivo") or "", "em": ev.get("em") or ""})
        tk = transp_de(c.get("transportadora"))
        out.append({"numero": c["numero"], "transportadora": tk, "transportadora_nome": nome_transp(tk), "data_iso": c.get("data_iso"), "data_entrega": c.get("data_entrega") or rsp.dia_util_seguinte(c.get("data_iso") or hoje()),
                    "placa": c.get("placa") or "", "motorista": mtr.nome_motorista(c),
                    "conc": c.get("conc") or {}, "saida": (r.get("saida") or {}).get("em") or "", "chegada": (r.get("chegada") or {}).get("em") or "",
                    "placa_conferir": bool(c.get("placa_conferir")), "pedidos": peds})
    return sorted(out, key=lambda x: (x["data_entrega"], x["placa"], x["numero"]))


@portal_api.get("/entregas")
def rota_portal_entregas(request: Request):
    import motorista as mtr
    s = sessao(request)
    with mtr.TRAVA:   # mesma trava das cargas do RouterKing (não a das ocorrências)
        return {"nome": s["nome"], "hoje": hoje(), "cargas": _entregas_da_transp(s), "varias": len(s["transps"]) > 1}


class PlacaTransp(BaseModel):
    placa: str
    motorista: Optional[str] = ""
    motivo: Optional[str] = ""


@portal_api.put("/entregas/{numero}/placa")
def rota_portal_placa(numero: str, payload: PlacaTransp, request: Request):
    import motorista as mtr
    s = sessao(request)
    if not str(payload.motorista or "").strip():
        raise HTTPException(400, "Informe o nome do motorista.")
    c = mtr.rk_carga(numero)
    tk = transp_de(c.get("transportadora"))
    if tk not in s["transps"]:
        raise HTTPException(404, "Carga não encontrada.")
    return mtr.trocar_placa_rk(numero, payload.placa, payload.motorista, payload.motivo or "",
                               {"por": f"{quem_transp(s, tk)} (transportadora)", "email": f"transp:{s.get('pessoa') or tk}"}, conferir_nova=True)


@portal_api.get("/placas")
def rota_portal_placas(request: Request):
    """[v8.10] Placas cadastradas (para escolher ao trocar): as da própria transportadora primeiro."""
    import motorista as mtr
    s = sessao(request)
    with mtr.TRAVA:
        out = [{"placa": pl, "motorista": v.get("motorista") or "", "minha": transp_de(v.get("transportadora")) in s["transps"]}
               for pl, v in mtr.placas_conhecidas().items() if len(pl) >= 5]
    return {"placas": sorted(out, key=lambda x: (not x["minha"], x["placa"]))}


@portal_api.post("/ocorrencias/{oid}/ciente")
def rota_ciente(oid: str, request: Request):
    s = sessao(request)
    with TRAVA:
        o = _da_transp(oid, s)
        if o["status"] != "notificada":
            raise HTTPException(409, "Esta ocorrência não está aguardando ciente.")
        q = quem_transp(s, o.get("transportadora"))
        o.update(status="ciente", ciente_em=agora(), ciente_por=q)
        hist(o, "transp", q, "Ciente — vamos executar")
        gravar(o)
        return {"ok": True, "ocorrencia": publica(o)}


class Entregue(BaseModel):
    nota: Optional[str] = ""


@portal_api.post("/ocorrencias/{oid}/entregue")
def rota_entregue(oid: str, payload: Entregue, request: Request):
    """[v8.25] A transportadora VALIDA que entregou (a única confirmação confiável — a baixa do app pode estar errada)."""
    s = sessao(request)
    with TRAVA:
        o = _da_transp(oid, s)
        if o["status"] not in ("notificada", "ciente"):
            raise HTTPException(409, "Esta ocorrência não está em aberto para validar.")
        q = quem_transp(s, o.get("transportadora"))
        if not o.get("ciente_em"):
            o.update(ciente_em=agora(), ciente_por=q)
        o.update(status="validada", validada_em=agora(), validada_por=q)
        hist(o, "transp", q, "Entregue — validado pela transportadora", payload.nota or "")
        gravar(o)
        return {"ok": True, "ocorrencia": publica(o)}


@portal_api.post("/ocorrencias/{oid}/troca")
def rota_troca(oid: str, payload: Troca, request: Request):
    s = sessao(request)
    mot, pl = str(payload.motorista or "").strip()[:120], qld.norm_placa(payload.placa)
    if not mot and not pl:
        raise HTTPException(400, "Informe o novo motorista ou a nova placa.")
    with TRAVA:
        o = _da_transp(oid, s)
        if o["status"] not in ABERTOS:
            raise HTTPException(409, "Esta ocorrência já foi fechada.")
        antes = f"{o.get('motorista') or '—'} / {o.get('placa') or '—'}"
        if mot:
            o["motorista"] = mot
        if pl:
            o["placa"] = pl
        hist(o, "transp", quem_transp(s, o.get("transportadora")), "Trocou motorista/placa", f"{antes} → {o.get('motorista') or '—'} / {o.get('placa') or '—'}"
             + (f" · {payload.nota}" if payload.nota else ""))
        gravar(o)
        return {"ok": True, "ocorrencia": publica(o)}


@portal_api.post("/ocorrencias/{oid}/nota")
def rota_nota_transp(oid: str, payload: Nota, request: Request):
    s = sessao(request)
    texto = str(payload.texto or "").strip()
    if not texto:
        raise HTTPException(400, "Escreva o recado.")
    with TRAVA:
        o = _da_transp(oid, s)
        hist(o, "transp", quem_transp(s, o.get("transportadora")), "Recado da transportadora", texto)
        gravar(o)
        return {"ok": True, "ocorrencia": publica(o)}


@portal_api.post("/ocorrencias")
def rota_sinalizar(payload: Sinalizar, request: Request):
    """A transportadora sinaliza (inclusive pedido já baixado como ENTREGUE no app) — já sugerindo a nova data."""
    s = sessao(request)
    if payload.tipo not in ("descumprimento", "baixa_errada", "info_cliente", "outro"):
        raise HTTPException(400, "Tipo inválido.")
    if not str(payload.pedido or "").strip():
        raise HTTPException(400, "Informe o pedido.")
    nd = data_ok(payload.nova_data)
    if payload.tipo in ("descumprimento", "baixa_errada") and not nd:
        raise HTTPException(400, "Sugira a nova data de reentrega.")
    tk = payload.transportadora or (s["transps"][0] if len(s["transps"]) == 1 else "")
    if tk not in s["transps"]:
        raise HTTPException(400, "Escolha de qual transportadora é esta ocorrência.")
    with TRAVA:
        q = quem_transp(s, tk)
        o = nova({**payload.model_dump(), "origem": "transportadora", "transportadora": tk, "data_combinada": nd,
                  "combinado": payload.nota or ""}, "transp", q)
        o.update(status="ciente", ciente_em=agora(), ciente_por=q)   # quem sinalizou já está ciente
        gravar(o)
        return {"ok": True, "ocorrencia": publica(o)}


# ══════════════════════════════════════════════════════════════════════════
# COLETA DO CONCIERGE (raspagem — homologação; desligada sem CONCIERGE_EMAIL/SENHA)
# ══════════════════════════════════════════════════════════════════════════
CONCIERGE_URL = (os.environ.get("CONCIERGE_URL") or "https://portal.kingstarcolchoes.com.br").rstrip("/")
COLETA_ESTADO: dict = {"ligada": False, "ultima": "", "resultado": "", "erro": ""}


def _texto(h: str) -> str:
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", h or ""))).strip()


# [v8.19] Linhas de pedidos de uma carga do Concierge, pelo NOME das colunas (a tela ganhou colunas novas em 10/12:
#   código do cliente, endereço de entrega completo e itens). Funciona com a tela antiga e com a nova.
def _cols_por_nome(cab: list) -> dict:
    nomes = {}
    for i, h in enumerate(cab):
        k = sem(h)
        if k.startswith("SEQ"):
            nomes["seq"] = i
        elif k.startswith("PEDIDO"):
            nomes["pedido"] = i
        elif k in ("NF", "NOTA", "NOTA FISCAL"):
            nomes["nf"] = i
        elif k.startswith("CLIENTE"):
            nomes["cliente"] = i
        elif k.startswith("TELEFONE") or k.startswith("FONE"):
            nomes["telefone"] = i
        elif "ENDERECO" in k or "BAIRRO" in k:
            nomes["endereco"] = i
        elif k.startswith("ITENS") or k.startswith("PRODUTOS"):
            nomes["itens"] = i
    return nomes


def linhas_pedidos(bloco: str) -> list:
    tab = re.search(r"(?is)<table\b.*?</table>", bloco or "")
    if not tab:
        return []
    t = tab.group(0)
    cab = [_texto(x) for x in re.findall(r"(?is)<th[^>]*>(.*?)</th>", t)]
    col = _cols_por_nome(cab) if cab else {}
    if "pedido" not in col:   # tela antiga sem cabeçalho reconhecido: Seq | Pedido | NF | Cliente | Telefone | Bairro · cidade
        col = {"seq": 0, "pedido": 1, "nf": 2, "cliente": 3, "telefone": 4, "endereco": 5}
    out = []
    for tr in re.findall(r"(?is)<tr\b[^>]*>(.*?)</tr>", t):
        if "<td" not in tr.lower():
            continue
        brutas = re.findall(r"(?is)<td[^>]*>(.*?)</td>", tr)
        cel = lambda k: brutas[col[k]] if k in col and col[k] < len(brutas) else ""
        ped = _texto(cel("pedido"))
        if not re.fullmatch(r"\d{4,8}", ped):
            continue
        # cliente: "NOME<br><span>cód. 8C2B7I/99</span>"
        cli_html = cel("cliente")
        cod = re.search(r"c[óo]d\.?\s*([A-Z0-9]+)(?:\s*/\s*([A-Z0-9]+))?", _texto(cli_html), re.I)
        nome = _texto(re.split(r"(?i)<br\s*/?>", cli_html)[0]) if cli_html else ""
        # endereço: "RUA X, 12, COMPL<br> BAIRRO · CIDADE/UF <br><span>CEP 18640-000</span>" (ou só "BAIRRO · CIDADE")
        linhas = [x for x in (_texto(y) for y in re.split(r"(?i)<br\s*/?>", cel("endereco"))) if x]
        cep = next((re.search(r"\d{5}-?\d{3}", x).group(0) for x in linhas if re.search(r"CEP\s*\d{5}-?\d{3}", x)), "")
        lugar = next((x for x in linhas if "·" in x), "")
        rua = ", ".join(x for x in linhas if x != lugar and "CEP" not in x.upper() and "cadastro do cliente" not in x.lower())
        bc = [x.strip() for x in lugar.split("·")] if lugar else []
        itens = []
        for d in re.findall(r"(?is)<div[^>]*>(.*?)</div>", cel("itens")):
            m = re.match(r"\s*(\d+(?:[.,]\d+)?)\s*[×x]\s*(.+)", _texto(d))
            if m:
                itens.append({"qtd": int(float(m.group(1).replace(",", "."))), "desc": m.group(2).strip()})
        out.append({"seq": _texto(cel("seq")), "pedido": ped, "nf": _texto(cel("nf")), "cliente": nome or _texto(cli_html),
                    "cod_cliente": cod.group(1) if cod else "", "loja": (cod.group(2) or "") if cod else "",
                    "telefone": _texto(cel("telefone")), "endereco": rua, "cep": cep,
                    "bairro": bc[0] if bc else "", "cidade": bc[1] if len(bc) > 1 else "", "itens": itens})
    return out


def ler_cargas_html(pagina: str, data_iso: str) -> list:
    """Página Ativo › Cargas do dia → casos das cargas em "No chão" (um por pedido)."""
    casos = []
    blocos = re.split(r'(?=<div class="card" id="carga-)', pagina)
    for b in blocos:
        m = re.match(r'<div class="card" id="carga-(\d+)"', b)
        if not m:
            continue
        numero = m.group(1)
        st = re.search(r'<span class="badge[^"]*">([^<]+)</span>', b)
        if not st or sem(st.group(1)) != "NO CHAO":
            continue
        cab = [_texto(x) for x in re.findall(r'<span class="muted">(.*?)</span>', b, re.S)]
        partes = cab[0].split("·") if cab else []
        transp_nome = partes[1].strip() if len(partes) > 1 else ""
        placa = partes[2].strip() if len(partes) > 2 else ""
        mot = re.search(r"Motivo:\s*(.*?)\s+—\s+(.*?),\s*(\d{2})/(\d{2})\s+\d{2}:\d{2}", _texto(b))
        motivo = mot.group(1) if mot else ""
        dia_aviso = data_iso
        if mot:
            ano = int(data_iso[:4])
            dia_aviso = date(ano, int(mot.group(4)), int(mot.group(3))).isoformat()
        for lp in linhas_pedidos(b):
            casos.append({"chave": f"ativo:{numero}:{lp['pedido']}:{dia_aviso}", "origem": "ativo", "tipo": "reentrega",
                          "pedido": lp["pedido"], "carga": numero, "cliente": lp["cliente"], "telefone": lp["telefone"],
                          "bairro": " · ".join(x for x in (lp["bairro"], lp["cidade"]) if x),
                          "transportadora_nome": transp_nome, "placa": placa, "data_combinada": proximo_dia_util(dia_aviso),
                          "data_sugerida": True,
                          "combinado": f"Carga no chão ({motivo or 'sem motivo'}). Reentrega no próximo dia útil — data sugerida pelo sistema, confira."})
    return casos


def _concierge_sessao():
    import raspagem as rsp   # [v8.40] código antigo (desativado desde a v8.7), mas também obedece à chave geral
    if not rsp.concierge_liberado():
        raise RuntimeError(rsp.DESLIGADA)
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    op.addheaders = [("User-Agent", "PQI-RouterKing/coleta")]
    pagina = op.open(f"{CONCIERGE_URL}/operacao/login", timeout=20).read().decode("utf-8", "replace")
    tok = re.search(r'name="_token"\s+value="([^"]+)"', pagina)
    corpo = urllib.parse.urlencode({"_token": tok.group(1) if tok else "", "email": os.environ.get("CONCIERGE_EMAIL", ""),
                                    "senha": os.environ.get("CONCIERGE_SENHA", "")}).encode()
    r = op.open(f"{CONCIERGE_URL}/operacao/login/senha", data=corpo, timeout=20)
    if "/operacao/login" in r.geturl():
        raise RuntimeError("login no Concierge recusado")
    return op


def coletar_uma_vez() -> dict:
    op = _concierge_sessao()
    casos = []
    for d in (hoje(), (date.fromisoformat(hoje()) - timedelta(days=1)).isoformat()):
        pagina = op.open(f"{CONCIERGE_URL}/operacao/cargas?data={d}", timeout=30).read().decode("utf-8", "replace")
        casos += ler_cargas_html(pagina, d)
    return receber_casos(casos, "Coleta do Concierge")


def _laco_coleta(minutos: int) -> None:
    while True:
        try:
            r = coletar_uma_vez()
            COLETA_ESTADO.update(ultima=agora(), resultado=f"{r['criadas']} nova(s), {r['repetidas']} já existiam", erro="")
        except Exception as e:   # nunca derruba o PQI; o erro aparece na aba
            COLETA_ESTADO.update(ultima=agora(), erro=f"{e.__class__.__name__}: {str(e)[:200]}")
        time.sleep(max(10, minutos) * 60)


def estado_coleta() -> dict:
    """[v8.7] A coleta agora é a RASPAGEM do RouterKing (Configurações › Raspagem): um login só lê a programação
    inteira e as cargas "No chão" viram ocorrência aqui. O estado mostrado na aba vem de lá."""
    import raspagem as rsp
    e = rsp.ESTADO["concierge"]
    return {"ligada": rsp._pode("concierge"), "ultima": e.get("ultima", ""), "resultado": e.get("resultado", ""), "erro": e.get("erro", "")}


def iniciar_coleta() -> None:
    return   # [v8.7] substituída pela raspagem (raspagem.py) — mesmo login, mesma página, um laço só
    if COLETA_ESTADO["ligada"] or not (os.environ.get("CONCIERGE_EMAIL") and os.environ.get("CONCIERGE_SENHA")):
        return
    COLETA_ESTADO["ligada"] = True
    minutos = int(os.environ.get("RK_COLETA_MIN") or 30)
    threading.Thread(target=_laco_coleta, args=(minutos,), daemon=True, name="rk-coleta").start()
