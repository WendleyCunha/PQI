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

[v7.7] O artigo descreve COMO É HOJE: vira IT atual (IT-<código>, com as regras gerais) + "Como é feito hoje"
  (ligado à IT, Conforme) + fluxograma AS IS — aparece no Fluxo interno. TO BE fica para a Melhoria Contínua.
  • Raia = SETOR (Organograma): passo do Fiscal na raia do Fiscal; o resto na do setor dono.
  • Setor dono editável no processo (Identificação); a raia dele acompanha a troca.
  • Editou o texto (⚙️, pendência publicada, ajuste DE→PARA) → refaz IT (nova revisão), passos e fluxograma.
  • Pergunta/definição curta não vira processo. Processo excluído → o texto volta a responder e não volta sozinho.
  • Processos da v7.6 (só no TO BE) passam para o AS IS ao ligar o servidor.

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
import formulario as FO

router = APIRouter(prefix="/api/agente/fluxo", tags=["agente-fluxo"])

MAX_PASSOS = 60
RAIA_PADRAO = "Executante"

# mesmas medidas do mapa.html (SIMB / RAIA_W / RAIA_MIN) — o desenho abre igual a um feito à mão
RAIA_W, RAIA_MIN, ESPACO = 150, 150, 56
SIMB = {"inicio": (120, 46), "fim": (120, 46), "processo": (160, 66), "decisao": (150, 100), "subprocesso": (160, 66), "conector": (46, 46)}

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
    for p in out:
        p["estoque"] = estoque_por_palavras(p["texto"] + " " + p["detalhe"])
        p["registro"] = ""
    e = normalizar({"titulo": titulo, "area": area, "passos": out, "regras": "\n".join(regras).strip()}, area)
    e["levantamento"] = levantamento_valido({"lacunas": LACUNAS_PADRAO})   # sem IA: as perguntas de sempre
    return e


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
    "detalhe": "como fazer, regras e cuidados deste passo, COM AS PALAVRAS de quem escreveu (não resuma nem reescreva)",
    "quem": "SETOR que executa este passo (ex.: CX, Fiscal, Logística) — vira a raia do fluxograma",
    "tipo": "atividade", "decisao" ou "predefinido" (predefinido = executar OUTRO processo já existente, sem repetir as etapas dele),
    "sim": "id do passo seguinte se a resposta for Sim, ou FIM (só em decisao)",
    "proximo": "só em atividade/predefinido: id do passo que vem DEPOIS deste quando NÃO for o próximo da lista (ex.: a exceção volta para o caminho principal, ou volta a um passo anterior), ou FIM; vazio = o próximo da lista",
    "num": "número do passo no formulário/texto (ex.: \"3\"); exceção que pertence a um passo usa o número dele; vazio se o texto não numera",
    "nao": "id do passo seguinte se a resposta for Não, ou FIM (só em decisao)",
    "estoque": "consome" | "libera" | "transfere" | "" ,
    "registro": "onde o passo fica registrado (tela do sistema, SSAC, observação do pedido, planilha, WhatsApp) — vazio se o texto não diz"}
 ],
 "regras": "tudo do texto que não é passo: prazos, regras, o que nunca fazer, perguntas frequentes, modelos de mensagem",
 "levantamento": {
   "gatilho": "o que faz o processo começar e quem origina",
   "entrega": "quando termina e o que é entregue",
   "excecoes": [{"situacao": "o que sai do caminho normal", "o_que_faz": "o que é feito", "quem_decide": "setor ou função"}],
   "estoque": ["fatos do texto sobre saldo, reserva, empenho e peças: quando consome, quando libera, quem perde a peça, quem é avisado"],
   "volume": "frequência e tempo, se o texto diz",
   "problemas": ["problemas que o texto cita"],
   "lacunas": ["perguntas que o texto NÃO responde e que o levantamento precisa responder"]}}
Regras (padrão de fluxograma da empresa):
- Os passos ficam na ordem em que acontecem; atividade segue para o passo seguinte da lista, a não ser que "proximo" diga outro.
- Caminhos: liste primeiro o caminho principal e logo depois de cada decisão o galho da exceção; a atividade do galho usa
  "proximo" para voltar ao caminho principal (ex.: "Aguardar retorno do pedido" → proximo = a decisão seguinte). Quando
  dois caminhos terminam no mesmo passo, os dois apontam para ele. Pode apontar para um passo anterior (laço).
- Se o texto vem do formulário de levantamento (tabela com Nº, "Vai para", "Sim → nº / Não → nº", "Segue outro processo"),
  use exatamente esses números: "num" = o Nº da linha, e "sim"/"nao"/"proximo" = o id do passo que tem o nº indicado.
- Toda atividade começa com VERBO NO INFINITIVO + objeto ("Receber solicitação", "Analisar documentação", "Autorizar troca",
  "Comunicar cliente"); nunca substantivo ("Solicitação recebida", "Análise da documentação"). Texto curto, uma ação executável.
- Uma atividade por passo: não junte duas ações independentes no mesmo passo. Não use nome de setor como atividade.
- Não repita a mesma atividade em dois passos: quando caminhos diferentes voltam a uma atividade que já existe, aponte
  "sim"/"nao" para o id dela.
- Decisão só quando a resposta muda o caminho; as duas saídas levam a passos diferentes.
- Quando o processo manda executar outro processo inteiro (ex.: "segue o processo de assistência técnica"), use tipo
  "predefinido" com texto "Executar processo de <nome>" — não detalhe as etapas do outro processo.
- Raia ("quem") é sempre quem executa (pessoa, cargo, área ou setor). Sistema ou ferramenta (Protheus, ERP, BI, portal,
  WhatsApp, e-mail, planilha) NUNCA é raia: o passo fica na raia de quem usa o sistema e o sistema vai no "detalhe"/"registro".
- Não invente atividades, responsáveis, aprovações ou decisões. Se o texto não diz quem faz ou para onde vai uma saída de
  decisão, não presuma: use o setor dono / FIM e coloque a pergunta em "levantamento.lacunas".
- Regras, explicações e observações não viram passo: vão para "detalhe" ou "regras", a menos que sejam uma ação de fato.
- Decisão é uma pergunta de sim/não terminada em "?" e precisa de "sim" e "nao".
- Não invente passos nem setores que o texto não diz. Não repita o mesmo texto em dois passos.
- "quem" é sempre o SETOR (não a pessoa nem o cargo): use o nome exato de um dos setores da empresa listados quando couber;
  quem é de fora (cliente, marketplace, transportadora) fica com o próprio nome. Se o texto não diz, use o setor dono ("area").
  Se a função/pessoa importar, escreva no "detalhe".
- Use no máximo 30 passos. Preserve TODO o conteúdo do texto entre "detalhe" e "regras".
- "estoque" de cada passo (o foco do levantamento é o saldo do pedido): "consome" = o passo tira saldo do estoque
  (gera pedido novo, libera/empenha o pedido, reserva peça); "libera" = o saldo volta ao estoque (estorno, cancelamento,
  remover documento de saída, peça que retorna); "transfere" = a peça passa de um pedido/cliente para outro ou entre
  armazéns (doador). Vazio quando o passo não mexe no saldo ou o texto não deixa claro.
- "levantamento" resume o processo; não invente: só o que o texto diz. Em "lacunas" liste de 3 a 10 perguntas objetivas
  que faltam para entender QUANTO, POR QUE e QUANDO o processo consome ou libera saldo. Exemplos: em que momento o saldo
  é consumido; o pedido novo nasce com a data do original?; em qual armazém nasce (01 ou 41)?; a peça que volta fica livre
  ou reservada?; o cliente que perde a peça é avisado? por quem?; o Compras fica sabendo da nova necessidade?;
  quantas vezes por semana acontece?; onde fica registrado? Não repita pergunta que o texto já responde."""


def gemini_ligado() -> bool:
    return bool(os.environ.get("GEMINI_API_KEY", "").strip())


def _gemini(texto: str, instrucao: str = "") -> Optional[str]:
    chave = os.environ.get("GEMINI_API_KEY", "").strip()
    if not chave:
        return None
    modelo = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()
    corpo = {"systemInstruction": {"parts": [{"text": instrucao or INSTRUCAO_IA}]},
             "contents": [{"role": "user", "parts": [{"text": texto[:60000]}]}],
             "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json", "maxOutputTokens": 32768}}
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent",
        data=json.dumps(corpo).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": chave}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            dados = json.loads(r.read().decode("utf-8"))
        partes = (((dados.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
        return "".join(p.get("text", "") for p in partes).strip() or None
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as e:
        print(f"[fluxo_auto] Gemini falhou: {type(e).__name__}: {e}")
        return None


def _groq_fluxo(instrucao: str, texto: str) -> Optional[str]:
    """[v9.5] Groq só para montar o fluxo: mais raciocínio e mais espaço de resposta que o Agente (que precisa ser rápido).
    Tenta com raciocínio alto e modo JSON; se o plano recusar (tamanho/limite), cai para médio e depois para o pedido normal."""
    chave = os.environ.get("GROQ_API_KEY", "").strip()
    if A.provedor() != "groq" or not chave:
        return None
    modelo = os.environ.get("GROQ_MODEL_FLUXO") or os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
    modo_json, esperas = True, 0
    tentativas = [("high", 20000), ("medium", 12000), ("low", 8000)]
    k = 0
    while k < len(tentativas):
        esforco, maximo = tentativas[k]
        corpo = {"model": modelo, "temperature": 0.2, "max_tokens": maximo,
                 "messages": [{"role": "system", "content": instrucao}, {"role": "user", "content": texto[:60000]}]}
        if "gpt-oss" in modelo:
            corpo.update(reasoning_effort=esforco, include_reasoning=False)
        if modo_json:
            corpo["response_format"] = {"type": "json_object"}
        try:
            r = A._http_json("https://api.groq.com/openai/v1/chat/completions", corpo, {"Authorization": "Bearer " + chave}, timeout=150)
            txt = ((r.get("choices") or [{}])[0].get("message") or {}).get("content", "").strip()
            if txt:
                ESTADO["modelo_ia"] = f"{modelo} ({esforco})"
                return txt
        except urllib.error.HTTPError as e:
            try:
                msg = e.read().decode("utf-8", "ignore")[:300]
            except Exception:  # noqa: BLE001
                msg = ""
            print(f"[fluxo_auto] Groq recusou ({e.code}, {esforco}): {msg}")
            if e.code == 400 and modo_json and "json" in msg.lower():
                modo_json = False   # o modelo não aceita o modo JSON: tenta de novo igual, sem ele
                continue
            lim = re.search(r"Limit\s+(\d+),\s*Requested\s+(\d+)", msg)
            if e.code in (413, 429) and lim and int(lim.group(2)) > int(lim.group(1)):
                # pedido maior que o limite do plano: diminui o espaço de resposta para caber e tenta de novo
                cabe = maximo - (int(lim.group(2)) - int(lim.group(1))) - 300
                if cabe >= 3000 and (k + 1 >= len(tentativas) or tentativas[k + 1][1] > cabe):
                    tentativas.insert(k + 1, (esforco if esforco != "high" else "medium", cabe))
            elif e.code == 429 and esperas < 2:
                esperas += 1   # limite por minuto (duas chamadas seguidas): espera e repete a mesma
                espera = e.headers.get("retry-after") if e.headers else None
                try:
                    time.sleep(min(30.0, float(espera or 12)))
                except ValueError:
                    time.sleep(12)
                continue
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as e:
            print(f"[fluxo_auto] Groq falhou ({esforco}): {type(e).__name__}: {e}")
        k += 1
    return None


def chamar_ia(texto: str, instrucao: str = "") -> Optional[str]:
    """Gemini (grátis) primeiro; senão a IA que o Agente já usa (AGENTE_IA), com mais raciocínio para o fluxo; None = sem IA."""
    instrucao = instrucao or INSTRUCAO_IA
    r = _gemini(texto, instrucao)
    if r:
        ESTADO["fonte_ia"] = "gemini"
        return r
    r = _groq_fluxo(instrucao, texto)
    if not r and A.provedor():
        r = A.ia_texto(instrucao, texto[:30000], max_tokens=8000)
    if r:
        ESTADO["fonte_ia"] = A.provedor()
    return r


def _refs(v) -> List[str]:
    """Referências ao formulário citadas pela IA ("L3", "E1"…), na ordem, sem repetir."""
    txt = " ".join(map(str, v)) if isinstance(v, list) else str(v or "")
    out = []
    for r in re.findall(r"\b(?:[LE]\d{1,3}|I1)\b", txt.upper()):
        if r not in out:
            out.append(r)
    return out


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
                       "quem": tx(p.get("quem")), "tipo": "decisao" if norm(p.get("tipo")).startswith("decis") else "predefinido" if norm(p.get("tipo")).startswith(("predef", "subproc", "pre-def", "pre def")) else "atividade",
                       "sim": tx(p.get("sim")), "nao": tx(p.get("nao")), "proximo": tx(p.get("proximo")), "num": tx(p.get("num"))[:6],
                       "refs": _refs(p.get("refs") if p.get("refs") is not None else p.get("ref")),
                       "estoque": efeito_estoque(p.get("estoque")), "registro": tx(p.get("registro"))[:200]})
    if len(passos) < 2:
        return None
    e = normalizar({"titulo": tx(d.get("titulo")), "area": tx(d.get("area")) or area_padrao, "passos": passos,
                    "regras": str(d.get("regras") or "").strip()}, area_padrao)
    e["levantamento"] = levantamento_valido(d.get("levantamento"))
    return e


# [v8.9] o levantamento olha o SALDO: cada passo diz se consome, libera ou passa a peça de um pedido para outro
EFEITOS_ESTOQUE = ("consome", "libera", "transfere")
LACUNAS_PADRAO = ["Em que passo o saldo é consumido ou volta para o estoque?",
                  "O pedido novo nasce com a data do pedido original? Em qual armazém (01 ou 41)?",
                  "A peça que volta fica livre ou já reservada para alguém?",
                  "Algum cliente perde a peça? Ele é avisado? Por quem?",
                  "O Compras fica sabendo da nova necessidade? Como?",
                  "Quantas vezes por semana acontece e quanto tempo leva?",
                  "Onde fica registrado cada passo?"]


def efeito_estoque(v) -> str:
    n = norm(v)
    if n.startswith("consom") or n.startswith("empenh") or n.startswith("reserv"):
        return "consome"
    if n.startswith("liber") or n.startswith("devolv") or n.startswith("volta"):
        return "libera"
    if n.startswith("transf") or n.startswith("passa") or n.startswith("doador"):
        return "transfere"
    return ""


def levantamento_valido(L) -> dict:
    """O resumo do levantamento que a IA devolve → só o que tem conteúdo, com tamanhos limitados."""
    L = L if isinstance(L, dict) else {}
    lista = lambda v, n=12: [tx(x)[:400] for x in (v if isinstance(v, list) else []) if tx(x)][:n]   # noqa: E731
    exc = []
    for x in (L.get("excecoes") if isinstance(L.get("excecoes"), list) else [])[:12]:
        if isinstance(x, dict) and tx(x.get("situacao")):
            exc.append({"situacao": tx(x.get("situacao"))[:300], "o_que_faz": tx(x.get("o_que_faz"))[:400], "quem_decide": tx(x.get("quem_decide"))[:80]})
        elif isinstance(x, str) and tx(x):
            exc.append({"situacao": tx(x)[:300], "o_que_faz": "", "quem_decide": ""})
    return {"gatilho": tx(L.get("gatilho"))[:600], "entrega": tx(L.get("entrega"))[:600], "excecoes": exc,
            "estoque": lista(L.get("estoque")), "volume": tx(L.get("volume"))[:400], "problemas": lista(L.get("problemas")),
            "lacunas": lista(L.get("lacunas"), 10)}


_PAL_CONSOME = re.compile(r"\b(empenh\w*|reserv\w*|consom\w*|gera(?:r)? (?:um )?(?:novo )?pedido|liberar o pedido|usa(?:r)? (?:o )?saldo|sai do armaz\w*|baixa(?:r)? (?:o )?estoque)\b", re.I)
_PAL_LIBERA = re.compile(r"\b(estorn\w*|cancel\w*|remov\w* o documento de sa[ií]da|volta(?:r)? (?:para|ao) (?:o )?estoque|sobe para o (?:sld|saldo)|retorn\w* (?:para|ao) cd)\b", re.I)
_PAL_TRANSF = re.compile(r"\b(doador|transfer\w*|troca de empenho)\b", re.I)


def estoque_por_palavras(texto: str) -> str:
    """Sem IA: palavras do passo dizem se ele mexe no saldo (o mais específico primeiro)."""
    t = str(texto or "")
    if _PAL_TRANSF.search(t):
        return "transfere"
    if _PAL_LIBERA.search(t):
        return "libera"
    if _PAL_CONSOME.search(t):
        return "consome"
    return ""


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
    ajustes = []   # [v9.5] o que a normalização precisou consertar (a validação devolve para a IA corrigir)

    def alvo_ok(p, campo, padrao):
        v = tx(p.get(campo))
        if v.upper() == "FIM":
            return "FIM"
        if v and v in vistos and v != p["id"]:
            return v
        if v:
            ajustes.append({"g": "erro", "m": f'O passo "{tx(p.get("texto"))}" ({p["id"]}) aponta "{campo}" para "{v}", que não existe na lista.'})
        elif campo == "nao":
            ajustes.append({"g": "aviso", "m": f'A decisão "{tx(p.get("texto"))}" ({p["id"]}) não diz para onde vai no Não (foi para o Fim).'})
        return padrao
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
        if p["tipo"] == "decisao":
            p["sim"] = alvo_ok(p, "sim", prox)
            p["nao"] = alvo_ok(p, "nao", "FIM")
            if p["nao"] == p["sim"]:
                ajustes.append({"g": "erro", "m": f'A decisão "{tx(p.get("texto"))}" ({p["id"]}) vai para o mesmo lugar no Sim e no Não.'})
                p["nao"] = "FIM" if p["sim"] != "FIM" else prox
        else:
            p["sim"], p["nao"] = "", ""
            p["proximo"] = alvo_ok(p, "proximo", prox) if tx(p.get("proximo")) else prox
    out = {"titulo": tx(e.get("titulo")) or "Processo", "area": area, "passos": passos, "regras": str(e.get("regras") or "").strip(),
           "_ajustes": ajustes}
    if isinstance(e.get("levantamento"), dict):
        out["levantamento"] = e["levantamento"]
    return out


def setores_da_empresa() -> list:
    """[(setor, [subsetores])] do Organograma (vazio se não der para ler)."""
    try:
        out = []
        for s_ in (A.H.get("setores", lambda: [])() or []):
            d = s_.get("dados") or {}
            if tx(d.get("nome")):
                out.append((tx(d["nome"]), sorted({tx(p.get("subsetor")) for p in d.get("pessoas") or [] if tx(p.get("subsetor"))})))
        return out
    except Exception:  # noqa: BLE001
        return []


def setor_de(quem: str, org: list) -> str:
    """'Analista de Logística' → 'Logística'; 'Expedição' → 'Logística' (subsetor de um setor só). Senão fica como veio."""
    q = norm(quem)
    if not q or not org:
        return tx(quem)
    for nome, _ in org:
        if norm(nome) == q:
            return nome
    donos = [nome for nome, subs in org if any(norm(x) == q for x in subs)]
    if len(set(donos)) == 1:
        return donos[0]
    palavras_q = set(q.split())
    achou = [nome for nome, _ in org if norm(nome) and set(norm(nome).split()) <= palavras_q]
    return achou[0] if len(achou) == 1 else tx(quem)


def ajustar_setores(e: dict, org: Optional[list] = None) -> dict:
    org = setores_da_empresa() if org is None else org
    for p in e.get("passos") or []:
        p["quem"] = setor_de(p.get("quem"), org) or p.get("quem")
    if tx(e.get("area")):
        e["area"] = setor_de(e["area"], org) or e["area"]
    return e


# ══════════════════════════════════════════════════════════════════════════
# [v9.5] MONTAGEM ROBUSTA: o formulário dá o conteúdo, a IA só desenha o caminho; o PQI confere e pede correção
# ══════════════════════════════════════════════════════════════════════════
INSTRUCAO_GRAFO = """Você desenha o FLUXOGRAMA (swimlane, COMO É HOJE) de um processo a partir do FORMULÁRIO DE LEVANTAMENTO preenchido.
O conteúdo de cada passo já está no formulário: você NÃO reescreve detalhes — você decide o CAMINHO (ordem, decisões, galhos e
para onde cada um vai) e diz de que linha do formulário cada símbolo vem. Pense com calma antes de responder.

Devolva SOMENTE um JSON:
{"passos": [
   {"id": "P1", "texto": "verbo no infinitivo + objeto (até 60 caracteres) ou, na decisão, uma pergunta de sim/não",
    "tipo": "atividade" | "decisao" | "predefinido",
    "quem": "quem executa (como está no formulário: setor, cargo ou área — nunca o sistema)",
    "sim": "id (só decisão)", "nao": "id ou FIM (só decisão)",
    "proximo": "id ou FIM (só atividade): para onde vai depois; vazio = o próximo da lista",
    "refs": ["L3", "E2"]   (L# = linha do passo a passo, E# = exceção, I1 = o pedido chegando de quem origina — seção 4),
    "num": "nº do passo do formulário (L) a que este símbolo pertence; exceção usa o nº do passo em que acontece",
    "estoque": "consome" | "libera" | "transfere" | ""}
 ],
 "lacunas": ["pergunta que o formulário não responde e que impede desenhar um caminho com certeza"]}

COMO DESENHAR
1. TODA linha L do índice vira pelo menos um símbolo (cite-a em refs). Linha com "Tem decisão? Sim: …" vira a atividade E,
   logo depois, a decisão com a pergunta do critério (ex.: "Pedido confere com o chamado?"); cite a mesma L nas duas.
2. TODA exceção E do índice tem de aparecer: em geral uma DECISÃO no ponto em que ela acontece ("Produto de medida especial?")
   e o GALHO com o que é feito ("Negar a troca", "Solicitar autorização ao supervisor"). Cite a E na decisão e no galho.
   Se a exceção é só um caso que já segue o caminho normal (ex.: "troca por liberalidade: lança a troca autorizada"), cite a E
   na decisão/atividade que já trata esse caso — não crie passo repetido.
3. Prefixos nos passos ("Adaptação: …", "7 dias: …") significam GALHOS: crie a decisão que separa os casos
   ("Troca por adaptação?") e coloque cada passo no galho dele.
4. Caminhos: liste o caminho principal na ordem e, logo depois de cada decisão, o galho da exceção. A atividade do galho usa
   "proximo" para dizer para onde segue (voltar ao caminho principal, ir para um passo anterior — laço — ou FIM).
   Duas saídas que terminam no mesmo passo apontam as duas para ele. Nenhum passo pode ficar sem ninguém que leve até ele.
5. Use EXATAMENTE as colunas "Vai para", "Sim → nº / Não → nº" e "Volta para o passo nº" quando existirem.
6. Não invente passo, responsável ou aprovação: todo símbolo tem refs. Nada de "Finalizar processo" / "Encerrar" — o fim é FIM.
   Quando o formulário não diz para onde vai uma saída, use FIM e escreva a pergunta em "lacunas".
7. Raia ("quem") é quem executa. Sistema/ferramenta (Protheus, ERP, BI, portal, WhatsApp, e-mail) NUNCA é raia.
   "Time CX", "Atendente responsável", "Backoffice" → o setor/área escrito; aprovação de liderança/supervisor = raia de quem aprova.
8. Texto da atividade: verbo no infinitivo + objeto, uma ação por símbolo. Decisão: pergunta que termina com "?".
9. Outro processo inteiro (coluna "Segue outro processo") = tipo "predefinido" com texto "Executar processo de <nome>".
10. O primeiro símbolo pode ser quem origina enviando o pedido (raia do solicitante, refs ["I1"]) quando a seção 4 diz quem pede.
11. Coluna de estoque/armazém que muda conforme o caso (ex.: "adaptação: armazém 01; avaria: AS") vira uma decisão com os galhos.
12. CONDIÇÃO ANTES DA AÇÃO: passo com "só quando…", "somente se…", "apenas quando…" na coluna de decisão acontece só às vezes:
    a DECISÃO vem ANTES dele (ex.: "Pedido perdeu o empenho?" → Sim: "Fazer a troca de empenho"; Não: segue sem ela).
    Nunca faça a ação e depois pergunte se era preciso.
13. TIPOS NO COMEÇO: quando a seção 4 (gatilho) lista tipos/cenários (1) … 2) … 3) …) e o tratamento muda conforme o tipo,
    logo depois de receber/analisar o pedido coloque a decisão do tipo, em sequência de perguntas de sim/não
    ("Falta de produto?", "TES incorreta?", "Frame incorreto?"…), cada uma levando ao seu galho. Cite I1 nessas decisões.
14. PROCESSOS QUE JÁ EXISTEM: se o formulário manda fazer algo que é um processo do CATÁLOGO (abaixo da lista de setores),
    use tipo "predefinido" com o texto "Executar processo de <nome do catálogo> (<código>)" — não detalhe as etapas dele.

EXEMPLO (curto): L2 = "Conferir a solicitação | decisão: Sim: só segue se o pedido confere com o chamado"; E1 = "Pedido faturado
ou em rota → aguarda o retorno ao CD"; L3 = "Estornar o pedido"; L7 = "Responder ao emissor".
{"passos":[{"id":"P2","texto":"Conferir a solicitação e o pedido","tipo":"atividade","quem":"Backoffice CX","refs":["L2"],"num":"2"},
 {"id":"D1","texto":"Pedido confere com o chamado?","tipo":"decisao","quem":"Backoffice CX","sim":"D2","nao":"P7","refs":["L2"],"num":""},
 {"id":"D2","texto":"Pedido faturado ou em rota?","tipo":"decisao","quem":"Backoffice CX","sim":"X1","nao":"P3","refs":["E1"],"num":""},
 {"id":"X1","texto":"Aguardar o retorno do pedido ao CD","tipo":"atividade","quem":"Backoffice CX","proximo":"P3","refs":["E1"],"num":"3"},
 {"id":"P3","texto":"Estornar o pedido","tipo":"atividade","quem":"Backoffice CX","refs":["L3"],"num":"3","estoque":"libera"},
 {"id":"P7","texto":"Responder ao emissor","tipo":"atividade","quem":"Backoffice CX","proximo":"FIM","refs":["L7"],"num":"7"}],"lacunas":[]}"""

INSTRUCAO_CORRECAO = """

CORREÇÃO: abaixo estão a SUA RESPOSTA ANTERIOR e os PROBLEMAS que o PQI encontrou nela. Devolva o JSON COMPLETO corrigido
(no mesmo formato), resolvendo TODOS os problemas, sem perder os passos que já estavam certos e sem criar passo sem refs."""

_RE_SISTEMA = re.compile(r"\b(sistema|protheus|proteus|erp|bi|portal|whats ?app|e-?mail|planilha)\b", re.I)


def _verbo_inf(t: str) -> bool:
    p = (re.match(r"^[^\W\d_]+", tx(t)) or [""])[0].lower()
    return bool(re.search(r"(ar|er|ir|or|ôr)$", p))


def validar_estrutura(e: dict, form: Optional[dict] = None) -> dict:
    """Confere o caminho montado antes de virar fluxograma: tudo alcançável a partir do início, tudo chega ao fim,
    alvos válidos e — vindo do formulário — todo passo e toda exceção presentes, nada inventado e o "Vai para" respeitado.
    {"erros": [...], "avisos": [...]} (erros voltam para a IA corrigir; o que sobrar vira pendência da montagem)."""
    erros, avisos = [], []
    for a in e.get("_ajustes") or []:
        (erros if a["g"] == "erro" else avisos).append(a["m"])
    ps = e.get("passos") or []
    if not ps:
        return {"erros": ["Nenhum passo montado."], "avisos": []}
    ids = [p["id"] for p in ps]
    P = {p["id"]: p for p in ps}
    nome = lambda p: f'"{tx(p.get("texto"))}" ({p["id"]})'   # noqa: E731

    def saidas(pid):
        p = P[pid]
        return [p["sim"], p["nao"]] if p["tipo"] == "decisao" else [p.get("proximo") or "FIM"]
    alc, fila = {ids[0]}, [ids[0]]
    while fila:
        for v in saidas(fila.pop()):
            if v in P and v not in alc:
                alc.add(v); fila.append(v)
    for pid in ids:
        if pid not in alc:
            erros.append(f"O passo {nome(P[pid])} não é alcançado a partir do início: nenhuma decisão ou passo leva até ele.")
    chega = set()
    mudou = True
    while mudou:
        mudou = False
        for pid in ids:
            if pid not in chega and any(v == "FIM" or v in chega for v in saidas(pid)):
                chega.add(pid); mudou = True
    for pid in ids:
        if pid in alc and pid not in chega:
            erros.append(f"O caminho a partir de {nome(P[pid])} nunca chega ao fim (fica em laço sem saída).")
    for p in ps:
        if p["tipo"] != "decisao" and not _verbo_inf(p["texto"]):
            avisos.append(f"{nome(p)} não começa com verbo no infinitivo.")
        if _RE_SISTEMA.search(tx(p.get("quem"))):
            avisos.append(f'A raia "{p.get("quem")}" de {nome(p)} parece um sistema — raia é quem executa.')
    if form:
        por_ref = {x["ref"]: x for x in form["passos"] + form["excecoes"]}
        por_ref["I1"] = {"ref": "I1"}
        usados = {r for p in ps for r in p.get("refs") or []}
        for x in form["passos"]:
            if x["ref"] not in usados:
                erros.append(f'O passo {x["num"]} do formulário ("{x["o_que"]}", {x["ref"]}) ficou de fora do fluxo.')
        for x in form["excecoes"]:
            if x["ref"] not in usados:
                erros.append(f'A exceção "{x["situacao"]}" ({x["ref"]}) não aparece no fluxo: represente-a com a decisão e o galho dela, '
                             f'ou cite {x["ref"]} no passo que já trata esse caso.')
        for p in ps:
            inval = [r for r in p.get("refs") or [] if r not in por_ref]
            if inval:
                erros.append(f'{nome(p)} cita {", ".join(inval)}, que não existe no índice do formulário.')
            if not p.get("refs"):
                (avisos if p["tipo"] == "decisao" else erros).append(
                    f"{nome(p)} não está no formulário (sem refs) — se não existe no formulário, retire; se existe, cite a linha.")
        # [v9.7] "só quando…": a decisão vem ANTES do passo (não depois de já ter feito)
        entra = {}
        for p in ps:
            for v in saidas(p["id"]):
                entra.setdefault(v, []).append(p)
        for x in form["passos"]:
            if not re.search(r"\b(so|somente|apenas)\s+(quando|se)\b", norm(x.get("decisao"))):
                continue
            ativ = [p for p in ps if x["ref"] in (p.get("refs") or []) and p["tipo"] != "decisao"]
            if ativ and not any(q["tipo"] == "decisao" for a in ativ for q in entra.get(a["id"], [])):
                erros.append(f'O passo {x["num"]} do formulário só acontece às vezes ("{tx(x["decisao"])[:90]}"): '
                             f'coloque a DECISÃO antes dele, levando até ele no Sim — não faça a ação e depois pergunte.')
        # "Vai para" do formulário respeitado
        alvo_num = {x["num"]: x["ref"] for x in form["passos"]}
        def chega_em(pid, ref, minha):
            """De pid se chega à linha 'ref' passando só por decisões/galhos de exceção (sem cruzar outra linha do formulário)?"""
            vistos, fila = set(), [(pid, 0)]
            while fila:
                q, prof = fila.pop(0)
                if q == "FIM" or q not in P or q in vistos or prof > 6:
                    continue
                vistos.add(q)
                rq = P[q].get("refs") or []
                if ref in rq:
                    return True
                if any(r.startswith("L") and r not in (ref, minha) for r in rq):
                    continue
                fila += [(v, prof + 1) for v in saidas(q)]
            return False
        for x in form["passos"]:
            vai = tx(x.get("vai"))
            if not vai or norm(vai) in ("-", "nao", "—"):
                continue
            meus = {p["id"] for p in ps if x["ref"] in (p.get("refs") or [])}
            destinos = {v for pid in meus for v in saidas(pid) if v not in meus}
            for n in re.findall(r"\d{1,3}", vai):
                r = alvo_num.get(n)
                if r and r != x["ref"] and not any(chega_em(v, r, x["ref"]) for v in destinos):
                    erros.append(f'O passo {x["num"]} do formulário diz "vai para {vai}", mas o fluxo não segue dele para o passo {n} ({r}).')
            if re.search(r"\bfim\b", norm(vai)) and "FIM" not in destinos:
                erros.append(f'O passo {x["num"]} do formulário diz "vai para {vai}", mas o fluxo não termina ali.')
    return {"erros": list(dict.fromkeys(erros)), "avisos": list(dict.fromkeys(avisos))}


def _esqueleto(e: dict) -> str:
    """A estrutura atual em JSON enxuto (sem detalhes) para a IA corrigir."""
    out = []
    for p in e.get("passos") or []:
        x = {"id": p["id"], "texto": p["texto"], "tipo": p["tipo"], "quem": p.get("quem", "")}
        if p["tipo"] == "decisao":
            x.update(sim=p["sim"], nao=p["nao"])
        else:
            x["proximo"] = p.get("proximo") or ""
        x.update(refs=p.get("refs") or [], num=p.get("num") or "", estoque=p.get("estoque") or "")
        out.append(x)
    return json.dumps({"passos": out}, ensure_ascii=False)


def _com_formulario(e: dict, form: dict, texto: str) -> dict:
    """As palavras do formulário entram nos passos (detalhe, sistema, registro, nº) e no levantamento e nas regras da IT."""
    for p in e.get("passos") or []:
        refs = p.get("refs") or []
        if refs:
            dd = FO.detalhe_de(form, refs)
            p["detalhe"] = dd["detalhe"][:3000]
            p["sistema"] = dd["sistema"][:300]
            p["registro"] = p.get("registro") or dd["registro"][:200]
            if dd["num"] and p["tipo"] != "decisao":
                p["num"] = dd["num"]
            if not p.get("estoque") and dd["estoque_txt"] and p["tipo"] != "decisao":
                p["estoque"] = estoque_por_palavras(dd["estoque_txt"])
        if not re.fullmatch(r"\d{1,3}", tx(p.get("num"))):
            p["num"] = ""   # [v9.7] etiqueta é só o nº do passo do formulário (nada de "I1", "E3")
        if p["tipo"] == "decisao":
            p["num"] = ""
    lev = FO.levantamento_de(form)
    lac = list(dict.fromkeys(lev["lacunas"] + list(((e.get("levantamento") or {}).get("lacunas")) or [])))
    e["levantamento"] = levantamento_valido({**lev, "lacunas": lac})
    e["regras"] = FO.regras_de(texto)
    return e


def do_formulario(form: dict, texto: str, area: str = "") -> dict:
    """Sem IA: o formulário vira o fluxo pelas colunas dele (passo a passo, decisão e "Vai para").
    As exceções sem lugar no caminho ficam como pendência (a IA é quem sabe encaixá-las)."""
    num_id = {x["num"]: f'L{x["num"]}' for x in form["passos"]}
    passos = []
    for x in form["passos"]:
        pid = f'L{x["num"]}'
        dec = re.match(r"^\s*sim\b", norm(x.get("decisao")))
        vai = tx(x.get("vai"))
        ramos = re.search(r"sim\s*(?:→|->|=|:)?\s*(\d{1,3}|fim).*?n[aã]o\s*(?:→|->|=|:)?\s*(\d{1,3}|fim)", vai, re.I)
        alvo = lambda v: "FIM" if norm(v) == "fim" else num_id.get(v, "")   # noqa: E731
        txt = re.sub(r"^[^:]{2,30}:\s*", "", x["o_que"]) if re.match(r"^[^:]{2,30}:\s", x["o_que"]) else x["o_que"]
        p = {"id": pid, "texto": txt.rstrip("."), "tipo": "atividade", "quem": x["quem"], "detalhe": "", "refs": [x["ref"]], "num": x["num"],
             "sim": "", "nao": "", "proximo": "", "estoque": "", "registro": ""}
        if not dec and re.fullmatch(r"\d{1,3}|fim", norm(vai)):
            p["proximo"] = alvo(vai)
        passos.append(p)
        if dec and ramos:
            crit = re.sub(r"^\s*sim\s*[:.,-]?\s*", "", x["decisao"], flags=re.I)
            perg = crit if crit.rstrip().endswith("?") else (re.split(r"[.;]", crit)[0].strip() + "?")
            passos.append({"id": f'D{x["num"]}', "texto": perg, "tipo": "decisao", "quem": x["quem"], "detalhe": "", "refs": [x["ref"]],
                           "num": "", "sim": alvo(ramos.group(1)), "nao": alvo(ramos.group(2)), "proximo": "", "estoque": "", "registro": ""})
    e = normalizar({"titulo": "", "area": area, "passos": passos, "regras": ""}, area)
    return _com_formulario(e, form, texto)


def catalogo() -> list:
    """[v9.7] Processos que já existem (id, código, nome) — para a IA apontar para eles (processo pré-definido)."""
    try:
        procs = A.H.get("processos", lambda: [])() or []
    except Exception:  # noqa: BLE001
        return []
    out = []
    for p in procs:
        d = p.get("dados") or {}
        if tx(d.get("codigo")) and tx(d.get("nome")):
            out.append((p["id"], tx(d.get("codigo")).upper(), tx(d.get("nome"))))
    return sorted(out, key=lambda x: x[1])[:150]


def _contexto(org: list, area: str, cat: Optional[list] = None) -> str:
    txt = (("Setores da empresa: " + "; ".join(n + (f" ({', '.join(sb)})" if sb else "") for n, sb in org) + "\n"
            + (f"Setor dono do processo: {area}\n" if area else "")) if org or area else "")
    if cat:
        txt += "CATÁLOGO de processos que já existem (use como processo pré-definido): " + "; ".join(f"{c} · {n}" for _, c, n in cat) + "\n"
    return txt + ("\n" if txt else "")


RODADAS_CORRECAO = 2


PRAZO_MONTAGEM = 420   # segundos: passou disso, não pede mais correção (fica com a melhor versão e as pendências)


def montar_com_ia(texto: str, area: str, org: list, form: Optional[dict], etapa=None) -> Optional[dict]:
    """IA desenha o caminho → o PQI confere → se houver erro, devolve a lista para a IA corrigir (até 2 vezes) e fica com a
    melhor versão. O que não se resolver vira pendência da montagem (aparece no processo, nada é escondido)."""
    cat = catalogo()
    if form:
        instr = INSTRUCAO_GRAFO
        entrada = _contexto(org, area, cat) + FO.indice(form) + "\n\nFORMULÁRIO COMPLETO (para entender o processo):\n" + texto
    else:
        instr = INSTRUCAO_IA
        entrada = _contexto(org, area, cat) + texto
    avisa = etapa or (lambda m: None)
    t0 = time.time()
    avisa("A IA está desenhando o caminho" + (" a partir do formulário" if form else "") + "…")
    e = estrutura_da_ia(chamar_ia(entrada, instr), area)
    if not e:
        return None
    lac_ia = list((e.get("levantamento") or {}).get("lacunas") or [])
    avisa("O PQI está conferindo o fluxo montado…")
    v = validar_estrutura(e, form)
    rodadas = 0
    while v["erros"] and rodadas < RODADAS_CORRECAO and time.time() - t0 < PRAZO_MONTAGEM * 0.6:
        rodadas += 1
        avisa(f"O PQI achou {len(v['erros'])} problema(s); a IA está corrigindo ({rodadas}/{RODADAS_CORRECAO})…")
        pedido = (entrada + "\n\nSUA RESPOSTA ANTERIOR:\n" + _esqueleto(e) + "\n\nPROBLEMAS A CORRIGIR:\n"
                  + "\n".join("- " + m for m in v["erros"]))
        e2 = estrutura_da_ia(chamar_ia(pedido, instr + INSTRUCAO_CORRECAO), area)
        if not e2:
            break
        v2 = validar_estrutura(e2, form)
        if (len(v2["erros"]), len(v2["avisos"])) <= (len(v["erros"]), len(v["avisos"])):
            e, v = e2, v2
            lac_ia += list((e2.get("levantamento") or {}).get("lacunas") or [])
    if form:
        e.setdefault("levantamento", {})["lacunas"] = lac_ia
        e = _com_formulario(e, form, texto)
    e["catalogo"] = {c: i for i, c, _ in cat}
    e["montagem"] = {"em": A.agora(), "ia": ESTADO.get("fonte_ia") or "ia", "modelo": ESTADO.get("modelo_ia", ""), "formulario": bool(form),
                     "rodadas": rodadas, "pendencias": v["erros"][:30], "avisos": v["avisos"][:30]}
    return e


def estruturar(texto: str, titulo: str = "", area: str = "", usar_ia: bool = True, etapa=None) -> dict:
    """[v9.5] Formulário de levantamento → a IA desenha o caminho com as linhas do formulário (conteúdo literal), o PQI confere
    e pede correção. Texto livre → a IA organiza tudo, com a mesma conferência. Sem IA → colunas do formulário ou leitura por regras.
    Raias = setores do Organograma."""
    org = setores_da_empresa()
    form = FO.ler_estrutura(texto)
    if usar_ia and (gemini_ligado() or A.provedor()):
        e = montar_com_ia(texto, area, org, form, etapa)
        if e:
            if titulo:
                e["titulo"] = tx(titulo)
            e["origem"] = ESTADO.get("fonte_ia") or "ia"
            return ajustar_setores(e, org)
        # [v9.6] a IA existe mas não respondeu: NÃO monta sem ela (isso apagaria um fluxo bom com um pior). Quem chamou decide.
        raise IAFalhou("A IA não respondeu agora (limite de uso por minuto, tempo esgotado ou resposta inválida). "
                       "O processo continua como estava — tente de novo em alguns minutos.")
    if form:
        e = do_formulario(form, texto, area)
        v = validar_estrutura(e, form)
        e["montagem"] = {"em": A.agora(), "ia": "", "formulario": True, "rodadas": 0, "pendencias": v["erros"][:30], "avisos": v["avisos"][:30]}
        e["titulo"] = tx(titulo) or tx(FO.campo(texto, "Nome do processo")) or "Processo"
        e["origem"] = "formulario"
        return ajustar_setores(e, org)
    e = interpretar(texto, titulo, area)
    v = validar_estrutura(e)
    e["montagem"] = {"em": A.agora(), "ia": "", "formulario": False, "rodadas": 0, "pendencias": v["erros"][:30], "avisos": v["avisos"][:30]}
    e["origem"] = "regras"
    return ajustar_setores(e, org)


# ══════════════════════════════════════════════════════════════════════════
# 3) ESTRUTURA → dados do processo (IT TO BE + fluxograma em raias, amarrados)
# ══════════════════════════════════════════════════════════════════════════
class IAFalhou(Exception):
    """[v9.6] A IA está configurada mas não respondeu (limite, tempo, resposta inválida): o processo NÃO é refeito sem ela."""


COL_W, ROW_H, LONGA = 210, 120, 7   # [v9.4] largura da coluna, altura da linha dentro da raia, linha "longa" (vira par de conectores)


def montar_fluxo(passos_it: List[dict], estrutura: dict) -> dict:
    """[v9.4] passos_it (já com id) + estrutura → {raias, nos, ligacoes}, arrumado como um fluxograma feito à mão:
    • o caminho principal corre reto, da esquerda para a direita; os galhos (exceções) ficam abaixo e voltam para ele;
    • cada passo vai para onde a estrutura diz (atividade usa "proximo"; decisão usa "sim"/"nao");
    • linha que volta para trás ou atravessa o desenho vira um par de conectores numerados (1, 2…)."""
    raias, nos, lig = [], [], []

    def raia_de(nome):
        nome = tx(nome) or RAIA_PADRAO
        r = next((r for r in raias if norm(r["nome"]) == norm(nome)), None)
        if not r:
            r = {"id": uid(), "nome": nome}
            raias.append(r)
        return r["id"]

    est = estrutura["passos"]
    if not est:
        r = raia_de(RAIA_PADRAO)
        ini = {"id": uid(), "tipo": "inicio", "texto": "Início", "raia": r, "x": RAIA_W + 40, "ry": 52}
        fim = {"id": uid(), "tipo": "fim", "texto": "Fim", "raia": r, "x": RAIA_W + 40 + COL_W, "ry": 52}
        return {"raias": raias, "nos": [ini, fim], "ligacoes": [{"id": uid(), "de": ini["id"], "para": fim["id"], "rotulo": "", "via": None}]}
    it_de = {p["id"]: x for p, x in zip(est, passos_it)}
    ids = [p["id"] for p in est]
    pos = {pid: k for k, pid in enumerate(ids)}
    P = {p["id"]: p for p in est}

    def saidas(pid):
        k = pos[pid]
        prox = ids[k + 1] if k + 1 < len(ids) else "FIM"
        p = P[pid]
        if p["tipo"] == "decisao":
            return [(tx(p.get("sim")) or prox, "Sim"), (tx(p.get("nao")) or "FIM", "Não")]
        return [(tx(p.get("proximo")) or prox, "")]

    arestas = [("INI", ids[0], "")] + [(u, v, rot) for u in ids for v, rot in saidas(u)]
    frente = lambda u, v: v == "FIM" or u == "INI" or pos.get(v, -1) > pos[u]   # noqa: E731

    # colunas: caminho mais longo pelas ligações que vão para a frente (a ordem da lista já é a ordem do fluxo)
    col = {"INI": 0}
    for pid in ids:
        ant = [col[u] + 1 for u, v, _ in arestas if v == pid and frente(u, v) and u in col]
        col[pid] = max(ant) if ant else (col[ids[pos[pid] - 1]] + 1 if pos[pid] else 1)
    col["FIM"] = max(col.values()) + 1

    # caminho principal: na decisão, o galho curto que volta ao outro é a exceção; senão segue o caminho mais longo
    seg = {u: [v for v, _ in saidas(u) if frente(u, v) and v != "FIM"] for u in ids}
    resto = {}
    for pid in reversed(ids):
        resto[pid] = 1 + max([resto[v] for v in seg[pid]] or [0])

    def alcanca(a, b, limite=4):
        """a chega em b em até 'limite' passos e o que vem depois de b é bem maior que o desvio: a é só um galho."""
        nivel, vistos = [a], {a}
        for k in range(1, limite + 1):
            prox_n = []
            for u in nivel:
                for v in seg.get(u, []):
                    if v == b:
                        return resto[b] >= 2 * k
                    if v not in vistos:
                        vistos.add(v); prox_n.append(v)
            nivel = prox_n
        return False

    # galho que só termina voltando para trás (laço) não é o caminho principal: quem chega ao Fim tem preferência
    fim_ok = {}
    for pid in reversed(ids):
        fim_ok[pid] = any(v == "FIM" or fim_ok.get(v, False) for v, _ in saidas(pid) if frente(pid, v))
    principal, atual = [], ids[0]
    while atual and atual != "FIM" and atual not in principal:
        principal.append(atual)
        op = seg[atual]
        if len(op) == 2 and fim_ok[op[0]] != fim_ok[op[1]]:
            op = [op[0] if fim_ok[op[0]] else op[1]]
        elif len(op) == 1 and not fim_ok[op[0]] and any(v == "FIM" for v, _ in saidas(atual)):
            break   # a decisão encerra aqui; o outro galho é um laço
        if not op:
            break
        if len(op) == 1:
            atual = op[0]
            continue
        a, b = op[0], op[1]
        atual = b if alcanca(a, b) else a if alcanca(b, a) else (a if resto[a] >= resto[b] else b)
    no_principal = set(principal)

    # linhas dentro de cada raia: o principal na linha 0; o resto na primeira linha livre (sem cair em cima da linha principal)
    raia_p = {pid: raia_de(it_de[pid]["quem"]) for pid in ids}
    raia_ini = raia_p[ids[0]]
    ocup = {(raia_ini, 0, 0)}
    linha = {}
    for pid in principal:
        ocup.add((raia_p[pid], col[pid], 0)); linha[pid] = 0
    for a_, b_ in zip(principal, principal[1:]):
        if raia_p[a_] == raia_p[b_]:
            for c in range(col[a_] + 1, col[b_]):
                ocup.add((raia_p[a_], c, 0))

    def livre(raia, c, de=0):
        r = de
        while (raia, c, r) in ocup:
            r += 1
        ocup.add((raia, c, r))
        return r

    # [v9.5] exceção que cai no "corredor" do caminho principal (entre dois passos principais da mesma raia) vai para baixo dele
    cols_princ = {}
    for pid in principal:
        cols_princ.setdefault(raia_p[pid], []).append(col[pid])
    for pid in ids:
        if pid not in linha:
            cp = cols_princ.get(raia_p[pid]) or []
            corredor = bool(cp) and min(cp) < col[pid] < max(cp)
            linha[pid] = livre(raia_p[pid], col[pid], 1 if corredor else 0)

    def xy(tipo, c, r):
        w, h = SIMB[tipo]
        return RAIA_W + 40 + c * COL_W + (160 - w) // 2, 25 + r * ROW_H + (100 - h) // 2

    def novo(tipo, texto, raia, c, r, passo=None):
        x, ry = xy(tipo, c, r)
        n = {"id": uid(), "tipo": tipo, "texto": texto, "raia": raia, "x": x, "ry": ry}
        if passo:
            n["passo"] = passo
        nos.append(n)
        return n

    no_de = {"INI": novo("inicio", "Início", raia_ini, 0, 0)}
    for pid in ids:
        p, x_ = P[pid], it_de[pid]
        tipo = "decisao" if p["tipo"] == "decisao" else "subprocesso" if p["tipo"] == "predefinido" else "processo"   # [v9.3] processo pré-definido
        no_de[pid] = novo(tipo, x_["rotulo"], raia_p[pid], col[pid], linha[pid], x_["id"])
    raia_fim = raia_p[principal[-1]] if principal else raia_ini
    no_de["FIM"] = novo("fim", "Fim", raia_fim, col["FIM"], livre(raia_fim, col["FIM"]))

    def ligar(de, para, rot="", **lados):
        if not any(l["de"] == de["id"] and l["para"] == para["id"] for l in lig):
            lig.append({"id": uid(), "de": de["id"], "para": para["id"], "rotulo": rot, "via": None, **lados})

    # pares de conectores: linha que volta para trás ou que atravessa muitas colunas fora do caminho principal
    # [v9.5] um número de conector por DESTINO (como no fluxograma feito à mão: todas as saídas para o Fim usam o mesmo nº);
    # cada origem ganha o seu círculo, o destino ganha um só
    num = 0
    alvo_con = {}
    consecutivos = set(zip(principal, principal[1:])) | {("INI", ids[0])}
    for u, v, rot in arestas:
        cu, cv = col[u], col[v]
        fora = u not in no_principal
        longa = ((not frente(u, v)) or (cv - cu >= LONGA and (u, v) not in consecutivos)
                 or (fora and v == "FIM" and cv - cu > 2) or (fora and v in no_principal and cv - cu >= LONGA - 2))
        if not longa:
            lados = {"ds": "bottom"} if (u in P and P[u]["tipo"] == "decisao" and u in no_principal and v not in no_principal and v != "FIM") else {}
            ligar(no_de[u], no_de[v], rot, **lados)
            continue
        ru, rv = no_de[u]["raia"], no_de[v]["raia"]
        if v not in alvo_con:
            num += 1
            c2 = novo("conector", str(num), rv, max(1, cv - 1), livre(rv, max(1, cv - 1), 1))
            alvo_con[v] = (str(num), c2)
            ligar(c2, no_de[v])
        n_txt, _ = alvo_con[v]
        lu = (no_de[u]["ry"] - 25) // ROW_H if no_de[u]["ry"] >= 25 else 0
        if u not in no_principal and (ru, cu + 1, lu) not in ocup and P.get(u, {}).get("tipo") != "decisao":
            ocup.add((ru, cu + 1, lu))   # galho que termina: o círculo fica logo à direita, na mesma linha (como à mão)
            c1 = novo("conector", n_txt, ru, cu + 1, lu)
            ligar(no_de[u], c1, rot)
        else:
            c1 = novo("conector", n_txt, ru, cu, livre(ru, cu, 1))
            ligar(no_de[u], c1, rot, ds="bottom")
    # da esquerda para a direita (início primeiro, fim por último)
    ini, fim = no_de["INI"], no_de["FIM"]
    meio = sorted((n for n in nos if n is not ini and n is not fim), key=lambda n: (n["x"], n["ry"]))
    return {"raias": raias, "nos": [ini] + meio + [fim], "ligacoes": lig}


def espelho(passos_it: List[dict], F: dict) -> dict:
    """O mesmo 'espelho' que o mapa.html grava (amarração IT ⇄ fluxograma) — abre já amarrado, sem ajuste."""
    nome_raia = {r["id"]: r["nome"] for r in F["raias"]}
    return {"passos": {x["id"]: {"quem": x["quem"], "rotulo": x["rotulo"]} for x in passos_it},
            "nos": {n["id"]: {"passo": n["passo"], "raia": nome_raia.get(n["raia"], ""), "texto": n["texto"]} for n in F["nos"] if n.get("passo")},
            "ordem": [x["id"] for x in passos_it]}


def montar_dados(estrutura: dict, codigo: str, artigo_id: Optional[str] = None) -> dict:
    """[v7.7] Dados de um processo do Fluxo interno a partir do artigo (que descreve COMO É HOJE):
    • IT atual (passos_it + cabeçalho IT-<código>, com as regras gerais)
    • Como é feito hoje (passos_real, cada um ligado ao passo da IT e "Conforme")
    • Fluxograma AS IS em raias, amarrado aos passos de hoje.
    O TO BE fica livre para a Melhoria Contínua."""
    hoje, quando = A.agora()[:10], A.agora()
    passos_it, passos_real = [], []
    for p in estrutura["passos"]:
        dec = p["tipo"] == "decisao"
        desc = p["texto"] if dec else (p["texto"] + (". " + p["detalhe"] if p["detalhe"] else ""))
        regra = tx(p["detalhe"])[:1500] if dec else ""
        if dec:
            ramos = f"Sim → {_nome_alvo(p['sim'], estrutura)} · Não → {_nome_alvo(p['nao'], estrutura)}"
            regra = tx((regra + " · " if regra else "") + ramos)
        it = {"id": uid(), "num": tx(p.get("num"))[:6], "descricao": tx(desc)[:2000], "rotulo": p["texto"], "quem": p["quem"], "sistema": tx(p.get("sistema"))[:300], "regra": regra, "obs": ""}
        real = {"id": uid(), "num": tx(p.get("num"))[:6], "descricao": tx(desc)[:2000], "rotulo": p["texto"], "quem": p["quem"], "sistema": tx(p.get("sistema"))[:300], "dado": "",
                "fonte": "Documento / IT", "tempo_min": "", "vezes_mes": "", "it_ref": it["id"], "aderencia": "Conforme",
                "diferenca": "", "obs": regra, "autor": "Fluxo automático", "criado_em": quando, "data_obs": hoje,
                "estoque": efeito_estoque(p.get("estoque")), "registro": tx(p.get("registro"))[:200]}
        if dec:
            it["decisao"] = real["decisao"] = True
        passos_it.append(it); passos_real.append(real)
    F = montar_fluxo(passos_real, estrutura)
    cat = estrutura.get("catalogo") or {}
    for n in F["nos"]:   # [v9.7] processo pré-definido já ligado ao processo do catálogo (botão "Abrir este processo")
        m = re.search(r"PROC-\d{2,4}", n.get("texto") or "", re.I) if n["tipo"] == "subprocesso" else None
        if m and cat.get(m.group(0).upper()):
            n["proc"] = cat[m.group(0).upper()]
    F["organizar"] = True   # [v10.2] ao abrir o fluxograma, o editor organiza as linhas (conectores automáticos + alinhamento)
    nome = tx(estrutura["titulo"])[:120]
    montagem = {**(estrutura.get("montagem") or {}), "assinatura": assinatura(passos_real)}   # [v9.5] para saber se mexeram à mão depois
    return {"codigo": codigo, "montagem": montagem, "nome": nome, "area": tx(estrutura["area"]),
            "criticidade": "Média", "status": "Em levantamento",
            "it": {"codigo": f"IT-{codigo}", "titulo": nome, "versao": "1", "data": hoje, "link": "", "obs": "",
                   "regras": estrutura.get("regras", "")[:20000]},
            "passos_it": passos_it, "passos_real": passos_real,
            "levantamento": levantamento_valido(estrutura.get("levantamento")),
            "tobe": {"codigo": "", "versao": "", "objetivo": "", "regras": "", "fluxo": "", "passos": [], "pendencias": []},
            "fluxo": {"asis": F, "tobe": {"raias": [], "nos": [], "ligacoes": []}},
            "amarracao": {"asis": {"ativo": True, "espelho": espelho(passos_real, F)}, "tobe": {"ativo": True, "espelho": None}},
            "origem_agente": {"artigo_id": artigo_id, "pendencias": [], "por": {"nome": "Fluxo automático", "email": ""},
                              "em": quando, "leitura": estrutura.get("origem", "regras"), "area_gerada": tx(estrutura["area"])}}


CAMPOS_GERADOS = ("passos_it", "passos_real", "montagem")


def assinatura(passos_real: list) -> str:
    """[v9.5] Impressão digital do passo a passo montado: se mudar depois, alguém ajustou à mão (no Como é hoje ou no fluxograma)."""
    import hashlib
    base = [[tx(x.get(k)) for k in ("id", "descricao", "rotulo", "quem")] + [bool(x.get("decisao"))] for x in passos_real or [] if tx(x.get("descricao"))]
    return hashlib.sha1(json.dumps(base, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def _aplicar_gerado(d: dict, novo: dict, versao_it: Optional[int] = None) -> dict:
    """Coloca no processo d o que foi gerado do artigo (IT atual, como é feito hoje, fluxograma AS IS),
    mantendo o que é do processo: nome, área (setor dono), dono, código e link da IT."""
    area_antes, area_ia = tx(d.get("area")), tx(novo.get("area"))
    for k in CAMPOS_GERADOS:
        d[k] = novo[k]
    d["levantamento"] = novo.get("levantamento") or levantamento_valido({})   # [v8.9] refeito junto com os passos
    L = d["levantamento"]
    if not tx(d.get("gatilho")) and L.get("gatilho"):
        d["gatilho"] = L["gatilho"]
    if not tx(d.get("saidas")) and L.get("entrega"):
        d["saidas"] = L["entrega"]
    it = d["it"] = d.get("it") or {}
    for k in ("titulo", "data", "regras"):
        it[k] = novo["it"][k]
    it["codigo"] = tx(it.get("codigo")) or novo["it"]["codigo"]
    it["versao"] = str(versao_it) if versao_it else (tx(it.get("versao")) or "1")
    (d.__setitem__("fluxo", d.get("fluxo") or {}) or d["fluxo"])["asis"] = novo["fluxo"]["asis"]
    d.setdefault("amarracao", {})["asis"] = novo["amarracao"]["asis"]
    d["origem_agente"] = {**(d.get("origem_agente") or {}), **novo["origem_agente"]}
    if not area_antes:
        d["area"] = area_ia
    elif area_ia and norm(area_ia) != norm(area_antes):
        trocar_raia(d, area_ia, area_antes)   # o setor dono foi trocado à mão: a raia dele acompanha
    return d


def trocar_raia(d: dict, de: str, para: str) -> int:
    """Renomeia a raia/quem faz 'de' → 'para' no AS IS (passos de hoje, IT e fluxograma)."""
    n = 0
    for lista in (d.get("passos_real") or [], d.get("passos_it") or []):
        for x in lista:
            if norm(x.get("quem")) == norm(de):
                x["quem"] = para; n += 1
    F = (d.get("fluxo") or {}).get("asis") or {}
    existe = next((r for r in F.get("raias") or [] if norm(r.get("nome")) == norm(para)), None)
    for r in list(F.get("raias") or []):
        if norm(r.get("nome")) == norm(de):
            if existe:   # já há raia do setor novo: junta as duas
                for no in F.get("nos") or []:
                    if no.get("raia") == r["id"]:
                        no["raia"] = existe["id"]
                F["raias"] = [x for x in F["raias"] if x["id"] != r["id"]]
            else:
                r["nome"] = para
    esp = ((d.get("amarracao") or {}).get("asis") or {}).get("espelho")
    if esp:
        for info in list((esp.get("passos") or {}).values()) + list((esp.get("nos") or {}).values()):
            for k in ("quem", "raia"):
                if norm(info.get(k)) == norm(de):
                    info[k] = para
    return n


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


_RE_PERGUNTA_CURTA = re.compile(r"^\s*(o\s+que|quem|qual|quais|quando|onde|por\s*que|quanto|existe|tem\b|h[aá]\b|voc[eê]\b)", re.I)
MIN_PASSOS = 3


def nao_vira_fluxo(art: dict) -> str:
    """Motivo para um artigo NÃO virar processo ('' = vira). Pergunta/definição curta continua só no Agente."""
    if art.get("fluxo") is False:
        return "marcado para não virar fluxograma"
    itens = [p for p in (art.get("passos") or []) if tx(p)]
    linhas = [l for p in itens for l in str(p).splitlines() if tx(l)]
    if len(linhas) < MIN_PASSOS:
        return "curto demais para ser processo"
    if _RE_PERGUNTA_CURTA.match(tx(art.get("titulo"))) and len(linhas) < 6:
        return "é uma pergunta/definição, não um processo"
    return ""


def _proc(procs: list, pid: str) -> Optional[dict]:
    return next((r for r in procs if r.get("id") == pid), None)


def _tem_conteudo(d: dict) -> bool:
    return (any(tx(x.get("descricao")) for x in (d.get("passos_real") or []) + (d.get("passos_it") or []))
            or bool(((d.get("fluxo") or {}).get("asis") or {}).get("nos")))


def _registrar(art: dict, reg: dict, e: dict, acao: str):
    art["virou_processo"] = reg["id"]
    art.pop("sem_fluxo", None)
    A.P["gravar"](A.COL_ART, art["id"], art)
    A._historico({"nome": "Fluxo automático", "email": ""}, "virou fluxograma" if acao != "refez" else "refez o processo",
                 {"id": art["id"], "titulo": art.get("titulo"), "versao": art.get("versao", 1)},
                 f"{(reg.get('dados') or {}).get('codigo')} · {len(e['passos'])} passo(s) · leitura: {e.get('origem')}")
    A.sincronizar_processo(reg, "Fluxo automático")
    A.esquecer_cache()


def converter_artigo(art: dict, procs: Optional[list] = None, usar_ia: bool = True) -> dict:
    """Um artigo manual → processo no Fluxo interno (ou liga ao de mesmo nome). Idempotente.
    [v7.7] Artigo que já virou processo e foi editado → refaz o processo (IT, como é feito hoje e fluxograma)."""
    if not _eh_manual(art):
        return {"acao": "ignorado"}
    if not (A.H.get("criar_processo") and A.H.get("salvar_processo")):
        return {"acao": "sem_mapa"}
    procs = procs if procs is not None else (A.H.get("processos", lambda: [])() or [])
    if art.get("virou_processo"):
        if _proc(procs, art["virou_processo"]):
            return refazer(art, procs, usar_ia)
        if art.get("sem_fluxo"):
            return {"acao": "excluido"}
        art.pop("virou_processo", None)          # processo sumiu sem passar pela exclusão: pode nascer de novo
    if art.get("ativo") is False or art.get("sem_fluxo"):
        return {"acao": "ignorado"}
    motivo = nao_vira_fluxo(art)
    if motivo:
        return {"acao": "fica_no_agente", "motivo": motivo}
    texto = texto_do_artigo(art)
    e = estruturar(texto, tx(art.get("titulo")), tx(art.get("setor")), usar_ia)
    if tx(art.get("setor")):
        e["area"] = tx(art.get("setor"))
    if len(e["passos"]) < MIN_PASSOS:
        return {"acao": "fica_no_agente", "motivo": "poucos passos"}
    mesmo = next((r for r in procs if norm((r.get("dados") or {}).get("nome")) == norm(e["titulo"])), None)
    if mesmo:
        d = json.loads(json.dumps(mesmo.get("dados") or {}))
        if not _tem_conteudo(d) and not any(tx(x.get("descricao")) for x in ((d.get("tobe") or {}).get("passos") or [])):
            _aplicar_gerado(d, montar_dados(e, d.get("codigo") or _proximo_codigo(procs), art["id"]))
            res, reg = A.H["salvar_processo"](mesmo["id"], d, None, "Fluxo automático")
            reg = reg if res == "ok" and reg else mesmo
            acao = "preencheu"
        else:
            reg, acao = mesmo, "ligou"
    else:
        reg = A.H["criar_processo"](montar_dados(e, _proximo_codigo(procs), art["id"]), "Fluxo automático", None)
        procs.append(reg)
        acao = "criou"
    _registrar(art, reg, e, acao)
    return {"acao": acao, "processo_id": reg["id"], "codigo": (reg.get("dados") or {}).get("codigo"),
            "passos": len(e["passos"]), "leitura": e.get("origem")}


def refazer(art: dict, procs: Optional[list] = None, usar_ia: bool = True, etapa=None) -> dict:
    """O artigo que gerou o processo mudou (edição na ⚙️, ajuste de pendência, DE→PARA): refaz TUDO —
    IT atual (nova revisão), como é feito hoje e fluxograma AS IS. Área (setor dono), dono e nome continuam."""
    procs = procs if procs is not None else (A.H.get("processos", lambda: [])() or [])
    reg = _proc(procs, art.get("virou_processo") or "")
    if not reg:
        return {"acao": "sem_processo"}
    d = json.loads(json.dumps(reg.get("dados") or {}))
    if (d.get("origem_agente") or {}).get("artigo_id") != art["id"]:
        return {"acao": "ligado", "processo_id": reg["id"]}     # processo feito à mão: o artigo só aponta para ele
    texto = texto_do_artigo(art)
    if len(tx(texto)) < 10:
        return {"acao": "vazio"}
    area_orig = tx(art.get("setor")) or tx((d.get("origem_agente") or {}).get("area_gerada")) or tx(d.get("area"))
    e = estruturar(texto, tx(d.get("nome")) or tx(art.get("titulo")), area_orig, usar_ia, etapa)
    if tx(art.get("setor")):
        e["area"] = tx(art.get("setor"))
    if len(e["passos"]) < 1:
        return {"acao": "sem_passos"}
    if etapa:
        etapa("Desenhando o fluxograma e gravando o processo…")
    try:
        ver = int(re.sub(r"\D", "", str((d.get("it") or {}).get("versao") or "1")) or 1) + 1
    except ValueError:
        ver = 2
    if not _tem_conteudo(d):
        ver = 1   # [v9.6] processo que acabou de nascer (vazio): a 1ª montagem é a revisão 1
    _aplicar_gerado(d, montar_dados(e, d.get("codigo") or _proximo_codigo(procs), art["id"]), ver)
    res, novo = A.H["salvar_processo"](reg["id"], d, None, "Fluxo automático (artigo atualizado)")
    if res != "ok":
        return {"acao": "erro", "motivo": res}
    _registrar(art, novo or {**reg, "dados": d}, e, "refez")
    return {"acao": "refez", "processo_id": reg["id"], "codigo": d.get("codigo"), "passos": len(e["passos"]), "versao_it": ver}


def migrar_tobe_para_asis(procs: Optional[list] = None) -> int:
    """[v7.7] Processos criados sozinhos na v7.6 (ficaram só no TO BE): passam para o AS IS (Fluxo interno) e
    ganham a IT atual. Só mexe em quem veio do Fluxo automático e ainda não tem nada no AS IS."""
    procs = procs if procs is not None else (A.H.get("processos", lambda: [])() or [])
    n = 0
    for reg in procs:
        d = json.loads(json.dumps(reg.get("dados") or {}))
        oa = d.get("origem_agente") or {}
        tb = (d.get("tobe") or {}).get("passos") or []
        F_tb = (d.get("fluxo") or {}).get("tobe") or {}
        if (oa.get("por") or {}).get("nome") != "Fluxo automático" or _tem_conteudo(d) or not tb or not F_tb.get("nos"):
            continue
        hoje, quando = A.agora()[:10], A.agora()
        ids = {}
        passos_it, passos_real = [], []
        for x in tb:
            it = {"id": uid(), "descricao": x.get("descricao", ""), "rotulo": x.get("rotulo", ""), "quem": x.get("quem", ""),
                  "sistema": x.get("sistema", ""), "regra": x.get("regra", ""), "obs": ""}
            real = {"id": uid(), "descricao": x.get("descricao", ""), "rotulo": x.get("rotulo", ""), "quem": x.get("quem", ""),
                    "sistema": x.get("sistema", ""), "dado": "", "fonte": "Documento / IT", "tempo_min": "", "vezes_mes": "",
                    "it_ref": it["id"], "aderencia": "Conforme", "diferenca": "", "obs": x.get("regra", ""),
                    "autor": "Fluxo automático", "criado_em": quando, "data_obs": hoje}
            if x.get("decisao"):
                it["decisao"] = real["decisao"] = True
            ids[x.get("id")] = real["id"]
            passos_it.append(it); passos_real.append(real)
        F = json.loads(json.dumps(F_tb))
        for no in F.get("nos") or []:
            if no.get("passo") in ids:
                no["passo"] = ids[no["passo"]]
        d["passos_it"], d["passos_real"] = passos_it, passos_real
        it = d["it"] = d.get("it") or {}
        it.update(codigo=tx(it.get("codigo")) or f"IT-{d.get('codigo')}", titulo=tx(it.get("titulo")) or tx(d.get("nome")),
                  versao=tx(it.get("versao")) or "1", data=tx(it.get("data")) or hoje, regras=(d.get("tobe") or {}).get("regras", ""))
        (d.__setitem__("fluxo", d.get("fluxo") or {}) or d["fluxo"])["asis"] = F
        d["fluxo"]["tobe"] = {"raias": [], "nos": [], "ligacoes": []}
        d.setdefault("amarracao", {})["asis"] = {"ativo": True, "espelho": espelho(passos_real, F)}
        d["amarracao"]["tobe"] = {"ativo": True, "espelho": None}
        d["tobe"] = {**(d.get("tobe") or {}), "passos": [], "regras": ""}
        res, novo = A.H["salvar_processo"](reg["id"], d, None, "Fluxo automático (passou para o AS IS)")
        if res == "ok":
            A.sincronizar_processo(novo or {**reg, "dados": d}, "Fluxo automático")
            n += 1
    if n:
        A.esquecer_cache()
    return n


def converter_todos(usar_ia: bool = True, pausa: float = 0.0) -> dict:
    with _trava:
        if ESTADO["rodando"]:
            return {"ok": False, "motivo": "já está rodando"}
        ESTADO.update(rodando=True, erros=[], convertidos=0, ligados=0)
    try:
        procs = A.H.get("processos", lambda: [])() or []
        for a in A.artigos_salvos():
            if not _eh_manual(a) or a.get("ativo") is False or a.get("virou_processo") or a.get("sem_fluxo"):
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
            r = converter_artigo(fresco)
            ESTADO["ultimo"] = {"artigo": fresco.get("titulo"), **r}
        except Exception as e:  # noqa: BLE001
            ESTADO["erros"].append(f"{art.get('titulo')}: {type(e).__name__}: {str(e)[:160]}")
            print(f"[fluxo_auto] {art.get('titulo')}: {e}")
    threading.Thread(target=tarefa, daemon=True, name="fluxo-auto").start()


def _laco_inicial():
    """Depois que o servidor liga: converte o que já estava na base. Se falhar (ex.: cota do banco), tenta a cada 3 h."""
    time.sleep(int(os.environ.get("FLUXO_AUTO_ESPERA", "180")))
    try:
        ESTADO["migrados_asis"] = migrar_tobe_para_asis()
    except Exception as e:  # noqa: BLE001
        print(f"[fluxo_auto] migração para o AS IS falhou: {e}")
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


def refazer_por_id(artigo_id: str, sincrono: bool = True) -> dict:
    """Usado pelo agente.py (ajuste DE→PARA, pendência publicada): refaz o processo a partir do artigo de origem."""
    art = A.P["ler"](A.COL_ART, artigo_id)
    if not art:
        return {"acao": "sem_artigo"}
    if sincrono:
        return converter_artigo(art)
    ao_salvar_artigo(art)
    return {"acao": "em_andamento"}


def ligar(app, automatico: bool = True) -> None:
    app.include_router(router)
    A.H["refazer_do_artigo"] = refazer_por_id
    if ao_salvar_artigo not in A.GANCHOS_ARTIGO:
        A.GANCHOS_ARTIGO.append(ao_salvar_artigo)
    if automatico and os.environ.get("FLUXO_AUTO", "1") != "0":
        threading.Thread(target=_laco_inicial, daemon=True, name="fluxo-auto-inicial").start()
