"""
conformidade.py — [v10.0] Fluxo interno · CONFORMIDADE (os processos estão sendo seguidos?)

Para cada processo do Fluxo interno ligado a um SUBMOTIVO do Concierge:
  1. Lê a planilha dos tickets internos do Concierge (Tickets internos › Exportar planilha), buscando pelos termos
     do processo (ex.: "Alterar Pedido") — situação, motivo, submotivo e etapa de cada ticket.
  2. Abre cada ticket do submotivo e lê a conversa: as notas "Etapa alterada de "A" para "B"." (com data e hora)
     e o pedido do ticket ("pedido #NNNNNN").
  3. Compara o caminho de etapas com as etapas do processo (ordem, etapas finais, obrigatórias) e o prazo (SLA):
        concluído · desistência · encerrado fora do fluxo · em andamento · parado
     e diz o desvio de cada caso.

Hoje a leitura é por RASPAGEM (mesmo usuário de serviço da Carteira — raspagem.py), só leitura: nada é gravado no
Concierge. Quando o TI subir a aba HUB no Concierge, troca-se só a FONTE (ler_planilha / ler_ticket); a regra
(caminho_do_ticket, avaliar, resumo) continua a mesma.

Grava um documento por processo em fluxo_conformidade/<id do processo>: {cfg, resultado}. Uma gravação por
atualização (o resultado guarda os casos já avaliados; ticket encerrado e sem mudança não é lido de novo).

Rotas (dentro de /api/fluxo → mesma permissão dos Processos do Fluxo interno):
  GET  /api/fluxo/conformidade                      todos os processos com o resumo da última leitura
  GET  /api/fluxo/conformidade/{pid}                configuração + resultado (casos) do processo
  PUT  /api/fluxo/conformidade/{pid}/cfg            liga o processo ao Concierge (termos, submotivo, etapas, SLA)
  POST /api/fluxo/conformidade/{pid}/atualizar      lê o Concierge agora (em segundo plano)
"""
from __future__ import annotations

import csv
import io
import re
import threading
import unicodedata
import urllib.parse
from datetime import date, datetime, timedelta
from typing import Callable, List, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import agente as A

COL = "fluxo_conformidade"
MAX_TICKETS = 400            # por atualização (os mais recentes primeiro)
TIPOS = ("andamento", "concluida", "desistencia")
SITUACOES_FECHADAS = ("concluido", "encerrado", "resolvido", "fechado")

router = APIRouter(prefix="/api/fluxo/conformidade", tags=["fluxo-conformidade"])
H: dict = {}
ESTADO: dict = {}            # pid → {rodando, etapa, lidos, total, erro, inicio}
TRAVA = threading.Lock()

# Processo-piloto: PROC-020 (Alteração de Pedido) — submotivo "Alterar Pedido" do Concierge
PADRAO = {
    "PROC-020": {
        "buscas": ["Alterar Pedido", "Alteração de Pedido", "Altera P.V"],
        "motivo": "Pedido", "submotivo": "Alterar Pedido", "sla_dias": 5,
        "etapas": [
            {"nome": "Aguardando cliente em loja", "tipo": "andamento", "obrigatoria": False, "passo": ""},
            {"nome": "Aguardando liberação", "tipo": "andamento", "obrigatoria": False, "passo": ""},
            {"nome": "Alteração concluída", "tipo": "concluida", "obrigatoria": False, "passo": ""},
            {"nome": "Desistência", "tipo": "desistencia", "obrigatoria": False, "passo": ""},
        ],
    },
}


def ligar(app, procs: Callable, proc: Callable, eu: Callable, admin: Callable, quem: Callable, rsp_mod=None) -> None:
    """procs() → processos do Fluxo interno · proc(pid) → um processo (404 se não existe) · eu(request) → usuário."""
    H.update(procs=procs, proc=proc, eu=eu, admin=admin, quem=quem)
    if rsp_mod is not None:
        H["rsp"] = rsp_mod
    app.include_router(router)


# ══════════════════════════════════════════════════════════════════════════
# utilidades
# ══════════════════════════════════════════════════════════════════════════
def tx(v) -> str:
    return re.sub(r"\s+", " ", str(v if v is not None else "")).strip()


def norm(s) -> str:
    s = unicodedata.normalize("NFD", tx(s).lower())
    return "".join(c for c in s if unicodedata.category(c) != "Mn")


def agora() -> str:
    return datetime.now().isoformat(timespec="seconds")


def hoje() -> date:
    return datetime.now().date()


def data_iso(txt: str, ref: Optional[str] = None) -> str:
    """'17/09/2026 11:03' → '2026-09-17T11:03' · '28/09 16:03' (sem ano) → ano do ref (o dia em que o ticket abriu)."""
    m = re.search(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?(?:\s+(\d{1,2}):(\d{2}))?", str(txt or ""))
    if not m:
        return ""
    d, mes, a = int(m.group(1)), int(m.group(2)), m.group(3)
    hh, mm = int(m.group(4) or 0), int(m.group(5) or 0)
    try:
        if a:
            x = datetime(int(a) + (2000 if len(a) == 2 else 0), mes, d, hh, mm)
        else:
            base = datetime.fromisoformat(ref[:16]) if ref else datetime.now()
            x = datetime(base.year, mes, d, hh, mm)
            if x < base - timedelta(days=1):   # nota de janeiro num ticket aberto em dezembro é do ano seguinte
                x = datetime(base.year + 1, mes, d, hh, mm)
        return x.isoformat(timespec="minutes")
    except ValueError:
        return ""


def _limpa_cfg(c: dict) -> dict:
    etapas = []
    for e in (c or {}).get("etapas") or []:
        nome = tx(e.get("nome"))[:80]
        if nome and norm(nome) not in [norm(x["nome"]) for x in etapas]:
            etapas.append({"nome": nome, "tipo": e.get("tipo") if e.get("tipo") in TIPOS else "andamento",
                           "obrigatoria": bool(e.get("obrigatoria")), "passo": tx(e.get("passo"))[:160]})
    buscas = [tx(b)[:60] for b in (c or {}).get("buscas") or [] if tx(b)][:6]
    try:
        sla = max(0, min(90, int((c or {}).get("sla_dias") or 0)))
    except (TypeError, ValueError):
        sla = 0
    return {"buscas": buscas, "motivo": tx((c or {}).get("motivo"))[:60], "submotivo": tx((c or {}).get("submotivo"))[:80],
            "sla_dias": sla, "etapas": etapas}


# ══════════════════════════════════════════════════════════════════════════
# FONTE (hoje: raspagem do Concierge) — trocar aqui quando o TI subir a aba HUB
# ══════════════════════════════════════════════════════════════════════════
COLUNAS = {"ticket": "ticket", "aberto em": "aberto", "situacao": "situacao", "assunto": "assunto", "quem abriu": "quem_abriu",
           "unidade": "unidade", "cod. cliente": "cod_cliente", "atribuido": "atribuido", "destino": "destino",
           "motivo": "motivo", "submotivo": "submotivo", "etapa": "etapa"}


def ler_planilha(texto: str) -> List[dict]:
    """CSV de Tickets internos › Exportar planilha (separado por ;) → linhas com os nomes de COLUNAS."""
    t = (texto or "").lstrip("\ufeff")
    linhas = list(csv.reader(io.StringIO(t), delimiter=";"))
    if not linhas:
        return []
    cab = [COLUNAS.get(norm(c)) for c in linhas[0]]
    if "ticket" not in cab:
        raise RuntimeError("a planilha do Concierge mudou (sem a coluna Ticket)")
    out = []
    for ln in linhas[1:]:
        r = {k: tx(ln[i]) for i, k in enumerate(cab) if k and i < len(ln)}
        r["ticket"] = re.sub(r"\D", "", r.get("ticket", ""))
        if r["ticket"]:
            r["aberto"] = data_iso(r.get("aberto", ""))
            out.append(r)
    return out


_RE_ETAPA = re.compile(r'Etapa alterada de\s*"([^"]*)"\s*para\s*"([^"]*)"', re.I)
_RE_QUANDO = re.compile(r"·\s*(\d{1,2}/\d{1,2}(?:/\d{2,4})?)\s+(\d{1,2}:\d{2})")


def ler_ticket(html: str, aberto: str = "") -> dict:
    """Página do ticket → {mudancas: [{de, para, em}], pedido, classificado_em}. Só lê (nada é gravado)."""
    rsp = H.get("rsp")
    if rsp is None:
        import raspagem as rsp
    texto = rsp._texto_html(rsp._so_conversa(html or ""))
    mud, quando, classif = [], "", ""
    for linha in texto.splitlines():
        q = _RE_QUANDO.search(linha)
        if q:
            quando = data_iso(f"{q.group(1)} {q.group(2)}", aberto)
        for m in _RE_ETAPA.finditer(linha):
            mud.append({"de": tx(m.group(1)), "para": tx(m.group(2)), "em": quando})
        if not classif and re.search(r"Ticket classificado como", linha, re.I):
            classif = quando
    ped = re.search(r"pedido\s*#\s*(\d{4,})", html or "", re.I)
    return {"mudancas": mud, "pedido": ped.group(1) if ped else "", "classificado_em": classif}


def _abrir(op, caminho: str, tempo: int = 40) -> str:
    rsp = H["rsp"]
    r = op.open(rsp.url_concierge() + caminho, timeout=tempo)
    if "/operacao/login" in r.geturl():
        raise RuntimeError("a sessão do Concierge caiu no meio da leitura")
    return r.read().decode("utf-8", "replace")


def buscar_planilha(op, termo: str) -> List[dict]:
    q = urllib.parse.urlencode({"situacao": "all", "tudo": "1", "busca": termo, "filtro": "1", "exportar": "csv"})
    return ler_planilha(_abrir(op, f"/operacao/tickets-internos?{q}", 60))


# ══════════════════════════════════════════════════════════════════════════
# REGRA (não depende da fonte)
# ══════════════════════════════════════════════════════════════════════════
def do_processo(linha: dict, cfg: dict) -> bool:
    return bool(cfg.get("submotivo")) and norm(linha.get("submotivo")) == norm(cfg["submotivo"]) and \
        (not cfg.get("motivo") or not linha.get("motivo") or norm(linha.get("motivo")) == norm(cfg["motivo"]))


def caminho_do_ticket(mudancas: list, etapa_atual: str) -> List[dict]:
    """Etapas por onde o caso passou, em ordem: [{etapa, desde}] (a primeira é o 'de' da 1ª mudança)."""
    cam: List[dict] = []
    for m in mudancas:
        if not cam and tx(m.get("de")):
            cam.append({"etapa": tx(m["de"]), "desde": ""})
        if tx(m.get("para")):
            cam.append({"etapa": tx(m["para"]), "desde": m.get("em", "")})
    if tx(etapa_atual) and (not cam or norm(cam[-1]["etapa"]) != norm(etapa_atual)):
        cam.append({"etapa": tx(etapa_atual), "desde": ""})
    return cam


def avaliar(caso: dict, cfg: dict, ref: Optional[date] = None) -> dict:
    """Caso (linha da planilha + leitura do ticket) → status, desvios e se seguiu o fluxo."""
    ref = ref or hoje()
    etapas = cfg.get("etapas") or []
    idx = {norm(e["nome"]): i for i, e in enumerate(etapas)}
    tipo = {norm(e["nome"]): e["tipo"] for e in etapas}
    cam = caminho_do_ticket(caso.get("mudancas") or [], caso.get("etapa", ""))
    fechado = norm(caso.get("situacao")) in SITUACOES_FECHADAS
    atual = cam[-1]["etapa"] if cam else ""
    t_atual = tipo.get(norm(atual), "")
    desvios: List[str] = []
    fora = [c["etapa"] for c in cam if norm(c["etapa"]) not in idx]
    for e in dict.fromkeys(fora):
        desvios.append(f'Etapa fora do fluxo: "{e}"')
    for a, b in zip(cam, cam[1:]):
        ia, ib = idx.get(norm(a["etapa"])), idx.get(norm(b["etapa"]))
        if ia is not None and ib is not None and ib < ia and tipo.get(norm(a["etapa"])) == "andamento":
            desvios.append(f'Voltou de "{a["etapa"]}" para "{b["etapa"]}"')
    ultimo = max([c.get("desde") or "" for c in cam] + [caso.get("aberto") or ""])
    dias = (ref - date.fromisoformat(ultimo[:10])).days if ultimo else 0
    if fechado:
        if t_atual == "concluida":
            status = "concluido"
        elif t_atual == "desistencia":
            status = "desistencia"
        else:
            status = "encerrado_fora"
            desvios.append(f'Encerrado sem etapa final (ficou em "{atual}")' if atual else "Encerrado sem etapa")
        if status in ("concluido",):
            passou = {norm(c["etapa"]) for c in cam}
            for e in etapas:
                if e.get("obrigatoria") and norm(e["nome"]) not in passou:
                    desvios.append(f'Pulou a etapa "{e["nome"]}"')
    else:
        sla = int(cfg.get("sla_dias") or 0)
        status = "parado" if sla and dias > sla else "andamento"
        if t_atual in ("concluida", "desistencia"):
            desvios.append(f'Etapa final "{atual}" mas o ticket continua {tx(caso.get("situacao")).lower() or "aberto"}')
        if status == "parado":
            desvios.append(f'Parado há {dias} dia(s) em "{atual or "sem etapa"}" (prazo: {sla})')
    conforme = None if not fechado else (status in ("concluido", "desistencia") and not desvios)
    return {"status": status, "conforme": conforme, "desvios": desvios, "caminho": cam, "etapa_atual": atual,
            "parado_dias": dias, "ultimo_mov": ultimo}


def resumo(casos: list, cfg: dict, de: str = "", ate: str = "") -> dict:
    """Totais de um período (pela data de abertura). Aderência = encerrados que seguiram o fluxo ÷ encerrados."""
    sel = [c for c in casos if (not de or (c.get("aberto") or "") >= de) and (not ate or (c.get("aberto") or "")[:10] <= ate)]
    cont = {k: 0 for k in ("concluido", "desistencia", "encerrado_fora", "andamento", "parado")}
    for c in sel:
        cont[c["status"]] = cont.get(c["status"], 0) + 1
    enc = [c for c in sel if c.get("conforme") is not None]
    ok = sum(1 for c in enc if c["conforme"])
    funil = []
    for e in cfg.get("etapas") or []:
        n = norm(e["nome"])
        funil.append({"etapa": e["nome"], "tipo": e["tipo"], "passo": e.get("passo", ""),
                      "passaram": sum(1 for c in sel if any(norm(x["etapa"]) == n for x in c.get("caminho") or [])),
                      "agora": sum(1 for c in sel if c["status"] in ("andamento", "parado") and norm(c.get("etapa_atual")) == n)})
    total = len(sel)
    pct = (lambda n: round(100 * n / total) if total else 0)
    return {"total": total, **cont, "feitos": cont["concluido"] + cont["desistencia"] + cont["encerrado_fora"],
            "pct_feitos": pct(cont["concluido"] + cont["desistencia"] + cont["encerrado_fora"]), "pct_parados": pct(cont["parado"]),
            "pct_andamento": pct(cont["andamento"]), "encerrados": len(enc), "conformes": ok,
            "aderencia": round(100 * ok / len(enc)) if enc else None, "funil": funil,
            "sem_etapa": sum(1 for c in sel if not c.get("caminho"))}


# ══════════════════════════════════════════════════════════════════════════
# leitura (em segundo plano)
# ══════════════════════════════════════════════════════════════════════════
def _doc(pid: str) -> dict:
    return A.P["ler"](COL, pid) or {}


def cfg_de(reg: dict, doc: Optional[dict] = None) -> dict:
    doc = doc if doc is not None else _doc(reg["id"])
    if doc.get("cfg"):
        return doc["cfg"]
    pad = PADRAO.get(tx((reg.get("dados") or {}).get("codigo")))
    return _limpa_cfg(pad) if pad else {}


def ler_concierge(reg: dict, cfg: dict, anterior: Optional[dict] = None, op=None, progresso: Optional[Callable] = None) -> dict:
    rsp = H["rsp"]
    op = op or rsp.sessao_concierge()
    linhas: dict = {}
    for termo in cfg.get("buscas") or []:
        for r in buscar_planilha(op, termo):
            linhas.setdefault(r["ticket"], r)
    dos = sorted([r for r in linhas.values() if do_processo(r, cfg)], key=lambda r: r.get("aberto", ""), reverse=True)
    nao_class = sorted([r for r in linhas.values() if not tx(r.get("submotivo"))], key=lambda r: r.get("aberto", ""), reverse=True)
    velhos = {c["ticket"]: c for c in (anterior or {}).get("casos") or []}
    casos, erros = [], 0
    alvo = dos[:MAX_TICKETS]
    for i, r in enumerate(alvo):
        v = velhos.get(r["ticket"])
        reaproveita = v and norm(v.get("situacao")) == norm(r.get("situacao")) and norm(v.get("etapa")) == norm(r.get("etapa")) \
            and norm(r.get("situacao")) in SITUACOES_FECHADAS
        if reaproveita:
            lido = {"mudancas": v.get("mudancas") or [], "pedido": v.get("pedido", "")}
        else:
            try:
                lido = ler_ticket(_abrir(op, f"/operacao/caixa/{r['ticket']}"), r.get("aberto", ""))
            except Exception:
                erros += 1
                lido = {"mudancas": [], "pedido": "", "erro": True}
        caso = {k: r.get(k, "") for k in ("ticket", "aberto", "situacao", "assunto", "quem_abriu", "unidade", "atribuido", "motivo", "submotivo", "etapa")}
        caso.update(mudancas=lido["mudancas"], pedido=lido.get("pedido", ""), nao_lido=bool(lido.get("erro")))
        caso.update(avaliar(caso, cfg))
        casos.append(caso)
        if progresso:
            progresso(i + 1, len(alvo))
    return {"em": agora(), "fonte": "raspagem do Concierge (Tickets internos)", "buscas": cfg.get("buscas"),
            "casos": casos, "fora_do_limite": max(0, len(dos) - MAX_TICKETS), "nao_lidos": erros,
            "nao_classificados": [{k: r.get(k, "") for k in ("ticket", "aberto", "situacao", "assunto", "unidade", "atribuido")} for r in nao_class[:200]],
            "total_nao_classificados": len(nao_class)}


def _rodar(pid: str, quem: str) -> None:
    st = ESTADO[pid]
    try:
        reg = H["proc"](pid)
        doc = _doc(pid)
        cfg = cfg_de(reg, doc)
        st["etapa"] = "entrando no Concierge"
        res = ler_concierge(reg, cfg, doc.get("resultado"), progresso=lambda n, t: st.update(etapa="lendo os tickets", lidos=n, total=t))
        res["por"] = quem
        doc = _doc(pid)   # lê de novo: alguém pode ter mudado a configuração no meio
        A.P["gravar"](COL, pid, {**doc, "id": pid, "cfg": doc.get("cfg") or cfg, "resultado": res})
        st.update(rodando=False, etapa="pronto", fim=agora())
    except Exception as e:   # noqa: BLE001 — o erro aparece na tela
        st.update(rodando=False, etapa="erro", erro=str(e)[:300], fim=agora())


def iniciar(pid: str, quem: str, sincrono: bool = False) -> dict:
    with TRAVA:
        st = ESTADO.get(pid)
        if st and st.get("rodando"):
            raise HTTPException(status_code=409, detail="Já estou lendo o Concierge para este processo — aguarde terminar.")
        ESTADO[pid] = {"rodando": True, "etapa": "começando", "lidos": 0, "total": 0, "erro": "", "inicio": agora(), "por": quem}
    if sincrono:
        _rodar(pid, quem)
    else:
        threading.Thread(target=_rodar, args=(pid, quem), daemon=True).start()
    return ESTADO[pid]


# ══════════════════════════════════════════════════════════════════════════
# rotas
# ══════════════════════════════════════════════════════════════════════════
def _passos(reg: dict) -> List[str]:
    d = reg.get("dados") or {}
    return [tx(p.get("rotulo") or p.get("descricao"))[:160] for p in d.get("passos_real") or [] if not p.get("decisao") and tx(p.get("rotulo") or p.get("descricao"))]


@router.get("")
def rota_lista(request: Request, de: str = "", ate: str = ""):
    H["eu"](request)
    docs = {d.get("id"): d for d in A.P["listar"](COL) or [] if d.get("id")}
    out = []
    for reg in H["procs"]():
        d = reg.get("dados") or {}
        doc = docs.get(reg["id"]) or {}
        cfg = cfg_de(reg, doc)
        res = doc.get("resultado") or {}
        out.append({"id": reg["id"], "codigo": tx(d.get("codigo")), "nome": tx(d.get("nome")), "area": tx(d.get("area")),
                    "ligado": bool(cfg.get("submotivo")), "fonte": "Concierge" if cfg.get("submotivo") else "",
                    "submotivo": cfg.get("submotivo", ""), "lido_em": res.get("em", ""),
                    "resumo": resumo(res.get("casos") or [], cfg, de, ate) if res else None,
                    "nao_classificados": res.get("total_nao_classificados", 0), "estado": ESTADO.get(reg["id"])})
    out.sort(key=lambda p: (not p["ligado"], p["codigo"]))
    return {"processos": out}


@router.get("/{pid}")
def rota_ficha(pid: str, request: Request):
    H["eu"](request)
    reg = H["proc"](pid)
    doc = _doc(pid)
    d = reg.get("dados") or {}
    return {"id": pid, "codigo": tx(d.get("codigo")), "nome": tx(d.get("nome")), "area": tx(d.get("area")), "cfg": cfg_de(reg, doc),
            "cfg_salva": bool(doc.get("cfg")), "passos": _passos(reg), "resultado": doc.get("resultado"), "estado": ESTADO.get(pid),
            "pode_configurar": bool(H["admin"](H["eu"](request))), "concierge_url": _url_concierge()}


def _url_concierge() -> str:
    try:
        return H["rsp"].url_concierge() if H.get("rsp") else ""
    except Exception:   # noqa: BLE001
        return ""


class Cfg(BaseModel):
    buscas: List[str] = []
    motivo: str = ""
    submotivo: str = ""
    sla_dias: int = 0
    etapas: List[dict] = []


@router.put("/{pid}/cfg")
def rota_cfg(pid: str, payload: Cfg, request: Request):
    u = H["eu"](request)
    if not H["admin"](u):
        raise HTTPException(status_code=403, detail="Só o administrador liga o processo ao Concierge.")
    H["proc"](pid)
    c = _limpa_cfg(payload.dict())
    if not c["submotivo"] or not c["buscas"]:
        raise HTTPException(status_code=400, detail="Informe o submotivo do Concierge e pelo menos um termo de busca.")
    if not any(e["tipo"] == "concluida" for e in c["etapas"]):
        raise HTTPException(status_code=400, detail="Marque pelo menos uma etapa como final (concluída).")
    doc = _doc(pid)
    res = doc.get("resultado")
    if res:   # reavalia os casos já lidos com a regra nova (sem ler o Concierge de novo)
        res = {**res, "casos": [{**c0, **avaliar(c0, c)} for c0 in res.get("casos") or []]}
    A.P["gravar"](COL, pid, {**doc, "id": pid, "cfg": {**c, "em": agora(), "por": H["quem"](u)["nome"]}, "resultado": res})
    return rota_ficha(pid, request)


@router.post("/{pid}/atualizar")
def rota_atualizar(pid: str, request: Request):
    u = H["eu"](request)
    reg = H["proc"](pid)
    if not cfg_de(reg).get("submotivo"):
        raise HTTPException(status_code=400, detail="Ligue o processo a um submotivo do Concierge antes de ler.")
    rsp = H.get("rsp")
    if rsp is not None and hasattr(rsp, "concierge_liberado") and not rsp.concierge_liberado():
        raise HTTPException(status_code=423, detail="As automações no Concierge estão desligadas (Segurança › Configurações).")
    return iniciar(pid, H["quem"](u)["nome"])
