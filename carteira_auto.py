"""
carteira_auto.py — [v8.33] Carteira de Pedidos · BAIXA AUTOMÁTICA DO CX (uma vez por dia, no horário de Configurar)

Para cada pedido PENDENTE COM O CX na esteira (mesma regra da tela: bloqueado em atraso, sem tabulação do CX,
"nova tentativa" ou "alinhamento não cumprido"):

  1. Busca o pedido no Concierge (Buscar cliente › Pedido) e olha os ATENDIMENTOS do cliente (fora os tickets internos).
  2. Cenário A — TABULA no PQI (regra do CX):
       · atendimento ABERTO  → "Cliente ciente do atraso" (A) com a data prevista do Compras
       · não achou / só fechado → "Contato sem sucesso" (C)
  3. Cenário B — o andamento do COMPRAS vira NOTA INTERNA no ticket do cliente (o cliente não vê).
       Ticket encerrado: reabre, grava a nota e conclui de novo (mesma tabulação do Concierge).
       Não repete a mesma nota no mesmo ticket.

Fica de fora (para o CX tratar na mão): fora de linha, encaminhado por outro setor, pedido em tratativa com alguém
(trava da esteira) e "ciente" sem data prevista do Compras.

A regra do pedido no fluxo é a mesma do carteira.html (prazo, Qtd Bloq, janela de 30 dias, fora de linha, dias úteis).
"""
import base64
import gzip
import hashlib
import json
import re
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("America/Sao_Paulo")
except Exception:   # pragma: no cover
    TZ = timezone(timedelta(hours=-3))

POR = "Automático (Concierge)"
EMAIL = "automatico@pqi"
IT = {"item": 0, "prod": 1, "desc": 2, "grupo": 3, "local": 4, "qtd": 5, "total": 6, "st": 7, "fil": 8}
SIT_CO = {"": "Sem registro do Compras", "encomendado": "Encomendado ao fornecedor", "cobrado": "Cobrado ao fornecedor",
          "aguardando": "Aguardando previsão do fornecedor", "atraso": "Fornecedor sinalizou atraso", "transito": "Faturado / em trânsito",
          "recebido": "Recebido — aguardando liberação", "sem_solucao": "Sem solução (fora de linha / descontinuado)"}
FECHADOS = ("concluido", "encerrado", "resolvido", "fechado", "cancelado")
PADRAO_CFG = {"ligado": True, "hora": "08:00", "nota": True, "max": 400}

# dependências que o main.py entrega (banco, cache das interações, trava da esteira)
CTX: dict = {}
ESTADO: dict = {"rodando": False, "ultima": "", "resultado": None, "erro": "", "previa": None}
TRAVA = threading.Lock()


# ══════════════════════════════════════════════════════════════════════════
# Utilitários (iguais aos do carteira.html)
# ══════════════════════════════════════════════════════════════════════════
def tx(v) -> str:
    return str("" if v is None else v).strip()


def nrm(s) -> str:
    s = unicodedata.normalize("NFD", tx(s).lower())
    return re.sub(r"\s+", " ", "".join(c for c in s if unicodedata.category(c) != "Mn"))


def hoje() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d")


def agora_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def dia_br(v) -> str:
    t = tx(v)
    if not t:
        return ""
    if "T" in t and re.search(r"(Z|[+-]\d\d:?\d\d)$", t):
        try:
            return datetime.fromisoformat(t.replace("Z", "+00:00")).astimezone(TZ).strftime("%Y-%m-%d")
        except ValueError:
            return t[:10]
    return t[:10]


def data_br(iso) -> str:
    t = tx(iso)[:10]
    return f"{t[8:10]}/{t[5:7]}/{t[:4]}" if len(t) == 10 else t


def dias_entre(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def _pascoa(y: int) -> date:
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    mes = (h + l - 7 * m + 114) // 31
    dia = ((h + l - 7 * m + 114) % 31) + 1
    return date(y, mes, dia)


def feriados(y: int, cfg: dict) -> set:
    s = {f"{y}-{x}" for x in ("01-01", "04-21", "05-01", "09-07", "10-12", "11-02", "11-15", "11-20", "12-25")}
    p = _pascoa(y)
    mais = lambda n: (p + timedelta(days=n)).isoformat()
    s.add(mais(-2))
    if cfg.get("feriados_facult") is not False:
        s |= {mais(-48), mais(-47), mais(60)}
    for t in re.split(r"[\s,;]+", str(cfg.get("feriados_locais") or "")):
        m = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{4}))?", t)
        if m and (not m.group(3) or int(m.group(3)) == y):
            s.add(f"{y}-{int(m.group(2)):02d}-{int(m.group(1)):02d}")
    return s


def dia_util(iso: str, cfg: dict) -> bool:
    d = date.fromisoformat(iso)
    return d.weekday() < 5 and iso not in feriados(d.year, cfg)


def soma_uteis(iso: str, n: int, cfg: dict) -> str:
    d, c = date.fromisoformat(iso), 0
    while c < n:
        d += timedelta(days=1)
        if dia_util(d.isoformat(), cfg):
            c += 1
    return d.isoformat()


# ══════════════════════════════════════════════════════════════════════════
# Regras do pedido (prazo, bloqueio, fluxo) — espelho do carteira.html
# ══════════════════════════════════════════════════════════════════════════
def prazo(p: dict, cfg: dict, h: str) -> dict:
    en = p.get("en") or ""
    if not en:
        return {"cls": "semdata"}
    if int(en[:4]) >= int(cfg.get("ano_ficticio") or 2030):
        return {"cls": "semdata"}
    n = dias_entre(h, en)
    if n <= int(cfg.get("dias_alerta") or 4):
        return {"cls": "atrasado", "n": n}
    if n <= int(cfg.get("dias_aviso") or 13):
        return {"cls": "alerta", "n": n}
    return {"cls": "emdia", "n": n}


def tem_bloqueio(p: dict) -> bool:
    if p.get("fo") != "itens" and p.get("qb") is not None:
        try:
            return float(p["qb"]) > 0
        except (TypeError, ValueError):
            return False
    return nrm(p.get("st")) == "bloqueado" or "bloque" in nrm(p.get("sp")) or any(nrm(i[IT["st"]]) == "bloqueado" for i in p.get("it") or [])


def na_janela(p: dict, cfg: dict, h: str) -> bool:
    pz = prazo(p, cfg, h)
    return pz["cls"] != "semdata" and pz.get("n") is not None and pz["n"] <= int(cfg.get("dias_carteira") if cfg.get("dias_carteira") is not None else 30)


def bloqueado(p, cfg, h) -> bool:
    return tem_bloqueio(p) and na_janela(p, cfg, h)


def itens_do_bloqueio(p: dict) -> list:
    b = [i for i in p.get("it") or [] if nrm(i[IT["st"]]) == "bloqueado"]
    return b or (p.get("it") or [] if tem_bloqueio(p) else [])


def fora_de_linha(i) -> bool:
    g = nrm(i[IT["grupo"]])
    return g.startswith("9999") or "fora de linha" in g


def fora_linha_ped(p) -> bool:
    return any(fora_de_linha(i) for i in itens_do_bloqueio(p))


def no_fluxo(p, cfg, h) -> bool:
    return bool(p) and not p.get("fora") and bloqueado(p, cfg, h) and (prazo(p, cfg, h)["cls"] == "atrasado" or fora_linha_ped(p))


def limpos(pedidos: list, cfg: dict) -> list:
    lim = float(cfg.get("pedido_minimo") if cfg.get("pedido_minimo") is not None else 10000)
    fora = {x.strip().upper() for x in re.split(r"[,;\s]+", str(cfg.get("clientes_fora") if cfg.get("clientes_fora") is not None else "0NG5EE")) if x.strip()}
    out = []
    for p in pedidos:
        d = re.sub(r"\D", "", str(p.get("p") or ""))
        if lim > 0 and d and int(d) < lim:
            continue
        if str(p.get("c") or "").strip().upper() in fora:
            continue
        out.append(p)
    return out


# ── tabulação de um setor ──
def motivos_setor(cfg: dict, a: str) -> list:
    return [m for m in cfg.get("motivos") or [] if m.get("setor") == a and m.get("ativo") is not False and tx(m.get("motivo"))]


def setores_esteira(cfg: dict) -> list:
    return [s for s in cfg.get("setores") or [] if motivos_setor(cfg, s.get("id"))]


def motivo_res(cfg, mid):
    return next((m for m in cfg.get("motivos") or [] if m.get("id") == mid), None)


def regras(cfg, r: dict) -> dict:
    m = motivo_res(cfg, r.get("cod")) or {}
    sla = r.get("sla") if r.get("sla") is not None else m.get("sla", 0)
    return {"tipo": r.get("tipo") or m.get("tipo") or "dias", "sla": int(float(sla or 0)), "vencer": r.get("vencer") or m.get("vencer") or "falhou",
            "envia": (m.get("envia") if m.get("id") else r.get("envia")) or [], "fl": r.get("fl") if r.get("fl") is not None else m.get("fl", False)}


def data_reg(r) -> str:
    return (r or {}).get("data") or (r or {}).get("limite") or (r or {}).get("prevista") or ""


def estado_cx(p: dict, d: Optional[dict], cfg: dict, h: str, foto_dia: str) -> dict:
    """{st: pendente|falhou|ok|aguarda|na, tipo: sem_tab|repetir|falhou|chegou|fora_linha|...}"""
    a = "cx"
    if not no_fluxo(p, cfg, h):
        return {"st": "na"}
    ms = motivos_setor(cfg, a)
    if not ms:
        return {"st": "na"}
    S = next((s for s in cfg.get("setores") or [] if s.get("id") == a), {"id": a, "recebe": "todos"})
    r = (d or {}).get("res_cx")
    outros = [(d or {}).get("res_" + s["id"]) for s in setores_esteira(cfg) if s["id"] != a]
    outros = [x for x in outros if x]
    chegou = [x for x in outros if a in regras(cfg, x)["envia"] and (not r or str(x.get("em")) > str(r.get("em")))]
    if chegou:
        return {"st": "pendente", "tipo": "chegou"}
    if S.get("recebe") == "encaminhado" and not r:
        return {"st": "na"}
    if fora_linha_ped(p) and any(m.get("fl") for m in ms) and not (r and regras(cfg, r)["fl"]):
        return {"st": "pendente", "tipo": "fora_linha"}
    if not r:
        return {"st": "pendente", "tipo": "sem_tab"}
    g = regras(cfg, r)
    venc = data_reg(r) if g["tipo"] == "data" else soma_uteis(dia_br(r.get("em")) or h, g["sla"], cfg)
    if g["vencer"] == "repetir":
        return {"st": "pendente", "tipo": "repetir"} if h >= venc else {"st": "aguarda"}
    if g["vencer"] == "falhou":
        return {"st": "falhou", "tipo": "falhou"} if venc and foto_dia > venc else {"st": "ok"}
    return {"st": "ok"}


def previsao_compras(p, d) -> str:
    ds = sorted(x for x in (((d or {}).get("compras") or {}).get(i[IT["prod"]], {}).get("nova_data") for i in itens_do_bloqueio(p)) if x)
    return ds[-1] if ds else ""


def texto_compras(p: dict, d: Optional[dict]) -> str:
    """O mesmo que o quadro "🛒 Compras — andamento do estoque" do pedido, em texto."""
    linhas = []
    for i in itens_do_bloqueio(p):
        c = ((d or {}).get("compras") or {}).get(i[IT["prod"]]) or {}
        cob = (c.get("cobrancas") or [])
        if not (c.get("situacao") or c.get("nova_data") or cob):
            continue
        u = cob[-1] if cob else None
        partes = [f"{i[IT['prod']]} · {tx(i[IT['desc']])}", SIT_CO.get(c.get("situacao") or "", c.get("situacao") or "")]
        if c.get("fornecedor"):
            partes.append(f"fornecedor {c['fornecedor']}")
        if c.get("nova_data"):
            partes.append(f"nova data {data_br(c['nova_data'])}")
        if c.get("motivo"):
            partes.append(f"motivo: {c['motivo']}")
        if u:
            partes.append(f"cobrado ao fornecedor em {data_br(dia_br(u.get('em')))} por {u.get('por') or '—'}" + (f" — “{u['obs']}”" if u.get("obs") else ""))
        linhas.append("• " + " · ".join(x for x in partes if x))
    if not linhas:
        return ""
    prev = previsao_compras(p, d)
    return ("🛒 Compras — andamento do estoque (pedido " + str(p.get("p")) + ")\n" + "\n".join(linhas)
            + (f"\nPrevisão: {data_br(prev)}" if prev else ""))


# ══════════════════════════════════════════════════════════════════════════
# Leitura da carteira (foto do dia, configuração, interações)
# ══════════════════════════════════════════════════════════════════════════
def descompactar(partes: list, formato: str) -> dict:
    bruto = base64.b64decode("".join(partes))
    if formato == "json":
        return json.loads(bruto.decode("utf-8"))
    return json.loads(gzip.decompress(bruto).decode("utf-8"))


def carregar() -> dict:
    db = CTX["db"]
    dias = [d for d in db.cart_dias_listar() if d.get("data") and d["data"] <= hoje()]
    if not dias:
        raise RuntimeError("não há carteira importada")
    data = dias[-1]["data"]
    r = db.cart_dia_ler(data)
    foto = descompactar(r["partes"], (r["meta"] or {}).get("formato") or "gzip")
    lst = db.docs_listar(db.COLECAO_CART_CONFIG)
    cfg = dict((lst[0] or {}).get("dados") or {}) if lst else {}
    for k, v in {"ano_ficticio": 2030, "dias_alerta": 4, "dias_aviso": 13, "pedido_minimo": 10000, "dias_carteira": 30, "clientes_fora": "0NG5EE"}.items():
        if cfg.get(k) is None:
            cfg[k] = v
    inter = {}
    for doc in CTX["inter_listar"]():
        k = (doc.get("dados") or {}).get("chave")
        if k and (k not in inter or str(doc.get("atualizado_em") or "") > str(inter[k].get("atualizado_em") or "")):
            inter[k] = doc
    return {"data": data, "pedidos": limpos(foto.get("pedidos") or [], cfg), "cfg": cfg, "inter": inter}


def pendentes_cx(base: dict) -> list:
    h, cfg, out = hoje(), base["cfg"], []
    for p in base["pedidos"]:
        doc = base["inter"].get(p.get("k"))
        e = estado_cx(p, (doc or {}).get("dados"), cfg, h, base["data"])
        if e["st"] in ("pendente", "falhou"):
            out.append({"p": p, "doc": doc, "tipo": e.get("tipo")})
    return out


# ══════════════════════════════════════════════════════════════════════════
# Concierge (Buscar cliente › Pedido → atendimentos)
# ══════════════════════════════════════════════════════════════════════════
def _txt(h: str) -> str:
    import html as _h
    return re.sub(r"\s+", " ", _h.unescape(re.sub(r"<[^>]+>", " ", h or ""))).strip()


def atendimentos_do_pedido(op, pedido: str) -> list:
    import urllib.parse
    import raspagem as rsp
    base = rsp.url_concierge()
    h = op.open(f"{base}/operacao/cliente", timeout=30).read().decode("utf-8", "replace")
    f = re.search(r'(?is)<form[^>]*action="[^"]*/operacao/cliente/buscar"[^>]*>.*?</form>', h)
    tok = re.search(r'name="_token"\s+value="([^"]+)"', f.group(0) if f else h)
    r = op.open(f"{base}/operacao/cliente/buscar",
                data=urllib.parse.urlencode({"_token": tok.group(1) if tok else "", "busca": str(pedido), "tipo": "pedido"}).encode(), timeout=40)
    if "/operacao/login" in r.geturl():
        raise RuntimeError("a sessão do Concierge caiu")
    h = r.read().decode("utf-8", "replace")
    if "Busca indisponível no momento" in h:
        raise RuntimeError("busca do Concierge indisponível (WS do Protheus)")
    i = h.find("Atendimentos</h2>")
    if i < 0:
        return []
    tab = h[i:h.find("</table>", i)]
    out = []
    for tr in re.findall(r"(?is)<tr\b[^>]*>(.*?)</tr>", tab):
        tds = re.findall(r"(?is)<td[^>]*>(.*?)</td>", tr)
        tk = re.search(r"/operacao/caixa/(\d+)", tr)
        if not tk or len(tds) < 5:
            continue
        origem = _txt(tds[1])
        out.append({"ticket": tk.group(1), "origem": origem, "assunto": _txt(tds[2]), "status": _txt(tds[3]), "aberto_em": _txt(tds[4]),
                    "interno": "ticket interno" in nrm(origem) or 'data-selo="administrativo"' in tds[2]})
    return out


def _motivo_erro(e) -> str:
    import urllib.error
    if isinstance(e, urllib.error.HTTPError):
        return f"Concierge respondeu HTTP {e.code}"
    if isinstance(e, urllib.error.URLError):
        return f"sem conexão com o Concierge ({e.reason})"
    t = str(e) or type(e).__name__
    return ("tempo esgotado esperando o Concierge" if "timed out" in t.lower() else t)[:200]


def _quando(a: dict) -> str:
    m = re.match(r"(\d{2})/(\d{2})/(\d{4})", a.get("aberto_em") or "")
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else ""


# ══════════════════════════════════════════════════════════════════════════
# Gravar a tabulação do CX (o mesmo que o "✔ Resolver" da tela grava)
# ══════════════════════════════════════════════════════════════════════════
def _uid() -> str:
    return format(int(time.time() * 1000), "x") + hashlib.sha1(str(time.time_ns()).encode()).hexdigest()[:5]


def _evento(dd, setor, acao, texto):
    dd.setdefault("eventos", []).append({"id": _uid(), "em": agora_iso(), "por": POR, "email": EMAIL, "setor": setor, "acao": acao, "texto": tx(texto)})


def _letra(cfg, m) -> str:
    ms = motivos_setor(cfg, m["setor"])
    i = next((k for k, x in enumerate(ms) if x.get("id") == m.get("id")), 0)
    return chr(65 + max(0, i))


def aplicar_tabulacao(dd: dict, p: dict, cfg: dict, m: dict, data: str, obs: str, foto_dia: str) -> None:
    for k in ("cx_hist", "alternativos", "solicitacoes", "eventos", "res_hist"):
        if not isinstance(dd.get(k), list):
            dd[k] = []
    dd.setdefault("compras", {})
    reg = {"area": "cx", "cod": m["id"], "rot": f"{_letra(cfg, m)} · {m['motivo']}", "classe": m.get("classe") or "", "tipo": m.get("tipo") or "dias",
           "sla": int(float(m.get("sla") or 0)), "vencer": m.get("vencer") or "falhou", "envia": m.get("envia") or [], "fl": bool(m.get("fl")),
           "acao": m.get("acao") or "", "em": agora_iso(), "por": POR, "email": EMAIL, "obs": obs, "foto": foto_dia, "auto": True}
    if data:
        reg["data"] = data
    dd["res_hist"].append(reg)
    dd["res_cx"] = reg
    _evento(dd, "cx", "resolver", f"{reg['rot']}{' — data ' + data_br(data) if data else ''}{' · “' + obs + '”' if obs else ''}")
    dev = {"ciente": "Aceitou aguardar o prazo", "sem_sucesso": "Sem sucesso"}.get(m.get("acao"))
    if dev:
        tent = len([x for x in dd["cx_hist"] if re.search(r"sem sucesso", str(x.get("devolutiva") or ""), re.I)])
        dv = f"{min(tent + 1, 9)}°Sem sucesso" if dev == "Sem sucesso" else dev
        r2 = {"devolutiva": dv, "colab": POR, "atendeu": "", "nova_previsao": data or "", "data_acao": hoje(), "obs": obs, "por": POR, "email": EMAIL,
              "em": agora_iso(), "aba": "atrasados", "tentativa": min(tent + 1, 9) if dev == "Sem sucesso" else 0, "auto": True}
        dd["cx"] = r2
        dd["cx_hist"].append(r2)
        if not dd.get("cx_resp"):
            dd["cx_resp"] = POR
        _evento(dd, "cx", "devolutiva", f"Devolutiva: {dv}{' · nova previsão ' + data_br(data) if data else ''}")
    dd["cliente"] = p.get("n") or dd.get("cliente")
    if len(dd["eventos"]) > 400:
        dd["eventos"] = dd["eventos"][-400:]


def gravar(p: dict, doc: Optional[dict], muda: Callable[[dict], None]) -> None:
    db = CTX["db"]
    for _ in range(3):
        if doc:
            dados = json.loads(json.dumps(doc.get("dados") or {}))
            muda(dados)
            res, reg = db.docs_salvar(CTX["colecao"], doc["id"], dados, doc.get("versao"), POR)
            if res == "ok":
                CTX["inter_gravar"](reg)
                return
            if res == "conflito" and reg:
                doc = reg
                continue
            raise RuntimeError(f"não consegui gravar o pedido {p.get('p')} ({res})")
        dados = {"chave": p["k"], "pedido": p.get("p"), "loja": p.get("l"), "cliente": p.get("n"), "cx": None, "cx_hist": [], "cx_resp": "",
                 "compras": {}, "alternativos": [], "solicitacoes": [], "eventos": []}
        muda(dados)
        reg = CTX["inter_criar"](dados)
        if reg:
            CTX["inter_gravar"](reg)
            return
        doc = CTX["inter_ler"]("i_" + re.sub(r"[^0-9A-Za-z_-]", "_", str(p["k"])))
    raise RuntimeError(f"muita gente mexendo no pedido {p.get('p')} ao mesmo tempo")


# ══════════════════════════════════════════════════════════════════════════
# A rodada
# ══════════════════════════════════════════════════════════════════════════
def cfg_auto() -> dict:
    d = CTX["cfg_ler"]() or {}
    return {**PADRAO_CFG, **d}


def rodar(executar: bool = True, por: str = "Rodada diária", limite: Optional[int] = None) -> dict:
    """executar=False = PRÉVIA: busca no Concierge e diz o que faria, sem gravar nada (nem no PQI, nem no Concierge)."""
    import raspagem as rsp
    if not TRAVA.acquire(blocking=False):
        raise RuntimeError("já tem uma rodada em andamento")
    ESTADO["rodando"] = True
    try:
        ca = cfg_auto()
        base = carregar()
        cfg = base["cfg"]
        m_a = next((m for m in motivos_setor(cfg, "cx") if m.get("acao") == "ciente"), None)
        m_c = next((m for m in motivos_setor(cfg, "cx") if m.get("acao") == "sem_sucesso"), None)
        if not m_a or not m_c:
            raise RuntimeError("faltam os motivos do CX “Cliente ciente do atraso” e “Contato sem sucesso” em Configurar")
        fila = pendentes_cx(base)
        res = {"executado": executar, "por": por, "em": agora_iso(), "foto": base["data"], "pendentes": len(fila),
               "A": 0, "C": 0, "notas": 0, "reabertos": 0, "ficou": 0, "erros": 0, "itens": []}
        op = rsp.sessao_concierge()
        lim = int(limite or ca.get("max") or 400)
        for n, x in enumerate(fila):
            p, doc, tipo = x["p"], x["doc"], x["tipo"]
            item = {"pedido": p.get("p"), "loja": p.get("l"), "cliente": p.get("n"), "tipo": tipo}
            res["itens"].append(item)
            if tipo in ("chegou", "fora_linha"):
                item.update(acao="fica com o CX", motivo="encaminhado por outro setor" if tipo == "chegou" else "fora de linha (ofertar alternativo)")
                res["ficou"] += 1
                continue
            if n >= lim:
                item.update(acao="fica para a próxima rodada", motivo=f"limite de {lim} por rodada")
                res["ficou"] += 1
                continue
            try:
                trav = CTX["reserva"](f"{p['k']}|cx")
            except Exception:
                trav = None
            if trav:
                item.update(acao="fica com o CX", motivo=f"{trav.get('por') or trav.get('email')} está tratando")
                res["ficou"] += 1
                continue
            # [v8.36] a sessão do Concierge cai (ex.: o mesmo usuário entrou em outro lugar) → entra de novo e tenta outra vez
            ats, falha = None, ""
            for tentativa in range(3):
                try:
                    ats = [a for a in atendimentos_do_pedido(op, p.get("p")) if not a["interno"]]
                    break
                except Exception as e:   # noqa: BLE001
                    falha = _motivo_erro(e)
                    if "indisponível" in falha:
                        break
                    time.sleep(2 + 3 * tentativa)
                    try:
                        op = rsp.sessao_concierge()
                        res["relogins"] = res.get("relogins", 0) + 1
                    except Exception as e2:   # noqa: BLE001
                        falha = f"não consegui entrar de novo no Concierge: {_motivo_erro(e2)}"
            if ats is None:
                item.update(acao="erro", motivo=falha)
                res["erros"] += 1
                seguidas = res.get("_indisp", 0) + 1
                res["_indisp"] = seguidas
                if seguidas >= 8:   # 8 seguidas: o Concierge está fora — para e tenta na próxima rodada
                    res["parou"] = falha
                    break
                continue
            res["_indisp"] = 0
            ats.sort(key=lambda a: (_quando(a), a["ticket"]), reverse=True)
            abertos = [a for a in ats if not any(nrm(a["status"]).startswith(f) for f in FECHADOS)]
            d = (doc or {}).get("dados")
            prev = previsao_compras(p, d)
            alvo = abertos[0] if abertos else (ats[0] if ats else None)
            mot, data, obs = None, "", ""
            item["tickets"] = [f"#{a['ticket']} {a['status']}" for a in ats[:4]]
            if abertos and not prev:
                item.update(acao="fica com o CX", motivo=f"atendimento aberto #{alvo['ticket']}, mas o Compras ainda não deu data prevista")
                res["ficou"] += 1
                mot = None
            elif abertos:
                mot, data, obs = m_a, prev, f"Atendimento aberto no Concierge #{alvo['ticket']} ({alvo['assunto']})"
                item.update(acao="A", motivo=f"#{alvo['ticket']} aberto · previsão {data_br(prev)}")
            else:
                mot, data = m_c, ""
                obs = f"Sem atendimento aberto no Concierge{' (último #' + alvo['ticket'] + ' ' + alvo['status'] + ')' if alvo else ''}"
                item.update(acao="C", motivo=obs)
            # cenário B: andamento do Compras como nota interna no ticket do cliente
            nota = texto_compras(p, d) if ca.get("nota", True) and alvo else ""
            ja = ((d or {}).get("auto_nota") or {})
            nova_nota = bool(nota) and not (ja.get("ticket") == alvo["ticket"] and ja.get("hash") == hashlib.sha1(nota.encode()).hexdigest())
            if nova_nota:
                item["nota"] = f"#{alvo['ticket']}" + (" (reabre, grava e conclui)" if alvo not in abertos else "")
            if not executar:
                if mot:
                    res[item["acao"]] += 1
                if nova_nota:
                    res["notas"] += 1
                continue
            nota_ok = None
            if nova_nota:
                try:
                    r = rsp.nota_concierge(alvo["ticket"], "[PQI · Carteira de Pedidos · automático]\n" + nota, reabrir=alvo not in abertos, op=op)
                    nota_ok = {"ticket": alvo["ticket"], "hash": hashlib.sha1(nota.encode()).hexdigest(), "em": agora_iso()}
                    res["notas"] += 1
                    if r.get("reaberto"):
                        res["reabertos"] += 1
                    if r.get("aviso"):
                        item["aviso"] = r["aviso"]
                except Exception as e:
                    item["aviso"] = f"nota não gravada: {e}"
            if not mot and not nota_ok:
                continue
            try:
                def muda(dd, mot=mot, data=data, obs=obs, nota_ok=nota_ok):
                    if mot:
                        aplicar_tabulacao(dd, p, cfg, mot, data, obs, base["data"])
                    if nota_ok:
                        dd["auto_nota"] = nota_ok
                        _evento(dd, "compras", "concierge", f"Andamento do Compras registrado como nota interna no Concierge (ticket #{nota_ok['ticket']})")
                gravar(p, doc, muda)
                if mot:
                    res[item["acao"]] += 1
            except Exception as e:
                item.update(acao="erro", motivo=str(e))
                res["erros"] += 1
        res.pop("_indisp", None)
        ESTADO.update(erro="")
        errs: dict = {}
        for i in res["itens"]:
            if i.get("acao") == "erro":
                errs[i.get("motivo") or "?"] = errs.get(i.get("motivo") or "?", 0) + 1
        res["erros_por_motivo"] = sorted(([k, v] for k, v in errs.items()), key=lambda x: -x[1])[:8]
        if executar:
            ESTADO.update(ultima=agora_iso(), resultado={k: v for k, v in res.items() if k != "itens"}, itens=res["itens"][:600])
            CTX["cfg_gravar"]({"ultima_dia": hoje(), "ultima": ESTADO["ultima"], "resultado": ESTADO["resultado"],
                               "itens": [{k: v for k, v in i.items() if k in ("pedido", "cliente", "acao", "motivo", "nota", "aviso")} for i in res["itens"][:400]]})
        else:
            ESTADO["previa"] = res
        return res
    except Exception as e:
        ESTADO["erro"] = _motivo_erro(e)
        raise
    finally:
        ESTADO["rodando"] = False
        TRAVA.release()


def _laco() -> None:
    """Uma vez por dia, no horário de Configurar. Se o PQI estava dormindo na hora, roda quando acordar (no mesmo dia)."""
    time.sleep(600)
    while True:
        try:
            ca = cfg_auto()
            if not ca.get("ultima_dia"):   # 1ª vez no ar: não roda sozinho hoje — começa amanhã (hoje: Prévia / Rodar agora em Configurar)
                CTX["cfg_gravar"]({"ultima_dia": hoje()})
                time.sleep(300)
                continue
            agora = datetime.now(TZ)
            hh, mm = (ca.get("hora") or "08:00").split(":")[:2]
            import raspagem as rsp
            if (ca.get("ligado") and rsp.concierge_liberado() and agora.weekday() < 6 and ca.get("ultima_dia") != hoje()
                    and agora.strftime("%H:%M") >= f"{int(hh):02d}:{int(mm):02d}" and not ESTADO["rodando"]):
                try:
                    rodar(True, "Rodada diária")
                except Exception as e:
                    print(f"[carteira-auto] {e}")
                    CTX["cfg_gravar"]({"ultima_dia": hoje(), "ultima": agora_iso(), "resultado": {"erro": str(e)}})
        except Exception as e:
            print(f"[carteira-auto] laço: {e}")
        time.sleep(300)


def iniciar() -> None:
    import os
    if os.environ.get("CARTEIRA_AUTO_DESLIGADA") == "1":
        return
    threading.Thread(target=_laco, daemon=True).start()
