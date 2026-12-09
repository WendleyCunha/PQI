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
import zlib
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
FONTES = ("dai", "rel", "sac", "emb", "bx")
NOMES_FONTE = {"emb": "Entregas do dia (Carga Embarcada)", "dai": "DAI", "rel": "Rel. Conf. Retorno Carga (KINR051)", "sac": "Rel. Query - SAC", "mapa": "Mapa de Entregas", "bx": "Rel. retorno de Cargas (KSOMSR02)"}
CHAVES = {"dai": ("carga", "pedido"), "rel": ("carga", "seq", "nfRaw", "prod", "item", "dup"), "sac": ("prot", "item"), "emb": ("carga",), "bx": ("carga", "seq", "pedido")}

router = APIRouter(prefix="/api/retornos")
H: dict = {}
TRAVA = threading.RLock()
LOTES: dict = {}          # id → {"fonte","dia","gz","n","cargas","pc","atualizado_em","por"} (o conteúdo fica compactado)
ONDE: dict = {}           # fonte → {chave da linha → id do lote}: acha a linha velha sem abrir todos os lotes
VER = {"lotes": 0}        # muda a cada importação/exclusão: invalida o cache do /dados
CACHE_DADOS: dict = {}    # (de, ate, versão) → bytes gzip do /dados (os últimos 3 períodos pedidos)
CAD: dict = {}
EXTRA: dict = {"avulsas": {}, "triagem": {}, "casos": {}, "bi": {}}   # ret_cad "avulsas" (peças que chegaram sem DAI/mapa) e "triagem" (colagem da Triagem AT)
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


PLACA_VAZIA = re.compile(r"^0+\d{0,3}$")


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
    if fonte in ("dai", "emb", "bx"):
        for x in corpo.values():
            c = str(x.get("carga") or "")
            cargas.add(c)
            pl = _placa(x.get("placa"))
            if fonte == "emb" and PLACA_VAZIA.match(pl):   # a Carga Embarcada traz 000-0010 quando o veículo ainda não foi definido
                pl = ""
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
        for nome in ("avulsas", "triagem", "casos", "bi"):
            try:
                EXTRA[nome] = descompactar(docs[nome]["gz"]) if (docs.get(nome) or {}).get("gz") else {}
            except Exception:  # noqa: BLE001
                EXTRA[nome] = {}
        if "status" in docs:                  # o "Status das cargas (OMS)" saiu do módulo: o documento sai do banco
            try:
                fs_del(COL_CAD, "status")
            except Exception:  # noqa: BLE001
                pass
        CAD.update({"nomes": cad.get("nomes") or {}, "baixas": cad.get("baixas") or {}, "conferencias": cad.get("conferencias") or {}, "baixas_cli": cad.get("baixas_cli") or {}, "ocultas": cad.get("ocultas") or {}, "sem_mapa": cad.get("sem_mapa") or {}, "sem_nf": cad.get("sem_nf") or {},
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


def _gravar_extra(nome: str) -> None:
    fs_set(COL_CAD, nome, {"gz": compactar(EXTRA[nome]), "n": len(EXTRA[nome]), "em": agora()})


# ─── Triagem AT · Retornos do CD (colagem do outro sistema) ─────────────
AT_RE = re.compile(r"^AT-(\d{2})(\d{2})-\d+$")
TIPOS_AT = ("Troca", "Avaria", "Retira", "Motivo não informado", "Devolu", "Cancel", "Garantia")


IGNORADOS: list = []


def ler_triagem(texto: str) -> list:
    """Lê a colagem da tela 'Registros mais recentes' da Triagem AT: um bloco por peça, separado por linha em branco.
    produto (código + descrição, '× 2') · tipo · [Fora do catálogo] · AT-AAMM-n · [Pedido] · [Cliente COD · NOME] ·
    [n - defeito] · transportadora · por QUEM · ARMxx · dd/mm hh:mm · Triado em …"""
    out = []
    blocos = re.split(r"\n\s*\n", str(texto or "").replace("\r", ""))
    for b in blocos:
        ls = [l.strip() for l in b.split("\n") if l.strip()]
        i_at = next((i for i, l in enumerate(ls) if AT_RE.match(l)), None)
        if i_at is None or i_at == 0:
            if len(ls) >= 4 and not any(l.startswith(("Registros", "Protocolo, pedido")) for l in ls):
                IGNORADOS.append(ls[0][:60])
            continue
        at = ls[i_at]
        prod_l = ls[0]
        q = 1
        m = re.search(r"\s*[×x]\s*(\d+)\s*$", prod_l)
        if m:
            q, prod_l = int(m.group(1)), prod_l[:m.start()].strip()
        cod, desc = "", prod_l
        m = re.match(r"^([A-Z0-9]{10,})\s+(.+)$", prod_l)
        if m:
            cod, desc = m.group(1), m.group(2)
        r = {"at": at, "cod": cod, "desc": desc[:120], "q": q, "tipo": "", "catalogo": True, "pedido": "", "cli": "", "nome": "",
             "defeito": "", "transp": "", "por": "", "arm": "", "data": "", "hora": ""}
        meio = ls[1:i_at]
        for l in meio:
            if l.lower().startswith("fora do cat"):
                r["catalogo"] = False
            elif not r["tipo"]:
                r["tipo"] = l[:60]
        aa, mm = AT_RE.match(at).groups()
        for l in ls[i_at + 1:]:
            if l.startswith("Pedido "):
                r["pedido"] = re.sub(r"\D", "", l)
                r["pedido"] = "" if r["pedido"].strip("0") == "" else r["pedido"].zfill(6)
            elif l.startswith("Cliente "):
                c = l[8:].split("·", 1)
                r["cli"] = re.sub(r"[^A-Z0-9]", "", c[0].upper())
                r["cli"] = "" if r["cli"].strip("0") == "" else r["cli"]
                r["nome"] = c[1].strip()[:80] if len(c) > 1 else ""
            elif re.match(r"^\d+\s*-\s*\S", l) and not r["defeito"]:
                r["defeito"] = l[:60]
            elif l.startswith("por "):
                r["por"] = l[4:][:60]
            elif re.match(r"^ARM\w+$", l):
                r["arm"] = l[3:]
            elif re.match(r"^\d{2}/\d{2}(\s+\d{2}:\d{2})?$", l):
                d, mes = l[:2], l[3:5]
                ano = 2000 + int(aa)
                if int(mes) > int(mm):          # o AT é do mês da triagem; dezembro colado em janeiro, etc.
                    ano -= 1
                r["data"], r["hora"] = f"{ano}-{mes}-{d}", l[6:11]
            elif l.lower().startswith("triado"):
                r["tempo"] = l[:40]
            elif not r["transp"]:
                r["transp"] = l[:60]
        out.append(r)
    return out


def _dt_br(v: str) -> tuple:
    """'14/10/2026 13:43' → ('2026-10-14', '13:43')"""
    m = re.match(r"^\s*(\d{2})/(\d{2})/(\d{4})(?:\s+(\d{2}:\d{2}))?", str(v or ""))
    return (f"{m.group(3)}-{m.group(2)}-{m.group(1)}", m.group(4) or "") if m else ("", "")


def ler_triagem_csv(texto: str) -> list:
    """Exportação da Triagem AT em CSV (separado por ';', uma linha por peça, cabeçalho 'Protocolo;Lançamento;Chegada;…').
    Devolve os mesmos campos da colagem (o resto do PQI não muda) e mais os que o CSV traz: carga, chegada, triagem, destino…"""
    import csv
    import io
    linhas = list(csv.reader(io.StringIO(str(texto or "").lstrip("\ufeff")), delimiter=";"))
    if not linhas:
        return []
    cab = [re.sub(r"\s+", " ", h).strip().lower() for h in linhas[0]]

    def col(*nomes):
        for n in nomes:
            if n in cab:
                return cab.index(n)
        return None
    I = {k: col(*v) for k, v in {
        "at": ("protocolo",), "chegada": ("chegada",), "inicio": ("início da triagem",), "transp": ("transportadora",), "carga": ("carga",),
        "motorista": ("motorista",), "pedido": ("pedido",), "filial": ("filial pedido",), "cli": ("código do cliente",), "loja": ("loja",),
        "nome": ("nome do cliente",), "cod": ("código do produto",), "desc": ("produto",), "grupo": ("grupo do produto",), "modelo": ("modelo",),
        "medida": ("medida",), "fora": ("fora do catálogo",), "categoria": ("categoria do motivo",), "tipo": ("motivo",), "origem": ("origem",),
        "q": ("qtd",), "embalagem": ("embalagem",), "status": ("status",), "condicao": ("condição",), "defeito": ("ocorrência tqual04",),
        "recuperado": ("recuperado",), "destino": ("destino",), "arm": ("armazém protheus",), "troca_aut": ("troca autorizada",),
        "obs": ("observação",), "obs_tri": ("obs. triagem",), "registrado": ("registrado em",), "por": ("registrado por",),
        "triado_em": ("triado em",), "triado_por": ("triado por",), "horas": ("horas até triagem",)}.items()}
    if I["at"] is None:
        return []
    g = lambda ln, k: (ln[I[k]].strip() if I[k] is not None and I[k] < len(ln) else "")
    out = []
    for ln in linhas[1:]:
        at = g(ln, "at")
        if not AT_RE.match(at):
            if any(x.strip() for x in ln):
                IGNORADOS.append(";".join(ln)[:60])
            continue
        ped = re.sub(r"\D", "", g(ln, "pedido"))
        cli = re.sub(r"[^A-Z0-9]", "", g(ln, "cli").upper())
        carga = re.sub(r"\D", "", g(ln, "carga"))
        dch, hch = _dt_br(g(ln, "chegada"))
        try:
            q = int(float(g(ln, "q").replace(",", ".") or 1))
        except ValueError:
            q = 1
        try:
            horas = float(g(ln, "horas").replace(",", ".")) if g(ln, "horas") else None
        except ValueError:
            horas = None
        arm = g(ln, "arm") or re.sub(r"^ARM", "", g(ln, "destino"))
        out.append({"at": at, "cod": g(ln, "cod"), "desc": g(ln, "desc")[:120], "q": q, "tipo": g(ln, "tipo")[:60],
                    "catalogo": g(ln, "fora").lower() not in ("sim", "s", "true", "1"),
                    "pedido": "" if not ped.strip("0") else ped.zfill(6), "cli": "" if not cli.strip("0") else cli, "nome": g(ln, "nome")[:80],
                    "defeito": g(ln, "defeito")[:60], "transp": g(ln, "transp")[:60], "por": g(ln, "por")[:60], "arm": arm[:4],
                    "data": dch, "hora": hch,
                    # o que só o CSV traz
                    "carga": "" if not carga.strip("0") else carga.zfill(6), "motorista": g(ln, "motorista")[:60], "loja": g(ln, "loja")[:4],
                    "filial": g(ln, "filial")[:4], "grupo": g(ln, "grupo")[:40], "modelo": g(ln, "modelo")[:60], "medida": g(ln, "medida")[:20],
                    "categoria": g(ln, "categoria")[:40], "origem": g(ln, "origem")[:20], "embalagem": g(ln, "embalagem")[:30],
                    "status": g(ln, "status")[:20], "condicao": g(ln, "condicao")[:30], "recuperado": g(ln, "recuperado")[:5],
                    "destino": g(ln, "destino")[:8], "troca_aut": g(ln, "troca_aut").lower() in ("sim", "s", "true", "1"),
                    "obs": g(ln, "obs")[:200], "obs_tri": g(ln, "obs_tri")[:200], "inicio": " ".join(_dt_br(g(ln, "inicio"))).strip(),
                    "registrado": " ".join(_dt_br(g(ln, "registrado"))).strip(), "triado_em": " ".join(_dt_br(g(ln, "triado_em"))).strip(),
                    "triado_por": g(ln, "triado_por")[:60], "horas": horas, "fonte": "csv"})
    return out


def importar_triagem(texto: str, por: str) -> dict:
    IGNORADOS.clear()
    t0 = str(texto or "").lstrip("\ufeff").lstrip()
    csv_ = t0[:200].lower().startswith(("protocolo;", '"protocolo";'))
    regs = ler_triagem_csv(t0) if csv_ else ler_triagem(texto)
    if not regs:
        raise HTTPException(400, "Não achei nenhum registro (AT-…) no arquivo." if csv_ else "Não achei nenhum registro (AT-…) na colagem.")
    _carregar()
    novas = mudou = 0
    with TRAVA:
        T = EXTRA["triagem"]
        for r in regs:
            ant = T.get(r["at"])
            if ant is None:
                novas += 1
            elif {k: v for k, v in ant.items() if k not in ("colado_em", "colado_por")} != r:
                mudou += 1
            else:
                continue
            T[r["at"]] = {**r, "colado_em": agora(), "colado_por": por}
        _gravar_extra("triagem")
    dai, _ = indice_dai()
    peds = set()
    for o in dai.values():
        peds |= o["pedidos"]
    com_ped = [r for r in regs if r["pedido"]]
    return {"lidas": len(regs), "novas": novas, "atualizadas": mudou, "total": len(EXTRA["triagem"]), "ignorados": list(IGNORADOS)[:20], "formato": "csv" if csv_ else "colagem",
            "pedidos": len(com_ped), "pedidos_no_dai": sum(1 for r in com_ped if r["pedido"] in peds)}


def _gravar_cad() -> None:
    fs_set(COL_CAD, "cad", {"gz": compactar(CAD), "em": agora()})   # compactado: o documento do Firestore tem limite de 1 MB


# ─── permissão ───────────────────────────────────────────────────────────
def quem(request: Request) -> dict:
    u = H["usuario_atual"](request) or {}
    return {"email": u.get("email") or "", "nome": u.get("nome") or u.get("email") or ""}


def exigir(request: Request, abas, minimo: int, acao: str) -> None:
    H["exigir_aba"](request, MODULO, abas, minimo, acao)


TODAS = ["painel", "pecas", "assistencia", "motoristas", "ceps", "trocas", "acuracidade", "retornos", "importar", "cadastros"]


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


# ─── VALIDAÇÃO antes de importar (todas as fontes) ─────────────────────
_IDX = {"ver": None, "dai": {}, "ped": {}}


def indice_dai() -> tuple:
    """carga → {dias, pedidos, clientes, placas} e pedido → cargas, de todo o DAI. Refeito só quando algo é importado."""
    _carregar()
    with TRAVA:
        if _IDX["ver"] == VER["lotes"]:
            return _IDX["dai"], _IDX["ped"]
        dai, ped = {}, {}
        for i, l in LOTES.items():
            if l.get("fonte") != "dai":
                continue
            for x in corpo(i).values():
                c = str(x.get("carga") or "")
                o = dai.setdefault(c, {"dias": set(), "pedidos": set(), "clis": set(), "placas": set()})
                o["dias"].add(x.get("data")); o["pedidos"].add(str(x.get("pedido") or "")); o["clis"].add(str(x.get("cli") or "").upper())
                if x.get("placa"):
                    o["placas"].add(_placa(x.get("placa")))
                ped.setdefault(str(x.get("pedido") or ""), set()).add(c)
        _IDX.update(ver=VER["lotes"], dai=dai, ped=ped)
        return dai, ped


def _dias_com(fonte: str) -> set:
    return {l.get("dia") for l in LOTES.values() if l.get("fonte") == fonte}


def _lista(xs, n=12) -> str:
    xs = sorted(xs)
    return ", ".join(xs[:n]) + (f" e mais {len(xs) - n}" if len(xs) > n else "")


def _br(d: str) -> str:
    return f"{d[8:10]}/{d[5:7]}" if d and len(d) >= 10 else str(d or "")


def conferir(fonte: str, linhas=None, mapa=None, arquivo: str = "") -> dict:
    """Confere um arquivo ANTES de entrar no banco. 'bloqueia' = provável arquivo/dia errado: só entra se a pessoa
    confirmar. 'avisos' = entra, mas com o que não bate. 'info' = o que vai acontecer."""
    dai, ped = indice_dai()
    hoje = agora()[:10]
    amanha = (date.fromisoformat(hoje) + timedelta(days=1)).isoformat()
    B, A, I = [], [], []
    dias_dai = _dias_com("dai")
    if fonte == "mapa":
        m = mapa or {}
        ent, emi = m.get("entrega"), str(m.get("emissao") or "")
        cargas = {str(c).zfill(6) for c in (m.get("cargas") or {})} | {str(p.get("carga") or "").zfill(6) for p in m.get("paradas") or []}
        cargas.discard("000000")
        I.append(f"{len(cargas)} cargas · {len(m.get('paradas') or [])} paradas · impresso em {_br(emi)}.")
        if not dia_ok(ent):
            B.append("Informe o dia da entrega.")
        else:
            if emi and ent < emi:
                B.append(f"O dia da entrega ({_br(ent)}) é <b>antes da impressão</b> do mapa ({_br(emi)}).")
            fm = re.search(r"(\d{1,2})[.\-/_ ]\s*(\d{1,2})(?:[.\-/_ ]\s*(\d{2,4}))?", re.sub(r"\(\d+\)", "", arquivo or ""))
            if fm:
                dd, mm = int(fm.group(1)), int(fm.group(2))
                if 1 <= dd <= 31 and 1 <= mm <= 12 and (dd, mm) != (int(ent[8:10]), int(ent[5:7])):
                    B.append(f"O nome do arquivo diz <b>{dd:02d}/{mm:02d}</b>, mas o dia informado é <b>{_br(ent)}</b>.")
        mid = mapa_id(m)
        with TRAVA:
            outros = {}
            for i, l in LOTES.items():
                if l.get("fonte") == "mapa" and i != mid:
                    for c in cargas & (l.get("cargas") or set()):
                        outros[c] = f"{c} (mapa de {_br(l['dia'])})"
            if mid in LOTES:
                A.append(f"Este mapa (impresso {_br(emi)} {m.get('hora', '')}) já foi importado para a entrega de {_br(LOTES[mid]['dia'])}: vai <b>substituir</b>.")
        if outros:
            B.append(f"<b>{len(outros)}</b> carga(s) já estão em <b>outro mapa</b>: {_lista(outros.values(), 8)}.")
        achou = {c: dai[c] for c in cargas if c in dai}
        falta = cargas - set(achou)
        if achou and dia_ok(ent):
            dif = lambda o: min(((date.fromisoformat(ent) - date.fromisoformat(d)).days for d in o["dias"] if d), key=lambda x: abs(x - 1), default=None)
            longe = sorted(c for c, o in achou.items() if not any(d and 1 <= (date.fromisoformat(ent) - date.fromisoformat(d)).days <= 4 for d in o["dias"])
                           and any(d and (date.fromisoformat(ent) - date.fromisoformat(d)).days == 5 for d in o["dias"]))
            if longe:
                A.append(f"<b>{len(longe)}</b> carga(s) com 5 dias entre o DAI e a entrega (feriado?): {_lista(longe, 8)}.")
            fora = sorted(c for c, o in achou.items() if not any(d and 1 <= (date.fromisoformat(ent) - date.fromisoformat(d)).days <= 5 for d in o["dias"]))
            if fora:
                dias = sorted({d for c in fora for d in dai[c]["dias"] if d})
                B.append(f"<b>{len(fora)}</b> de {len(achou)} cargas saíram no DAI em <b>{', '.join(_br(d) for d in dias[:4])}</b>: a entrega de {_br(ent)} não combina (o normal é o dia útil seguinte ao DAI). Cargas: {_lista(fora, 8)}.")
        if falta:
            perto = emi and any(d in dias_dai for d in (emi, (date.fromisoformat(emi) - timedelta(days=1)).isoformat() if dia_ok(emi) else ""))
            if not achou and perto:
                B.append(f"<b>Nenhuma</b> das {len(cargas)} cargas deste mapa está no DAI, que já tem o dia {_br(emi)}: é mesmo o mapa certo?")
            else:
                A.append(f"<b>{len(falta)}</b> carga(s) não estão no DAI{'' if perto else ' (o DAI desse dia ainda não foi importado)'}: {_lista(falta, 10)}.")
        pv_total = pv_ok = 0
        pv_outra = set()
        for p in m.get("paradas") or []:
            c, pv = str(p.get("carga") or "").zfill(6), str(p.get("pv") or "").zfill(6)
            if c not in achou or not pv.strip("0"):
                continue
            pv_total += 1
            if pv in achou[c]["pedidos"]:
                pv_ok += 1
            elif ped.get(pv) and c not in ped[pv]:
                pv_outra.add(f"PV {pv} (mapa: carga {c} · DAI: carga {', '.join(sorted(ped[pv]))})")
        if pv_total:
            I.append(f"PV conferidos com o DAI: <b>{pv_ok} de {pv_total}</b> (troca/retira nem sempre tem PV no DAI).")
        if pv_outra:
            A.append(f"<b>{len(pv_outra)}</b> PV estão no DAI em <b>outra carga</b>: {_lista(pv_outra, 5)}.")
        emb = set()
        with TRAVA:
            for l in LOTES.values():
                if l.get("fonte") == "emb":
                    emb |= l.get("cargas") or set()
        if emb and cargas - emb and dia_ok(emi) and any(l.get("fonte") == "emb" and abs((date.fromisoformat(l["dia"]) - date.fromisoformat(emi)).days) <= 1 for l in LOTES.values()):
            A.append(f"<b>{len(cargas - emb)}</b> carga(s) fora das Entregas do dia: {_lista(cargas - emb, 10)}.")
        return {"bloqueia": B, "avisos": A, "info": I}
    L = [x for x in (linhas or []) if isinstance(x, dict)]
    datas = [str(x.get("data") or "")[:10] for x in L]
    validas = [d for d in datas if dia_ok(d)]
    if not validas:
        return {"bloqueia": ["Nenhuma linha com data válida: é mesmo este relatório?"], "avisos": [], "info": []}
    I.append(f"{len(L)} linhas · de <b>{_br(min(validas))}/{min(validas)[:4]}</b> a <b>{_br(max(validas))}/{max(validas)[:4]}</b>.")
    sem = len(datas) - len(validas)
    if sem:
        A.append(f"<b>{sem}</b> linha(s) sem data: serão ignoradas.")
    futuras = [d for d in validas if d > amanha]
    if futuras:
        (B if len(futuras) > len(validas) * 0.05 else A).append(f"<b>{len(futuras)}</b> linha(s) com data no <b>futuro</b> (até {_br(max(futuras))}/{max(futuras)[:4]}).")
    antigas = [d for d in validas if d < (date.fromisoformat(hoje) - timedelta(days=730)).isoformat()]
    if antigas:
        A.append(f"<b>{len(antigas)}</b> linha(s) com mais de 2 anos (desde {_br(min(antigas))}/{min(antigas)[:4]}).")
    ja = sorted({d for d in validas if d in _dias_com(fonte)})
    if ja:
        I.append(f"{len(ja)} dia(s) já existem no banco: o que for igual fica, o que mudou é atualizado.")
    if fonte == "dai":
        vazios = sum(1 for x in L if not str(x.get("carga") or "").strip("0") or not str(x.get("pedido") or "").strip("0"))
        if vazios:
            A.append(f"<b>{vazios}</b> linha(s) sem carga ou sem pedido.")
        cd = {}
        for x in L:
            cd.setdefault(str(x.get("carga") or ""), set()).add(str(x.get("data") or "")[:10])
        multi = [c for c, ds in cd.items() if len(ds) > 1 and c]
        if multi:
            A.append(f"<b>{len(multi)}</b> carga(s) com mais de um dia no arquivo: {_lista(multi, 8)}.")
        muda = sorted({c for c, ds in cd.items() if c in dai and not (ds & dai[c]["dias"])})
        if muda:
            A.append(f"<b>{len(muda)}</b> carga(s) já estão no banco com <b>outro dia</b>: {_lista(muda, 8)}.")
    elif fonte in ("rel", "emb"):
        cargas = {str(x.get("carga") or "").zfill(6) for x in L} - {"000000"}
        falta = sorted(c for c in cargas if c not in dai)
        if falta:
            (B if len(falta) == len(cargas) and dias_dai and min(validas) >= min(dias_dai) else A).append(
                f"<b>{len(falta)}</b> de {len(cargas)} carga(s) não estão no DAI: {_lista(falta, 10)}.")
        else:
            I.append(f"Todas as {len(cargas)} cargas estão no DAI.")
        if fonte == "rel":
            troca = lambda x: str(x.get("motivo") or "")[:2] in ("13", "16", "33")   # troca/retira sai sem NF de venda: não aparece no DAI
            fora = sorted({f"{str(x.get('cli') or '').upper()} na carga {str(x.get('carga') or '').zfill(6)}" for x in L
                           if not troca(x) and str(x.get("carga") or "").zfill(6) in dai and str(x.get("cli") or "").upper() not in dai[str(x.get("carga") or "").zfill(6)]["clis"]})
            if fora:
                A.append(f"<b>{len(fora)}</b> cliente(s) não estão nessa carga no DAI (fora as trocas 13/16/33, que não saem no DAI; pode ser troca com outro motivo): {_lista(fora, 6)}.")
            sem_cod = sum(1 for x in L if not re.match(r"^\d{2}\s*-", str(x.get("motivo") or "")))
            if sem_cod:
                A.append(f"<b>{sem_cod}</b> linha(s) sem o código do motivo (ex.: 04-CLIENTE AUSENTE).")
        else:
            dif = sorted(f"{str(x.get('carga')).zfill(6)} ({_placa(x.get('placa'))} × DAI {'/'.join(sorted(dai[str(x.get('carga')).zfill(6)]['placas']))})" for x in L
                         if not PLACA_VAZIA.match(_placa(x.get("placa"))) and str(x.get("carga") or "").zfill(6) in dai and dai[str(x.get("carga")).zfill(6)]["placas"] and _placa(x.get("placa")) not in dai[str(x.get("carga")).zfill(6)]["placas"])
            if dif:
                A.append(f"<b>{len(dif)}</b> carga(s) com placa diferente do DAI: {_lista(dif, 6)}.")
    elif fonte == "bx":
        _conferir_bx(L, dai, ped, B, A, I)
    elif fonte == "sac":
        sem_p = sum(1 for x in L if not str(x.get("prot") or "").strip())
        if sem_p:
            A.append(f"<b>{sem_p}</b> linha(s) sem protocolo: serão ignoradas.")
        clis = {str(x.get("cli") or "").upper() for x in L} - {""}
        conhecidos = set()
        for o in dai.values():
            conhecidos |= o["clis"]
        I.append(f"{len(clis & conhecidos)} de {len(clis)} clientes do SAC aparecem no DAI.")
    return {"bloqueia": B, "avisos": A, "info": I}


BX_ENTREGUE = {"01", "02", "03", "42", "13"}   # KSOMSR02: entregue (13 = troca efetuada)
BX_PARCIAL = {"11", "39"}                        # parcial; o resto = voltou
BX_TROCA = {"13", "16", "33"}                    # troca/retira: sai sem NF de venda, não aparece no DAI


def _cod(t) -> str:
    m = re.match(r"^\s*(\d{2})", str(t or ""))
    return m.group(1) if m else ""


def _rel_por_cli() -> dict:
    """KINR051: carga|cliente → códigos de retorno (para achar a divergência com o KSOMSR02)."""
    out = {}
    with TRAVA:
        for i, l in LOTES.items():
            if l.get("fonte") == "rel":
                for x in corpo(i).values():
                    out.setdefault(str(x.get("carga") or "").zfill(6) + "|" + str(x.get("cli") or "").upper(), set()).add(_cod(x.get("motivo")))
    return out


def _conferir_bx(L, dai, ped, B, A, I) -> None:
    """KSOMSR02 (Rel. retorno de Cargas): a baixa do sistema, pedido a pedido. Confere com o DAI e com o KINR051."""
    C = lambda x: str(x.get("carga") or "").zfill(6)
    P = lambda x: str(x.get("pedido") or "").strip()
    sem_tipo = [x for x in L if not _cod(x.get("tipo"))]
    if sem_tipo:
        (B if len(sem_tipo) > len(L) * 0.05 else A).append(f"<b>{len(sem_tipo)}</b> linha(s) sem o código do tipo (ex.: 01 - ENTREGA CONCLUIDA): é mesmo o KSOMSR02?")
    vazios = sum(1 for x in L if not C(x).strip("0") or not P(x).strip("0"))
    if vazios:
        A.append(f"<b>{vazios}</b> linha(s) sem carga ou sem pedido.")
    cargas = {C(x) for x in L} - {"000000"}
    fora = sorted(c for c in cargas if c not in dai)
    dias_dai = _dias_com("dai")
    validas = [str(x.get("data") or "")[:10] for x in L if dia_ok(str(x.get("data") or "")[:10])]
    if fora:
        (B if len(fora) == len(cargas) and dias_dai and validas and min(validas) >= min(dias_dai) else A).append(
            f"<b>{len(fora)}</b> de {len(cargas)} carga(s) não estão no DAI (o DAI desse dia foi importado?): {_lista(fora, 10)}.")
    else:
        I.append(f"Todas as {len(cargas)} cargas estão no DAI.")
    sem_nf, outra, troca_fora, cli_dif, antes = set(), set(), set(), set(), set()
    for x in L:
        c, p, cod = C(x), P(x), _cod(x.get("tipo"))
        if c not in dai or not p.strip("0"):
            continue
        p6 = p.zfill(6)
        if p6 in dai[c]["pedidos"]:
            cli = str(x.get("cli") or "").upper()
            if cli and dai[c]["clis"] and cli not in dai[c]["clis"]:
                cli_dif.add(f"pedido {p6} ({cli}) na carga {c}")
            d = str(x.get("data") or "")[:10]
            if dia_ok(d) and all(dd and d < dd for dd in dai[c]["dias"]):
                antes.add(f"{c} (baixa {_br(d)} · DAI {', '.join(_br(dd) for dd in sorted(dai[c]['dias']) if dd)})")
        elif ped.get(p6):
            outra.add(f"pedido {p6}: KSOMSR02 carga {c} · DAI carga {', '.join(sorted(ped[p6]))}")
        elif cod in BX_TROCA:
            troca_fora.add(p6)
        else:
            sem_nf.add(f"pedido {p6} na carga {c} ({str(x.get('tipo') or '')[:28]})")
    if sem_nf:
        A.append(f"<b>{len(sem_nf)}</b> entrega(s) <b>sem NF no DAI</b>: a carga está no DAI, mas o pedido não (NF cancelada?). Vão para a lista <b>Sem NF</b> em Retornos, para tratativa: {_lista(sem_nf, 6)}.")
    if outra:
        A.append(f"<b>{len(outra)}</b> pedido(s) baixados numa carga e faturados em <b>outra</b> no DAI (re-entrega?): {_lista(outra, 5)}.")
    if troca_fora:
        I.append(f"{len(troca_fora)} troca(s)/retira(s) (13/16/33) fora do DAI: normal, saem sem NF de venda.")
    if cli_dif:
        A.append(f"<b>{len(cli_dif)}</b> pedido(s) com <b>cliente diferente</b> do DAI: {_lista(cli_dif, 5)}.")
    if antes:
        A.append(f"<b>{len(antes)}</b> carga(s) com a baixa <b>antes</b> da data do DAI: {_lista(antes, 5)}.")
    tipos = {}
    for x in L:
        tipos.setdefault(C(x) + "|" + P(x), set()).add(_cod(x.get("tipo")))
    dois = sorted(k.replace("|", " · pedido ") for k, t in tipos.items() if len(t - {""}) > 1)
    if dois:
        A.append(f"<b>{len(dois)}</b> pedido(s) com <b>dois tipos diferentes</b> na mesma carga: {_lista(dois, 5)}.")
    rel = _rel_por_cli()
    conflito = sorted({f"{C(x)} · {str(x.get('cli') or '').upper()}" for x in L if _cod(x.get("tipo")) in BX_ENTREGUE - {"13"}
                       and (rel.get(C(x) + "|" + str(x.get("cli") or "").upper()) or set()) - {"13", "33", ""}})
    if conflito:
        A.append(f"<b>{len(conflito)}</b> cliente(s) <b>entregues</b> no KSOMSR02 com peça voltando no KINR051 (o KINR051 manda nas peças; a baixa fica a do KSOMSR02): {_lista(conflito, 5)}.")
    cont = {}
    for x in L:
        k = _cod(x.get("tipo")) or "?"
        cont[k] = cont.get(k, 0) + 1
    ent = sum(n for k, n in cont.items() if k in BX_ENTREGUE); par = sum(n for k, n in cont.items() if k in BX_PARCIAL)
    I.append(f"Entregue: <b>{ent}</b> · parcial (11/39): <b>{par}</b> · voltou: <b>{len(L) - ent - par}</b> · por tipo: " + ", ".join(f"{k}: {n}" for k, n in sorted(cont.items(), key=lambda kv: -kv[1])))
    with TRAVA:
        ja = ONDE.get("bx") or {}
        novos = sum(1 for x in L if chave("bx", x) not in ja)
    I.append(f"{novos} linha(s) novas · {len(L) - novos} já estavam no banco (o que mudou é atualizado, nada duplica).")


def sem_nf() -> dict:
    """Entregas do KSOMSR02 sem NF no DAI: a carga está no DAI, o pedido não (fora troca/retira). Para tratativa."""
    dai, ped = indice_dai()
    out = []
    with TRAVA:
        ids = [i for i, l in LOTES.items() if l.get("fonte") == "bx"]
    for i in ids:
        for x in corpo(i).values():
            c, p = str(x.get("carga") or "").zfill(6), str(x.get("pedido") or "").strip().zfill(6)
            if c not in dai or not p.strip("0") or p in dai[c]["pedidos"] or ped.get(p) or _cod(x.get("tipo")) in BX_TROCA:
                continue
            k = c + "|" + p
            out.append({"k": k, "carga": c, "pedido": p, "seq": x.get("seq"), "data": x.get("data"), "tipo": x.get("tipo"), "cli": x.get("cli"), "nome": x.get("nome"),
                        "mot": x.get("motNome") or x.get("mot"), "emissao": x.get("emissao"), "obs": x.get("obs"), "trat": (CAD.get("sem_nf") or {}).get(k)})
    out.sort(key=lambda x: (x["data"] or "", x["carga"]))
    return {"linhas": out, "abertas": sum(1 for x in out if not x["trat"])}


@router.get("/sem-nf")
def r_sem_nf(request: Request):
    exigir(request, TODAS, 1, "Ver entregas sem NF")
    return sem_nf()


@router.put("/sem-nf")
async def r_sem_nf_trat(request: Request):
    """Tratativa da entrega sem NF: anota o que foi feito (ou desfaz)."""
    exigir(request, "retornos", 2, "Tratar entrega sem NF")
    b = await request.json()
    ks = [str(k)[:20] for k in (b.get("itens") or []) if re.match(r"^\d{6}\|\d{6}$", str(k))][:500]
    nota = str(b.get("nota") or "").strip()[:200]
    if not ks or (not nota and not b.get("desfazer")):
        raise HTTPException(400, "Informe os pedidos e o que foi feito.")
    _carregar()
    q = quem(request)
    with TRAVA:
        for k in ks:
            if b.get("desfazer"):
                CAD["sem_nf"].pop(k, None)
            else:
                CAD["sem_nf"][k] = {"nota": nota, "por": q["nome"], "em": agora()}
        _gravar_cad()
    return {"ok": True, "n": len(ks)}


def auditoria() -> dict:
    """Passa a mesma conferência da importação no que JÁ está gravado: mapa a mapa, e cada relatório inteiro."""
    _carregar()
    with TRAVA:
        ids = list(LOTES.items())
    mapas = []
    for i, l in ids:
        if l.get("fonte") != "mapa":
            continue
        m = corpo(i)
        m["entrega"] = l["dia"]
        c = conferir("mapa", mapa=m, arquivo=str(l.get("arquivo") or m.get("arquivo") or ""))
        c["avisos"] = [x for x in c["avisos"] if "substituir" not in x]
        if c["bloqueia"] or c["avisos"]:
            mapas.append({"id": i, "dia": l["dia"], "arquivo": l.get("arquivo") or m.get("arquivo") or "", "emissao": m.get("emissao"), "por": l.get("por"), **c})
    out = {"mapas": sorted(mapas, key=lambda x: x["dia"]), "n_mapas": sum(1 for _, l in ids if l.get("fonte") == "mapa")}
    for f in ("dai", "rel", "sac", "emb", "bx"):
        linhas = [r for i, l in ids if l.get("fonte") == f for r in corpo(i).values()]
        if linhas:
            c = conferir(f, linhas=linhas)
            c["info"] = [x for x in c["info"] if "já existem no banco" not in x]
            out[f] = c
    return out


@router.get("/auditoria")
def r_auditoria(request: Request):
    exigir(request, "importar", 1, "Auditar a base")
    return _gz_json(request, auditoria())


@router.post("/conferir")
async def r_conferir(request: Request):
    exigir(request, "importar", 2, "Conferir relatório")
    b = await request.json()
    return conferir(str(b.get("fonte") or ""), b.get("linhas"), b.get("mapa"), str(b.get("arquivo") or ""))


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
    jan = {"dai": (de, ate), "mapa": (de, ate), "emb": ((d0 - timedelta(days=3)).isoformat(), ate), "rel": (de, (d1 + timedelta(days=30)).isoformat()), "bx": (de, (d1 + timedelta(days=30)).isoformat()),
           "sac": ((d0 - timedelta(days=120)).isoformat(), (d1 + timedelta(days=30)).isoformat())}
    out = {"dai": [], "rel": [], "sac": [], "emb": [], "bx": [], "mapas": []}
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


MAPA_FORA = ("fones", "endereco", "compl", "obs", "ref", "periodo")   # campos do mapa que a tela não usa: não trafegam


def _ids_periodo(de: str, ate: str) -> list:
    d0, d1 = date.fromisoformat(de), date.fromisoformat(ate)
    jan = {"dai": (de, ate), "mapa": (de, ate), "emb": ((d0 - timedelta(days=3)).isoformat(), ate), "rel": (de, (d1 + timedelta(days=30)).isoformat()), "bx": (de, (d1 + timedelta(days=30)).isoformat()),
           "sac": ((d0 - timedelta(days=120)).isoformat(), (d1 + timedelta(days=30)).isoformat())}
    with TRAVA:
        return sorted([i for i, l in LOTES.items() if l.get("fonte") in jan and jan[l["fonte"]][0] <= (l.get("dia") or "") <= jan[l["fonte"]][1]], key=lambda i: LOTES[i]["dia"] or "")


def dados_gz(de: str, ate: str) -> bytes:
    """O mesmo /dados, montado em partes: abre um lote por vez e já compacta. Assim o período 'Geral' (o ano
    todo) não precisa caber inteiro na memória do servidor grátis."""
    _carregar()
    ids = _ids_periodo(de, ate)
    z = zlib.compressobj(5, zlib.DEFLATED, 31)
    partes = []
    put = lambda b: partes.append(z.compress(b))
    dump = lambda o: json.dumps(o, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    put(b"{")
    for n, (chave, fonte) in enumerate((("dai", "dai"), ("rel", "rel"), ("sac", "sac"), ("emb", "emb"), ("bx", "bx"), ("mapas", "mapa"))):
        put((',' if n else '') .encode() + dump(chave) + b":[")
        primeiro = True
        for i in ids:
            if LOTES.get(i, {}).get("fonte") != fonte:
                continue
            c = corpo(i)
            itens = [{**c, "paradas": [{k: v for k, v in p.items() if k not in MAPA_FORA} for p in c.get("paradas", [])]}] if fonte == "mapa" else list(c.values())
            for x in itens:
                put((b"" if primeiro else b",") + dump(x))
                primeiro = False
            del c, itens
        put(b"]")
    put(b',"periodo":' + dump({"de": de, "ate": ate}) + b"}")
    partes.append(z.flush())
    return b"".join(partes)


def estado(de: str, ate: str) -> dict:
    """O leve, que muda a todo clique: nomes, baixas, conferências e o que vem da Qualidade."""
    _carregar()
    with TRAVA:
        out = {"cad": json.loads(json.dumps(CAD)), "avulsas": list(EXTRA["avulsas"].values()), "triagem": list(EXTRA["triagem"].values()), "casos": EXTRA["casos"], "bi": EXTRA["bi"]}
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
def inicio_base() -> str:
    """O primeiro dia com envio no banco (DAI, mapa ou Entregas do dia): o começo do período 'Geral'."""
    with TRAVA:
        ds = [l["dia"] for l in LOTES.values() if l.get("fonte") in ("dai", "mapa", "emb") and l.get("dia")]
    return min(ds) if ds else date.today().isoformat()


def _periodo(de: Optional[str], ate: Optional[str]) -> tuple:
    hoje = date.today()
    if de == "geral":
        _carregar()
        de = inicio_base()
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
        gz = dados_gz(de, ate)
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
    if not b.get("confirmado"):   # sem a conferência aceita na tela: confere aqui e recusa o que parece errado
        c = conferir(fonte, b.get("linhas"), b.get("mapa"), str(b.get("arquivo") or (b.get("mapa") or {}).get("arquivo") or ""))
        if c["bloqueia"]:
            raise HTTPException(422, "Conferência: " + " · ".join(re.sub("<[^>]+>", "", x) for x in c["bloqueia"]))
    if fonte == "mapa":
        return importar_mapa(b.get("mapa") or {}, quem(request)["nome"], bool(b.get("substituir")))
    linhas = b.get("linhas")
    if not isinstance(linhas, list) or not linhas:
        raise HTTPException(400, "Nenhuma linha recebida.")
    if len(linhas) > 60000:
        raise HTTPException(400, "Arquivo grande demais: divida em partes de até 60 mil linhas.")
    return importar_linhas(fonte, linhas, str(b.get("arquivo") or ""), quem(request)["nome"])


def resumo() -> dict:
    """Por relatório: total, dias com dado, última atualização (quando e quem) e o que parece faltar."""
    _carregar()
    out = {f: {"linhas": 0, "dias": {}, "atualizado_em": None, "por": None, "arquivo": None} for f in ("emb", "dai", "rel", "mapa", "sac", "bx")}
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
    out["fase1"] = fase1()
    out["pend_mapa"] = pend_mapas()
    out["sem_nf"] = sem_nf()["abertas"] if any(l.get("fonte") == "bx" for l in LOTES.values()) else 0
    return out


def _dia_util_seguinte(d: str) -> str:
    x = date.fromisoformat(d) + timedelta(days=1)
    return (x + timedelta(days=1)).isoformat() if x.weekday() == 6 else x.isoformat()


def pend_mapas(dias: int = 90) -> dict:
    """MAPAS: de 100% das cargas que saíram (DAI ou Entregas do dia) nos últimos 90 dias, quantas estão num Mapa
    de Entregas, quantas faltam e quantas foram dispensadas. Uma conta só: total = com mapa + sem mapa + dispensadas.
    As que faltam vêm por dia de saída: 'dia' = não há PDF nenhum da entrega; 'soltas' = o PDF existe, mas a carga não está nele."""
    lim = (date.fromisoformat(agora()[:10]) - timedelta(days=dias)).isoformat()
    dispensa = CAD.get("sem_mapa") or {}
    with TRAVA:
        em_mapa, dias_mapa, mapa_recente = set(), set(), set()
        for l in LOTES.values():
            if l.get("fonte") == "mapa":
                cs = {str(c).zfill(6) for c in (l.get("cargas") or ())}
                em_mapa |= cs
                dias_mapa.add(l["dia"])
                if l["dia"] >= lim:
                    mapa_recente |= cs
        saiu = {}
        for l in LOTES.values():
            if l.get("fonte") in ("dai", "emb") and (l.get("dia") or "") >= lim:
                for c in l.get("cargas") or ():
                    c = str(c).zfill(6)
                    if not c.strip("0"):
                        continue
                    o = saiu.setdefault(c, {"dia": l["dia"], "fontes": set()})
                    o["dia"] = min(o["dia"], l["dia"])
                    o["fontes"].add("DAI" if l["fonte"] == "dai" else "Entregas do dia")
    com = {c for c in saiu if c in em_mapa}
    disp = {c for c in saiu if c not in com and c in dispensa}
    falta = {c: o for c, o in saiu.items() if c not in com and c not in disp}
    por_dia = {}
    for c, o in falta.items():
        por_dia.setdefault(o["dia"], []).append({"carga": c, "fontes": sorted(o["fontes"])})
    lista = []
    for d, cs in sorted(por_dia.items(), reverse=True):
        ent = _dia_util_seguinte(d)
        lista.append({"saida": d, "entrega": ent, "tipo": "soltas" if ent in dias_mapa else "dia", "cargas": sorted(cs, key=lambda x: x["carga"])})
    return {"desde": lim, "total": len(saiu), "com_mapa": len(com), "sem_mapa": len(falta), "dispensadas": len(disp),
            "dias_sem_pdf": sum(1 for x in lista if x["tipo"] == "dia"), "cargas_dias_sem_pdf": sum(len(x["cargas"]) for x in lista if x["tipo"] == "dia"),
            "mapa_sem_saida": sorted(mapa_recente - set(saiu))[:300], "dias": lista}


@router.get("/carga/{carga}")
def r_carga(carga: str, request: Request):
    """Tudo que se sabe de uma carga: pedidos e clientes do DAI, a linha das Entregas do dia e em que mapa está."""
    exigir(request, TODAS, 1, "Ver a carga")
    c = re.sub(r"\D", "", carga).zfill(6)
    _carregar()
    out = {"carga": c, "dai": [], "emb": [], "mapas": []}
    with TRAVA:
        for i, l in LOTES.items():
            if c not in {str(x).zfill(6) for x in (l.get("cargas") or ())}:
                continue
            b = corpo(i)
            if l["fonte"] in ("dai", "emb"):
                out[l["fonte"]] += [x for x in b.values() if str(x.get("carga") or "").zfill(6) == c]
            elif l["fonte"] == "mapa":
                out["mapas"].append({"entrega": l["dia"], "arquivo": l.get("arquivo"), "paradas": [{"seq": p.get("seq"), "pv": p.get("pv"), "cliente": p.get("cliente"), "nome": p.get("nome"), "classe": p.get("classe")}
                                                                                                   for p in b.get("paradas", []) if str(p.get("carga") or "").zfill(6) == c]})
    out["sem_mapa"] = (CAD.get("sem_mapa") or {}).get(c)
    with TRAVA:
        rel = [x for i, l in LOTES.items() if l.get("fonte") == "rel" for x in corpo(i).values() if str(x.get("carga") or "").zfill(6) == c] if any(
            l.get("fonte") == "rel" for l in LOTES.values()) else []
    out["rel"] = [{"cli": x.get("cli"), "motivo": x.get("motivo"), "desc": x.get("desc"), "q": x.get("q"), "data": x.get("data")} for x in rel]
    with TRAVA:
        out["bx"] = [{k: x.get(k) for k in ("pedido", "cli", "tipo", "data", "seq", "motNome")} for i, l in LOTES.items() if l.get("fonte") == "bx" and c in (l.get("cargas") or ())
                     for x in corpo(i).values() if str(x.get("carga") or "").zfill(6) == c]
    return out


@router.put("/sem-mapa")
async def r_sem_mapa(request: Request):
    """Carga que não tem Mapa de Entregas mesmo (loja, retira no balcão…): sai da pendência, com o motivo."""
    exigir(request, "importar", 2, "Dispensar mapa")
    b = await request.json()
    cargas = [str(c).zfill(6) for c in (b.get("cargas") or []) if str(c).strip("0")][:500]
    motivo = str(b.get("motivo") or "").strip()[:120]
    if not cargas or not motivo:
        raise HTTPException(400, "Informe as cargas e o motivo.")
    q = quem(request)
    _carregar()
    with TRAVA:
        for c in cargas:
            if b.get("desfazer"):
                CAD["sem_mapa"].pop(c, None)
            else:
                CAD["sem_mapa"][c] = {"motivo": motivo, "por": q["nome"], "em": agora()}
        _gravar_cad()
    return {"ok": True, "n": len(cargas)}


def fase1() -> dict:
    """FASE 1 · o que saiu: Mapa de Entregas × Entregas do dia (Carga Embarcada, KSOMSR04). As cargas precisam
    estar nas duas listas e com a mesma placa. Só se compara no período em que as duas foram importadas."""
    mapa, emb = {}, {}
    with TRAVA:
        for l in LOTES.values():
            alvo = mapa if l.get("fonte") == "mapa" else emb if l.get("fonte") == "emb" else None
            if alvo is None:
                continue
            for c in l.get("cargas") or ():
                alvo.setdefault(c, {"dia": l["dia"], "placas": set()})
            for pl, cs in (l.get("pc") or {}).items():
                for c in cs:
                    alvo.setdefault(c, {"dia": l["dia"], "placas": set()})["placas"].add(pl)
    if not mapa or not emb:
        return {"ok": False, "so_mapa": [], "so_emb": [], "placa": [], "conferidas": 0}
    dm = sorted(x["dia"] for x in mapa.values()); de_ = sorted(x["dia"] for x in emb.values())
    ini, fim = max(dm[0], de_[0]), min(dm[-1], de_[-1])
    if (date.fromisoformat(ini) - date.fromisoformat(fim)).days > 2:   # nenhum dia em comum (o mapa é do dia da entrega; a embarcada, do embarque)
        return {"ok": False, "sem_comum": True, "so_mapa": [], "so_emb": [], "placa": [], "conferidas": 0}
    dias_emb = {x["dia"] for x in emb.values()}; dias_map = {x["dia"] for x in mapa.values()}
    # só compara o dia que tem as DUAS listas: a embarcada é do dia da saída; o mapa, do dia útil seguinte
    tem_emb = lambda d: any((date.fromisoformat(d) - timedelta(days=k)).isoformat() in dias_emb for k in range(1, 4))
    tem_map = lambda d: any((date.fromisoformat(d) + timedelta(days=k)).isoformat() in dias_map for k in range(1, 4))
    so_mapa = sorted([{"carga": c, "dia": x["dia"], "placa": "/".join(sorted(x["placas"]))} for c, x in mapa.items() if c not in emb and tem_emb(x["dia"])], key=lambda x: (x["dia"], x["carga"]))
    so_emb = sorted([{"carga": c, "dia": x["dia"], "placa": "/".join(sorted(x["placas"]))} for c, x in emb.items() if c not in mapa and tem_map(x["dia"])], key=lambda x: (x["dia"], x["carga"]))
    placa = sorted([{"carga": c, "dia": emb[c]["dia"], "mapa": "/".join(sorted(mapa[c]["placas"])), "emb": "/".join(sorted(emb[c]["placas"]))}
                    for c in mapa.keys() & emb.keys() if mapa[c]["placas"] and emb[c]["placas"] and not (mapa[c]["placas"] & emb[c]["placas"])], key=lambda x: (x["dia"], x["carga"]))
    return {"ok": True, "de": ini, "ate": fim, "conferidas": len(mapa.keys() & emb.keys()), "so_mapa": so_mapa[-300:], "so_emb": so_emb[-300:], "placa": placa[-300:]}


# ─── AMARRAÇÃO · FASE 1: Programação de cargas × Mapa × DAI (NF) × Baixa ─────────────────────────────
_AMR = {"ver": None}


def _amarracao_base() -> dict:
    """O pesado da amarração (muda só quando se importa): em que relatório cada carga aparece, em que dia, e os pedidos
    de entrega de cada Mapa de Entregas. Olha a base INTEIRA (não o período), para não acusar falta na virada do período."""
    _carregar()
    with TRAVA:
        if _AMR["ver"] == VER["lotes"]:
            return _AMR
        itens = list(LOTES.items())
    fonte_c = {"emb": {}, "mapa": {}, "dai": {}, "bx": {}, "rel": {}}
    dias = {f: set() for f in fonte_c}
    emb_info, mapa_ped = {}, []
    for i, l in itens:
        f = l.get("fonte")
        if f not in fonte_c:
            continue
        dia = l.get("dia") or ""
        dias[f].add(dia)
        cs = l.get("cargas") or ()
        if f in ("rel", "emb", "mapa"):   # o KINR051 não guarda as cargas no lote; a embarcada e o mapa precisam do corpo
            b = corpo(i)
            if f == "rel":
                cs = {str(x.get("carga") or "").zfill(6) for x in b.values()}
            elif f == "emb":
                for x in b.values():
                    c = str(x.get("carga") or "").zfill(6)
                    emb_info[c] = {"tipo": x.get("tipo") or "", "local": x.get("local") or "", "pontos": x.get("pontos"), "transp": x.get("transp") or x.get("motorista") or "",
                                   "placa": "" if PLACA_VAZIA.match(_placa(x.get("placa"))) else _placa(x.get("placa"))}
            else:
                for pp in b.get("paradas", []):
                    mapa_ped.append({"carga": str(pp.get("carga") or "").zfill(6), "pv": str(pp.get("pv") or "").strip().zfill(6), "nf": pp.get("nf") or "",
                                     "classe": pp.get("classe") or "", "cli": pp.get("cliente") or "", "nome": pp.get("nome") or "", "seq": pp.get("seq"), "entrega": dia})
        for c in cs:
            c = str(c).zfill(6)
            if c.strip("0"):
                d = fonte_c[f].get(c)
                fonte_c[f][c] = min(d, dia) if d else dia
    with TRAVA:
        _AMR.update(ver=VER["lotes"], c=fonte_c, dias=dias, emb=emb_info, mapa_ped=mapa_ped)
        return _AMR


def _perto(dia: str, dias: set, antes: int, depois: int) -> bool:
    """Há relatório importado perto deste dia? (se não há, a falta é de importação, não erro da operação)"""
    if not dia_ok(dia):
        return False
    d = date.fromisoformat(dia)
    return any((d + timedelta(days=k)).isoformat() in dias for k in range(-antes, depois + 1))


AMR_SIT = {   # P = programação (Carga Embarcada) · M = mapa · D = DAI (NF) · B = baixa
    "ok": ("ok", "Completa", "Programada, com mapa, com NF e com baixa."),
    "sem_baixa": ("amb", "Sem baixa", "Saiu certinha (programação, mapa e NF), mas ainda não tem baixa."),
    "mapa_sem_nf": ("bad", "Mapa sem NF", "Está no Mapa de Entregas (o PDF que a operação usa para conferir e entregar), mas a carga não está no DAI: saiu sem nota ou a nota foi cancelada."),
    "prog_sem_mapa_nf": ("bad", "Programada sem mapa e sem NF", "Está na programação de cargas (transportadora), mas não tem mapa nem NF: carga que não existe sendo paga?"),
    "prog_sem_mapa": ("bad", "Programada e faturada sem mapa", "Tem NF e está na programação, mas não há Mapa de Entregas: a operação saiu sem o PDF?"),
    "mapa_sem_prog": ("amb", "Mapa sem programação", "Está no mapa (e no DAI), mas não na programação de cargas: a transportadora não recebeu esta carga?"),
    "nf_sem_saida": ("amb", "Faturada sem programação e sem mapa", "Tem NF no DAI, mas não aparece na programação nem em mapa: não saiu?"),
    "baixa_sem_nf": ("bad", "Baixa sem NF", "Tem baixa (KSOMSR02/KINR051/manual), mas a carga não está no DAI: entrega sem nota?"),
    "falta_importar": ("cinza", "Falta importar", "Algum relatório do dia desta carga não foi importado: importe antes de concluir."),
}


def amarracao(de: str, ate: str) -> dict:
    """Cada carga do período cai em UMA situação (a conta fecha) e leva as marcas P/M/D/B. Mais os pedidos do mapa sem NF."""
    A = _amarracao_base()
    C, dias, emb = A["c"], A["dias"], A["emb"]
    dai, ped = indice_dai()
    baixas_cli = {k.split("|")[0] for k in (CAD.get("baixas_cli") or {})}
    fechadas = set(CAD.get("baixas") or {}) | {str(c).zfill(6) for c in _baixadas_qualidade(de, ate)}
    dispensa = CAD.get("sem_mapa") or {}
    todas = set().union(*[set(x) for x in C.values()])
    out, cont = [], {k: 0 for k in AMR_SIT}
    for c in todas:
        dP, dM, dD = C["emb"].get(c), C["mapa"].get(c), C["dai"].get(c)
        saida = min([d for d in (dP, dD) if d] or [""]) or (dM and (date.fromisoformat(dM) - timedelta(days=1)).isoformat()) or C["bx"].get(c) or C["rel"].get(c) or ""
        if not (de <= saida <= ate):
            continue
        P, Mp, D = bool(dP), bool(dM) or c in dispensa, bool(dD)
        fontes_b = [n for n, ok in (("KSOMSR02", c in C["bx"]), ("KINR051", c in C["rel"]), ("manual", c in baixas_cli), ("fechada", c in fechadas)) if ok]
        B = bool(fontes_b)
        # falta de importação: o relatório do dia (embarque = saída; mapa = entrega, 1–3 dias depois; DAI ±2 dias) não está no banco
        faltaP = not P and not _perto(saida, dias["emb"], 1, 1)
        faltaM = not Mp and not _perto(saida, dias["mapa"], 0, 4)
        faltaD = not D and not _perto(saida, dias["dai"], 2, 2)
        if (not P and faltaP) or (not Mp and faltaM) or (not D and faltaD):
            sit = "falta_importar"
        elif P and Mp and D:
            sit = "ok" if B else "sem_baixa"
        elif Mp and not D:
            sit = "mapa_sem_nf"
        elif P and not Mp and not D:
            sit = "baixa_sem_nf" if B else "prog_sem_mapa_nf"
        elif P and not Mp and D:
            sit = "prog_sem_mapa"
        elif not P and Mp and D:
            sit = "mapa_sem_prog"
        elif not P and not Mp and D:
            sit = "nf_sem_saida"
        else:
            sit = "baixa_sem_nf"
        cont[sit] += 1
        e = emb.get(c) or {}
        out.append({"carga": c, "saida": saida, "sit": sit, "P": P, "M": bool(dM), "disp": c in dispensa, "D": D, "B": B, "baixa": fontes_b,
                    "tipo": e.get("tipo", ""), "local": e.get("local", ""), "pontos": e.get("pontos"), "transp": e.get("transp", ""), "placa": e.get("placa", ""),
                    "falta": [n for n, f in (("Programação", faltaP), ("Mapa", faltaM), ("DAI", faltaD)) if f]})
    out.sort(key=lambda x: (x["saida"], x["carga"]))
    # pedidos de ENTREGA do mapa sem NF no DAI (a carga pode estar no DAI e o pedido não): o erro mais grave
    ped_sem = []
    for x in A["mapa_ped"]:
        if x["classe"] not in ("", "Entrega") or not x["pv"].strip("0") or x["pv"] in ped:
            continue
        sa = (date.fromisoformat(x["entrega"]) - timedelta(days=1)).isoformat() if dia_ok(x["entrega"]) else ""
        if not (de <= sa <= ate) or not _perto(sa, dias["dai"], 2, 2):
            continue
        ped_sem.append({**x, "saida": sa, "carga_no_dai": x["carga"] in dai, "trat": (CAD.get("sem_nf") or {}).get(x["carga"] + "|" + x["pv"])})
    ped_sem.sort(key=lambda x: (x["saida"], x["carga"], str(x["seq"] or "")))
    return {"de": de, "ate": ate, "total": len(out), "cont": cont, "sit": {k: list(v) for k, v in AMR_SIT.items()}, "cargas": out, "mapa_sem_nf": ped_sem}


@router.get("/amarracao")
def r_amarracao(request: Request, de: Optional[str] = None, ate: Optional[str] = None):
    exigir(request, TODAS, 1, "Ver a amarração")
    de, ate = _periodo(de, ate)
    return _gz_json(request, amarracao(de, ate))


def base(fonte: str) -> list:
    """A base completa de um relatório (para ver e exportar)."""
    _carregar()
    with TRAVA:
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
    """Placa → quantas cargas já levou (DAI + mapas) e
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
    if fonte not in ("dai", "rel", "sac", "mapa", "emb", "bx"):
        raise HTTPException(404, "Relatório desconhecido.")
    return _gz_json(request, {"linhas": base(fonte)})


@router.delete("/periodo/{fonte}")
def r_apagar_periodo(fonte: str, request: Request, de: str = "", ate: str = ""):
    exigir(request, "importar", 4, "Excluir dados importados")
    if fonte not in ("dai", "rel", "sac", "mapa", "emb", "bx") or not dia_ok(de) or not dia_ok(ate) or de > ate:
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
    exigir(request, "retornos", 2, "Baixar carga sem retorno")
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


def _itens(lista) -> list:
    """Peças que voltaram: descrição (e código, quando há), quantidade e se veio avariada."""
    out = []
    for i in (lista or [])[:60]:
        if not isinstance(i, dict):
            continue
        d = re.sub(r"\s+", " ", str(i.get("desc") or "")).strip()[:120]
        if not d:
            continue
        out.append({"desc": d, "cod": re.sub(r"[^A-Z0-9]", "", str(i.get("cod") or "").upper())[:40],
                    "q": max(1, min(999, int(float(i.get("q") or 1)))), "avaria": bool(i.get("avaria"))})
    return out


@router.post("/avulsa")
async def r_avulsa(request: Request):
    """Entrada de peça de uma carga que não está no DAI nem no mapa: registra e segue até o destino."""
    exigir(request, "pecas", 2, "Registrar entrada de peça")
    b = await request.json()
    itens = _itens(b.get("itens"))
    if not itens:
        raise HTTPException(400, "Informe ao menos um produto.")
    carga = re.sub(r"\D", "", str(b.get("carga") or ""))
    _carregar()
    with TRAVA:
        aid = "AV" + re.sub(r"\D", "", agora())[2:14] + str(len(EXTRA["avulsas"]) % 100).zfill(2)
        EXTRA["avulsas"][aid] = {"id": aid, "carga": carga.zfill(6) if carga else "", "cli": re.sub(r"[^A-Z0-9]", "", str(b.get("cli") or "").upper())[:12],
                                 "nome": str(b.get("nome") or "")[:80], "pedido": re.sub(r"\D", "", str(b.get("pedido") or ""))[:10],
                                 "placa": _placa(b.get("placa")), "motorista": str(b.get("motorista") or "")[:60], "motivo": str(b.get("motivo") or "")[:60],
                                 "data": b.get("data") if dia_ok(b.get("data")) else agora()[:10], "itens": itens, "por": quem(request)["nome"], "em": agora()}
        _gravar_extra("avulsas")
    return {"ok": True, "id": aid}


@router.delete("/avulsa/{aid}")
def r_avulsa_del(aid: str, request: Request):
    exigir(request, "pecas", 4, "Excluir entrada de peça")
    _carregar()
    with TRAVA:
        if EXTRA["avulsas"].pop(aid, None) is None:
            raise HTTPException(404, "Não encontrada.")
        _gravar_extra("avulsas")
    return {"ok": True}


ETAPAS = ("aguardando", "recebido", "triado", "encerrado")
DEST_OK = ("01", "AS", "RF", "TROCA", "FORNECEDOR", "")
COBRAR_OK = ("motorista", "transportadora", "fabrica", "")


@router.put("/caso")
async def r_caso(request: Request):
    """Tratativa de um caso devolvido (carga|cliente) na Assistência: etapa, observação, quem responde pela perda,
    e o destino de uma peça dado à mão (quando a Triagem AT não trouxe). Cada passo fica no histórico."""
    exigir(request, "assistencia", 2, "Tratar caso da Assistência")
    b = await request.json()
    k = str(b.get("chave") or "")[:40]
    if "|" not in k:
        raise HTTPException(400, "Caso sem chave.")
    q = quem(request)
    _carregar()
    with TRAVA:
        c = EXTRA["casos"].setdefault(k, {"hist": [], "destinos": {}})
        passo = {"por": q["nome"], "em": agora()}
        if b.get("etapa") is not None:
            if b["etapa"] not in ETAPAS:
                raise HTTPException(400, "Etapa desconhecida.")
            c["etapa"] = passo["etapa"] = b["etapa"]
        if b.get("cobrar") is not None:
            if b["cobrar"] not in COBRAR_OK:
                raise HTTPException(400, "Responsável desconhecido.")
            c["cobrar"] = passo["cobrar"] = b["cobrar"]
        for pk, d in (b.get("destinos") or {}).items():
            d = str(d or "").upper()
            if d not in DEST_OK:
                raise HTTPException(400, "Destino desconhecido.")
            if d:
                c["destinos"][str(pk)[:160]] = d
            else:
                c["destinos"].pop(str(pk)[:160], None)
            passo.setdefault("destinos", {})[str(pk)[:160]] = d
        obs = str(b.get("obs") or "").strip()[:500]
        if obs:
            passo["obs"] = obs
        c["hist"] = (c.get("hist") or [])[-60:] + [passo]
        _gravar_extra("casos")
        return {"ok": True, "caso": c}


@router.put("/bi-vistos")
async def r_bi_vistos(request: Request):
    """Quem já foi conferido no BI (carga|cliente → quando e o resultado): o próximo lote começa dos que ainda não foram vistos."""
    exigir(request, "retornos", 2, "Registrar conferência no BI")
    b = await request.json()
    _carregar()
    with TRAVA:
        em = agora()
        for x in (b.get("itens") or [])[:5000]:
            k = str(x.get("k") or "")[:40]
            if "|" in k:
                EXTRA["bi"][k] = {"em": em, "res": str(x.get("res") or "")[:80]}
        if len(EXTRA["bi"]) > 30000:   # guarda só os mais recentes
            for k in sorted(EXTRA["bi"], key=lambda k: EXTRA["bi"][k]["em"])[:len(EXTRA["bi"]) - 30000]:
                del EXTRA["bi"][k]
        _gravar_extra("bi")
    return {"ok": True, "n": len(EXTRA["bi"])}


@router.post("/triagem")
async def r_triagem(request: Request):
    exigir(request, "assistencia", 2, "Colar a Triagem AT")
    b = await request.json()
    return importar_triagem(str(b.get("texto") or "")[:8_000_000], quem(request)["nome"])


@router.put("/baixa-cliente")
async def r_baixa_cliente(request: Request):
    """Baixa manual de um cliente da carga: entregue, ou voltou (com o Cod. Retorno). st=null desfaz."""
    exigir(request, "retornos", 2, "Dar baixa no cliente")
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
                if st == "retorno" and isinstance(x.get("itens"), list):
                    CAD["baixas_cli"][k]["itens"] = _itens(x["itens"])
                if x.get("fonte"):
                    CAD["baixas_cli"][k]["fonte"] = str(x["fonte"])[:80]   # ex.: "BI monitorg2 · pedido 716041 ENTREGUE"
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
