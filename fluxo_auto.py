"""
fluxo_auto.py — TEXTO DA BASE DE CONHECIMENTO VIRA FLUXOGRAMA SOZINHO (v7.6)

"Jogou o processo na base do Agente → nasce o processo no Fluxo interno, com a IT e o fluxograma
 em raias já amarrados. Sem intervenção humana."

Como funciona
  1. Todo artigo MANUAL do Agente (criado/editado na ⚙️) vira, sozinho e em segundo plano, um processo
     no Fluxo interno › Processos: passos (TO BE / IT) + fluxograma em raias (uma raia por "quem faz"),
     com início, fim e DECISÕES em losango com saídas Sim / Não.
  2. Os artigos que já estavam na base também viram fluxograma: logo depois que o servidor liga
     (e de novo a cada 3 h, até dar certo — ex.: cota do banco do dia acabou).
  3. Quem organiza o texto:
       • GEMINI_API_KEY no Render (IA gratuita do Google, AI Studio) → a IA entende texto livre
         (quem faz, decisões, desvios) e devolve a estrutura;
       • sem a chave (ou se a IA falhar) → leitura por regras (Etapa N — título (Responsável),
         "Decisão: …? Sim → Etapa X / Não → Etapa Y", lista numerada, linha terminada em "?").
  4. Nada se perde: o resto do texto (regras, prazos, "nunca fazer", perguntas frequentes…) vai para
     as REGRAS GERAIS da IT — o Agente continua respondendo tudo. O artigo manual sai de cena e o
     Agente passa a responder pela IT do processo (como já acontecia no "Falta virar IT").
  5. Se já existe um processo com o MESMO nome no Fluxo interno: sem IT → recebe os passos e o
     fluxograma; com IT → só é ligado (nada é sobrescrito).

Funções puras (testáveis sem banco): interpretar(), estrutura_da_ia(), montar_dados().
Testes: python testes_fluxo_auto.py
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Request

import agente as A

router = APIRouter(prefix="/api/agente/fluxo", tags=["agente-fluxo"])

MAX_PASSOS = 40
RAIA_PADRAO = "Executante"

# mesmas medidas do mapa.html (SIMB / RAIA_W / RAIA_MIN) — o desenho abre igual a um feito à mão
RAIA_W, RAIA_MIN, ESPACO = 150, 150, 56
SIMB = {"inicio": (120, 46), "fim": (120, 46), "processo": (160, 66), "decisao": (150, 100)}

ESTADO: dict = {"rodando": False, "ultima": "", "convertidos": 0, "ligados": 0, "erros": [], "fonte_ia": ""}
_trava = threading.Lock()


# ══════════════════════════════════════════════════════════════════════════
# Utilidades
# ══════════════════════════════════════════════════════════════════════════
def uid() -> str:
    return uuid.uuid4().hex[:10]


def tx(v) -> str:
    return re.sub(r"\s+", " ", str(v if v is not None else "")).strip()


def norm(s) -> str:
    s = unicodedata.normalize("NFD", str(s or "").lower())
    return re.sub(r"\s+", " ", "".join(c for c in s if unicodedata.category(c) != "Mn")).strip()


def curto(t: str, n: int = 60) -> str:
    t = tx(t)
    if len(t) <= n:
        return t
    c = t[:n]
    return c[:max(c.rfind(" "), 40)] + "…"


def _limpar_md(linha: str) -> str:
    s = re.sub(r"^\s*(#{1,6}\s*|[-*•·]\s+|>\s*)", "", linha)
    s = re.sub(r"\*\*|__|`", "", s)
    return s.strip()


# ══════════════════════════════════════════════════════════════════════════
# 1) LEITURA POR REGRAS (sem IA)
# ══════════════════════════════════════════════════════════════════════════
_RE_ETAPA = re.compile(r"^\s*(?:#{1,6}\s*)?(?:\*\*)?\s*(?:etapa|passo)\s*(\d{1,3})\s*(?:\*\*)?\s*(?:[—–:\-.)]\s*)?(.*)$", re.I)
_RE_NUM = re.compile(r"^\s*(\d{1,3})\s*[.)]\s+(.+)$")
_RE_RESP = re.compile(r"\(([^()]{2,60})\)\s*(?:[—–\-:]\s*[^()]*)?$")
_RE_QUEM = re.compile(r"^\s*(?:respons[aá]vel|quem(?:\s+faz)?|executante|dono)\s*[:\-]\s*(.+)$", re.I)
_RE_DEC = re.compile(r"^\s*(?:decis[aã]o\s*[:\-]|◇|se\s+)(.+)$", re.I)
_RE_RAMO = re.compile(r"\b(sim|n[aã]o)\b\s*(?:[→>⇒=]+|-+>|:)\s*(?:(?:etapa|passo)\s*)?(\d{1,3}|fim)\b", re.I)
_RE_TITULO_SECAO = re.compile(r"^\s*#{1,6}\s*\S")
_RE_NAO_EH_QUEM = re.compile(r"^\s*(?:ex\.?|exemplo|obs|opcional|se\b|no mesmo dia|dentro do prazo|\d)", re.I)


def _quem_do_titulo(titulo: str):
    """'Abrir o caso (CX) — no mesmo dia' → ('Abrir o caso', 'CX')."""
    m = _RE_RESP.search(titulo)
    if m and not _RE_NAO_EH_QUEM.match(m.group(1)) and len(m.group(1).split()) <= 5:
        resto = tx(titulo[:m.start()] + " " + titulo[m.end():].lstrip(" —–-:"))
        return resto.rstrip(" —–-:"), tx(m.group(1))
    return tx(titulo), ""


def _ramos(texto: str) -> dict:
    out = {}
    for m in _RE_RAMO.finditer(texto):
        lado = "sim" if norm(m.group(1)) == "sim" else "nao"
        alvo = m.group(2).lower()
        out[lado] = "FIM" if alvo == "fim" else f"P{int(alvo)}"
    return out


def interpretar(texto: str, titulo_padrao: str = "", area_padrao: str = "") -> dict:
    """Texto livre/markdown → {titulo, area, passos:[{id,texto,detalhe,quem,tipo,sim,nao}], regras}."""
    linhas = [l.rstrip() for l in str(texto or "").replace("\r", "").split("\n")]
    titulo = tx(titulo_padrao)
    for l in linhas:
        if re.match(r"^\s*#\s+\S", l):
            titulo = titulo or tx(re.sub(r"^\s*#\s+", "", l)).replace("PROCEDIMENTO —", "").strip(" —-")
            break
    if not titulo:
        titulo = next((curto(_limpar_md(l), 120) for l in linhas if tx(l)), "Processo")

    usa_etapa = any(_RE_ETAPA.match(l) for l in linhas)
    passos: List[dict] = []
    regras: List[str] = []
    atual: Optional[dict] = None
    secao_fora = False   # depois de uma seção que não é etapa, o texto é regra geral

    def fechar():
        if atual is not None:
            passos.append(atual)

    for bruta in linhas:
        if not tx(bruta) or re.fullmatch(r"\s*[-=_*]{3,}\s*", bruta):
            continue
        m_et = _RE_ETAPA.match(bruta) if usa_etapa else None
        m_num = None if usa_etapa else _RE_NUM.match(bruta)
        if m_et or m_num:
            n = int((m_et or m_num).group(1))
            corpo = _limpar_md((m_et or m_num).group(2) or "")
            if m_num and atual is not None and not secao_fora and bruta[:1] in (" ", "\t"):
                atual["detalhe"].append(corpo)   # sublista numerada dentro de um passo
                continue
            fechar()
            t, quem = _quem_do_titulo(corpo)
            ram = _ramos(t)
            t = tx(_RE_RAMO.sub("", t)).rstrip(" /;,—–-")
            atual = {"n": n, "texto": t or f"Etapa {n}", "quem": quem, "detalhe": [], "ramos": ram,
                     "decisao": t.endswith("?")}
            secao_fora = False
            continue
        limpa = _limpar_md(bruta)
        if _RE_TITULO_SECAO.match(bruta):
            # outra seção (ex.: "## 5. Carta de Correção") — fecha a etapa; o conteúdo vira regra geral
            if atual is not None and not _RE_ETAPA.match(bruta):
                fechar(); atual = None
            secao_fora = True
            regras.append("") if regras else None
            regras.append(limpa.upper() if len(limpa) < 70 else limpa)
            continue
        if atual is None or secao_fora:
            if tx(limpa) and not (not passos and norm(limpa) == norm(titulo)):
                regras.append(limpa)
            continue
        mq = _RE_QUEM.match(limpa)
        if mq and not atual["quem"]:
            atual["quem"] = tx(mq.group(1)).rstrip(".")
            continue
        md = _RE_DEC.match(limpa)
        if md and ("?" in limpa or _RAMO_EM(limpa)):
            fechar()
            pergunta = tx(_RE_RAMO.sub("", md.group(1))).rstrip(" /;,—–-")
            if not pergunta.endswith("?"):
                pergunta = pergunta.split("?")[0].strip() + "?"
            atual = {"n": None, "texto": pergunta, "quem": atual["quem"], "detalhe": [], "ramos": _ramos(limpa), "decisao": True}
            continue
        atual["detalhe"].append(limpa)
    fechar()

    if not passos:   # texto sem Etapa nem numeração: cada linha (sem título de seção) vira um passo
        simples = [_limpar_md(l) for l in linhas if tx(l) and not _RE_TITULO_SECAO.match(l) and norm(_limpar_md(l)) != norm(titulo)]
        if 2 <= len(simples) <= MAX_PASSOS:
            passos = [{"n": i, "texto": t, "quem": "", "detalhe": [], "ramos": {}, "decisao": t.endswith("?")} for i, t in enumerate(simples, 1)]
            regras = []
    # ids estáveis: etapa N → "P<N>"; decisões ganham ids próprios logo depois da etapa
    out, usados = [], set()
    for i, p in enumerate(passos[:MAX_PASSOS]):
        pid = f"P{p['n']}" if p.get("n") is not None and f"P{p['n']}" not in usados else f"D{i + 1}"
        usados.add(pid)
        out.append({"id": pid, "texto": p["texto"], "detalhe": " ".join(x for x in p["detalhe"] if x)[:1500],
                    "quem": p["quem"], "tipo": "decisao" if p["decisao"] else "atividade",
                    "sim": p["ramos"].get("sim", ""), "nao": p["ramos"].get("nao", "")})
    area = tx(area_padrao)
    return normalizar({"titulo": titulo, "area": area, "passos": out, "regras": "\n".join(regras).strip()}, area)


def _RAMO_EM(s: str) -> bool:
    return bool(_RE_RAMO.search(s))


# ══════════════════════════════════════════════════════════════════════════
# 2) IA GRATUITA (Google Gemini) — organiza texto livre
# ══════════════════════════════════════════════════════════════════════════
INSTRUCAO_IA = """Você organiza procedimentos de trabalho de uma empresa em FLUXOGRAMA de raias (swimlane).
Leia o texto e devolva SOMENTE um JSON neste formato:
{"titulo": "nome curto do processo",
 "area": "setor dono do processo",
 "passos": [
   {"id": "P1", "texto": "verbo no infinitivo + objeto, até 60 caracteres",
    "detalhe": "como fazer, regras e cuidados deste passo (pode ser longo)",
    "quem": "setor ou função que executa (ex.: CX, Fiscal, Logística)",
    "tipo": "atividade" ou "decisao",
    "sim": "id do passo seguinte se a resposta for Sim, ou FIM (só em decisao)",
    "nao": "id do passo seguinte se a resposta for Não, ou FIM (só em decisao)"}
 ],
 "regras": "tudo do texto que não é passo: prazos, regras, o que nunca fazer, perguntas frequentes, modelos de mensagem"}
Regras:
- Os passos ficam na ordem em que acontecem; atividade segue para o passo seguinte da lista.
- Decisão é uma pergunta de sim/não terminada em "?" e precisa de "sim" e "nao".
- Não invente passos nem setores que o texto não diz. Não repita o mesmo texto em dois passos.
- Use no máximo 30 passos. Preserve TODO o conteúdo do texto entre "detalhe" e "regras"."""


def gemini_ligado() -> bool:
    return bool(os.environ.get("GEMINI_API_KEY", "").strip())


def _gemini(texto: str) -> Optional[str]:
    chave = os.environ.get("GEMINI_API_KEY", "").strip()
    if not chave:
        return None
    modelo = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()
    corpo = {"systemInstruction": {"parts": [{"text": INSTRUCAO_IA}]},
             "contents": [{"role": "user", "parts": [{"text": texto[:30000]}]}],
             "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"}}
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent",
        data=json.dumps(corpo).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": chave}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            dados = json.loads(r.read().decode("utf-8"))
        partes = (((dados.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
        return "".join(p.get("text", "") for p in partes).strip() or None
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as e:
        print(f"[fluxo_auto] Gemini falhou: {type(e).__name__}: {e}")
        return None


def chamar_ia(texto: str) -> Optional[str]:
    """Gemini (grátis) primeiro; senão a IA que o Agente já usa (AGENTE_IA); None = sem IA."""
    r = _gemini(texto)
    if r:
        ESTADO["fonte_ia"] = "gemini"
        return r
    r = A.ia_texto(INSTRUCAO_IA, texto[:30000], max_tokens=4000) if A.provedor() else None
    if r:
        ESTADO["fonte_ia"] = A.provedor()
    return r


def estrutura_da_ia(resposta: Optional[str], area_padrao: str = "") -> Optional[dict]:
    """JSON devolvido pela IA → estrutura validada (None se não der para usar)."""
    if not resposta:
        return None
    s = resposta.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s)
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        d = json.loads(s[i:j + 1])
    except ValueError:
        return None
    if not isinstance(d, dict) or not isinstance(d.get("passos"), list):
        return None
    passos = []
    for k, p in enumerate(d["passos"][:MAX_PASSOS]):
        if not isinstance(p, dict) or not tx(p.get("texto")):
            continue
        passos.append({"id": tx(p.get("id")) or f"P{k + 1}", "texto": tx(p.get("texto")), "detalhe": tx(p.get("detalhe"))[:1500],
                       "quem": tx(p.get("quem")), "tipo": "decisao" if norm(p.get("tipo")).startswith("decis") else "atividade",
                       "sim": tx(p.get("sim")), "nao": tx(p.get("nao"))})
    if len(passos) < 2:
        return None
    return normalizar({"titulo": tx(d.get("titulo")), "area": tx(d.get("area")) or area_padrao, "passos": passos,
                       "regras": str(d.get("regras") or "").strip()}, area_padrao)


def normalizar(e: dict, area_padrao: str = "") -> dict:
    """Garante ids únicos, alvos válidos, decisões com Sim/Não, quem preenchido e textos sem repetição."""
    passos = e.get("passos") or []
    vistos, ids = set(), []
    for k, p in enumerate(passos):
        if not p.get("id") or p["id"] in vistos or p["id"].upper() == "FIM":
            p["id"] = f"X{k + 1}"
        vistos.add(p["id"]); ids.append(p["id"])
    area = tx(e.get("area")) or tx(area_padrao)
    ultimo_quem = ""
    textos = {}
    for k, p in enumerate(passos):
        p["quem"] = tx(p.get("quem")) or ultimo_quem or area or RAIA_PADRAO
        ultimo_quem = p["quem"]
        t = curto(p["texto"])
        if p["tipo"] == "decisao" and not t.endswith("?"):
            t = t.rstrip(".") + "?"
        if p["tipo"] != "decisao" and t.endswith("?"):
            p["tipo"] = "decisao"
        base, n = t, 2
        while norm(t) in textos:          # nunca dois cards com a mesma frase
            t = curto(f"{base} ({n})"); n += 1
        textos[norm(t)] = True
        p["texto"] = t
        prox = ids[k + 1] if k + 1 < len(ids) else "FIM"
        valido = lambda a: a if (a == "FIM" or a in vistos) else ""   # noqa: E731
        if p["tipo"] == "decisao":
            p["sim"] = valido(tx(p.get("sim")).upper() if tx(p.get("sim")).upper() == "FIM" else tx(p.get("sim"))) or prox
            p["nao"] = valido(tx(p.get("nao")).upper() if tx(p.get("nao")).upper() == "FIM" else tx(p.get("nao"))) or "FIM"
            if p["nao"] == p["sim"]:
                p["nao"] = "FIM" if p["sim"] != "FIM" else prox
        else:
            p["sim"], p["nao"] = "", ""
    return {"titulo": tx(e.get("titulo")) or "Processo", "area": area, "passos": passos, "regras": str(e.get("regras") or "").strip()}


def estruturar(texto: str, titulo: str = "", area: str = "", usar_ia: bool = True) -> dict:
    """IA gratuita quando houver; sempre cai para a leitura por regras."""
    if usar_ia and (gemini_ligado() or A.provedor()):
        e = estrutura_da_ia(chamar_ia(texto), area)
        if e:
            if titulo:
                e["titulo"] = tx(titulo)
            e["origem"] = ESTADO.get("fonte_ia") or "ia"
            return e
    e = interpretar(texto, titulo, area)
    e["origem"] = "regras"
    return e


# ══════════════════════════════════════════════════════════════════════════
# 3) ESTRUTURA → dados do processo (IT TO BE + fluxograma em raias, amarrados)
# ══════════════════════════════════════════════════════════════════════════
def montar_fluxo(passos_it: List[dict], estrutura: dict) -> dict:
    """passos_it (já com id) + estrutura (sim/nao por id da estrutura) → {raias, nos, ligacoes}."""
    raias, nos, lig = [], [], []

    def raia_de(nome):
        nome = tx(nome) or RAIA_PADRAO
        r = next((r for r in raias if norm(r["nome"]) == norm(nome)), None)
        if not r:
            r = {"id": uid(), "nome": nome}
            raias.append(r)
        return r["id"]

    x = RAIA_W + 40

    def add(tipo, texto, raia, passo=None):
        nonlocal x
        w, h = SIMB[tipo]
        n = {"id": uid(), "tipo": tipo, "texto": texto, "raia": raia, "x": x, "ry": round((RAIA_MIN - h) / 2)}
        if passo:
            n["passo"] = passo
        nos.append(n)
        x += w + ESPACO
        return n

    est = estrutura["passos"]
    inicio = add("inicio", "Início", raia_de(est[0]["quem"] if est else RAIA_PADRAO))
    no_de = {}
    for p_est, p_it in zip(est, passos_it):
        no_de[p_est["id"]] = add("decisao" if p_est["tipo"] == "decisao" else "processo", p_it["rotulo"], raia_de(p_it["quem"]), p_it["id"])
    fim = add("fim", "Fim", nos[-1]["raia"])
    alvo = lambda a: fim if a == "FIM" else no_de.get(a)   # noqa: E731

    def ligar(de, para, rot=""):
        if de and para and not any(l["de"] == de["id"] and l["para"] == para["id"] for l in lig):
            lig.append({"id": uid(), "de": de["id"], "para": para["id"], "rotulo": rot, "via": None})

    if est:
        ligar(inicio, no_de[est[0]["id"]])
    for k, p in enumerate(est):
        n = no_de[p["id"]]
        prox = no_de[est[k + 1]["id"]] if k + 1 < len(est) else fim
        if p["tipo"] == "decisao":
            ligar(n, alvo(p["sim"]) or prox, "Sim")
            ligar(n, alvo(p["nao"]) or fim, "Não")
        else:
            ligar(n, prox)
    return {"raias": raias, "nos": nos, "ligacoes": lig}


def espelho(passos_it: List[dict], F: dict) -> dict:
    """O mesmo 'espelho' que o mapa.html grava (amarração IT ⇄ fluxograma) — abre já amarrado, sem ajuste."""
    nome_raia = {r["id"]: r["nome"] for r in F["raias"]}
    return {"passos": {x["id"]: {"quem": x["quem"], "rotulo": x["rotulo"]} for x in passos_it},
            "nos": {n["id"]: {"passo": n["passo"], "raia": nome_raia.get(n["raia"], ""), "texto": n["texto"]} for n in F["nos"] if n.get("passo")},
            "ordem": [x["id"] for x in passos_it]}


def montar_dados(estrutura: dict, codigo: str, artigo_id: Optional[str] = None) -> dict:
    """Dados de um processo novo do Fluxo interno: IT (TO BE) + fluxograma TO BE amarrados."""
    passos_it = []
    for p in estrutura["passos"]:
        desc = p["texto"] if p["tipo"] == "decisao" else (p["texto"] + (". " + p["detalhe"] if p["detalhe"] else ""))
        item = {"id": uid(), "descricao": tx(desc)[:2000], "rotulo": p["texto"], "quem": p["quem"], "sistema": "",
                "regra": tx(p["detalhe"])[:1500] if p["tipo"] == "decisao" else "", "mudanca": "Novo"}
        if p["tipo"] == "decisao":
            ramos = f"Sim → {_nome_alvo(p['sim'], estrutura)} · Não → {_nome_alvo(p['nao'], estrutura)}"
            item.update(decisao=True, regra=tx((item["regra"] + " · " if item["regra"] else "") + ramos))
        passos_it.append(item)
    F = montar_fluxo(passos_it, estrutura)
    return {"codigo": codigo, "nome": tx(estrutura["titulo"])[:120], "area": tx(estrutura["area"]),
            "criticidade": "Média", "status": "Em levantamento",
            "tobe": {"codigo": "", "versao": "", "objetivo": "", "regras": estrutura.get("regras", "")[:20000], "fluxo": "",
                     "passos": passos_it, "pendencias": []},
            "fluxo": {"tobe": F, "asis": {"raias": [], "nos": [], "ligacoes": []}},
            "amarracao": {"tobe": {"ativo": True, "espelho": espelho(passos_it, F)}, "asis": {"ativo": True, "espelho": None}},
            "origem_agente": {"artigo_id": artigo_id, "pendencias": [], "por": {"nome": "Fluxo automático", "email": ""},
                              "em": A.agora(), "leitura": estrutura.get("origem", "regras")}}


def _nome_alvo(a: str, estrutura: dict) -> str:
    if a == "FIM":
        return "fim"
    p = next((p for p in estrutura["passos"] if p["id"] == a), None)
    return f"“{p['texto']}”" if p else "próximo passo"


# ══════════════════════════════════════════════════════════════════════════
# 4) AUTOMÁTICO: artigo manual → processo com fluxograma
# ══════════════════════════════════════════════════════════════════════════
def _eh_manual(a: dict) -> bool:
    aid = str(a.get("id", ""))
    return (bool(aid) and not aid.startswith(A.PREFIXO_MAPA) and not a.get("gerado")
            and (a.get("origem") or {}).get("tipo") not in ("mapa", "processo_ficha"))


def texto_do_artigo(a: dict) -> str:
    """Artigo com o texto inteiro colado (markdown, Etapas…) vai como está; artigo com um passo por item ganha a
    numeração (1., 2., 3.…) para cada item virar um passo do fluxograma."""
    itens = [str(p) for p in (a.get("passos") or []) if tx(p)]
    estruturado = any("\n" in p or _RE_ETAPA.match(p) or re.match(r"^\s*#", p) or _RE_NUM.match(p) for p in itens)
    if estruturado:
        return "\n".join(itens)
    return "\n".join(f"{i}. {p}" for i, p in enumerate(itens, 1))


def _proximo_codigo(procs: list) -> str:
    n = max([int(m.group(1)) for r in procs for m in [re.search(r"(\d+)$", str((r.get("dados") or {}).get("codigo") or ""))] if m] + [0])
    return f"PROC-{n + 1:03d}"


def converter_artigo(art: dict, procs: Optional[list] = None, usar_ia: bool = True) -> dict:
    """Um artigo manual → processo no Fluxo interno (ou liga ao de mesmo nome). Idempotente."""
    if not _eh_manual(art) or art.get("ativo") is False:
        return {"acao": "ignorado"}
    if art.get("virou_processo"):
        return {"acao": "ja_era", "processo_id": art["virou_processo"]}
    if not (A.H.get("criar_processo") and A.H.get("salvar_processo")):
        return {"acao": "sem_mapa"}
    texto = texto_do_artigo(art)
    if len(tx(texto)) < 10:
        return {"acao": "vazio"}
    procs = procs if procs is not None else (A.H.get("processos", lambda: [])() or [])
    e = estruturar(texto, tx(art.get("titulo")), tx(art.get("setor")), usar_ia)
    if len(e["passos"]) < 1:
        return {"acao": "sem_passos"}
    mesmo = next((r for r in procs if norm((r.get("dados") or {}).get("nome")) == norm(e["titulo"])), None)
    if mesmo:
        d = json.loads(json.dumps(mesmo.get("dados") or {}))
        tem_it = any(tx(x.get("descricao")) for x in ((d.get("tobe") or {}).get("passos") or []))
        if not tem_it and not (((d.get("fluxo") or {}).get("tobe") or {}).get("nos")):
            novo = montar_dados(e, d.get("codigo") or _proximo_codigo(procs), art["id"])
            d["tobe"] = novo["tobe"]; d.setdefault("fluxo", {})["tobe"] = novo["fluxo"]["tobe"]
            d.setdefault("amarracao", {})["tobe"] = novo["amarracao"]["tobe"]; d["origem_agente"] = novo["origem_agente"]
            d["area"] = d.get("area") or novo["area"]
            res, reg = A.H["salvar_processo"](mesmo["id"], d, None, "Fluxo automático")
            reg = reg if res == "ok" and reg else mesmo
            acao = "preencheu"
        else:
            reg, acao = mesmo, "ligou"
    else:
        reg = A.H["criar_processo"](montar_dados(e, _proximo_codigo(procs), art["id"]), "Fluxo automático", None)
        procs.append(reg)
        acao = "criou"
    art["virou_processo"] = reg["id"]
    A.P["gravar"](A.COL_ART, art["id"], art)
    A._historico({"nome": "Fluxo automático", "email": ""}, "virou fluxograma",
                 {"id": art["id"], "titulo": art.get("titulo"), "versao": art.get("versao", 1)},
                 f"{(reg.get('dados') or {}).get('codigo')} · {len(e['passos'])} passo(s) · leitura: {e.get('origem')}")
    A.sincronizar_processo(reg, "Fluxo automático")
    A.esquecer_cache()
    return {"acao": acao, "processo_id": reg["id"], "codigo": (reg.get("dados") or {}).get("codigo"),
            "passos": len(e["passos"]), "leitura": e.get("origem")}


def converter_todos(usar_ia: bool = True, pausa: float = 0.0) -> dict:
    with _trava:
        if ESTADO["rodando"]:
            return {"ok": False, "motivo": "já está rodando"}
        ESTADO.update(rodando=True, erros=[], convertidos=0, ligados=0)
    try:
        procs = A.H.get("processos", lambda: [])() or []
        for a in A.artigos_salvos():
            if not _eh_manual(a) or a.get("ativo") is False or a.get("virou_processo"):
                continue
            try:
                r = converter_artigo(a, procs, usar_ia)
                if r["acao"] in ("criou", "preencheu"):
                    ESTADO["convertidos"] += 1
                elif r["acao"] == "ligou":
                    ESTADO["ligados"] += 1
            except Exception as e:  # noqa: BLE001
                ESTADO["erros"].append(f"{a.get('titulo')}: {type(e).__name__}: {str(e)[:160]}")
            if pausa and gemini_ligado():
                time.sleep(pausa)   # respeita o limite por minuto da camada grátis
        return {"ok": not ESTADO["erros"], **ESTADO}
    finally:
        ESTADO["rodando"] = False
        ESTADO["ultima"] = A.agora()


def ao_salvar_artigo(art: dict) -> None:
    """Gancho do agente.py: artigo manual criado/editado na ⚙️ vira fluxograma em segundo plano."""
    def tarefa():
        try:
            fresco = A.P["ler"](A.COL_ART, art["id"]) or art
            converter_artigo(fresco)
        except Exception as e:  # noqa: BLE001
            ESTADO["erros"].append(f"{art.get('titulo')}: {type(e).__name__}: {str(e)[:160]}")
            print(f"[fluxo_auto] {art.get('titulo')}: {e}")
    threading.Thread(target=tarefa, daemon=True, name="fluxo-auto").start()


def _laco_inicial():
    """Depois que o servidor liga: converte o que já estava na base. Se falhar (ex.: cota do banco), tenta a cada 3 h."""
    time.sleep(int(os.environ.get("FLUXO_AUTO_ESPERA", "180")))
    while True:
        try:
            r = converter_todos(usar_ia=True, pausa=6.0)
            if r.get("ok"):
                return
        except Exception as e:  # noqa: BLE001
            print(f"[fluxo_auto] conversão inicial falhou: {e}")
        time.sleep(3 * 3600)


# ══════════════════════════════════════════════════════════════════════════
# Rotas (quem tem a ⚙️ do Agente)
# ══════════════════════════════════════════════════════════════════════════
@router.get("/status")
def rota_status(request: Request):
    A._exigir_alimentar(request)
    return {**ESTADO, "gemini": gemini_ligado(), "ia_agente": A.provedor() or ""}


@router.post("/previa")
async def rota_previa(request: Request):
    """Mostra como o texto vira fluxograma, sem gravar nada."""
    A._exigir_alimentar(request)
    corpo = await request.json()
    texto = str(corpo.get("texto") or "")
    if len(tx(texto)) < 10:
        raise HTTPException(status_code=400, detail="Cole o texto do processo.")
    return estruturar(texto, tx(corpo.get("titulo")), tx(corpo.get("area")), bool(corpo.get("usar_ia", True)))


@router.post("/converter")
async def rota_converter(request: Request):
    A._exigir_alimentar(request)
    corpo = await request.json()
    art = A.P["ler"](A.COL_ART, str(corpo.get("artigo_id") or ""))
    if not art:
        raise HTTPException(status_code=404, detail="Artigo não encontrado.")
    return converter_artigo(art)


@router.post("/converter-todos")
def rota_converter_todos(request: Request):
    A._exigir_alimentar(request)
    if ESTADO["rodando"]:
        return {"ok": False, "motivo": "já está rodando"}
    threading.Thread(target=converter_todos, kwargs={"usar_ia": True, "pausa": 6.0}, daemon=True).start()
    return {"ok": True, "motivo": "começou — veja em /api/agente/fluxo/status"}


def ligar(app, automatico: bool = True) -> None:
    app.include_router(router)
    if ao_salvar_artigo not in A.GANCHOS_ARTIGO:
        A.GANCHOS_ARTIGO.append(ao_salvar_artigo)
    if automatico and os.environ.get("FLUXO_AUTO", "1") != "0":
        threading.Thread(target=_laco_inicial, daemon=True, name="fluxo-auto-inicial").start()
