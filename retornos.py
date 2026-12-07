"""
retornos.py — RETORNOS: efetividade das entregas e trocas (v8.5)

De 100% do que saiu (DAI = toda NF emitida), quanto foi entregue, quanto voltou, por quê, com quem,
onde — e quanto isso custa. Quatro relatórios, cruzados na tela (retornos.html):

  • DAI ........................ 100% dos envios (carga + pedido, cliente, CEP, rota, caminhão, valor)
  • Mapa de Entregas (PDF) ..... a carga como saiu: sequência, NF, itens, trocas com o protocolo
  • Rel. Conf. Retorno Carga ... KINR051 (OMS): cada peça que voltou, Cod. Retorno e destino 01 / AS
  • Rel. Query - SAC ........... onde a troca nasce (protocolo, análise do fabricante, geração da troca)

A leitura dos arquivos é feita no navegador; aqui só se guarda, sem duplicar: cada linha tem uma
chave (DAI: carga+pedido · KINR051: carga+seq+NF+produto+item · SAC: protocolo+item). Subir o mesmo
período de novo só acrescenta o que é novo e atualiza o que mudou.

Firestore (economia do plano grátis: tudo em poucos documentos compactados, lidos uma vez):
  ret_lotes  "<fonte>_<AAAA-MM-DD>"  linhas de um dia de uma fonte (gzip)
             "mapa_<id>"             um Mapa de Entregas lido (gzip)
  ret_cad    "cad"                   nomes dos motoristas por placa, cargas baixadas sem retorno,
                                     conferência dos parciais (11/39), custo por tentativa
"""
import base64
import gzip
import json
import re
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

import db_diario as db

MODULO = "retornos"
COL_LOTES = "ret_lotes"
COL_CAD = "ret_cad"
FONTES = ("dai", "rel", "sac")
NOMES_FONTE = {"dai": "DAI", "rel": "Rel. Conf. Retorno Carga (KINR051)", "sac": "Rel. Query - SAC", "mapa": "Mapa de Entregas"}
CHAVES = {"dai": ("carga", "pedido"), "rel": ("carga", "seq", "nfRaw", "prod", "item", "dup"), "sac": ("prot", "item")}

router = APIRouter(prefix="/api/retornos")
H: dict = {}
TRAVA = threading.RLock()
LOTES: dict = {}          # id → {"fonte","dia","gz","n","cargas","pc","atualizado_em","por"} (o conteúdo fica compactado)
ONDE: dict = {}           # fonte → {chave da linha → id do lote}: acha a linha velha sem abrir todos os lotes
VER = {"lotes": 0}        # muda a cada importação/exclusão: invalida o cache do /dados
CACHE_DADOS: dict = {}    # (de, ate, versão) → bytes gzip do /dados (os últimos 3 períodos pedidos)
CAD: dict = {}
STATUS: dict = {}         # Status das cargas (OMS): a foto mais recente das cargas EM ABERTO + as que já fecharam
_ESTADO = {"carregado": False}


def ligar(app, usuario_atual: Callable, exigir_aba: Callable, nivel_aba: Callable, **extra) -> None:
    H.update(usuario_atual=usuario_atual, exigir_aba=exigir_aba, nivel_aba=nivel_aba, **extra)
    app.include_router(router)


# ─── Firestore (trocável nos testes) ─────────────────────────────────────
def _fs():
    return db.get_db()


def fs_listar(col: str) -> list:
    if "fs_listar" in H:
        return H["fs_listar"](col)
    return [(d.id, d.to_dict()) for d in _fs().collection(col).stream(timeout=db.TIMEOUT_FS)]


def fs_set(col: str, doc_id: str, dados: dict) -> None:
    if "fs_set" in H:
        return H["fs_set"](col, doc_id, dados)
    _fs().collection(col).document(doc_id).set(dados, timeout=db.TIMEOUT_FS)


def fs_del(col: str, doc_id: str) -> None:
    if "fs_del" in H:
        return H["fs_del"](col, doc_id)
    _fs().collection(col).document(doc_id).delete(timeout=db.TIMEOUT_FS)


def compactar(obj) -> str:
    return base64.b64encode(gzip.compress(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 6)).decode("ascii")


def descompactar(txt: str):
    return json.loads(gzip.decompress(base64.b64decode(txt)).decode("utf-8"))


def agora() -> str:
    return (H.get("agora") or (lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")))()


def _meta(fonte: str, corpo) -> dict:
    """O que se guarda aberto de cada lote (pouco): nº de linhas, cargas e placa → cargas. O resto fica compactado."""
    cargas, pc = set(), {}
    if fonte == "mapa":
        cs = corpo.get("cargas") or {}
        for p in corpo.get("paradas", []):
            c = str(p.get("carga") or "").zfill(6)
            cargas.add(c)
            pl = _placa(((cs.get(p.get("carga")) or {}).get("placa")))
            if pl:
                pc.setdefault(pl, set()).add(c)
        cargas.update(str(k).zfill(6) for k in cs)
        return {"n": len(corpo.get("paradas", [])), "cargas": cargas, "pc": pc}
    if fonte == "dai":
        for x in corpo.values():
            c = str(x.get("carga") or "")
            cargas.add(c)
            pl = _placa(x.get("placa"))
            if pl:
                pc.setdefault(pl, set()).add(c)
    return {"n": len(corpo), "cargas": cargas, "pc": pc}


def _por_lote(doc_id: str, l: dict, corpo) -> None:
    l.update(_meta(l["fonte"], corpo))
    if l["fonte"] in CHAVES:
        o = ONDE.setdefault(l["fonte"], {})
        for k in corpo:
            o[k] = doc_id


def corpo(doc_id: str):
    """Abre (descompacta) um lote: as linhas {chave: linha} ou o mapa."""
    l = LOTES[doc_id]
    try:
        c = descompactar(l["gz"]) if l.get("gz") else None
    except Exception:  # noqa: BLE001
        c = None
    return c if c is not None else ({} if l["fonte"] != "mapa" else {"paradas": [], "cargas": {}})


def _carregar() -> None:
    with TRAVA:
        if _ESTADO["carregado"]:
            return
        for doc_id, d in fs_listar(COL_LOTES):
            l = {"fonte": d.get("fonte"), "dia": d.get("dia"), "atualizado_em": d.get("atualizado_em"), "por": d.get("por"), "arquivo": d.get("arquivo"), "gz": d.get("gz") or ""}
            LOTES[doc_id] = l
            _por_lote(doc_id, l, corpo(doc_id))      # abre uma vez para o índice e fecha (a memória do servidor grátis é pouca)
        docs = dict(fs_listar(COL_CAD))
        cad = docs.get("cad") or {}
        if cad.get("gz"):
            try:
                cad = descompactar(cad["gz"])
            except Exception:  # noqa: BLE001
                cad = {}
        CAD.clear()
        st = docs.get("status") or {}
        STATUS.clear()
        try:
            STATUS.update(descompactar(st["gz"]) if st.get("gz") else {})
        except Exception:  # noqa: BLE001
            pass
        STATUS.setdefault("cargas", {}); STATUS.setdefault("fechadas", {})
        CAD.update({"nomes": cad.get("nomes") or {}, "baixas": cad.get("baixas") or {}, "conferencias": cad.get("conferencias") or {}, "baixas_cli": cad.get("baixas_cli") or {}, "ocultas": cad.get("ocultas") or {},
                    "custo_tentativa": float(cad.get("custo_tentativa") or 0), "dias_sem_retorno": int(cad.get("dias_sem_retorno") if cad.get("dias_sem_retorno") is not None else 1)})
        _ESTADO.update(carregado=True, boot=re.sub(r"\D", "", agora())[-8:])


def _gravar_lote(doc_id: str, conteudo) -> None:
    """Grava o lote compactado (Firestore e memória) e refaz o índice dele."""
    l = LOTES[doc_id]
    if l["fonte"] in CHAVES:
        o = ONDE.setdefault(l["fonte"], {})
        for k in [k for k, v in o.items() if v == doc_id and k not in conteudo]:
            del o[k]
    l["gz"] = compactar(conteudo)
    _por_lote(doc_id, l, conteudo)
    VER["lotes"] += 1
    fs_set(COL_LOTES, doc_id, {"fonte": l["fonte"], "dia": l["dia"], "gz": l["gz"], "n": l["n"],
                               "atualizado_em": l.get("atualizado_em"), "por": l.get("por"), "arquivo": l.get("arquivo")})


def _tirar_lote(doc_id: str) -> int:
    l = LOTES.pop(doc_id)
    if l["fonte"] in CHAVES:
        o = ONDE.get(l["fonte"]) or {}
        for k in [k for k, v in o.items() if v == doc_id]:
            del o[k]
    VER["lotes"] += 1
    fs_del(COL_LOTES, doc_id)
    return l.get("n") or 0


def _gravar_cad() -> None:
    fs_set(COL_CAD, "cad", {"gz": compactar(CAD), "em": agora()})   # compactado: o documento do Firestore tem limite de 1 MB


def _gravar_status() -> None:
    fs_set(COL_CAD, "status", {"gz": compactar(STATUS), "importado_em": STATUS.get("importado_em"), "por": STATUS.get("por")})


ABERTO_RE = re.compile(r"ABERT|PENDENT|CARREG|ROTA", re.I)


def importar_status(linhas: list, arquivo: str, por: str) -> dict:
    """Status das cargas (OMS). Carga EM ABERTO sem data de retorno = pendente de retorno.
    A carga que estava em aberto e saiu da lista (ou voltou com Dt. Ret. Carga) é dada como fechada."""
    _carregar()
    novas = {}
    for bruta in linhas:
        if not isinstance(bruta, dict):
            continue
        l = limpar(bruta)
        c = re.sub(r"\D", "", str(l.get("carga") or "")).zfill(6)
        if c.strip("0") == "":
            continue
        novas[c] = {k: l.get(k) for k in ("status", "veiculo", "motorista", "pontos", "data", "dtRet")}
    if not novas:
        raise HTTPException(400, "Nenhuma carga na lista.")
    with TRAVA:
        hoje_ = agora()[:10]
        aberta = lambda x: not dia_ok(x.get("dtRet")) and ABERTO_RE.search(str(x.get("status") or "EM ABERTO"))
        antes = {c for c, x in STATUS["cargas"].items() if aberta(x)}
        agora_abertas = {c for c, x in novas.items() if aberta(x)}
        fechou = 0
        for c in antes - agora_abertas:
            if c not in STATUS["fechadas"]:
                STATUS["fechadas"][c] = {"em": hoje_, "dtRet": (novas.get(c) or {}).get("dtRet")}
                fechou += 1
        for c, x in novas.items():
            if not aberta(x):
                STATUS["fechadas"][c] = {"em": hoje_, "dtRet": x.get("dtRet")}
            else:
                STATUS["fechadas"].pop(c, None)
        STATUS["cargas"] = {c: x for c, x in novas.items() if aberta(x)}
        datas = sorted(x.get("data") for x in novas.values() if dia_ok(x.get("data")))
        STATUS.update(importado_em=agora(), por=por, arquivo=arquivo[:120], ate=hoje_, desde=datas[0] if datas else None)
        _gravar_status()
    return {"abertas": len(agora_abertas), "fecharam": fechou, "linhas": len(novas)}


# ─── permissão ───────────────────────────────────────────────────────────
def quem(request: Request) -> dict:
    u = H["usuario_atual"](request) or {}
    return {"email": u.get("email") or "", "nome": u.get("nome") or u.get("email") or ""}


def exigir(request: Request, abas, minimo: int, acao: str) -> None:
    H["exigir_aba"](request, MODULO, abas, minimo, acao)


TODAS = ["painel", "pendentes", "motoristas", "ceps", "trocas", "acuracidade", "retornos", "importar", "cadastros"]


# ─── utilidades ──────────────────────────────────────────────────────────
def chave(fonte: str, l: dict) -> str:
    return "|".join(str(l.get(k) or "") for k in CHAVES[fonte])


DIA_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def dia_ok(s) -> bool:
    return bool(s and DIA_RE.match(str(s)))


def limpar(v, n=400):
    if isinstance(v, str):
        return v[:n]
    if isinstance(v, (int, float, bool)) or v is None:
        return v
    if isinstance(v, dict):
        return {str(k)[:40]: limpar(x, n) for k, x in list(v.items())[:60]}
    if isinstance(v, list):
        return [limpar(x, n) for x in v[:5000]]
    return str(v)[:n]


# ─── importar linhas (DAI / KINR051 / SAC) ───────────────────────────────
def importar_linhas(fonte: str, linhas: list, arquivo: str, por: str) -> dict:
    """Junta as linhas aos lotes do dia de cada uma: novas entram, as que mudaram são atualizadas."""
    if fonte not in FONTES:
        raise HTTPException(400, "Fonte desconhecida.")
    _carregar()
    novas = atualizadas = iguais = sem_dia = 0
    abertos: dict = {}                     # lotes abertos nesta importação (só os que a importação toca)
    def aberto(doc_id):
        if doc_id not in abertos:
            abertos[doc_id] = corpo(doc_id) if doc_id in LOTES else {}
        return abertos[doc_id]
    mexidos = set()
    with TRAVA:
        onde = ONDE.setdefault(fonte, {})
        for bruta in linhas:
            if not isinstance(bruta, dict):
                continue
            l = limpar(bruta)
            dia = l.get("data")
            if not dia_ok(dia):
                sem_dia += 1
                continue
            k = chave(fonte, l)
            doc_id = f"{fonte}_{dia}"
            velho = onde.get(k)
            ant = aberto(velho).get(k) if velho in LOTES or velho in abertos else None
            if ant is None:
                novas += 1
            elif ant != l:
                atualizadas += 1
            else:
                iguais += 1
                continue
            if velho and velho != doc_id:          # a data da linha mudou: sai do dia antigo
                aberto(velho).pop(k, None)
                mexidos.add(velho)
            aberto(doc_id)[k] = l
            onde[k] = doc_id
            mexidos.add(doc_id)
        for doc_id in mexidos:
            if abertos[doc_id]:
                LOTES.setdefault(doc_id, {"fonte": fonte, "dia": doc_id.split("_", 1)[1], "gz": ""})
                LOTES[doc_id].update(atualizado_em=agora(), por=por, arquivo=arquivo[:120])
                _gravar_lote(doc_id, abertos[doc_id])
            elif doc_id in LOTES:                  # o dia ficou vazio (todas as linhas mudaram de data)
                _tirar_lote(doc_id)
    return {"novas": novas, "atualizadas": atualizadas, "iguais": iguais, "sem_data": sem_dia, "dias": len(mexidos)}


def mapa_id(m: dict) -> str:
    return "mapa_" + re.sub(r"[^0-9]", "", f"{m.get('emissao', '')}{m.get('hora', '')}")[:14]


def importar_mapa(m: dict, por: str, substituir: bool = False) -> dict:
    if not dia_ok(m.get("entrega")):
        raise HTTPException(400, "Informe o dia da entrega (o PDF só traz o dia da impressão).")
    if not m.get("paradas"):
        raise HTTPException(400, "Mapa sem paradas.")
    _carregar()
    m = limpar(m, 600)
    doc_id = mapa_id(m)
    with TRAVA:
        if doc_id in LOTES and not substituir:
            raise HTTPException(409, f"Este mapa (impresso {m.get('emissao')} {m.get('hora')}) já foi importado para a entrega de {LOTES[doc_id]['dia']}.")
        LOTES[doc_id] = {"fonte": "mapa", "dia": m["entrega"], "gz": "", "atualizado_em": agora(), "por": por, "arquivo": str(m.get("arquivo") or "")[:120]}
        _gravar_lote(doc_id, {**m, "id": doc_id})
    return {"id": doc_id, "paradas": len(m["paradas"])}


# ─── leitura ─────────────────────────────────────────────────────────────
def dados(de: str, ate: str) -> dict:
    """Os relatórios do período (o pesado; muda só quando se importa). SAC vem 120 dias antes (a troca nasce
    antes de sair); o retorno vem até 30 dias depois (a peça volta depois de sair)."""
    _carregar()
    d0, d1 = date.fromisoformat(de), date.fromisoformat(ate)
    jan = {"dai": (de, ate), "mapa": (de, ate), "rel": (de, (d1 + timedelta(days=30)).isoformat()),
           "sac": ((d0 - timedelta(days=120)).isoformat(), (d1 + timedelta(days=30)).isoformat())}
    out = {"dai": [], "rel": [], "sac": [], "mapas": []}
    with TRAVA:
        ids = [i for i, l in LOTES.items() if l.get("fonte") in jan and jan[l["fonte"]][0] <= (l.get("dia") or "") <= jan[l["fonte"]][1]]
        for i in sorted(ids, key=lambda i: LOTES[i]["dia"] or ""):
            c = corpo(i)
            if LOTES[i]["fonte"] == "mapa":
                out["mapas"].append(c)
            else:
                out[LOTES[i]["fonte"]].extend(c.values())
    out["periodo"] = {"de": de, "ate": ate}
    return out


def estado(de: str, ate: str) -> dict:
    """O leve, que muda a todo clique: nomes, baixas, conferências, status das cargas e o que vem da Qualidade."""
    _carregar()
    with TRAVA:
        out = {"cad": json.loads(json.dumps(CAD)), "status": json.loads(json.dumps(STATUS))}
    out["nomes_qualidade"] = _nomes_qualidade()
    out["baixadas_qualidade"] = _baixadas_qualidade(de, ate)
    return out


def _nomes_qualidade() -> dict:
    """Nome do motorista já cadastrado na Qualidade (placa → motorista), só para mostrar."""
    try:
        import qualidade as qld
        return {k: v.get("motorista") for k, v in qld.placas().items() if (v or {}).get("motorista")}
    except Exception:  # noqa: BLE001
        return {}


def _baixadas_qualidade(de: str, ate: str) -> list:
    """Cargas com o retorno concluído na Qualidade (retorno feito no sistema)."""
    try:
        import qualidade as qld
        return [c.get("numero") for c in qld.no_periodo(de, ate) if c.get("status") in ("retorno_concluido", "baixada")]
    except Exception:  # noqa: BLE001
        return []


def lotes_resumo() -> list:
    _carregar()
    with TRAVA:
        return sorted([{"id": i, "fonte": l["fonte"], "nome": NOMES_FONTE.get(l["fonte"], l["fonte"]), "dia": l["dia"],
                        "n": l.get("n") or 0,
                        "atualizado_em": l.get("atualizado_em"), "por": l.get("por"), "arquivo": l.get("arquivo")}
                       for i, l in LOTES.items()], key=lambda x: (x["dia"] or "", x["fonte"]), reverse=True)


# ─── rotas ───────────────────────────────────────────────────────────────
def _periodo(de: Optional[str], ate: Optional[str]) -> tuple:
    hoje = date.today()
    ate = ate if dia_ok(ate) else hoje.isoformat()
    de = de if dia_ok(de) else (date.fromisoformat(ate) - timedelta(days=90)).isoformat()
    if de > ate:
        de, ate = ate, de
    return de, ate


def _gz_json(request: Request, obj, extra: Optional[dict] = None) -> Response:
    corpo = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    h = {"Cache-Control": "no-store", **(extra or {})}
    if "gzip" in (request.headers.get("accept-encoding") or ""):
        return Response(gzip.compress(corpo, 5), media_type="application/json", headers={**h, "Content-Encoding": "gzip"})
    return Response(corpo, media_type="application/json", headers=h)


@router.get("/dados")
def r_dados(request: Request, de: Optional[str] = None, ate: Optional[str] = None):
    """O pesado: montado uma vez por período e guardado compactado; o navegador revalida pelo ETag e,
    sem importação nova no meio, recebe 304 (nada trafega: poupa a banda e a CPU do servidor grátis)."""
    exigir(request, TODAS, 1, "Ver os retornos")
    de, ate = _periodo(de, ate)
    _carregar()
    chave_c = (de, ate, VER["lotes"])
    etag = f'W/"ret-{VER["lotes"]}-{_ESTADO.get("boot", "")}-{de}-{ate}"'
    h = {"ETag": etag, "Cache-Control": "private, no-cache", "Vary": "Accept-Encoding"}
    if etag in (request.headers.get("if-none-match") or ""):
        return Response(status_code=304, headers=h)
    with TRAVA:
        gz = CACHE_DADOS.get(chave_c)
    if gz is None:
        gz = gzip.compress(json.dumps(dados(de, ate), ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 5)
        with TRAVA:
            for k in [k for k in CACHE_DADOS if k[2] != VER["lotes"]] + list(CACHE_DADOS)[:-2]:
                CACHE_DADOS.pop(k, None)
            CACHE_DADOS[chave_c] = gz
    if "gzip" in (request.headers.get("accept-encoding") or ""):
        return Response(gz, media_type="application/json", headers={**h, "Content-Encoding": "gzip"})
    return Response(gzip.decompress(gz), media_type="application/json", headers=h)


@router.get("/estado")
def r_estado(request: Request, de: Optional[str] = None, ate: Optional[str] = None):
    exigir(request, TODAS, 1, "Ver os retornos")
    de, ate = _periodo(de, ate)
    return _gz_json(request, estado(de, ate))


@router.get("/lotes")
def r_lotes(request: Request):
    exigir(request, ["importar", "cadastros"], 1, "Ver os arquivos importados")
    return {"lotes": lotes_resumo()}


@router.post("/importar")
async def r_importar(request: Request):
    exigir(request, "importar", 2, "Importar relatórios")
    b = await request.json()
    fonte = str(b.get("fonte") or "")
    if fonte == "mapa":
        return importar_mapa(b.get("mapa") or {}, quem(request)["nome"], bool(b.get("substituir")))
    if fonte == "status":
        return importar_status(b.get("linhas") or [], str(b.get("arquivo") or ""), quem(request)["nome"])
    linhas = b.get("linhas")
    if not isinstance(linhas, list) or not linhas:
        raise HTTPException(400, "Nenhuma linha recebida.")
    if len(linhas) > 60000:
        raise HTTPException(400, "Arquivo grande demais: divida em partes de até 60 mil linhas.")
    return importar_linhas(fonte, linhas, str(b.get("arquivo") or ""), quem(request)["nome"])


def resumo() -> dict:
    """Por relatório: total, dias com dado, última atualização (quando e quem) e o que parece faltar."""
    _carregar()
    out = {f: {"linhas": 0, "dias": {}, "atualizado_em": None, "por": None, "arquivo": None} for f in ("dai", "rel", "mapa", "sac")}
    cargas_dai, cargas_mapa = {}, set()
    with TRAVA:
        for l in LOTES.values():
            f = l.get("fonte")
            if f not in out:
                continue
            n = l.get("n") or 0
            o = out[f]
            o["linhas"] += n
            o["dias"][l["dia"]] = o["dias"].get(l["dia"], 0) + n
            if (l.get("atualizado_em") or "") > (o["atualizado_em"] or ""):
                o.update(atualizado_em=l.get("atualizado_em"), por=l.get("por"), arquivo=l.get("arquivo"))
            if f == "dai":
                cargas_dai.setdefault(l["dia"], set()).update(l.get("cargas") or ())
            if f == "mapa":
                cargas_mapa.update(l.get("cargas") or ())
    for f, o in out.items():
        dias = sorted(o["dias"])
        o["primeiro"], o["ultimo"] = (dias[0], dias[-1]) if dias else (None, None)
        # dias úteis (seg–sáb) sem nenhum dado entre o primeiro e o último
        buracos = []
        if dias:
            d, fim = date.fromisoformat(dias[0]), date.fromisoformat(dias[-1])
            while d <= fim:
                if d.weekday() < 6 and d.isoformat() not in o["dias"]:
                    buracos.append(d.isoformat())
                d += timedelta(days=1)
        o["buracos"] = buracos[-60:]
    # mapa faltando: cargas do DAI sem Mapa de Entregas importado
    falta = [{"dia": d, "cargas": sorted(c - cargas_mapa)} for d, c in sorted(cargas_dai.items()) if c - cargas_mapa]
    out["mapa"]["falta_cargas"] = falta[-60:]
    # retorno faltando: dias com DAI depois do último KINR051
    ult_rel = out["rel"]["ultimo"] or ""
    out["rel"]["dias_sem"] = [d for d in sorted(cargas_dai) if d > ult_rel][-60:]
    out["status"] = {"linhas": len(STATUS.get("cargas") or {}), "fechadas": len(STATUS.get("fechadas") or {}), "atualizado_em": STATUS.get("importado_em"),
                     "por": STATUS.get("por"), "arquivo": STATUS.get("arquivo"), "desde": STATUS.get("desde"), "dias": {}, "buracos": []}
    return out


def base(fonte: str) -> list:
    """A base completa de um relatório (para ver e exportar)."""
    _carregar()
    with TRAVA:
        if fonte == "status":
            return sorted([{"carga": c, **x, "situacao": "EM ABERTO"} for c, x in (STATUS.get("cargas") or {}).items()], key=lambda x: (str(x.get("data") or ""), x["carga"]))
        if fonte == "mapa":
            linhas = []
            for i, l in LOTES.items():
                if l.get("fonte") != "mapa":
                    continue
                m = corpo(i)
                for p in m.get("paradas", []):
                    c = (m.get("cargas") or {}).get(p.get("carga")) or {}
                    linhas.append({"entrega": m.get("entrega"), "impresso": f"{m.get('emissao')} {m.get('hora')}", "carga": p.get("carga"), "placa": c.get("placa"), "transportadora": c.get("motorista"),
                                   "seq": p.get("seq"), "tipo": p.get("classe"), "pv": p.get("pv"), "nf": p.get("nf"), "pv_retira": p.get("pvRetira"), "nf_troca": p.get("nfTroca"),
                                   "cliente": p.get("cliente"), "nome": p.get("nome"), "endereco": p.get("endereco"), "bairro": p.get("bairro"), "municipio": p.get("mun"), "cep": p.get("cep"),
                                   "periodo": p.get("periodo"), "origem": p.get("origem"), "protocolo": p.get("protocolo"), "motivo_troca": p.get("motivoTroca"),
                                   "itens": " | ".join(f"{i.get('q')}x {i.get('d')}" for i in p.get("itens") or []), "retirar": " | ".join(f"{i.get('q')}x {i.get('d')}" for i in p.get("retirar") or [])})
            return sorted(linhas, key=lambda x: (x["entrega"] or "", x["carga"] or "", x["seq"] or ""))
        linhas = [r for i, l in LOTES.items() if l.get("fonte") == fonte for r in corpo(i).values()]
    return sorted(linhas, key=lambda x: str(x.get("data") or ""))


def apagar_periodo(fonte: str, de: str, ate: str) -> dict:
    """Apaga de vez (o documento sai do Firestore e libera espaço) os dias do período."""
    _carregar()
    with TRAVA:
        alvo = [i for i, l in LOTES.items() if l.get("fonte") == fonte and de <= (l.get("dia") or "") <= ate]
        n = sum(_tirar_lote(i) for i in alvo)
    return {"dias": len(alvo), "linhas": n}


def _placa(v) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(v or "").upper())[:10]


def placas_resumo() -> dict:
    """Placa → quantas cargas já levou (DAI + mapas; do Status das cargas só quando o veículo vem como placa) e
    quando apareceu pela última vez num relatório importado. Sai do índice em memória: não abre nenhum lote."""
    _carregar()
    cs: dict = {}
    visto: dict = {}
    with TRAVA:
        for l in LOTES.values():
            for pl, cargas in (l.get("pc") or {}).items():
                cs.setdefault(pl, set()).update(cargas)
                if (l.get("atualizado_em") or "") > visto.get(pl, ""):
                    visto[pl] = l.get("atualizado_em") or ""
        for c, x in (STATUS.get("cargas") or {}).items():
            if re.search(r"[A-Za-z]", str(x.get("veiculo") or "")):  # no OMS o "Veiculo" costuma ser um código (00000101), não a placa
                pl = _placa(x.get("veiculo"))
                cs.setdefault(pl, set()).add(c)
                if (STATUS.get("importado_em") or "") > visto.get(pl, ""):
                    visto[pl] = STATUS.get("importado_em") or ""
    return {pl: {"n": len(c), "visto": visto.get(pl)} for pl, c in cs.items()}


def cargas_da_placa(pl: str) -> list:
    """As cargas de uma placa com os clientes de cada uma: abre só os lotes onde a placa aparece."""
    _carregar()
    out: dict = {}
    def soma(carga, dia, cli=None):
        c = out.setdefault(str(carga).zfill(6), {"data": dia, "clientes": {}})
        if dia and (not c["data"] or dia < c["data"]):
            c["data"] = dia
        if cli and (cli.get("cli") or cli.get("nome")):
            c["clientes"].setdefault(cli.get("cli") or cli.get("nome"), cli)
    with TRAVA:
        ids = [i for i, l in LOTES.items() if pl in (l.get("pc") or {})]
        for i in ids:
            l, b = LOTES[i], corpo(i)
            if l["fonte"] == "dai":
                for x in b.values():
                    if _placa(x.get("placa")) == pl:
                        soma(x.get("carga"), x.get("data"), {"cli": x.get("cli"), "nome": x.get("nome"), "pedido": x.get("pedido"), "cep": x.get("cep"), "bairro": x.get("bairro")})
            elif l["fonte"] == "mapa":
                cs = b.get("cargas") or {}
                for p in b.get("paradas", []):
                    if _placa((cs.get(p.get("carga")) or {}).get("placa")) == pl:
                        soma(p.get("carga"), b.get("entrega"), {"cli": p.get("cliente"), "nome": p.get("nome"), "pedido": p.get("pv"), "cep": p.get("cep"), "bairro": p.get("bairro")})
        for c, x in (STATUS.get("cargas") or {}).items():
            if re.search(r"[A-Za-z]", str(x.get("veiculo") or "")) and _placa(x.get("veiculo")) == pl:
                soma(c, x.get("data"))
    return sorted([{"carga": c, "data": x["data"], "clientes": list(x["clientes"].values())} for c, x in out.items()], key=lambda x: (str(x["data"] or ""), x["carga"]), reverse=True)


@router.get("/placas")
def r_placas(request: Request):
    exigir(request, ["cadastros", "motoristas"], 1, "Ver os motoristas")
    return {"placas": placas_resumo()}


@router.get("/placa/{placa}")
def r_placa(placa: str, request: Request):
    exigir(request, ["cadastros", "motoristas"], 1, "Ver as cargas do motorista")
    return _gz_json(request, {"cargas": cargas_da_placa(_placa(placa))})


@router.put("/ocultar")
async def r_ocultar(request: Request):
    """Apaga o motorista do cadastro (o nome sai e a placa some da lista). Se a placa vier num relatório importado depois, volta."""
    exigir(request, "cadastros", 2, "Apagar o motorista")
    b = await request.json()
    pl = _placa(b.get("placa"))
    if not pl:
        raise HTTPException(400, "Placa vazia.")
    _carregar()
    with TRAVA:
        CAD["nomes"].pop(pl, None)
        CAD.setdefault("ocultas", {})[pl] = agora()
        _gravar_cad()
    return {"ok": True}


@router.get("/resumo")
def r_resumo(request: Request):
    exigir(request, ["importar", "cadastros"], 1, "Ver os arquivos importados")
    return resumo()


@router.get("/base/{fonte}")
def r_base(fonte: str, request: Request):
    exigir(request, ["importar", "cadastros"], 1, "Ver a base")
    if fonte not in ("dai", "rel", "sac", "mapa", "status"):
        raise HTTPException(404, "Relatório desconhecido.")
    return _gz_json(request, {"linhas": base(fonte)})


@router.delete("/periodo/{fonte}")
def r_apagar_periodo(fonte: str, request: Request, de: str = "", ate: str = ""):
    exigir(request, "importar", 4, "Excluir dados importados")
    if fonte not in ("dai", "rel", "sac", "mapa") or not dia_ok(de) or not dia_ok(ate) or de > ate:
        raise HTTPException(400, "Informe o relatório e o período (de / até).")
    return apagar_periodo(fonte, de, ate)


@router.delete("/lotes/{doc_id}")
def r_apagar_lote(doc_id: str, request: Request):
    exigir(request, "importar", 4, "Excluir dados importados")
    _carregar()
    with TRAVA:
        if doc_id not in LOTES:
            raise HTTPException(404, "Não encontrado.")
        _tirar_lote(doc_id)
    return {"ok": True}


@router.put("/nome")
async def r_nome(request: Request):
    exigir(request, ["cadastros", "motoristas"], 2, "Dar nome ao motorista")
    b = await request.json()
    placa = re.sub(r"[^A-Z0-9]", "", str(b.get("placa") or "").upper())[:10]
    if not placa:
        raise HTTPException(400, "Placa vazia.")
    _carregar()
    with TRAVA:
        nome = re.sub(r"\s+", " ", str(b.get("nome") or "")).strip()[:60]
        if nome:
            CAD["nomes"][placa] = nome
            CAD.setdefault("ocultas", {}).pop(placa, None)
        else:
            CAD["nomes"].pop(placa, None)
        _gravar_cad()
    return {"ok": True, "placa": placa, "nome": nome}


@router.put("/nomes")
async def r_nomes(request: Request):
    """Vários de uma vez: {"nomes": {"placa": "nome", ...}}. Nome vazio apaga."""
    exigir(request, "cadastros", 2, "Cadastrar motoristas")
    b = await request.json()
    itens = b.get("nomes") if isinstance(b.get("nomes"), dict) else {}
    if not itens or len(itens) > 2000:
        raise HTTPException(400, "Envie de 1 a 2000 placas.")
    _carregar()
    novos = mudou = apagados = 0
    with TRAVA:
        for pl, nome in itens.items():
            placa = re.sub(r"[^A-Z0-9]", "", str(pl or "").upper())[:10]
            nome = re.sub(r"\s+", " ", str(nome or "")).strip()[:60]
            if not placa:
                continue
            ant = CAD["nomes"].get(placa)
            if not nome:
                if ant is not None:
                    CAD["nomes"].pop(placa, None); apagados += 1
            elif ant != nome:
                CAD["nomes"][placa] = nome
                CAD.setdefault("ocultas", {}).pop(placa, None)
                novos += ant is None; mudou += ant is not None
        _gravar_cad()
    return {"ok": True, "novos": novos, "alterados": mudou, "apagados": apagados}


@router.put("/baixa")
async def r_baixa(request: Request):
    exigir(request, ["pendentes", "retornos"], 2, "Baixar carga sem retorno")
    b = await request.json()
    cargas = [re.sub(r"\D", "", str(c)).zfill(6) for c in (b.get("cargas") or [b.get("carga")]) if re.sub(r"\D", "", str(c or ""))]
    if not cargas:
        raise HTTPException(400, "Informe a carga.")
    _carregar()
    q = quem(request)
    with TRAVA:
        for c in cargas:
            if b.get("baixar", True):
                CAD["baixas"][c] = {"por": q["nome"], "em": agora(), "obs": str(b.get("obs") or "")[:200]}
            else:
                CAD["baixas"].pop(c, None)
        _gravar_cad()
    return {"ok": True, "cargas": cargas}


@router.put("/baixa-cliente")
async def r_baixa_cliente(request: Request):
    """Baixa manual de um cliente da carga: entregue, ou voltou (com o Cod. Retorno). st=null desfaz."""
    exigir(request, ["pendentes", "retornos"], 2, "Dar baixa no cliente")
    b = await request.json()
    itens = b.get("itens") if isinstance(b.get("itens"), list) else [b]
    _carregar()
    q = quem(request)
    with TRAVA:
        for x in itens[:500]:
            c = re.sub(r"\D", "", str(x.get("carga") or "")).zfill(6)
            cli = re.sub(r"[^A-Z0-9]", "", str(x.get("cli") or "").upper())[:12]
            if c.strip("0") == "" or not cli:
                continue
            k = c + "|" + cli
            st = x.get("st")
            if st in ("entregue", "retorno"):
                CAD["baixas_cli"][k] = {"st": st, "motivo": str(x.get("motivo") or "")[:60] if st == "retorno" else "", "por": q["nome"], "em": agora()}
            else:
                CAD["baixas_cli"].pop(k, None)
        _gravar_cad()
    return {"ok": True}


@router.put("/conferencia")
async def r_conferencia(request: Request):
    exigir(request, "retornos", 2, "Conferir o que voltou")
    b = await request.json()
    k = str(b.get("chave") or "")[:40]
    if not k:
        raise HTTPException(400, "Sem chave.")
    _carregar()
    with TRAVA:
        if b.get("volta") is None:
            CAD["conferencias"].pop(k, None)
        else:
            CAD["conferencias"][k] = {"volta": [int(x) for x in b.get("volta") or []][:50], "por": quem(request)["nome"], "em": agora()}
        _gravar_cad()
    return {"ok": True}


@router.put("/config")
async def r_config(request: Request):
    exigir(request, "cadastros", 3, "Mudar a configuração")
    b = await request.json()
    _carregar()
    with TRAVA:
        if "custo_tentativa" in b:
            CAD["custo_tentativa"] = max(0.0, float(b.get("custo_tentativa") or 0))
        if "dias_sem_retorno" in b:
            CAD["dias_sem_retorno"] = max(0, min(30, int(b.get("dias_sem_retorno") or 0)))
        _gravar_cad()
    return {"ok": True, "cad": {k: CAD[k] for k in ("custo_tentativa", "dias_sem_retorno")}}
