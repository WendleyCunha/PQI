"""
raspagem.py — ROUTERKING · CONFIGURAÇÕES › RASPAGEM  [v8.7]

Copia, raspa, cola e fica atualizado — SÓ LEITURA nas duas pontas.

  CONCIERGE (portal.kingstarcolchoes.com.br › Operação › Cargas do dia)
    · Login com o usuário de serviço (e-mail + senha guardados aqui, ou CONCIERGE_EMAIL/CONCIERGE_SENHA no Render).
    · A cada N minutos (padrão 30) lê a página de cada dia e guarda a PROGRAMAÇÃO: carga, status
      (Aguardando · Atrasada · Embarcada · No chão + motivo), transportadora, placa, pedidos, NF, cliente,
      telefone, bairro/cidade.
    · Regra do Concierge: a carga com data de HOJE é entrega do próximo dia útil (amanhã ou segunda);
      a carga do dia útil ANTERIOR é a entrega de HOJE. Lemos as duas.
    · A mesma leitura alimenta as Ocorrências (carga "No chão" → reentrega), sem um 2º login.
    · Nunca grava nada no Concierge (só GET depois do login).

  SIMPLIROUTE (opcional — só se houver um token de API já existente)
    · A cada N minutos (padrão 10) lê as visitas do dia pela API oficial (GET /v1/routes/visits/paginated/).
    · NUNCA cria, altera ou apaga nada no SimpliRoute: só GET. Sem token, fica de fora.

  NO ROUTERKING
    · Ao vivo ganha o bloco "Programação do Concierge" (entregas de hoje e as da próxima saída), com o status
      da carga no Concierge, se ela já está no RouterKing (veio do Mapa) e o status da visita no SimpliRoute.
    · NADA do que vem daqui sobrescreve as cargas da Qualidade/RouterKing: o Mapa continua sendo a fonte da verdade.

Firestore (gasta pouco do plano grátis)
  qld_cadastros/rk_raspagem      configuração (senha e token ficam só no servidor — a tela nunca recebe)
  rk_programacao/<AAAA-MM-DD>    o que foi lido do Concierge naquele dia (substituído a cada leitura)
  rk_simpliroute/<AAAA-MM-DD>    visitas lidas do SimpliRoute (substituído a cada leitura)
"""
import http.cookiejar
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import qualidade as qld

MODULO_RK = "routerking"
ABA = "motoristas"           # a aba "Motoristas e app" virou "Configurações" (mesmo id: as permissões continuam valendo)
DOC_CFG = "rk_raspagem"
COL_PROG = "rk_programacao"
COL_SIMPLI = "rk_simpliroute"
COL_CARGAS_RK = "rk_cargas"     # [v8.8] carga do Concierge que virou carga do RouterKing (app, Ao vivo, transportadora)
DIAS_CARGAS = 10                # memória: cargas do Concierge dos últimos 10 dias
SIMPLI_API = (os.environ.get("SIMPLIROUTE_API") or "https://api.simpliroute.com").rstrip("/")

CFG_PADRAO = {
    "concierge": {"ligada": True, "url": "https://portal.kingstarcolchoes.com.br", "email": "", "senha": "", "filial": "01",
                  "min_raspar": 30},
    "simpliroute": {"ligada": True, "token": "", "min_puxar": 10},
}
ESTADO: dict = {"concierge": {"rodando": False, "ultima": "", "resultado": "", "erro": "", "proxima": ""},
                "simpliroute": {"rodando": False, "ultima": "", "resultado": "", "erro": "", "proxima": ""}}
MEM: dict = {"cfg": None, "prog": {}, "simpli": {}, "cargas": None, "end": None}
DOC_END = "rk_enderecos"   # [v8.30] endereço do CADASTRO do cliente no ERP (via Concierge), por código do cliente
TRAVA = threading.RLock()
_ACORDA = {"concierge": threading.Event(), "simpliroute": threading.Event()}
_LACOS = {"ligados": False}

api = APIRouter(prefix="/api/routerking/raspagem")


# ══════════════════════════════════════════════════════════════════════════
# Persistência (trocável nos testes)
# ══════════════════════════════════════════════════════════════════════════
def _fs_get(col: str, doc_id: str) -> Optional[dict]:
    return qld._fs_get(col, doc_id)


def _fs_set(col: str, doc_id: str, dados: dict) -> None:
    qld._fs_set(col, doc_id, dados)


def agora() -> str:
    return datetime.now().isoformat(timespec="seconds")


def hoje() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def cfg() -> dict:
    if MEM["cfg"] is None:
        d = _fs_get(qld.COL_CAD, DOC_CFG) or {}
        MEM["cfg"] = {k: {**v, **(d.get(k) or {})} for k, v in json.loads(json.dumps(CFG_PADRAO)).items()}
        MEM["cfg"]["atualizado_em"], MEM["cfg"]["atualizado_por"] = d.get("atualizado_em", ""), d.get("atualizado_por", "")
    return MEM["cfg"]


def _salvar_cfg(por: str) -> None:
    c = cfg()
    c["atualizado_em"], c["atualizado_por"] = agora(), por
    _fs_set(qld.COL_CAD, DOC_CFG, c)


def credenciais() -> tuple:
    """E-mail e senha do usuário de serviço: o que foi salvo nas Configurações; senão, o do Render."""
    c = cfg()["concierge"]
    return (c.get("email") or os.environ.get("CONCIERGE_EMAIL", "")).strip(), c.get("senha") or os.environ.get("CONCIERGE_SENHA", "")


def url_concierge() -> str:
    return (cfg()["concierge"].get("url") or os.environ.get("CONCIERGE_URL") or CFG_PADRAO["concierge"]["url"]).rstrip("/")


def token_simpli() -> str:
    return (cfg()["simpliroute"].get("token") or os.environ.get("SIMPLIROUTE_TOKEN", "")).strip()


# ══════════════════════════════════════════════════════════════════════════
# Datas: carga de hoje = entrega do próximo dia útil; carga do dia útil anterior = entrega de hoje
# ══════════════════════════════════════════════════════════════════════════
def dia_util_anterior(iso: str) -> str:
    d = date.fromisoformat(iso) - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.isoformat()


def dia_util_seguinte(iso: str) -> str:
    d = date.fromisoformat(iso) + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.isoformat()


def datas_para_ler(dia: Optional[str] = None) -> list:
    """Datas de CARGA no Concierge que interessam hoje: a de hoje (próxima saída) e a do dia útil anterior (na rua hoje)."""
    dia = dia or hoje()
    return [dia_util_anterior(dia), dia]


# ══════════════════════════════════════════════════════════════════════════
# CONCIERGE — leitura da página Cargas do dia
# ══════════════════════════════════════════════════════════════════════════
def _txt(h: str) -> str:
    import html as _h
    return re.sub(r"\s+", " ", _h.unescape(re.sub(r"<[^>]+>", " ", h or ""))).strip()


def _num(s) -> float:
    s = re.sub(r"[^\d,.-]", "", str(s or "")).replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return 0.0


STATUS_CONC = {"AGUARDANDO": "aguardando", "ATRASADA": "atrasada", "EMBARCADA": "embarcada", "NO CHAO": "no_chao"}


def ler_programacao(pagina: str, data_iso: str) -> list:
    """HTML de /operacao/cargas?data=… → lista de cargas com os pedidos (tudo o que a página mostra)."""
    cargas = []
    for b in re.split(r'(?=<div class="card" id="carga-)', pagina or ""):
        m = re.match(r'<div class="card" id="carga-(\d+)"', b)
        if not m:
            continue
        st = re.search(r'<span class="badge[^"]*">([^<]+)</span>', b)
        status_txt = _txt(st.group(1)) if st else ""
        mutos = [_txt(x) for x in re.findall(r'<span class="muted">(.*?)</span>', b, re.S)]
        cab = [x.strip() for x in (mutos[0].split("·") if mutos else [])]
        res = mutos[1] if len(mutos) > 1 else ""
        mot = re.search(r"Motivo:\s*(.*?)\s+—\s+(.*?),\s*(\d{2}/\d{2}\s+\d{2}:\d{2})", _txt(b))
        ret = re.search(r"(\d+)\s+retirada", _txt(b))
        import ocorrencias as oco
        peds = oco.linhas_pedidos(b)   # [v8.19] pelo nome das colunas (endereço completo, código do cliente e itens)
        cargas.append({
            "numero": m.group(1), "data_carga": data_iso, "data_entrega": dia_util_seguinte(data_iso),
            "status": STATUS_CONC.get(qld.sem(status_txt), qld.sem(status_txt).lower() or "aguardando"), "status_txt": status_txt,
            "hora": cab[0] if cab else "", "transportadora": cab[1] if len(cab) > 1 else "", "placa": qld.norm_placa(cab[2]) if len(cab) > 2 else "",
            "n_pedidos": int(_num((re.search(r"(\d+)\s+pedidos?", res) or [0, 0])[1])) if res else len(peds),
            "n_pontos": int(_num((re.search(r"(\d+)\s+pontos?", res) or [0, 0])[1])) if res else 0,
            "kg": _num((re.search(r"([\d.,]+)\s*kg", res) or [0, "0"])[1]) if res else 0,
            "valor": _num((re.search(r"R\$\s*([\d.,]+)", res) or [0, "0"])[1]) if res else 0,
            "retiradas": int(ret.group(1)) if ret else 0,
            "motivo": mot.group(1) if mot else "", "motivo_por": mot.group(2) if mot else "", "motivo_em": mot.group(3) if mot else "",
            "pedidos": peds})
    return cargas


# ══════════════════════════════════════════════════════════════════════════
# [v8.40] CHAVE GERAL das automações no Concierge (Segurança › Configurações) — começa DESLIGADA.
# Desligada, NADA do PQI entra no Concierge: raspagem das cargas, baixa automática do CX, Ocorrências,
# Conformidade do Fluxo interno… (tudo passa por sessao_concierge).
# ══════════════════════════════════════════════════════════════════════════
DOC_CHAVE = "concierge_chave_geral"
DESLIGADA = "as automações no Concierge estão DESLIGADAS (Segurança › Configurações › Automações no Concierge)"


def chave_geral() -> dict:
    m = MEM.get("chave")
    if m and time.time() - m[0] < 30:
        return m[1]
    try:
        d = _fs_get(qld.COL_CAD, DOC_CHAVE) or {}
    except Exception:   # noqa: BLE001 — sem banco = desligada (lado seguro)
        d = {}
    v = {"ligado": bool(d.get("ligado")), "em": d.get("em", ""), "por": d.get("por", "")}
    MEM["chave"] = (time.time(), v)
    return v


def concierge_liberado() -> bool:
    return chave_geral()["ligado"]


def mudar_chave_geral(ligado: bool, por: str) -> dict:
    v = {"ligado": bool(ligado), "em": agora(), "por": por}
    _fs_set(qld.COL_CAD, DOC_CHAVE, v)
    MEM["chave"] = (time.time(), v)
    if ligado:
        for ev in _ACORDA.values():
            ev.set()
    return v


def sessao_concierge():
    if not concierge_liberado():
        raise RuntimeError(DESLIGADA)
    email, senha = credenciais()
    if not (email and senha):
        raise RuntimeError("faltam o e-mail e a senha do usuário de serviço do Concierge")
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    op.addheaders = [("User-Agent", "PQI-RouterKing")]
    base = url_concierge()
    pagina = op.open(f"{base}/operacao/login", timeout=20).read().decode("utf-8", "replace")
    tok = re.search(r'name="_token"\s+value="([^"]+)"', pagina)
    corpo = urllib.parse.urlencode({"_token": tok.group(1) if tok else "", "email": email, "senha": senha}).encode()
    r = op.open(f"{base}/operacao/login/senha", data=corpo, timeout=20)
    if "/operacao/login" in r.geturl():
        raise RuntimeError("o Concierge recusou o login do usuário de serviço (confira e-mail e senha)")
    return op


def ler_dia(op, data_iso: str) -> tuple:
    filial = urllib.parse.quote(str(cfg()["concierge"].get("filial") or "01"))
    r = op.open(f"{url_concierge()}/operacao/cargas?data={data_iso}&filial={filial}", timeout=30)
    if "/operacao/login" in r.geturl():
        raise RuntimeError("a sessão do Concierge caiu no meio da leitura")
    pagina = r.read().decode("utf-8", "replace")
    return pagina, ler_programacao(pagina, data_iso)


def raspar_concierge(datas: Optional[list] = None, por: str = "Raspagem automática") -> dict:
    """Login → lê cada dia → guarda a programação → alimenta as Ocorrências (No chão). Só leitura no Concierge."""
    import ocorrencias as oco
    op = sessao_concierge()
    datas = datas or datas_para_ler()
    tot = {"dias": [], "cargas": 0, "pedidos": 0, "no_chao": 0, "ocorrencias_novas": 0}
    casos = []
    lidos = []
    for d in datas:
        pagina, cargas = ler_dia(op, d)
        # [v8.19] TRAVA DE SEGURANÇA: a tela diz que há pedidos e não conseguimos ler nenhum → o formato mudou.
        #   Não grava nada (os dados de antes ficam) e o erro aparece em Configurações › Raspagem.
        if cargas and not any(c["pedidos"] for c in cargas) and any(c.get("n_pedidos") for c in cargas):
            raise RuntimeError(f"a tela de Cargas do dia ({d}) mudou e nenhum pedido foi lido — os dados de antes foram mantidos")
        lidos.append((d, pagina, cargas))
    for d, pagina, cargas in lidos:
        doc = {"data_carga": d, "data_entrega": dia_util_seguinte(d), "lida_em": agora(), "por": por, "cargas": cargas}
        _fs_set(COL_PROG, d, doc)
        MEM["prog"][d] = doc
        casos += oco.ler_cargas_html(pagina, d)
        m = materializar(cargas, por)
        tot["novas"] = tot.get("novas", 0) + m["novas"]
        tot["dias"].append(d)
        tot["cargas"] += len(cargas)
        tot["pedidos"] += sum(len(c["pedidos"]) for c in cargas)
        tot["no_chao"] += sum(1 for c in cargas if c["status"] == "no_chao")
    if casos:
        r = oco.receber_casos(casos, "Coleta do Concierge")
        tot["ocorrencias_novas"] = r.get("criadas", 0)
    try:   # [v8.30] pedido sem rua/CEP na tela de Cargas ("rua e CEP no cadastro do cliente no ERP") → busca o cadastro
        tot["enderecos"] = completar_enderecos(op)
    except Exception as e:
        print(f"[raspagem] endereços do cadastro: {e}")
        tot["enderecos"] = 0
    try:   # [v8.14] data REAL combinada com o cliente (ticket do aviso no Concierge) — nunca derruba a raspagem
        tot["alinhadas"] = ler_alinhamentos(op)
    except Exception as e:
        print(f"[raspagem] alinhamentos: {e}")
        tot["alinhadas"] = 0
    return tot


# ══════════════════════════════════════════════════════════════════════════
# [v8.14] DATA COMBINADA — o aviso de "carga no chão" abre um ticket por pedido no Concierge.
#   No ticket (só LEITURA):
#     · "A nova data é 11/12/2026"                                → a data SUGERIDA no aviso
#     · cliente responde "Posso receber"                           → a sugerida vira COMBINADA (cliente aceitou)
#     · nota "Cliente escolheu a nova data 16/12/2026 pelo bot"    → COMBINADA (bot)
#     · nota da equipe "DATA COMBINADA: 18/12"                     → COMBINADA (equipe) — regra para quem atende
#     · cliente escolhe "Falar com a equipe" e ainda não há nota   → AGUARDANDO alinhamento
#   Vale o último acontecimento do ticket.
# ══════════════════════════════════════════════════════════════════════════
MAX_TICKETS = 120


def _texto_html(h: str) -> str:
    import html as _h
    h = re.sub(r"(?is)<(script|style|noscript|svg)\b.*?</\1>", " ", h)
    h = re.sub(r"(?i)<br\s*/?>|</(p|div|li|tr|h\d|section|article)>", "\n", h)
    t = _h.unescape(re.sub(r"<[^>]+>", " ", h))
    return "\n".join(" ".join(l.split()) for l in t.splitlines() if l.strip())


def _so_conversa(h: str) -> str:
    """Só o quadro "Conversa" do ticket (o resto da página — respostas prontas, menus — não conta)."""
    i = h.find('id="ks-card-conversa"')
    if i < 0:
        return h
    j = h.find('id="ks-card-responder"', i)
    return h[i:j if j > 0 else None]


def _data_br(txt: str, ref: Optional[str] = None) -> str:
    m = re.match(r"\s*(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?", str(txt or ""))
    if not m:
        return ""
    d, mes, a = int(m.group(1)), int(m.group(2)), m.group(3)
    base = date.fromisoformat(ref or hoje())
    try:
        if a:
            return date(int(a) + (2000 if len(a) == 2 else 0), mes, d).isoformat()
        x = date(base.year, mes, d)
        if x < base - timedelta(days=60):   # "05/01" lido em dezembro é do ano que vem
            x = date(base.year + 1, mes, d)
        return x.isoformat()
    except ValueError:
        return ""


def ler_alinhamento(texto: str, ref: Optional[str] = None) -> dict:
    """Texto do ticket → {status: combinada|aguardando|sugerida, data, origem, sugerida, em}."""
    t = texto or ""
    m = re.search(r"A nova data (?:é|e)\s*\*?(\d{1,2}/\d{1,2}/\d{2,4})", t, re.I)
    sug = _data_br(m.group(1), ref) if m else ""
    ev = []   # (posição, tipo, data)
    for m in re.finditer(r"\(cliente\)[^\n]*(?:\n[^\n]*){0,2}?\n\s*(Posso receber|Falar com a equipe)\s*(?:\n|$)", t, re.I):
        ev.append((m.start(), "aceite" if m.group(1).lower().startswith("posso") else "falar", sug))
    for m in re.finditer(r"escolheu a nova data (\d{1,2}/\d{1,2}/\d{2,4}) pelo bot", t, re.I):
        ev.append((m.start(), "bot", _data_br(m.group(1), ref)))
    for m in re.finditer(r"DATA\s+COMBINADA\s*[:\-]\s*(\d{1,2}/\d{1,2}(?:/\d{2,4})?)", t, re.I):
        ev.append((m.start(), "equipe", _data_br(m.group(1), ref)))
    ev.sort()
    if not ev:
        return {"status": "sugerida", "data": sug, "origem": "", "sugerida": sug}
    _, tipo, dt = ev[-1]
    if tipo == "falar":
        return {"status": "aguardando", "data": "", "origem": "cliente pediu para falar com a equipe", "sugerida": sug}
    if not dt:
        return {"status": "sugerida", "data": sug, "origem": "", "sugerida": sug}
    origem = {"aceite": "cliente aceitou a data do aviso", "bot": "cliente escolheu pelo bot", "equipe": "combinada pela equipe (nota DATA COMBINADA)"}[tipo]
    return {"status": "combinada", "data": dt, "origem": origem, "sugerida": sug}


def _tickets_da_carga(op, data_carga: str, numero: str) -> dict:
    """Tela "Avisar clientes desta carga" → {pedido: ticket}."""
    r = op.open(f"{url_concierge()}/operacao/cargas/avisar?data={data_carga}&carga={urllib.parse.quote(numero)}", timeout=30)
    if "/operacao/login" in r.geturl():
        raise RuntimeError("a sessão do Concierge caiu")
    h = r.read().decode("utf-8", "replace")
    out = {}
    for tr in re.findall(r"(?is)<tr\b.*?</tr>", h):
        tk = re.search(r"/operacao/caixa/(\d+)", tr)
        ped = re.search(r"<td[^>]*>\s*(?:<[^>]+>\s*)*(\d{5,8})\s*<", tr)
        if tk and ped:
            out[ped.group(1)] = tk.group(1)
    return out


class TicketEncerrado(RuntimeError):
    pass


def _form_ticket(h: str, acao: str) -> Optional[tuple]:
    """Acha o <form> do ticket cuja action termina em /<acao>: (action, _token)."""
    for f in re.findall(r"(?is)<form\b[^>]*>.*?</form>", h):
        a = re.search(r'action="([^"]*/' + acao + r')"', f)
        if a:
            tok = re.search(r'name="_token"\s+value="([^"]+)"', f)
            return _html_unesc(a.group(1)), tok.group(1) if tok else ""
    return None


def _html_unesc(x: str) -> str:
    import html as _h
    return _h.unescape(x)


def ticket_do_pedido(op, carga: str, pedido: str, datas: list) -> str:
    for d in dict.fromkeys(x for x in datas if x):
        try:
            tk = _tickets_da_carga(op, d, carga).get(str(pedido))
        except Exception:
            tk = None
        if tk:
            return tk
    return ""


def nota_concierge(ticket: str, texto: str, reabrir: bool = False, op=None) -> dict:
    """[v8.26] Grava NOTA INTERNA no ticket do Concierge usando o formulário que já existe lá
    (Responder › 🔒 Nota interna: POST /operacao/caixa/<id>/responder com publica=0). O cliente NÃO vê.
    Ticket encerrado não tem o formulário: só reabre (botão Reabrir do próprio Concierge) se reabrir=True."""
    op = op or sessao_concierge()
    base = url_concierge()
    url = f"{base}/operacao/caixa/{urllib.parse.quote(str(ticket))}?modal=1"
    h = op.open(url, timeout=30).read().decode("utf-8", "replace")
    f = _form_ticket(h, "responder")
    reaberto = False
    if not f:
        rf = _form_ticket(h, "reabrir")
        if not rf:
            raise RuntimeError(f"não achei o formulário de resposta do ticket #{ticket} no Concierge")
        if not reabrir:
            raise TicketEncerrado(f"o ticket #{ticket} está encerrado no Concierge")
        acao, tok = rf
        op.open(acao if acao.startswith("http") else base + acao, data=urllib.parse.urlencode({"_token": tok}).encode(), timeout=30)
        reaberto = True
        h = op.open(url, timeout=30).read().decode("utf-8", "replace")
        f = _form_ticket(h, "responder")
        if not f:
            raise RuntimeError(f"reabri o ticket #{ticket}, mas o formulário de resposta não apareceu")
    acao, tok = f
    r = op.open(acao if acao.startswith("http") else base + acao,
                data=urllib.parse.urlencode({"_token": tok, "publica": "0", "macro_id": "", "texto": texto}).encode(), timeout=30)
    if "/operacao/login" in r.geturl():
        raise RuntimeError("a sessão do Concierge caiu ao gravar a nota")
    # confere: a nota aparece na conversa do ticket
    h2 = op.open(url, timeout=30).read().decode("utf-8", "replace")
    limpa = lambda x: " ".join(re.sub(r"[*_~]", "", x).split()).lower()
    trecho = limpa(texto)[:40]
    conferido = bool(trecho) and trecho in limpa(_texto_html(_so_conversa(h2)))
    res = {"ok": True, "ticket": str(ticket), "reaberto": reaberto, "conferido": conferido, "reconcluido": False, "aviso": ""}
    if reaberto:   # [v8.28] estava encerrado: grava e CONCLUI de novo, com a mesma tabulação
        try:
            res["reconcluido"] = concluir_ticket(op, ticket, h2)
        except Exception as e:
            res["aviso"] = f"a nota foi gravada, mas não consegui concluir o ticket #{ticket} de novo ({e}) — conclua no Concierge"
    return res


def concluir_ticket(op, ticket: str, h: str) -> bool:
    """Botão Concluir do próprio Concierge (form ks-tab-form → /concluir), mantendo motivo/submotivo e a etapa atual."""
    base = url_concierge()
    i = h.find('id="ks-tab-form"')
    if i < 0:
        raise RuntimeError("não achei o botão Concluir")
    a, j = h.rfind("<form", 0, i), h.find("</form>", i)
    f = h[a:j]
    acao = re.search(r'action="([^"]*/concluir)"', f)
    tok = re.search(r'name="_token"\s+value="([^"]+)"', f)
    mot = re.search(r'(?is)<select[^>]*name="problema"[^>]*>', f)
    if not acao or not tok:
        raise RuntimeError("formulário de conclusão diferente do esperado")
    if mot and "disabled" not in mot.group(0):
        raise RuntimeError("o ticket não tem tabulação (motivo/submotivo)")
    etapa = re.search(r"atual:\s*([^<]+?)\s*</span>", f)
    dados = {"_token": tok.group(1), "etapa": _html_unesc(etapa.group(1)).strip() if etapa else ""}
    if 'name="sem_resposta_motivo"' in f:
        dados["sem_resposta_motivo"] = "Registro do PQI (nota interna) em atendimento já concluído"
    u = _html_unesc(acao.group(1))
    op.open(u if u.startswith("http") else base + u, data=urllib.parse.urlencode(dados).encode(), timeout=30)
    h3 = op.open(f"{base}/operacao/caixa/{urllib.parse.quote(str(ticket))}?modal=1", timeout=30).read().decode("utf-8", "replace")
    if not _form_ticket(h3, "reabrir"):
        raise RuntimeError("o Concierge não confirmou a conclusão")
    return True


# ══════════════════════════════════════════════════════════════════════════
# [v8.30] ENDEREÇO DO CADASTRO — a tela de Cargas do dia traz rua e CEP só de parte dos pedidos; o resto diz
#   "rua e CEP no cadastro do cliente no ERP". Busca no Concierge (só LEITURA):
#     Buscar cliente (por pedido) → um atendimento do cliente → "ver cadastro no ERP" (/operacao/caixa/<id>/cadastro)
#   Guarda por código do cliente (não repete a busca). Limite por rodada para não pesar no Concierge/Protheus.
# ══════════════════════════════════════════════════════════════════════════
MAX_CADASTROS = 120
REFAZER_SEM_DIAS = 2


def enderecos() -> dict:
    if MEM["end"] is None:
        MEM["end"] = (_fs_get(qld.COL_CAD, DOC_END) or {}).get("por_cliente") or {}
    return MEM["end"]


def _salvar_enderecos() -> None:
    _fs_set(qld.COL_CAD, DOC_END, {"por_cliente": enderecos(), "em": agora()})


def ler_endereco_cadastro(txt: str) -> dict:
    """'Rua da Fonte, 139 · Jardim Bela Vista · SANTO ANDRE - SP · CEP 09040-270' → partes."""
    partes = [x.strip() for x in str(txt or "").split("·") if x.strip()]
    cep = next((re.search(r"\d{5}-?\d{3}", x).group(0) for x in partes if re.search(r"CEP\s*\d{5}-?\d{3}", x, re.I)), "")
    resto = [x for x in partes if not re.search(r"CEP\s*\d", x, re.I)]
    cid = next((x for x in reversed(resto) if re.search(r"\s-\s?[A-Z]{2}$|/[A-Z]{2}$", x)), "")
    rua = resto[0] if resto and resto[0] != cid else ""
    bairro = next((x for x in resto[1:] if x != cid), "")
    if cep and len(re.sub(r"\D", "", cep)) == 8:
        d = re.sub(r"\D", "", cep); cep = f"{d[:5]}-{d[5:]}"
    return {"endereco": rua, "bairro": bairro, "cidade": re.sub(r"\s*-\s*", "/", cid), "cep": cep, "completo": str(txt or "").strip()}


def cadastro_do_pedido(op, pedido: str) -> Optional[dict]:
    base = url_concierge()
    h = op.open(f"{base}/operacao/cliente", timeout=30).read().decode("utf-8", "replace")
    f = re.search(r'(?is)<form[^>]*action="[^"]*/operacao/cliente/buscar"[^>]*>.*?</form>', h)
    tok = re.search(r'name="_token"\s+value="([^"]+)"', f.group(0) if f else h)
    r = op.open(f"{base}/operacao/cliente/buscar", data=urllib.parse.urlencode({"_token": tok.group(1) if tok else "", "busca": str(pedido), "tipo": "pedido"}).encode(), timeout=40)
    if "/operacao/login" in r.geturl():
        raise RuntimeError("a sessão do Concierge caiu")
    h = r.read().decode("utf-8", "replace")
    if "Busca indisponível no momento" in h:
        raise RuntimeError("busca do Concierge indisponível (WS do Protheus)")
    tickets = list(dict.fromkeys(re.findall(r"/operacao/caixa/(\d+)", h)))
    for tk in tickets[:3]:
        try:
            j = json.loads(op.open(urllib.request.Request(f"{base}/operacao/caixa/{tk}/cadastro", headers={"Accept": "application/json"}), timeout=40).read().decode("utf-8", "replace"))
        except Exception:
            continue
        cad = (j or {}).get("cadastro") or {}
        if cad.get("endereco"):
            return {**ler_endereco_cadastro(cad["endereco"]), "ticket": tk}
    return None


def completar_enderecos(op, limite: int = MAX_CADASTROS) -> int:
    import motorista as mtr
    feitos, buscas, mudou_cache = 0, 0, False
    hoje_d = date.fromisoformat(hoje())
    with mtr.TRAVA:
        cargas = [c for c in cargas_rk().values() if (c.get("data_iso") or "") >= dia_util_anterior(hoje())]
    for c in cargas:
        alvo = []
        for p in c.get("pedidos") or []:
            if p.get("endereco") and p.get("cep"):
                continue
            cod = str(p.get("cliente") or "").strip()
            alvo.append((p.get("pv"), cod))
        if not alvo:
            continue
        achados = {}
        for pv, cod in alvo:
            e = enderecos().get(cod) if cod else None
            if e and e.get("sem") and (hoje_d - date.fromisoformat(e.get("em", "2000-01-01")[:10])).days < REFAZER_SEM_DIAS:
                continue
            if not e or e.get("sem"):
                if buscas >= limite:
                    continue
                buscas += 1
                try:
                    e = cadastro_do_pedido(op, pv)
                except RuntimeError as x:
                    if "indisponível" in str(x):
                        return feitos
                    raise
                except Exception as x:
                    print(f"[raspagem] cadastro do pedido {pv}: {x}")
                    continue
                if cod:
                    enderecos()[cod] = {**e, "em": agora()} if e else {"sem": True, "em": agora()}
                    mudou_cache = True
                if not e:
                    continue
            if e and not e.get("sem"):
                achados[str(pv)] = e
        if not achados:
            continue
        with mtr.TRAVA:
            cc = cargas_rk().get(c["numero"])
            if not cc:
                continue
            geo = (cc.get("rua") or {}).get("geo") or {}
            for p in cc.get("pedidos") or []:
                e = achados.get(str(p.get("pv")))
                if not e or (p.get("endereco") and p.get("cep")):
                    continue
                p["endereco"] = e["endereco"] or p.get("endereco") or ""
                p["cep"] = e["cep"] or p.get("cep") or ""
                p["bairro"] = p.get("bairro") or e["bairro"]
                p["cidade"] = p.get("cidade") or e["cidade"]
                p["end_fonte"] = "cadastro"
                k = mtr.chave_pv(p.get("pv"))
                if k in geo and geo[k].get("fonte") not in ("endereço", "endereco"):
                    geo.pop(k, None)   # o ponto era aproximado (bairro/CEP/falhou): localiza de novo pela rua
                feitos += 1
            gravar_carga(cc)
            try:
                mtr.pedir_geo(cc)
            except Exception:
                pass
    if mudou_cache:
        _salvar_enderecos()
    return feitos


def ler_alinhamentos(op) -> int:
    """Para cada ocorrência ABERTA vinda do Ativo (carga no chão): lê o ticket do aviso e aplica a data combinada."""
    import ocorrencias as oco
    with oco.TRAVA:
        abertas = [o for o in oco.ocs().values() if o.get("origem") == "ativo" and o.get("status") in oco.ABERTOS and o.get("carga")]
    if not abertas:
        return 0
    por_carga: dict = {}
    for o in abertas:
        dc = (str(o.get("chave") or "").split(":") + [""] * 4)[3]   # ativo:<carga>:<pedido>:<dia do aviso>
        por_carga.setdefault((o["carga"], dc), []).append(o)
    lidos, mudou = 0, 0
    for (carga, dc), lista in por_carga.items():
        if lidos >= MAX_TICKETS or not dc:
            continue
        # a tela do aviso abre pela DATA DA CARGA (a chave guarda o dia do aviso): tenta a da carga, depois as vizinhas
        datas_c = [x for x in [(cargas_rk().get(carga) or {}).get("data_iso"), dc, dia_util_anterior(dc)] if x]
        tks = {}
        for dtc in dict.fromkeys(datas_c):
            try:
                tks = _tickets_da_carga(op, dtc, carga)
            except Exception as e:
                print(f"[raspagem] aviso da carga {carga} ({dtc}): {e}")
                continue
            if tks:
                break
        for o in lista:
            tk = tks.get(str(o.get("pedido")))
            if not tk or lidos >= MAX_TICKETS:
                continue
            try:
                r = op.open(f"{url_concierge()}/operacao/caixa/{tk}?modal=1", timeout=30)
                lidos += 1
                al = ler_alinhamento(_texto_html(_so_conversa(r.read().decode("utf-8", "replace"))))
            except Exception as e:
                print(f"[raspagem] ticket {tk}: {e}")
                continue
            if oco.aplicar_alinhamento(o["id"], {**al, "ticket": tk}):
                mudou += 1
    return mudou


# ══════════════════════════════════════════════════════════════════════════
# [v8.8] BASE DO ROUTERKING = Ativo › Cargas do dia
#   Cada carga lida vira uma carga do RouterKing (rk_cargas/<numero>) no MESMO formato das cargas da Qualidade,
#   para o app do motorista, o Ao vivo, o histórico e o portal da transportadora funcionarem igual.
#   A raspagem atualiza só o que vem do Concierge (status, pedidos, transportadora, placa); o que acontece na
#   rua (rua.*), a placa/motorista que a transportadora ou o PQI ajustaram e o histórico nunca são apagados.
#   Se a mesma carga existir na Qualidade (Mapa importado), a da Qualidade manda (é mais completa).
# ══════════════════════════════════════════════════════════════════════════
def cargas_rk() -> dict:
    if MEM["cargas"] is None:
        desde = (date.fromisoformat(hoje()) - timedelta(days=DIAS_CARGAS)).isoformat()
        try:
            docs = qld._fs_periodo(COL_CARGAS_RK, "data_iso", desde, "9999-12-31")
        except Exception as e:   # sem banco (teste/arranque): começa vazio, a raspagem enche
            print(f"[raspagem] cargas do RouterKing: {e}")
            docs = []
        MEM["cargas"] = {c["numero"]: c for c in docs if c and c.get("numero")}
    return MEM["cargas"]


VERSAO = [0]


def gravar_carga(c: dict) -> None:
    VERSAO[0] += 1
    c["atualizado_em"] = agora()
    _fs_set(COL_CARGAS_RK, c["numero"], c)
    cargas_rk()[c["numero"]] = c


def _ped_rk(p: dict, antigo: Optional[dict]) -> dict:
    base = dict(antigo or {})
    base.update({"seq": p.get("seq"), "pv": p.get("pedido"), "nf": p.get("nf"), "nome": p.get("cliente"), "telefone": p.get("telefone")})
    for k in ("bairro", "cidade"):   # [v8.30] não apaga o que veio do cadastro
        if p.get(k) or not base.get(k):
            base[k] = p.get(k)
    # [v8.19] o que a tela nova traz: endereço de entrega, CEP, código do cliente e os itens (só preenche, nunca apaga)
    if p.get("endereco"):
        base["endereco"] = p["endereco"]
    if p.get("cep"):
        base["cep"] = p["cep"]
    if p.get("cod_cliente"):
        base["cliente"] = p["cod_cliente"] + (f"/{p['loja']}" if p.get("loja") else "")
    if p.get("itens"):
        base["entregar"] = [{"desc": i["desc"], "qtd": i["qtd"]} for i in p["itens"]]
    base.setdefault("cliente", "")
    base.setdefault("entregar", [])
    base.setdefault("col2", [])
    base.setdefault("obs", [])
    return base


def materializar(cargas: list, por: str = "Raspagem do Concierge") -> dict:
    """Programação lida → cargas do RouterKing (cria as novas; atualiza as existentes sem apagar o que foi feito)."""
    novas = mudadas = 0
    with TRAVA:
        memo = cargas_rk()
        for cc in cargas:
            num = str(cc.get("numero") or "")
            if not num:
                continue
            c = memo.get(num)
            antes = json.dumps(c, sort_keys=True, default=str) if c else ""
            if not c:
                c = {"numero": num, "fonte": "concierge", "status": "validada", "historico": [], "rua": {},
                     "criado_em": agora(), "criado_por": por}
                novas += 1
            antigos = {qld.num_chave(p.get("pv")): p for p in c.get("pedidos") or []}
            c.update({"data_iso": cc.get("data_carga"), "data_mapa": cc.get("data_carga"), "data_entrega": cc.get("data_entrega"),
                      "transportadora": cc.get("transportadora") or c.get("transportadora", ""),
                      "pedidos": [_ped_rk(p, antigos.get(qld.num_chave(p.get("pedido")))) for p in cc.get("pedidos") or []]
                      if cc.get("pedidos") or not (c or {}).get("pedidos") else c["pedidos"],   # [v8.19] leitura vazia não apaga
                      "conc": {k: cc.get(k) for k in ("status", "status_txt", "hora", "n_pedidos", "n_pontos", "kg", "valor", "retiradas",
                                                      "motivo", "motivo_por", "motivo_em")}})
            if not c.get("placa_editada"):
                c["placa"] = cc.get("placa") or c.get("placa", "")
                c["placa_concierge"] = cc.get("placa") or ""
            else:
                c["placa_concierge"] = cc.get("placa") or ""
            if json.dumps(c, sort_keys=True, default=str) != antes:
                if antes:
                    mudadas += 1
                c["lido_em"] = agora()
                gravar_carga(c)
    return {"novas": novas, "atualizadas": mudadas}


def programacao(data_carga: str) -> Optional[dict]:
    if data_carga not in MEM["prog"]:
        MEM["prog"][data_carga] = _fs_get(COL_PROG, data_carga)
    return MEM["prog"][data_carga]


# ══════════════════════════════════════════════════════════════════════════
# SIMPLIROUTE — só GET pela API oficial (sem token, fica de fora)
# ══════════════════════════════════════════════════════════════════════════
def _simpli_get(caminho: str, token: str) -> dict:
    req = urllib.request.Request(caminho if caminho.startswith("http") else SIMPLI_API + caminho, method="GET",
                                 headers={"Authorization": f"Token {token}", "Accept": "application/json",
                                          "User-Agent": "PQI-RouterKing/leitura"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def _chaves_visita(v: dict) -> set:
    """Pedido / NF que a visita carrega (reference, title, notas) → para casar com o Concierge."""
    alvo = " ".join(str(v.get(k) or "") for k in ("reference", "title", "notes", "contact_name"))
    return {qld.num_chave(x) for x in re.findall(r"\d{5,9}", alvo)}


def puxar_simpli(dia: Optional[str] = None) -> dict:
    tok = token_simpli()
    if not tok:
        raise RuntimeError("sem token da API do SimpliRoute — fica de fora")
    dia = dia or hoje()
    url = f"/v1/routes/visits/paginated/?planned_date={dia}&page_size=500"
    visitas, paginas = [], 0
    while url and paginas < 20:
        j = _simpli_get(url, tok)
        visitas += j.get("results") or []
        url, paginas = j.get("next"), paginas + 1
    enx = [{"id": v.get("id"), "reference": str(v.get("reference") or ""), "title": str(v.get("title") or ""),
            "status": str(v.get("status") or ""), "checkout_time": v.get("checkout_time") or "", "vehicle": v.get("vehicle"),
            "address": str(v.get("address") or "")[:200], "lat": v.get("latitude"), "lng": v.get("longitude"),
            "comentario": str(v.get("checkout_comment") or "")[:300],
            "chaves": sorted(_chaves_visita(v))} for v in visitas]
    doc = {"dia": dia, "lida_em": agora(), "visitas": enx}
    _fs_set(COL_SIMPLI, dia, doc)
    MEM["simpli"][dia] = doc
    cont: dict = {}
    for v in enx:
        cont[v["status"]] = cont.get(v["status"], 0) + 1
    return {"dia": dia, "visitas": len(enx), "por_status": cont}


def simpli_do_dia(dia: str) -> dict:
    if dia not in MEM["simpli"]:
        MEM["simpli"][dia] = _fs_get(COL_SIMPLI, dia)
    doc = MEM["simpli"][dia] or {}
    cache = MEM.setdefault("simpli_idx", {}).get(dia)
    if cache and cache["lida_em"] == doc.get("lida_em", ""):
        return cache
    idx, por_cli = {}, {}
    for v in doc.get("visitas") or []:
        for k in v.get("chaves") or []:
            idx[k] = v
        t = titulo_simpli(v.get("title"))
        if t["carga"] and t["nome"]:
            por_cli.setdefault((t["carga"], _chave_nome(t["nome"])), []).append(v)
    out = {"lida_em": doc.get("lida_em", ""), "idx": idx, "por_cli": por_cli}
    MEM["simpli_idx"][dia] = out
    return out


# [v8.10] A visita do SimpliRoute vem como "PLACA|CARGA|CÓDIGO DO CLIENTE|NOME" + endereço completo
#   ("RUA X, 12,03021000,Bairro,Cidade,UF"). Não traz o número do pedido: casa pela CARGA + NOME do cliente.
#   Só LEITURA: serve para mostrar o andamento enquanto o app do motorista não é usado (o app manda).
def _nome(x) -> str:
    import unicodedata
    t = unicodedata.normalize("NFKD", str(x or "")).encode("ascii", "ignore").decode().upper()
    return " ".join(re.sub(r"[^A-Z0-9 ]+", " ", t).split())


def _chave_nome(n: str) -> str:
    """O SimpliRoute perde o E de 'AE' (RAFAEL → RAFAL, MORAES → MORAS): compara sem ele."""
    return _nome(n).replace("AE", "A")


def titulo_simpli(t) -> dict:
    partes = [x.strip() for x in str(t or "").split("|")]
    if len(partes) < 4:
        return {"placa": "", "carga": "", "cod": "", "nome": ""}
    return {"placa": partes[0], "carga": re.sub(r"\D", "", partes[1]).zfill(6) if re.sub(r"\D", "", partes[1]) else "",
            "cod": partes[2], "nome": _nome("|".join(partes[3:]))}


def endereco_simpli(a) -> dict:
    """'RUA CATUMBI, 1213,03021000,Catumbi,Sao Paulo,SP' → rua, número, CEP, bairro, cidade, UF (o que der)."""
    a = str(a or "").strip()
    m = re.search(r"^(.*?),\s*([^,]*?)\s*,\s*(\d{8})\s*,(.*)$", a)
    if not m:
        return {"endereco": a, "cep": "", "bairro": "", "cidade": ""}
    resto = [x.strip() for x in m.group(4).split(",")]
    cep = m.group(3)
    return {"endereco": f"{m.group(1).strip()}, {m.group(2).strip()}".strip(", "), "cep": f"{cep[:5]}-{cep[5:]}",
            "bairro": resto[0] if resto else "", "cidade": "/".join(x for x in resto[1:3] if x)}


def _hora_local(x) -> str:
    """Hora do checkout do SimpliRoute (pode vir em UTC, com Z ou fuso) → hora de Brasília, sem fuso."""
    t = str(x or "").strip()
    if not t:
        return ""
    try:
        d = datetime.fromisoformat(t.replace("Z", "+00:00").replace(" ", "T", 1))
    except ValueError:
        return t[:19]
    if d.tzinfo:
        from datetime import timezone
        d = d.astimezone(timezone(timedelta(hours=-3))).replace(tzinfo=None)
    return d.isoformat(timespec="seconds")


DESF_SIMPLI = {"completed": "entregue", "failed": "retorno", "partial": "parcial"}


def visita_do_pedido(c: dict, p: dict) -> Optional[dict]:
    """O que o SimpliRoute diz deste cliente na carga (ou None)."""
    try:
        dia = c.get("data_entrega") or dia_util_seguinte(c.get("data_iso") or hoje())
        s = simpli_do_dia(dia)
    except Exception:
        return None
    num = re.sub(r"\D", "", str(c.get("numero") or "")).zfill(6)
    nome = _chave_nome(p.get("nome") or p.get("cliente"))
    memo = s.setdefault("memo", {})   # [v8.15] a mesma leitura do SimpliRoute não é recalculada a cada consulta
    if (num, nome) in memo:
        return memo[(num, nome)]
    r = _visita(s, num, nome)
    memo[(num, nome)] = r
    return r


def _visita(s: dict, num: str, nome: str) -> Optional[dict]:
    vs = s["por_cli"].get((num, nome))
    if not vs and nome:   # nome com letra trocada/abreviado: o mais parecido NA MESMA CARGA, se for claro
        import difflib
        cand = sorted(((difflib.SequenceMatcher(None, nome, k[1]).ratio(), k) for k in s["por_cli"] if k[0] == num), reverse=True)
        if cand and cand[0][0] >= 0.86 and (len(cand) == 1 or cand[0][0] - cand[1][0] >= 0.08):
            vs = s["por_cli"][cand[0][1]]
        else:   # nome abreviado de um lado ("JOSE CARDOSO" × "JOSE CARDOSO SILVA"): só se for único na carga
            pre = [k for _, k in cand if k[1].startswith(nome + " ") or nome.startswith(k[1] + " ")]
            vs = s["por_cli"][pre[0]] if len(pre) == 1 else None
    if not vs:
        return None
    st = {v.get("status") for v in vs}
    if st == {"completed"}:
        desf = "entregue"
    elif "partial" in st or ("completed" in st and "failed" in st):
        desf = "parcial"
    elif st <= {"failed", "canceled"} and "failed" in st:
        desf = "retorno"
    else:
        desf = ""
    feitas = [v for v in vs if v.get("checkout_time")]
    ult = max(feitas, key=lambda v: str(v.get("checkout_time"))) if feitas else vs[0]
    t = titulo_simpli(vs[0].get("title"))
    return {"desfecho": desf, "status": ",".join(sorted(x for x in st if x)), "em": _hora_local(ult.get("checkout_time")),
            "motivo": ult.get("comentario") or "", "cod_cliente": t["cod"], "visitas": len(vs),
            "lat": vs[0].get("lat"), "lng": vs[0].get("lng"), **endereco_simpli(vs[0].get("address"))}


# ══════════════════════════════════════════════════════════════════════════
# Laços automáticos (Concierge a cada 30 min · SimpliRoute a cada 10 min — ajustáveis)
# ══════════════════════════════════════════════════════════════════════════
def _rodar(qual: str) -> None:
    est = ESTADO[qual]
    est["rodando"] = True
    try:
        if qual == "concierge":
            r = raspar_concierge()
            est.update(resultado=f"{r['cargas']} carga(s) · {r['pedidos']} pedido(s) · {r['no_chao']} no chão · "
                                 f"{r['ocorrencias_novas']} ocorrência(s) nova(s)"
                                 + (f" · {r['enderecos']} endereço(s) do cadastro" if r.get("enderecos") else ""), erro="")
        else:
            r = puxar_simpli()
            est.update(resultado=f"{r['visitas']} visita(s) · " + ", ".join(f"{k or '—'} {n}" for k, n in r["por_status"].items()), erro="")
    except Exception as e:   # nunca derruba o PQI; o erro aparece em Configurações
        est["erro"] = f"{str(e)[:240]}" if isinstance(e, RuntimeError) else f"{e.__class__.__name__}: {str(e)[:200]}"
    finally:
        est["ultima"], est["rodando"] = agora(), False


def _pode(qual: str) -> bool:
    c = cfg()[qual]
    if not c.get("ligada"):
        return False
    if qual == "concierge" and not concierge_liberado():
        return False
    return all(credenciais()) if qual == "concierge" else bool(token_simpli())


def _laco(qual: str, chave_min: str) -> None:
    time.sleep(20)   # deixa o PQI subir primeiro
    while True:
        minutos = max(5, int(cfg()[qual].get(chave_min) or CFG_PADRAO[qual][chave_min]))
        if _pode(qual):
            _rodar(qual)
        ESTADO[qual]["proxima"] = (datetime.now() + timedelta(minutes=minutos)).isoformat(timespec="seconds")
        _ACORDA[qual].wait(minutos * 60)
        _ACORDA[qual].clear()


def iniciar() -> None:
    if _LACOS["ligados"] or os.environ.get("RK_RASPAGEM_DESLIGADA"):
        return
    _LACOS["ligados"] = True
    threading.Thread(target=_laco, args=("concierge", "min_raspar"), daemon=True, name="rk-raspagem-concierge").start()
    threading.Thread(target=_laco, args=("simpliroute", "min_puxar"), daemon=True, name="rk-raspagem-simpli").start()


def ligar(app) -> None:
    app.include_router(api)
    iniciar()


# ══════════════════════════════════════════════════════════════════════════
# Rotas — aba Configurações do RouterKing (id "motoristas")
# ══════════════════════════════════════════════════════════════════════════
def exigir(request: Request, minimo: int, acao: str) -> None:
    qld.exigir_mod(request, MODULO_RK, [ABA], minimo, acao)


def publica() -> dict:
    c = cfg()
    email, senha = credenciais()
    return {"concierge": {"ligada": c["concierge"].get("ligada", True), "url": url_concierge(), "email": email, "tem_senha": bool(senha),
                          "senha_do_render": bool(not c["concierge"].get("senha") and os.environ.get("CONCIERGE_SENHA")),
                          "filial": c["concierge"].get("filial") or "01", "min_raspar": int(c["concierge"].get("min_raspar") or 30),
                          "estado": ESTADO["concierge"], "datas": [{"carga": d, "entrega": dia_util_seguinte(d)} for d in datas_para_ler()]},
            "simpliroute": {"ligada": c["simpliroute"].get("ligada", True), "tem_token": bool(token_simpli()),
                            "min_puxar": int(c["simpliroute"].get("min_puxar") or 10), "estado": ESTADO["simpliroute"]},
            "atualizado_em": c.get("atualizado_em", ""), "atualizado_por": c.get("atualizado_por", "")}


@api.get("")
def rota_ver(request: Request):
    exigir(request, 1, "Ver as configurações de raspagem")
    return {**publica(), "pode_editar": qld.nivel(request, ABA, MODULO_RK) >= 3}


class CfgIn(BaseModel):
    concierge: Optional[dict] = None
    simpliroute: Optional[dict] = None


@api.put("")
def rota_salvar(payload: CfgIn, request: Request):
    exigir(request, 3, "Alterar a raspagem")
    q = qld.quem(request)
    with TRAVA:
        c = cfg()
        if payload.concierge is not None:
            p = payload.concierge
            cc = c["concierge"]
            if "ligada" in p:
                cc["ligada"] = bool(p["ligada"])
            if "email" in p:
                cc["email"] = str(p["email"] or "").strip()[:120]
            if p.get("senha"):                      # vazio = mantém a senha atual (a tela nunca recebe a senha)
                cc["senha"] = str(p["senha"])[:200]
            if p.get("apagar_senha"):
                cc["senha"] = ""
            if "filial" in p:
                cc["filial"] = re.sub(r"\D", "", str(p["filial"] or ""))[:4] or "01"
            if "min_raspar" in p:
                cc["min_raspar"] = max(5, min(int(p["min_raspar"] or 30), 720))
        if payload.simpliroute is not None:
            p = payload.simpliroute
            cs = c["simpliroute"]
            if "ligada" in p:
                cs["ligada"] = bool(p["ligada"])
            if p.get("token"):
                cs["token"] = str(p["token"]).strip()[:200]
            if p.get("apagar_token"):
                cs["token"] = ""
            if "min_puxar" in p:
                cs["min_puxar"] = max(5, min(int(p["min_puxar"] or 10), 720))
        _salvar_cfg(q["por"])
    for ev in _ACORDA.values():   # vale na hora: o laço recalcula o intervalo
        ev.set()
    return {"ok": True, **publica()}


@api.post("/testar")
def rota_testar(request: Request, qual: str = "concierge"):
    exigir(request, 3, "Testar a raspagem")
    try:
        if qual == "simpliroute":
            if not token_simpli():
                raise RuntimeError("sem token — o SimpliRoute fica de fora")
            j = _simpli_get("/v1/accounts/me/", token_simpli())
            return {"ok": True, "msg": f"SimpliRoute respondeu (conta {j.get('account', {}).get('name') or j.get('username') or 'ok'}). Só leitura."}
        op = sessao_concierge()
        _, cargas = ler_dia(op, hoje())
        return {"ok": True, "msg": f"Login no Concierge OK. Hoje: {len(cargas)} carga(s), {sum(len(c['pedidos']) for c in cargas)} pedido(s)."}
    except Exception as e:
        return {"ok": False, "msg": str(e)[:300] if isinstance(e, RuntimeError) else f"{e.__class__.__name__}: {str(e)[:200]}"}


@api.post("/agora")
def rota_agora(request: Request, qual: str = "concierge"):
    exigir(request, 3, "Puxar agora")
    if qual not in ESTADO:
        raise HTTPException(400, "Fonte inválida.")
    if ESTADO[qual]["rodando"]:
        return {"ok": True, "msg": "Já está lendo — espere um instante.", **publica()}
    _rodar(qual)
    return {"ok": not ESTADO[qual]["erro"], "msg": ESTADO[qual]["erro"] or ESTADO[qual]["resultado"], **publica()}


@api.get("/programacao")
def rota_programacao(request: Request, entrega: str = ""):
    """Programação do Concierge para um dia de ENTREGA (padrão: hoje) + o que já está no RouterKing + SimpliRoute."""
    qld.exigir_mod(request, MODULO_RK, ["aovivo"], 1, "Ver a programação do Concierge")
    entrega = qld.iso_ok(entrega, hoje())
    d_carga = dia_util_anterior(entrega)
    doc = programacao(d_carga) or {}
    with qld.TRAVA:
        qld._carregar()
        no_rk = {str(k).lstrip("0"): c for k, c in qld.CARGAS.items()}
    sim = simpli_do_dia(entrega)
    cargas = []
    for c in doc.get("cargas") or []:
        rk = no_rk.get(str(c["numero"]).lstrip("0"))
        peds = []
        for p in c.get("pedidos") or []:
            v = sim["idx"].get(qld.num_chave(p["pedido"])) or sim["idx"].get(qld.num_chave(str(p.get("nf", "")).split("/")[0]))
            peds.append({**p, "simpli": {"status": v["status"], "checkout": v["checkout_time"]} if v else None})
        cargas.append({**{k: v for k, v in c.items() if k != "pedidos"}, "pedidos": peds,
                       "no_routerking": bool(rk), "rk_status": (rk or {}).get("status", ""),
                       "rk_placa": (rk or {}).get("placa", "")})
    est = {s: sum(1 for c in cargas if c["status"] == s) for s in ("aguardando", "atrasada", "embarcada", "no_chao")}
    return {"entrega": entrega, "data_carga": d_carga, "proxima_entrega": dia_util_seguinte(hoje()), "lida_em": doc.get("lida_em", ""),
            "simpli_lida_em": sim["lida_em"], "tem_simpli": bool(token_simpli()), "cargas": cargas,
            "kpi": {"cargas": len(cargas), "pedidos": sum(len(c["pedidos"]) for c in cargas), **est,
                    "fora_do_rk": sum(1 for c in cargas if not c["no_routerking"])},
            "estado": {"concierge": ESTADO["concierge"], "simpliroute": ESTADO["simpliroute"]}}
