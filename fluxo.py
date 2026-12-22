"""
fluxo.py — FLUXO INTERNO v8 (um sistema só, amarrado)

  Pessoas (Organograma) ─┐
  Atividades da área ────┼─ uma atividade pode ser um PROCESSO (mesmo nome, mesma área) e tem PESSOAS ligadas
  Processos ─────────────┘   └ "Como é hoje" (texto) → a IA monta passos, IT (revisões) e fluxograma em raias
  Reuniões  → anota o que foi alinhado → a IA propõe AJUSTE de processo ou PROCESSO NOVO
  Validações → o dono do processo valida (pode editar) → o administrador aplica → tudo se refaz

Nada de dado novo para o que já existia: pessoas = organograma_setores; atividades = inventário do antigo
Diagnóstico (diagnostico_dep/<setor>/inventario); processos = mapa; texto do processo = artigo do Agente que o gera
(fluxo_auto.py). Coleções novas: fluxo_reunioes e fluxo_validacoes.

Rotas (/api/fluxo…, protegidas pela aba do Fluxo interno — ver modulos.py):
  GET    /api/fluxo/base                         tudo o que a tela precisa (setores, pessoas, atividades, processos, contadores)
  GET    /api/fluxo/processos/{pid}              ficha do processo (texto, passos, IT, fonte)
  POST   /api/fluxo/processos                    novo processo (com o texto: a IA monta tudo) — cria/liga a atividade
  PUT    /api/fluxo/processos/{pid}              nome, setor dono, responsável, criticidade, atividade
  PUT    /api/fluxo/processos/{pid}/texto        corrigiu o texto → IA refaz passos, IT (nova revisão) e fluxograma
  PUT    /api/fluxo/processos/{pid}/passos/{id}  [v8.2] detalhe de um passo (salvo sozinho); o nome muda o símbolo junto
  DELETE /api/fluxo/processos/{pid}              exclui (vai para a lixeira); ?atividade=1 apaga a atividade junto
  POST/PUT/DELETE /api/fluxo/atividades          atividades da área, com as pessoas ligadas
  GET/POST/PUT/DELETE /api/fluxo/reunioes        anotações de reunião; POST …/{id}/analisar → IA propõe
  GET    /api/fluxo/validacoes                   propostas (minhas e todas)
  POST   /api/fluxo/validacoes/{id}/dono         dono: aprovar (com texto ajustado) ou recusar
  POST   /api/fluxo/validacoes/{id}/admin        administrador: aplicar, devolver ou recusar
"""
from __future__ import annotations

import json
import re
import threading
import time
import unicodedata
import uuid
from typing import Callable, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

import agente as A
import fluxo_auto as F

def _fresco(request: Request):
    """[v8.35] Toda GRAVAÇÃO lê o processo/atividade direto do banco (nunca a cópia de 90 s da memória):
    a cópia velha gravava por cima do que foi feito no fluxograma (que grava por /api/mapa) — os ajustes "sumiam"."""
    if request.method != "GET":
        _CACHE.clear()


router = APIRouter(prefix="/api/fluxo", tags=["fluxo-interno"], dependencies=[Depends(_fresco)])
H: dict = {}
COL_REU = "fluxo_reunioes"
COL_VAL = "fluxo_validacoes"


# [v8.5] economia de leituras: o que a tela pede muitas vezes fica 90 s na memória (qualquer gravação daqui limpa)
_CACHE: dict = {}
TTL = 90


def _memo(chave, fn):
    import time
    v = _CACHE.get(chave)
    if v and time.time() - v[0] < TTL:
        return v[1]
    r = fn()
    _CACHE[chave] = (time.time(), r)
    return r


def esquecer():
    _CACHE.clear()


def ligar(app, usuario_atual: Callable, setores_do: Callable, inventario_ler: Callable, inventario_salvar: Callable,
          processos: Callable, criar_processo: Callable, salvar_processo: Callable, excluir_processo: Callable,
          nome: Callable, nivel_aba: Callable) -> None:
    def limpa(fn):   # toda gravação esquece o que estava na memória
        def f(*a, **k):
            try:
                return fn(*a, **k)
            finally:
                esquecer()
        return f
    H.update(usuario_atual=usuario_atual, setores_do=setores_do, inv_ler=inventario_ler, inv_salvar=limpa(inventario_salvar),
             processos=processos, criar=limpa(criar_processo), salvar=limpa(salvar_processo), excluir=limpa(excluir_processo), nome=nome,
             nivel_aba=nivel_aba)
    if not getattr(A.P.get("gravar"), "_fluxo", False):
        g = limpa(A.P["gravar"]); g._fluxo = True; A.P["gravar"] = g
    app.include_router(router)


# ══════════════════════════════════════════════════════════════════════════
# utilidades
# ══════════════════════════════════════════════════════════════════════════
def tx(v) -> str:
    return re.sub(r"\s+", " ", str(v if v is not None else "")).strip()


def norm(s) -> str:
    s = unicodedata.normalize("NFD", str(s or "").lower())
    return re.sub(r"\s+", " ", "".join(c for c in s if unicodedata.category(c) != "Mn")).strip()


def uid() -> str:
    return uuid.uuid4().hex[:12]


def _eu(request: Request) -> dict:
    return H["usuario_atual"](request)


def _quem(u: dict) -> dict:
    return {"nome": u.get("nome") or u.get("email") or "", "email": (u.get("email") or "").lower()}


def _admin(u: dict) -> bool:
    return A.pode_alimentar(u)


def _setores(u: dict) -> list:
    out = []
    for s in H["setores_do"](u) or []:
        d = s.get("dados") or {}
        if d.get("_tipo") == "niveis" or not tx(d.get("nome")):
            continue
        pessoas = [{"id": p.get("id") or "", "nome": tx(p.get("nome")), "cargo": tx(p.get("cargo")), "subsetor": tx(p.get("subsetor")),
                    "email": tx(p.get("email")).lower(), "nivel": tx(p.get("nivel"))}
                   for p in d.get("pessoas") or [] if tx(p.get("nome")) and not p.get("vaga")]
        subs = [s_ if isinstance(s_, str) else (s_ or {}).get("nome", "") for s_ in d.get("subsetores") or []]
        out.append({"id": s["id"], "nome": tx(d.get("nome")), "cor": d.get("cor") or "", "responsavel": tx(d.get("responsavel")),
                    "subsetores": sorted({tx(x) for x in subs + [p["subsetor"] for p in pessoas] if tx(x)}), "pessoas": pessoas})
    return sorted(out, key=lambda x: norm(x["nome"]))


def _procs() -> list:
    return [p for p in _memo("procs", lambda: H["processos"]() or []) if not (p.get("dados") or {}).get("_tipo")]


def _proc(pid: str) -> dict:
    p = next((x for x in _procs() if x.get("id") == pid), None)
    if not p:
        raise HTTPException(status_code=404, detail="Processo não encontrado.")
    return p


def _fonte(reg: dict) -> Optional[dict]:
    d = reg.get("dados") or {}
    oa = (d.get("origem_agente") or {}).get("artigo_id")
    if not oa:
        return None
    a = A.P["ler"](A.COL_ART, oa)
    return a if a and a.get("virou_processo") == reg.get("id") and ((d.get("origem_agente") or {}).get("por") or {}).get("nome") == "Fluxo automático" else None


def texto_do_processo(reg: dict) -> tuple:
    """(texto, de_onde): [v9.5] o texto ORIGINAL (o formulário ou o texto que montou o processo) — refazer com IA sempre parte
    dele, nunca do resumo que a própria IA gerou (senão o processo empobrece a cada refação). Sem texto de origem (processo
    desenhado à mão), o texto sai do passo a passo de hoje."""
    f = _fonte(reg)
    if f and any(tx(x) for x in f.get("passos") or []):
        return "\n".join(str(x) for x in f.get("passos") or []), "fonte"
    return texto_dos_passos(reg), "passos"


def texto_dos_passos(reg: dict) -> str:
    """O passo a passo de hoje escrito como texto (para refazer a partir do que foi ajustado à mão)."""
    d = reg.get("dados") or {}
    linhas = []
    for i, x in enumerate([x for x in d.get("passos_real") or [] if tx(x.get("descricao"))] or
                          [x for x in d.get("passos_it") or [] if tx(x.get("descricao"))], 1):
        linhas.append(f"{i}. {tx(x.get('descricao'))}" + (f" ({tx(x.get('quem'))})" if tx(x.get("quem")) else ""))
    regras = tx((d.get("it") or {}).get("regras"))
    if regras:
        linhas += ["", "Regras gerais:", (d.get("it") or {}).get("regras")]
    return "\n".join(linhas)


def editado_a_mao(d: dict) -> bool:
    """[v9.5] O passo a passo mudou depois da última montagem (ajuste no Como é hoje ou no fluxograma)?"""
    ass = (d.get("montagem") or {}).get("assinatura")
    return bool(ass) and F.assinatura(d.get("passos_real") or []) != ass


def _setor_por_id(u: dict, dep: str) -> dict:
    s = next((x for x in _setores(u) if x["id"] == dep), None)
    if not s:
        raise HTTPException(status_code=404, detail="Setor não encontrado (ou sem acesso a ele).")
    return s


def _setor_do_proc(setores: list, d: dict) -> Optional[dict]:
    dep = (d.get("origem") or {}).get("dep")
    return next((s for s in setores if s["id"] == dep), None) or next((s for s in setores if norm(s["nome"]) == norm(d.get("area"))), None)


def resumo(reg: dict, setores: list) -> dict:
    d = reg.get("dados") or {}
    og = d.get("origem") or {}
    st = _setor_do_proc(setores, d)
    real = [x for x in d.get("passos_real") or [] if tx(x.get("descricao"))]
    it = [x for x in d.get("passos_it") or [] if tx(x.get("descricao"))]
    nos = len(((d.get("fluxo") or {}).get("asis") or {}).get("nos") or [])
    oa = d.get("origem_agente") or {}
    auto = (oa.get("por") or {}).get("nome") == "Fluxo automático"
    situacao = ("Sem passos" if not real and not it else "Montado pela IA" if auto else "Em levantamento")
    if auto and real and (d.get("montagem") or {}).get("pendencias") and not editado_a_mao(d):
        situacao = "Montado com pendências"   # [v9.5] a conferência da montagem achou problema que a IA não resolveu
    if str((d.get("validacao") or {}).get("parecer", "")).startswith("Validado"):
        situacao = "Validado"
    return {"id": reg["id"], "codigo": tx(d.get("codigo")), "nome": tx(d.get("nome")), "area": tx(d.get("area")),
            "dep": st["id"] if st else (og.get("dep") or ""), "atividade": tx(og.get("atividade")) or tx(d.get("nome")),
            "subsetor": tx(og.get("subsetor")), "dono": tx(d.get("dono")), "criticidade": tx(d.get("criticidade")) or "Média",
            "passos": len(real or it), "fluxo_nos": nos, "it": {"codigo": tx((d.get("it") or {}).get("codigo")), "versao": tx((d.get("it") or {}).get("versao"))},
            "auto": auto, "fonte_id": oa.get("artigo_id") if auto else "", "situacao": situacao,
            "raias": [tx(r.get("nome")) for r in (((d.get("fluxo") or {}).get("asis") or {}).get("raias") or [])],
            "atualizado_em": reg.get("atualizado_em"), "atualizado_por": reg.get("atualizado_por"), "versao": reg.get("versao")}


def _inv(dep: str) -> list:
    return [x for x in json.loads(json.dumps(_memo("inv:" + dep, lambda: H["inv_ler"](dep, "inventario") or []))) if isinstance(x, dict)]


def _pessoas_de(item: dict) -> List[str]:
    return [tx(x) for x in re.split(r"\s*[,;]\s*", str(item.get("executores") or "")) if tx(x)]


def _salvar_proc(reg: dict, d: dict, quem: str) -> dict:
    # [v8.35] grava conferindo a versão: se o processo mudou desde a leitura, NÃO grava por cima (avisa para recarregar)
    res, novo = H["salvar"](reg["id"], d, reg.get("versao"), quem)
    if res == "conflito":
        esquecer()
        raise HTTPException(status_code=409, detail="Este processo foi alterado em outra tela (fluxograma ou outra pessoa) enquanto você editava. "
                                                    "Recarregue a página e faça o ajuste de novo — nada foi gravado por cima.")
    if res != "ok":
        raise HTTPException(status_code=409, detail="Não consegui gravar o processo agora. Tente de novo.")
    A.sincronizar_processo(novo or {**reg, "dados": d}, quem)
    A.esquecer_cache()
    return novo or {**reg, "dados": d}


def _garantir_atividade(u: dict, request: Request, dep: str, atividade: str, subsetor: str = "", pessoas: Optional[list] = None) -> None:
    inv = _inv(dep)
    alvo = next((i for i in inv if norm(i.get("atividade")) == norm(atividade)), None)
    if alvo:
        mudou = False
        if subsetor and not tx(alvo.get("subsetor")):
            alvo["subsetor"] = subsetor; mudou = True
        if pessoas and not tx(alvo.get("executores")):
            alvo["executores"] = ", ".join(pessoas); mudou = True
        if not mudou:
            return
    else:
        inv.append({"atividade": tx(atividade), "subsetor": tx(subsetor), "executores": ", ".join(pessoas or []), "modo": "Individual",
                    "categoria": "", "descricao": "", "registrada": "", "_por": u.get("email")})
        inv.sort(key=lambda i: norm(i.get("atividade")))
    H["inv_salvar"](dep, "inventario", inv, H["nome"](request))


def _linhas(texto: str) -> List[str]:
    return [l.rstrip() for l in str(texto or "").replace("\r", "").split("\n")][:150]


# ══════════════════════════════════════════════════════════════════════════
# base única
# ══════════════════════════════════════════════════════════════════════════
@router.get("/base")
def base(request: Request):
    u = _eu(request)
    setores = _setores(u)
    procs = [resumo(p, setores) for p in _procs()]
    ativs = {}
    for s in setores:
        lst = []
        for i in _inv(s["id"]):
            nome = tx(i.get("atividade"))
            if not nome:
                continue
            p = next((x for x in procs if x["dep"] == s["id"] and norm(x["atividade"]) == norm(nome)), None)
            lst.append({"atividade": nome, "subsetor": tx(i.get("subsetor")), "pessoas": _pessoas_de(i), "descricao": tx(i.get("descricao")),
                        "categoria": tx(i.get("categoria")), "processo_id": p["id"] if p else ""})
        ativs[s["id"]] = lst
    vals = [v for v in _memo("vals", lambda: A.P["listar"](COL_VAL)) if v.get("status") in ("dono", "admin")]
    try:
        pend = len(A._abertas()) if _admin(u) else 0
    except Exception:  # noqa: BLE001
        pend = 0
    niv = {a: int(H["nivel_aba"](request, "mapeamento", a)) for a in ("organograma", "atividades", "areas", "processos", "it", "avancado")}
    return {"eu": {**_quem(u), "admin": _admin(u), "papel": u.get("papel")}, "niveis": niv, "setores": setores, "atividades": ativs,
            "processos": sorted(procs, key=lambda x: x["codigo"]),
            "contadores": {"validacoes": len(vals), "minhas": len([v for v in vals if _pode_validar(u, v)]), "pendencias_agente": pend},
            "ia": {"ligada": bool(A.provedor() or F.gemini_ligado()), "provedor": "gemini" if F.gemini_ligado() else (A.provedor() or "")}}


@router.get("/processos/{pid}")
def ficha(pid: str, request: Request):
    u = _eu(request)
    reg = _proc(pid)
    d = reg.get("dados") or {}
    texto, de_onde = texto_do_processo(reg)
    hist = [h for h in _memo("hist", lambda: A.P["listar"](A.COL_HIS)) if h.get("artigo_id") in (A.PREFIXO_MAPA + pid, (d.get("origem_agente") or {}).get("artigo_id"))]
    hist.sort(key=lambda h: h.get("em") or "", reverse=True)
    vals = [v for v in _memo("vals", lambda: A.P["listar"](COL_VAL)) if v.get("processo_id") == pid]
    vals.sort(key=lambda v: v.get("criado_em") or "", reverse=True)
    mont = d.get("montagem") or {}
    return {**resumo(reg, _setores(u)), "texto": texto, "texto_de": de_onde, "texto_passos": texto_dos_passos(reg) if de_onde == "fonte" else "",
            "editado_a_mao": editado_a_mao(d), "montando": _job_pub(montando(pid)),
            "montagem": {k: mont.get(k) for k in ("em", "ia", "modelo", "formulario", "rodadas", "pendencias", "avisos")} if mont else None,
            "passos_real": [{k: x.get(k) for k in ("id", "descricao", "rotulo", "quem", "sistema", "decisao", "obs", "estoque", "registro")} for x in d.get("passos_real") or [] if tx(x.get("descricao"))],
            "levantamento": d.get("levantamento") or {},
            "passos_it": [{k: x.get(k) for k in ("id", "descricao", "rotulo", "quem", "sistema", "regra", "decisao")} for x in d.get("passos_it") or [] if tx(x.get("descricao"))],
            "it_dados": {k: (d.get("it") or {}).get(k, "") for k in ("codigo", "titulo", "versao", "data", "link", "obs", "regras")},
            "objetivo": tx(d.get("objetivo")), "historico": hist[:40], "validacoes": vals[:20]}


# ══════════════════════════════════════════════════════════════════════════
# processos
# ══════════════════════════════════════════════════════════════════════════
class NovoProcesso(BaseModel):
    nome: str
    dep: str
    subsetor: str = ""
    atividade: str = ""
    dono: str = ""
    criticidade: str = "Média"
    texto: str = ""


def criar_processo(u: dict, request: Optional[Request], nome: str, dep: str, texto: str, subsetor: str = "", atividade: str = "",
                   dono: str = "", criticidade: str = "Média", quem: str = "") -> dict:
    """Cria o processo (o texto vira passos, IT e fluxograma pela IA) e liga/cria a atividade da área."""
    nome = tx(nome)[:120]
    if not nome:
        raise HTTPException(status_code=400, detail="Dê um nome ao processo.")
    st = _setor_por_id(u, dep)
    atividade = tx(atividade) or nome
    quem = quem or _quem(u)["nome"]
    procs = H["processos"]() or []
    if any(norm((p.get("dados") or {}).get("nome")) == norm(nome) for p in _procs()):
        raise HTTPException(status_code=409, detail="Já existe um processo com esse nome.")
    reg = None
    if len([l for l in _linhas(texto) if tx(l)]) >= F.MIN_PASSOS:
        aid = A.novo_id()
        art = {"id": aid, "titulo": nome, "setor": st["nome"], "passos": [l for l in _linhas(texto) if tx(l)] or [nome], "palavras": "",
               "ativo": True, "fluxo": True, "versao": 1, "usos": 0, "criado_em": A.agora(), "criado_por": _quem(u),
               "atualizado_em": A.agora(), "atualizado_por": _quem(u), "versoes": []}
        A.P["gravar"](A.COL_ART, aid, art)
        r = F.converter_artigo(art, procs)
        if r.get("processo_id"):
            reg = next((p for p in (H["processos"]() or []) if p.get("id") == r["processo_id"]), None)
    if not reg:
        dados = {"codigo": F._proximo_codigo(procs), "nome": nome, "area": st["nome"], "criticidade": criticidade, "status": "Em levantamento",
                 "amarracao": {"asis": {"ativo": True, "espelho": None}, "tobe": {"ativo": True, "espelho": None}}}
        reg = H["criar"](dados, quem, u.get("email"))
    d = json.loads(json.dumps(reg.get("dados") or {}))
    d.update(area=st["nome"], origem={**(d.get("origem") or {}), "dep": st["id"], "atividade": atividade, "subsetor": tx(subsetor)},
             criticidade=criticidade or d.get("criticidade") or "Média")
    if tx(dono):
        d["dono"] = tx(dono)
    reg = _salvar_proc(reg, d, quem)
    if request is not None:
        _garantir_atividade(u, request, st["id"], atividade, subsetor, [x for x in re.split(r"\s*,\s*", tx(dono)) if x])
    return reg


@router.post("/processos")
def rota_criar(payload: NovoProcesso, request: Request, esperar: int = 0):
    """[v9.6] Com texto: o processo nasce na hora e a IA monta em segundo plano (a página acompanha pelo 'job')."""
    u = _eu(request)
    tem_texto = len([l for l in _linhas(payload.texto) if tx(l)]) >= F.MIN_PASSOS
    reg = criar_processo(u, request, payload.nome, payload.dep, "" if tem_texto else payload.texto, payload.subsetor, payload.atividade,
                         payload.dono, payload.criticidade)
    job = iniciar_montagem(u, reg, payload.texto, "processo criado com texto", sincrono=bool(esperar)) if tem_texto else None
    return {**resumo(_proc(reg["id"]), _setores(u)), "job": _job_pub(job)}


class DadosProcesso(BaseModel):
    nome: Optional[str] = None
    dep: Optional[str] = None
    dono: Optional[str] = None
    criticidade: Optional[str] = None
    atividade: Optional[str] = None
    subsetor: Optional[str] = None
    objetivo: Optional[str] = None


@router.put("/processos/{pid}")
def rota_dados(pid: str, payload: DadosProcesso, request: Request):
    u = _eu(request)
    reg = _proc(pid)
    d = json.loads(json.dumps(reg.get("dados") or {}))
    og = d["origem"] = d.get("origem") or {}   # processo antigo pode ter "origem": null
    if payload.nome is not None and tx(payload.nome):
        if norm(og.get("atividade")) == norm(d.get("nome")) and og.get("dep"):   # atividade com o mesmo nome acompanha
            _renomear_atividade(request, og["dep"], d.get("nome"), tx(payload.nome))
            og["atividade"] = tx(payload.nome)
        d["nome"] = tx(payload.nome)[:120]
    if payload.dep is not None and payload.dep:
        st = _setor_por_id(u, payload.dep)
        antes = tx(d.get("area"))
        if norm(antes) != norm(st["nome"]):
            if antes and (d.get("origem_agente") or {}).get("artigo_id"):
                F.trocar_raia(d, antes, st["nome"])   # a raia do setor dono acompanha
            d["area"] = st["nome"]
        if og.get("dep") != st["id"]:
            og["dep"] = st["id"]
            _garantir_atividade(u, request, st["id"], og.get("atividade") or d.get("nome"), tx(payload.subsetor or og.get("subsetor")))
    for k in ("dono", "criticidade", "objetivo"):
        v = getattr(payload, k)
        if v is not None:
            d[k] = tx(v)
    if payload.atividade is not None and tx(payload.atividade):
        og["atividade"] = tx(payload.atividade)
        if og.get("dep"):
            _garantir_atividade(u, request, og["dep"], og["atividade"], tx(payload.subsetor or og.get("subsetor")))
    if payload.subsetor is not None:
        og["subsetor"] = tx(payload.subsetor)
    reg = _salvar_proc(reg, d, _quem(u)["nome"])
    return resumo(reg, _setores(u))


class Texto(BaseModel):
    texto: str
    pendencia_id: Optional[str] = None
    motivo: Optional[str] = None


def aplicar_texto(u: dict, reg: dict, texto: str, motivo: str = "", etapa=None) -> dict:
    """O texto do processo mudou: grava o texto de origem e a IA refaz passos, IT (nova revisão) e fluxograma."""
    linhas = [l for l in _linhas(texto) if tx(l)]
    if len(linhas) < 2:
        raise HTTPException(status_code=400, detail="Escreva o processo com pelo menos alguns passos.")
    d = json.loads(json.dumps(reg.get("dados") or {}))
    fonte = _fonte(reg)
    if fonte:
        anterior = {**A._conteudo(fonte), "versao": fonte.get("versao", 1), "em": fonte.get("atualizado_em"), "por": fonte.get("atualizado_por")}
        fonte.update(passos=linhas, versao=int(fonte.get("versao", 1)) + 1, atualizado_em=A.agora(), atualizado_por=_quem(u),
                     versoes=([anterior] + list(fonte.get("versoes") or []))[:A.MAX_VERSOES])
        A.P["gravar"](A.COL_ART, fonte["id"], fonte)
        A._historico(u, "editou", fonte, motivo or "texto do processo corrigido no Fluxo interno")
    else:   # processo feito à mão: passa a ser gerado deste texto
        aid = A.novo_id()
        fonte = {"id": aid, "titulo": tx(d.get("nome")), "setor": tx(d.get("area")), "passos": linhas, "palavras": "", "ativo": False,
                 "fluxo": True, "versao": 1, "usos": 0, "criado_em": A.agora(), "criado_por": _quem(u), "atualizado_em": A.agora(),
                 "atualizado_por": _quem(u), "versoes": [], "virou_processo": reg["id"]}
        A.P["gravar"](A.COL_ART, aid, fonte)
        d["origem_agente"] = {**(d.get("origem_agente") or {}), "artigo_id": aid, "por": {"nome": "Fluxo automático", "email": ""},
                              "em": A.agora(), "area_gerada": tx(d.get("area"))}
        reg = _salvar_proc(reg, d, _quem(u)["nome"])
    try:
        r = F.refazer(A.P["ler"](A.COL_ART, fonte["id"]), etapa=etapa)
    except F.IAFalhou as e:
        raise HTTPException(status_code=503, detail=f"{e} O texto ficou salvo.")
    if r.get("acao") != "refez":
        raise HTTPException(status_code=502, detail=f"Não consegui refazer o processo ({r.get('acao')}). Tente de novo.")
    return _proc(reg["id"])


# ══════════════════════════════════════════════════════════════════════════
# [v9.6] MONTAGEM EM SEGUNDO PLANO: a IA pode levar minutos; a página acompanha pelo andamento e não dá para disparar duas
# montagens do mesmo processo ao mesmo tempo (a segunda atropelava a primeira)
# ══════════════════════════════════════════════════════════════════════════
JOBS: dict = {}
_JTRAVA = threading.Lock()


def _job_pub(j: Optional[dict]) -> Optional[dict]:
    if not j:
        return None
    return {k: j.get(k) for k in ("id", "processo_id", "status", "etapa", "inicio", "fim", "erro", "por", "codigo")} | {
        "segundos": int((j.get("t_fim") or time.time()) - j["t0"])}


def montando(pid: str) -> Optional[dict]:
    return next((j for j in JOBS.values() if j["processo_id"] == pid and j["status"] == "rodando"), None)


def iniciar_montagem(u: dict, reg: dict, texto: str, motivo: str = "", pendencia_id: Optional[str] = None, sincrono: bool = False) -> dict:
    """Grava o texto e manda a IA montar em segundo plano. Recusa se o processo já está sendo montado."""
    if len([l for l in _linhas(texto) if tx(l)]) < 2:
        raise HTTPException(status_code=400, detail="Escreva o processo com pelo menos alguns passos.")
    with _JTRAVA:
        ja = montando(reg["id"])
        if ja:
            raise HTTPException(status_code=409, detail=f"Este processo já está sendo montado (desde {ja['inicio'][11:16]}, por {ja['por']}). "
                                                        "Aguarde terminar — não precisa clicar de novo.")
        for k in [k for k, j in JOBS.items() if j["status"] != "rodando" and time.time() - j["t0"] > 6 * 3600]:
            JOBS.pop(k, None)   # limpa os antigos
        job = {"id": uid(), "processo_id": reg["id"], "codigo": tx((reg.get("dados") or {}).get("codigo")), "status": "rodando",
               "etapa": "Gravando o texto…", "inicio": A.agora(), "fim": None, "erro": "", "por": _quem(u)["nome"], "t0": time.time()}
        JOBS[job["id"]] = job

    def tarefa():
        try:
            aplicar_texto(u, _proc(reg["id"]), texto, motivo, etapa=lambda m: job.update(etapa=m))
            if pendencia_id:
                try:
                    A._fechar_pendencia(pendencia_id, _quem(u), A.PREFIXO_MAPA + reg["id"])
                except Exception:  # noqa: BLE001
                    pass
            job.update(status="ok", etapa="Pronto")
        except HTTPException as e:
            job.update(status="erro", erro=str(e.detail))
        except Exception as e:  # noqa: BLE001
            print(f"[fluxo] montagem {reg['id']} falhou: {type(e).__name__}: {e}")
            job.update(status="erro", erro=f"Não consegui montar ({type(e).__name__}). Tente de novo.")
        finally:
            job.update(fim=A.agora(), t_fim=time.time())
            A.esquecer_cache()

    if sincrono:
        tarefa()
    else:
        threading.Thread(target=tarefa, daemon=True, name=f"montagem-{reg['id']}").start()
    return job


@router.put("/processos/{pid}/texto")
def rota_texto(pid: str, payload: Texto, request: Request, esperar: int = 0):
    """Começa a montagem e devolve o andamento (a página acompanha em /montagem/{id}). esperar=1: só volta quando terminar."""
    u = _eu(request)
    job = iniciar_montagem(u, _proc(pid), payload.texto, payload.motivo or "", payload.pendencia_id, sincrono=bool(esperar))
    if esperar and job["status"] == "erro":
        raise HTTPException(status_code=503 if "IA" in job["erro"] else 502, detail=job["erro"])
    return {"job": _job_pub(job), **(resumo(_proc(pid), _setores(u)) if esperar else {})}


@router.get("/montagem/{jid}")
def rota_montagem(jid: str, request: Request):
    _eu(request)
    j = JOBS.get(jid)
    if not j:
        raise HTTPException(status_code=404, detail="Montagem não encontrada (o servidor pode ter reiniciado). Recarregue a página.")
    return _job_pub(j)


class PassoEd(BaseModel):
    rotulo: Optional[str] = None
    descricao: Optional[str] = None
    sistema: Optional[str] = None
    obs: Optional[str] = None
    estoque: Optional[str] = None    # [v8.9] consome | libera | transfere | "" (não mexe / não sei)
    registro: Optional[str] = None   # onde fica registrado


def editar_passo(d: dict, passo_id: str, payload: PassoEd) -> dict:
    """[v8.2] Como é hoje = detalhe de cada passo; o fluxograma = o resumo (nome no símbolo). Muda um passo e, se o
    nome mudou, o símbolo amarrado a ele muda junto (e o espelho da amarração, para o fluxograma não desfazer)."""
    passos = d.get("passos_real") or []
    x = next((p for p in passos if p.get("id") == passo_id), None)
    if not x:
        raise HTTPException(status_code=404, detail="Passo não encontrado (o fluxograma pode ter mudado — recarregue).")
    if payload.descricao is not None:
        x["descricao"] = str(payload.descricao)[:2000]
    for k in ("sistema", "obs", "registro"):
        v = getattr(payload, k)
        if v is not None:
            x[k] = str(v)[:500]
    if payload.estoque is not None:
        x["estoque"] = F.efeito_estoque(payload.estoque)
    if payload.rotulo is not None and tx(payload.rotulo):
        rot = tx(payload.rotulo)[:120]
        x["rotulo"] = rot
        F_ = (d.get("fluxo") or {}).get("asis") or {}
        nos = [n for n in F_.get("nos") or [] if n.get("passo") == passo_id]
        pr = sorted([n for n in nos if n.get("tipo") != "decisao"] or nos, key=lambda n: n.get("x") or 0)
        if pr:
            pr[0]["texto"] = rot
            E = (((d.get("amarracao") or {}).get("asis") or {}).get("espelho")) or None
            if E:
                (E.setdefault("passos", {}).setdefault(passo_id, {}))["rotulo"] = rot
                if pr[0].get("id") in (E.get("nos") or {}):
                    E["nos"][pr[0]["id"]]["texto"] = rot
    if not tx(x.get("descricao")):
        x["descricao"] = tx(x.get("rotulo"))
    return x


@router.put("/processos/{pid}/passos/{passo_id}")
def rota_passo(pid: str, passo_id: str, payload: PassoEd, request: Request):
    u = _eu(request)
    reg = _proc(pid)
    d = json.loads(json.dumps(reg.get("dados") or {}))
    x = editar_passo(d, passo_id, payload)
    _salvar_proc(reg, d, _quem(u)["nome"])
    return {"ok": True, "passo": {k: x.get(k) for k in ("id", "descricao", "rotulo", "quem", "sistema", "obs", "estoque", "registro")}}


@router.delete("/processos/{pid}")
def rota_excluir(pid: str, request: Request, atividade: int = 0):
    u = _eu(request)
    reg = _proc(pid)
    d = reg.get("dados") or {}
    if not H["excluir"](pid, H["nome"](request)):
        raise HTTPException(status_code=404, detail="Processo não encontrado.")
    A.remover_processo(pid)
    og = d.get("origem") or {}
    if atividade and og.get("dep") and tx(og.get("atividade")):
        inv = _inv(og["dep"])
        novo = [i for i in inv if norm(i.get("atividade")) != norm(og["atividade"])]
        if len(novo) != len(inv):
            H["inv_salvar"](og["dep"], "inventario", novo, H["nome"](request))
    A.esquecer_cache()
    return {"ok": True}


# ══════════════════════════════════════════════════════════════════════════
# atividades (inventário da área) com pessoas
# ══════════════════════════════════════════════════════════════════════════
class Atividade(BaseModel):
    dep: str
    atividade: str
    original: Optional[str] = None
    subsetor: str = ""
    pessoas: List[str] = []
    descricao: str = ""


def _renomear_atividade(request: Request, dep: str, de: str, para: str) -> None:
    inv = _inv(dep)
    alvo = next((i for i in inv if norm(i.get("atividade")) == norm(de)), None)
    if alvo and norm(de) != norm(para):
        alvo["atividade"] = tx(para)
        H["inv_salvar"](dep, "inventario", inv, H["nome"](request))


@router.post("/atividades")
def ativ_criar(payload: Atividade, request: Request):
    u = _eu(request)
    _setor_por_id(u, payload.dep)
    nome = tx(payload.atividade)
    if not nome:
        raise HTTPException(status_code=400, detail="Escreva a atividade.")
    inv = _inv(payload.dep)
    if any(norm(i.get("atividade")) == norm(nome) for i in inv):
        raise HTTPException(status_code=409, detail="Essa atividade já existe nesta área.")
    inv.append({"atividade": nome, "subsetor": tx(payload.subsetor), "executores": ", ".join(tx(p) for p in payload.pessoas if tx(p)),
                "descricao": tx(payload.descricao), "modo": "Individual", "categoria": "", "registrada": "", "_por": u.get("email")})
    inv.sort(key=lambda i: norm(i.get("atividade")))
    H["inv_salvar"](payload.dep, "inventario", inv, H["nome"](request))
    return {"ok": True}


@router.put("/atividades")
def ativ_editar(payload: Atividade, request: Request):
    u = _eu(request)
    _setor_por_id(u, payload.dep)
    orig = tx(payload.original or payload.atividade)
    inv = _inv(payload.dep)
    alvo = next((i for i in inv if norm(i.get("atividade")) == norm(orig)), None)
    if not alvo:
        raise HTTPException(status_code=404, detail="Atividade não encontrada.")
    novo_nome = tx(payload.atividade) or orig
    if norm(novo_nome) != norm(orig) and any(norm(i.get("atividade")) == norm(novo_nome) for i in inv):
        raise HTTPException(status_code=409, detail="Já existe outra atividade com esse nome.")
    alvo.update(atividade=novo_nome, subsetor=tx(payload.subsetor), executores=", ".join(tx(p) for p in payload.pessoas if tx(p)),
                descricao=tx(payload.descricao) if payload.descricao is not None else alvo.get("descricao", ""))
    H["inv_salvar"](payload.dep, "inventario", inv, H["nome"](request))
    if norm(novo_nome) != norm(orig):   # o processo da atividade acompanha o nome
        for reg in _procs():
            d = reg.get("dados") or {}
            og = d.get("origem") or {}
            if og.get("dep") == payload.dep and norm(og.get("atividade")) == norm(orig):
                d2 = json.loads(json.dumps(d)); d2["origem"]["atividade"] = novo_nome
                _salvar_proc(reg, d2, _quem(u)["nome"])
    return {"ok": True}


class MoverAtividade(BaseModel):
    dep: str
    atividade: str
    para: str


@router.post("/atividades/mover")
def ativ_mover(payload: MoverAtividade, request: Request):
    """[v8.4] Transfere a atividade para outro setor; o processo dela (se houver) passa a ser desse setor, com a raia do dono."""
    u = _eu(request)
    _setor_por_id(u, payload.dep)
    dest = _setor_por_id(u, payload.para)
    if payload.para == payload.dep:
        raise HTTPException(status_code=400, detail="Escolha outro setor.")
    inv = _inv(payload.dep)
    alvo = next((i for i in inv if norm(i.get("atividade")) == norm(payload.atividade)), None)
    if not alvo:
        raise HTTPException(status_code=404, detail="Atividade não encontrada.")
    inv2 = _inv(payload.para)
    if any(norm(i.get("atividade")) == norm(alvo.get("atividade")) for i in inv2):
        raise HTTPException(status_code=409, detail=f"{dest['nome']} já tem uma atividade com esse nome.")
    item = dict(alvo)
    if tx(item.get("subsetor")) and tx(item.get("subsetor")) not in (dest.get("subsetores") or []):
        item["subsetor"] = ""   # subsetor do setor antigo não existe no novo
    inv2.append(item)
    inv2.sort(key=lambda i: norm(i.get("atividade")))
    H["inv_salvar"](payload.para, "inventario", inv2, H["nome"](request))
    H["inv_salvar"](payload.dep, "inventario", [i for i in inv if i is not alvo], H["nome"](request))
    movidos = []
    for reg in _procs():
        d = reg.get("dados") or {}
        og = d.get("origem") or {}
        if og.get("dep") == payload.dep and norm(og.get("atividade")) == norm(alvo.get("atividade")):
            d2 = json.loads(json.dumps(d))
            o2 = d2["origem"] = d2.get("origem") or {}
            antes = tx(d2.get("area"))
            if antes and norm(antes) != norm(dest["nome"]) and (d2.get("origem_agente") or {}).get("artigo_id"):
                F.trocar_raia(d2, antes, dest["nome"])
            d2["area"] = dest["nome"]
            o2["dep"] = payload.para
            o2["subsetor"] = item.get("subsetor", "")
            _salvar_proc(reg, d2, _quem(u)["nome"])
            movidos.append(tx(d2.get("codigo")))
    return {"ok": True, "processos": movidos}


@router.delete("/atividades")
def ativ_excluir(dep: str, atividade: str, request: Request):
    u = _eu(request)
    _setor_por_id(u, dep)
    inv = _inv(dep)
    novo = [i for i in inv if norm(i.get("atividade")) != norm(atividade)]
    if len(novo) == len(inv):
        raise HTTPException(status_code=404, detail="Atividade não encontrada.")
    H["inv_salvar"](dep, "inventario", novo, H["nome"](request))
    return {"ok": True}


# ══════════════════════════════════════════════════════════════════════════
# IA — pedidos do Fluxo interno (Gemini grátis primeiro; senão a IA do Agente)
# ══════════════════════════════════════════════════════════════════════════
def ia(sistema: str, texto: str, max_tokens: int = 4000) -> Optional[str]:
    if F.gemini_ligado():
        orig = F.INSTRUCAO_IA
        try:
            F.INSTRUCAO_IA = sistema
            r = F._gemini(texto)
        finally:
            F.INSTRUCAO_IA = orig
        if r:
            return r
    return A.ia_texto(sistema, texto[:30000], max_tokens=max_tokens) if A.provedor() else None


def _json(resp: Optional[str]) -> Optional[dict]:
    if not resp:
        return None
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", resp.strip())
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        v = json.loads(s[i:j + 1])
        return v if isinstance(v, dict) else None
    except ValueError:
        return None


INSTR_REUNIAO = """Você ajuda a manter os processos de uma empresa atualizados a partir de anotações de reunião.
Recebe: a lista de processos que já existem (código, nome, setor e um resumo) e as anotações da reunião.
Devolva SOMENTE um JSON:
{"propostas": [
  {"tipo": "ajuste", "processo": "PROC-010", "resumo": "uma frase: o que muda", "mudancas": "o que foi alinhado e muda neste processo, com todos os detalhes"},
  {"tipo": "novo", "nome": "nome curto do processo novo", "setor": "setor dono", "resumo": "uma frase",
   "texto": "o processo completo como é feito, um passo por linha, com quem faz cada passo (setor) entre parênteses, decisões com 'Sim →' / 'Não →' e as regras no fim"}
]}
Regras: NUNCA invente passos, sistemas, campos, status, registros ou automações que as anotações não dizem — se faltar
detalhe, escreva só o que foi dito (é melhor um processo curto e fiel do que um completo e inventado); só proponha o que as anotações dizem; ajuste só em processo da lista (use o código); um processo novo só quando o
assunto não cabe em nenhum existente; sem proposta se for só informação. Escreva em português do Brasil."""

INSTR_AJUSTE = """Você reescreve o texto de um processo de trabalho incorporando o que foi alinhado em reunião.
Devolva SOMENTE o texto completo e atualizado do processo (sem comentários, sem markdown de código), no mesmo estilo:
um passo por linha, com quem faz (setor) entre parênteses, decisões com "Sim →" / "Não →", e as regras gerais no fim.
Mantenha tudo o que continua valendo; mude só o que o alinhamento muda; NUNCA invente passos, sistemas ou detalhes que não foram ditos."""


def _dono_email(reg: Optional[dict]) -> Optional[dict]:
    if not reg:
        return None
    try:
        return A._dono_do_artigo(A.PREFIXO_MAPA + reg["id"])
    except Exception:  # noqa: BLE001
        return None


def analisar_reuniao(u: dict, reu: dict) -> list:
    procs = _procs()
    lista = []
    for p in procs:
        d = p.get("dados") or {}
        t = texto_dos_passos(p)
        lista.append(f"- {tx(d.get('codigo'))} · {tx(d.get('nome'))} · setor {tx(d.get('area'))}: {tx(t)[:300]}")
    pedido = "PROCESSOS QUE EXISTEM:\n" + "\n".join(lista) + "\n\nANOTAÇÕES DA REUNIÃO (" + tx(reu.get("titulo")) + ", " + tx(reu.get("data")) + "):\n" + str(reu.get("texto") or "")
    j = _json(ia(INSTR_REUNIAO, pedido))
    if j is None:
        raise HTTPException(status_code=502, detail="A IA não respondeu agora (ou não está configurada). Tente de novo em instantes.")
    criadas = []
    for pr in (j.get("propostas") or [])[:12]:
        if not isinstance(pr, dict):
            continue
        tipo = "novo" if norm(pr.get("tipo")).startswith("novo") else "ajuste"
        v = {"id": uid(), "tipo": tipo, "reuniao_id": reu["id"], "reuniao_titulo": tx(reu.get("titulo")), "resumo": tx(pr.get("resumo"))[:300],
             "criado_em": A.agora(), "criado_por": _quem(u), "historico": [{"em": A.agora(), "por": "IA", "acao": "propôs"}]}
        if tipo == "ajuste":
            reg = next((p for p in procs if norm((p.get("dados") or {}).get("codigo")) == norm(pr.get("processo"))), None)
            if not reg:
                continue
            atual, _ = texto_do_processo(reg)
            novo = ia(INSTR_AJUSTE, f"TEXTO ATUAL DO PROCESSO:\n{atual}\n\nO QUE FOI ALINHADO:\n{pr.get('mudancas') or pr.get('resumo')}", 6000)
            novo = re.sub(r"^```[a-z]*\s*|\s*```$", "", (novo or "").strip())
            if not tx(novo):
                continue
            d = reg.get("dados") or {}
            v.update(processo_id=reg["id"], processo_codigo=tx(d.get("codigo")), processo_nome=tx(d.get("nome")), area=tx(d.get("area")),
                     mudancas=tx(pr.get("mudancas"))[:2000], texto_atual=atual, texto_novo=novo)
            dono = _dono_email(reg)
        else:
            if not tx(pr.get("texto")) or not tx(pr.get("nome")):
                continue
            v.update(nome=tx(pr.get("nome"))[:120], area=tx(pr.get("setor")), texto_novo=str(pr.get("texto")), texto_atual="")
            dono = None
        v["dono"] = {k: dono[k] for k in ("email", "nome")} if dono else None
        v["status"] = "dono" if dono else "admin"
        A.P["gravar"](COL_VAL, v["id"], v)
        criadas.append(v)
    reu.update(analisada_em=A.agora(), propostas=[c["id"] for c in criadas], status="analisada")
    A.P["gravar"](COL_REU, reu["id"], reu)
    return criadas


# ══════════════════════════════════════════════════════════════════════════
# reuniões
# ══════════════════════════════════════════════════════════════════════════
class Reuniao(BaseModel):
    titulo: str
    data: str = ""
    participantes: str = ""
    setores: List[str] = []
    texto: str = ""


@router.get("/reunioes")
def reu_listar(request: Request):
    _eu(request)
    lst = sorted([r for r in A.P["listar"](COL_REU) if not r.get("excluida")], key=lambda r: (r.get("data") or "", r.get("criado_em") or ""), reverse=True)
    return {"reunioes": lst}


@router.post("/reunioes")
def reu_criar(payload: Reuniao, request: Request):
    u = _eu(request)
    if not tx(payload.titulo):
        raise HTTPException(status_code=400, detail="Dê um título à reunião.")
    r = {"id": uid(), **payload.model_dump(), "texto": str(payload.texto or "")[:30000], "status": "anotada",
         "criado_em": A.agora(), "criado_por": _quem(u), "atualizado_em": A.agora()}
    A.P["gravar"](COL_REU, r["id"], r)
    return r


@router.put("/reunioes/{rid}")
def reu_editar(rid: str, payload: Reuniao, request: Request):
    u = _eu(request)
    r = A.P["ler"](COL_REU, rid)
    if not r:
        raise HTTPException(status_code=404, detail="Reunião não encontrada.")
    r.update(payload.model_dump(), texto=str(payload.texto or "")[:30000], atualizado_em=A.agora(), atualizado_por=_quem(u))
    A.P["gravar"](COL_REU, rid, r)
    return r


@router.delete("/reunioes/{rid}")
def reu_excluir(rid: str, request: Request):
    u = _eu(request)
    r = A.P["ler"](COL_REU, rid)
    if not r:
        raise HTTPException(status_code=404, detail="Reunião não encontrada.")
    r.update(excluida=True, excluida_em=A.agora(), excluida_por=_quem(u))
    A.P["gravar"](COL_REU, rid, r)
    return {"ok": True}


@router.post("/reunioes/{rid}/analisar")
def reu_analisar(rid: str, request: Request):
    u = _eu(request)
    r = A.P["ler"](COL_REU, rid)
    if not r or r.get("excluida"):
        raise HTTPException(status_code=404, detail="Reunião não encontrada.")
    if len(tx(r.get("texto"))) < 20:
        raise HTTPException(status_code=400, detail="Anote o que foi alinhado antes de pedir à IA.")
    criadas = analisar_reuniao(u, r)
    return {"propostas": criadas, "n": len(criadas)}


# ══════════════════════════════════════════════════════════════════════════
# validações: dono do processo → administrador → aplica
# ══════════════════════════════════════════════════════════════════════════
def _pode_validar(u: dict, v: dict) -> bool:
    if v.get("status") == "dono":
        return ((v.get("dono") or {}).get("email") or "") == (u.get("email") or "").lower() or _admin(u)
    if v.get("status") == "admin":
        return _admin(u)
    return False


@router.get("/validacoes")
def val_listar(request: Request, todas: int = 0):
    u = _eu(request)
    lst = A.P["listar"](COL_VAL)
    if not todas:
        lst = [v for v in lst if v.get("status") in ("dono", "admin")]
    lst.sort(key=lambda v: v.get("criado_em") or "", reverse=True)
    return {"validacoes": [{**v, "posso": _pode_validar(u, v)} for v in lst[:200]], "admin": _admin(u)}


class Decisao(BaseModel):
    acao: str                       # aprovar | recusar | aplicar | devolver
    texto_novo: Optional[str] = None
    obs: str = ""
    dep: Optional[str] = None       # processo novo: setor dono escolhido na validação
    nome: Optional[str] = None


def _val(vid: str) -> dict:
    v = A.P["ler"](COL_VAL, vid)
    if not v:
        raise HTTPException(status_code=404, detail="Validação não encontrada.")
    return v


def aplicar_validacao(u: dict, v: dict, request: Optional[Request]) -> dict:
    if v["tipo"] == "ajuste":
        reg = _proc(v["processo_id"])
        job = iniciar_montagem(u, reg, v["texto_novo"], f"alinhado em reunião: {v.get('reuniao_titulo')}")
        return {"processo_id": reg["id"], "job": _job_pub(job)}
    setores = _setores(u)
    st = next((s for s in setores if s["id"] == v.get("dep")), None) or next((s for s in setores if norm(s["nome"]) == norm(v.get("area"))), None)
    if not st:
        raise HTTPException(status_code=400, detail="Escolha o setor dono do processo novo.")
    reg = criar_processo(u, request, v.get("nome"), st["id"], "")
    job = iniciar_montagem(u, reg, v["texto_novo"], "processo novo alinhado em reunião")
    return {"processo_id": reg["id"], "job": _job_pub(job)}


@router.post("/validacoes/{vid}/dono")
def val_dono(vid: str, payload: Decisao, request: Request):
    u = _eu(request)
    v = _val(vid)
    if v.get("status") != "dono" or not _pode_validar(u, v):
        raise HTTPException(status_code=403, detail="Esta validação não está com você.")
    if payload.texto_novo is not None and tx(payload.texto_novo):
        v["texto_novo"] = str(payload.texto_novo)
    if payload.acao == "recusar":
        v["status"] = "recusada"
    else:
        v["status"] = "admin"
    v.setdefault("historico", []).append({"em": A.agora(), "por": _quem(u)["nome"], "acao": "dono " + ("recusou" if payload.acao == "recusar" else "aprovou"), "obs": tx(payload.obs)[:300]})
    if v["status"] == "admin" and _admin(u) and payload.acao == "aplicar":   # admin que também é o dono: aprova e aplica de uma vez
        return decidir_admin(u, v, Decisao(acao="aplicar", obs=payload.obs), request)
    A.P["gravar"](COL_VAL, vid, v)
    return v


@router.post("/validacoes/{vid}/admin")
def val_admin(vid: str, payload: Decisao, request: Request):
    u = _eu(request)
    if not _admin(u):
        raise HTTPException(status_code=403, detail="Só o administrador aplica.")
    return decidir_admin(u, _val(vid), payload, request)


def decidir_admin(u: dict, v: dict, payload: Decisao, request: Optional[Request]) -> dict:
    vid = v["id"]
    job = None
    if v.get("status") not in ("admin", "dono"):
        raise HTTPException(status_code=409, detail="Esta validação já foi fechada.")
    if payload.texto_novo is not None and tx(payload.texto_novo):
        v["texto_novo"] = str(payload.texto_novo)
    if payload.dep:
        v["dep"] = payload.dep
    if payload.nome and tx(payload.nome):
        v["nome"] = tx(payload.nome)[:120]
    if payload.acao == "recusar":
        v["status"] = "recusada"
    elif payload.acao == "devolver":
        v["status"] = "dono" if v.get("dono") else "admin"
    else:
        r = aplicar_validacao(u, v, request)
        job = r.pop("job", None)   # [v9.6] a remontagem segue em segundo plano
        v.update(status="aplicada", aplicada_em=A.agora(), aplicada_por=_quem(u), **r)
    v.setdefault("historico", []).append({"em": A.agora(), "por": _quem(u)["nome"], "acao": {"recusar": "recusou", "devolver": "devolveu ao dono"}.get(payload.acao, "aplicou"),
                                          "obs": tx(payload.obs)[:300]})
    A.P["gravar"](COL_VAL, vid, v)
    return {**v, "job": job} if payload.acao not in ("recusar", "devolver") else v


# ───────────── [v9.0] timbrado da empresa nos PDFs ─────────────
# Ajustes › Timbrado: liga/desliga o cabeçalho e o rodapé da empresa (imagens) e as cores dos PDFs
# do processo, da IT, do fluxograma e da ata de reunião. Desligado, os PDFs saem no modelo genérico.
COL_CFG = "fluxo_config"
TIMBRADO_PADRAO = {"ativo": False, "cabecalho": "", "rodape": "", "cor1": "#1B2436", "cor2": "#C9A227"}
_COR = re.compile(r"^#[0-9a-fA-F]{6}$")
_IMG_MAX = 600_000   # caracteres do data URL (cabe folgado no limite de 1 MB do documento)


def timbrado_ler() -> dict:
    try:
        t = A.P["ler"](COL_CFG, "timbrado") or {}
    except Exception:  # noqa: BLE001
        t = {}
    return {**TIMBRADO_PADRAO, **{k: t.get(k) for k in TIMBRADO_PADRAO if t.get(k) is not None},
            "atualizado_em": t.get("atualizado_em") or "", "atualizado_por": t.get("atualizado_por") or {}}


def _img_ok(v) -> str:
    v = str(v or "")
    if not v:
        return ""
    if not re.match(r"^data:image/(png|jpe?g|webp);base64,[A-Za-z0-9+/=]+$", v):
        raise HTTPException(400, "Imagem inválida: envie PNG, JPG ou WEBP.")
    if len(v) > _IMG_MAX:
        raise HTTPException(400, "Imagem grande demais (até ~450 KB). Use uma imagem menor.")
    return v


class TimbradoEd(BaseModel):
    ativo: Optional[bool] = None
    cabecalho: Optional[str] = None
    rodape: Optional[str] = None
    cor1: Optional[str] = None
    cor2: Optional[str] = None


@router.get("/timbrado")
def rota_timbrado(request: Request):
    _eu(request)
    return timbrado_ler()


@router.put("/timbrado")
def rota_timbrado_gravar(payload: TimbradoEd, request: Request):
    u = _eu(request)
    if not _admin(u):
        raise HTTPException(403, "Só o administrador muda o timbrado.")
    t = timbrado_ler()
    if payload.ativo is not None:
        t["ativo"] = bool(payload.ativo)
    for k in ("cabecalho", "rodape"):
        v = getattr(payload, k)
        if v is not None:
            t[k] = _img_ok(v)
    for k in ("cor1", "cor2"):
        v = getattr(payload, k)
        if v is not None:
            if not _COR.match(v):
                raise HTTPException(400, "Cor inválida (use #RRGGBB).")
            t[k] = v
    t["atualizado_em"] = A.agora()
    t["atualizado_por"] = _quem(u)
    A.P["gravar"](COL_CFG, "timbrado", t)
    return t



# ══════════════════════════════════════════════════════════════════════════
# [v9.4] formulário de levantamento (.docx): baixar por setor e carregar o preenchido
# ══════════════════════════════════════════════════════════════════════════
@router.get("/formulario")
def rota_formulario(dep: str, request: Request):
    """O formulário do setor, pré-preenchido: setor, subsetores, pessoas e as atividades (com o código do processo, se já existe)."""
    import formulario as FO
    from fastapi.responses import Response
    u = _eu(request)
    st = _setor_por_id(u, dep)
    procs = [resumo(p, [st]) for p in _procs()]
    ativs = []
    for i in _inv(st["id"]):
        nome = tx(i.get("atividade"))
        if nome:
            p = next((x for x in procs if x["dep"] == st["id"] and norm(x["atividade"]) == norm(nome)), None)
            ativs.append({"atividade": nome, "subsetor": tx(i.get("subsetor")), "codigo": p["codigo"] if p else ""})
    hoje = A.agora()[:10]
    dados = FO.gerar(st["nome"], [x for x in st.get("subsetores") or [] if tx(x)], [p["nome"] for p in st.get("pessoas") or []], ativs,
                     "/".join(reversed(hoje.split("-"))))
    nome = re.sub(r"[^A-Za-z0-9 _.-]", "", unicodedata.normalize("NFKD", st["nome"]).encode("ascii", "ignore").decode()).strip() or "setor"
    return Response(dados, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": f'attachment; filename="Formulario de levantamento - {nome}.docx"'})


class Arquivo(BaseModel):
    nome: str = ""
    base64: str


@router.post("/formulario/ler")
def rota_ler_formulario(payload: Arquivo, request: Request):
    """O .docx preenchido → texto para montar o processo (+ nome e código do processo escritos no formulário)."""
    import base64
    import formulario as FO
    _eu(request)
    b64 = payload.base64.split(",", 1)[-1]
    if len(b64) > 14_000_000:
        raise HTTPException(status_code=413, detail="Arquivo grande demais (máx. 10 MB).")
    try:
        txt = FO.texto(base64.b64decode(b64))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Não consegui ler o arquivo. Envie o formulário em .docx (Word).")
    if len(tx(txt)) < 20:
        raise HTTPException(status_code=400, detail="O arquivo está vazio.")
    m = re.search(r"PROC-\d{2,4}", FO.campo(txt, "Código do processo") or "", re.I)
    cod = m.group(0).upper() if m else ""
    ja = next((p for p in _procs() if tx((p.get("dados") or {}).get("codigo")).upper() == cod.upper()), None) if cod else None
    return {"texto": txt, "nome": FO.campo(txt, "Nome do processo"), "codigo": cod, "processo_id": ja["id"] if ja else ""}
