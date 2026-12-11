"""
testes_carteira_auto.py — [v8.33] Baixa automática do CX (Carteira de Pedidos) SEM Firestore e SEM Concierge de verdade.

    python testes_carteira_auto.py
"""
import base64
import gzip
import json
import os
import sys
import urllib.parse

os.environ["CARTEIRA_AUTO_DESLIGADA"] = "1"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import carteira_auto as CA  # noqa: E402
import raspagem as R  # noqa: E402
from datetime import date, timedelta  # noqa: E402

OK = 0


def ok(cond, txt):
    global OK
    assert cond, txt
    OK += 1
    print("  ✓", txt)


HJ = CA.hoje()
EN = (date.fromisoformat(HJ) + timedelta(days=2)).isoformat()      # entrega em 2 dias = ATRASADO
LONGE = (date.fromisoformat(HJ) + timedelta(days=20)).isoformat()  # fora do atraso
MOTIVOS = [
    {"id": "ciente", "setor": "cx", "classe": "Cliente aguardando", "motivo": "Cliente ciente do atraso", "acao": "ciente", "tipo": "data", "sla": 0, "vencer": "falhou", "envia": ["compras"], "ativo": True},
    {"id": "cancelamento", "setor": "cx", "classe": "Cancelamento", "motivo": "Cliente solicitou cancelamento", "acao": "cancelamento", "tipo": "dias", "sla": 1, "vencer": "falhou", "envia": [], "fl": True, "ativo": True},
    {"id": "sem_sucesso", "setor": "cx", "classe": "Sem contato", "motivo": "Contato sem sucesso", "acao": "sem_sucesso", "tipo": "dias", "sla": 1, "vencer": "repetir", "envia": [], "ativo": True},
    {"id": "fornecedor", "setor": "compras", "classe": "Pendente fornecedor", "motivo": "Fornecedor atrasado", "acao": "fornecedor", "tipo": "dias", "sla": 4, "vencer": "falhou", "envia": [], "ativo": True},
]
CFG = {"dias_alerta": 4, "setores": [{"id": "cx", "nome": "CX", "recebe": "todos"}, {"id": "compras", "nome": "Compras", "recebe": "todos"}], "motivos": MOTIVOS}


def ped(num, en=EN, grupo="COLCHAO", cod="ABC1"):
    return {"k": f"01-{num}", "p": num, "l": "01", "c": cod, "n": f"CLIENTE {num}", "en": en, "st": "BLOQUEADO", "sp": "", "qb": 1, "fo": "ambas",
            "it": [["1", "CMP1", "COLCHAO X", grupo, "01", 1, 100, "BLOQUEADO", "01"]]}


PEDS = [ped("750001"), ped("750002"), ped("750003"), ped("750004", grupo="9999 FORA DE LINHA"), ped("750005", en=LONGE), ped("750006"), ped("750007"), ped("000123")]
INTER = {
    "01-750001": {"id": "i_01-750001", "versao": 3, "dados": {"chave": "01-750001", "compras": {"CMP1": {"situacao": "atraso", "nova_data": "2026-12-20", "fornecedor": "FORN", "cobrancas": [{"em": "2026-12-10T15:00:00Z", "por": "Gilberto", "obs": "prometeu dia 20"}]}}, "eventos": []}},
    "01-750006": {"id": "i_01-750006", "versao": 1, "dados": {"chave": "01-750006", "res_cx": {"area": "cx", "cod": "ciente", "em": "2026-12-11T12:00:00Z", "data": "2099-01-01"}, "eventos": []}},
    "01-750007": {"id": "i_01-750007", "versao": 1, "dados": {"chave": "01-750007", "compras": {"CMP1": {"situacao": "transito", "nova_data": "2026-12-18"}}, "eventos": []}},
}


class FakeDB:
    COLECAO_CART_CONFIG = "carteira_config"

    def __init__(self):
        self.salvos = {}

    def cart_dias_listar(self):
        return [{"data": HJ}]

    def cart_dia_ler(self, data):
        b64 = base64.b64encode(gzip.compress(json.dumps({"pedidos": PEDS}).encode())).decode()
        return {"meta": {"formato": "gzip"}, "partes": [b64[:50], b64[50:]]}

    def docs_listar(self, col):
        return [{"dados": CFG}]

    def docs_salvar(self, col, i, dados, versao, por):
        atual = INTER_DOCS[i]
        if versao != atual["versao"]:
            return "conflito", atual
        novo = {**atual, "dados": dados, "versao": versao + 1}
        INTER_DOCS[i] = novo
        return "ok", novo


INTER_DOCS = {v["id"]: v for v in INTER.values()}
CRIADOS = {}
CFG_AUTO = {}
db = FakeDB()
CA.CTX.update(db=db, colecao="x", inter_listar=lambda: list(INTER_DOCS.values()) + list(CRIADOS.values()), inter_gravar=lambda r: None,
              inter_criar=lambda d: CRIADOS.setdefault("i_" + d["chave"], {"id": "i_" + d["chave"], "dados": d, "versao": 1}),
              inter_ler=lambda i: CRIADOS.get(i), reserva=lambda k: {"por": "Ana CX"} if k.startswith("01-750003") else None,
              cfg_ler=lambda: CFG_AUTO, cfg_gravar=lambda m: CFG_AUTO.update(m))

# Concierge falso: atendimentos por pedido
ATS = {
    "750001": [("341000", "WhatsApp", "WhatsApp: Entrega", "Novo", "10/12/2026"), ("340000", "Ticket interno", "Empenho", "Novo", "09/12/2026")],
    "750002": [("339000", "WhatsApp", "Outros", "Encerrado", "05/12/2026")],
    "750007": [("338000", "E-mail", "Entrega", "Encerrado", "04/12/2026")],
}
BUSCAS = []


class Op:
    def open(self, url, data=None, timeout=0):
        u = url.full_url if hasattr(url, "full_url") else url
        h = ""
        if u.endswith("/operacao/cliente") and data is None:
            h = '<form method="post" action="/operacao/cliente/buscar"><input type="hidden" name="_token" value="T"></form>'
        elif u.endswith("/cliente/buscar"):
            pv = urllib.parse.parse_qs(data.decode())["busca"][0]
            BUSCAS.append(pv)
            selo = ' <span data-selo="administrativo">nota interna</span>'
            rows = "".join(f'<tr><td class="mono"><a href="/operacao/caixa/{t}">{t}</a></td><td>{o}</td><td>{a}{selo if "interno" in o else ""}</td>'
                           f'<td><span class="badge">{st}</span></td><td>{em}</td><td></td></tr>' for t, o, a, st, em in ATS.get(pv, []))
            h = f"<h2>Atendimentos</h2><table><tr><th>Número</th></tr>{rows}</table>"

        class Rsp:
            def read(s): return h.encode()
            def geturl(s): return u
        return Rsp()


NOTAS = []
R.sessao_concierge = lambda: Op()
R.url_concierge = lambda: "https://concierge.teste"
R.nota_concierge = lambda tk, texto, reabrir=False, op=None: NOTAS.append((tk, texto, reabrir)) or {"ok": True, "ticket": tk, "reaberto": reabrir, "aviso": ""}


def teste():
    print("Quem está pendente com o CX")
    base = CA.carregar()
    ok(all(p["p"] != "000123" for p in base["pedidos"]), "sujeira (pedido < 10000) fica de fora")
    pend = {x["p"]["p"]: x["tipo"] for x in CA.pendentes_cx(base)}
    ok(set(pend) == {"750001", "750002", "750003", "750004", "750007"}, "atrasados sem tabulação + fora de linha (o de 20 dias e o já tabulado ficam de fora)")
    ok(pend["750004"] == "fora_linha", "fora de linha reconhecido")
    ok("Previsão: 20/12/2026" in CA.texto_compras(base["pedidos"][0], INTER["01-750001"]["dados"]), "texto do andamento do Compras")

    print("Prévia (não grava nada)")
    r = CA.rodar(False, "teste")
    it = {i["pedido"]: i for i in r["itens"]}
    ok(it["750001"]["acao"] == "A" and "20/12/2026" in it["750001"]["motivo"], "atendimento aberto (fora o interno) + data do Compras = A")
    ok(it["750002"]["acao"] == "C" and it["750007"]["acao"] == "C", "só atendimento encerrado = C")
    ok(it["750003"]["acao"] == "fica com o CX" and "Ana CX" in it["750003"]["motivo"], "em tratativa com alguém fica com o CX")
    ok(it["750004"]["acao"] == "fica com o CX", "fora de linha fica com o CX")
    ok(it["750007"].get("nota", "").startswith("#338000") and "reabre" in it["750007"]["nota"], "nota no ticket encerrado: reabre, grava e conclui")
    ok(not NOTAS and INTER_DOCS["i_01-750001"]["versao"] == 3 and not CRIADOS, "prévia não gravou nada")

    print("Sessão do Concierge caiu no meio [v8.36]")
    global Op
    Base = Op
    class OpCai(Base):
        n = 0
        def open(self, url, data=None, timeout=0):
            u = url.full_url if hasattr(url, "full_url") else url
            if u.endswith("/cliente/buscar") and OpCai.n == 0:
                OpCai.n += 1
                raise RuntimeError("a sessão do Concierge caiu")
            return Base.open(self, url, data, timeout)
    R.sessao_concierge = lambda: OpCai()
    CA.time.sleep = lambda s: None
    r = CA.rodar(False, "teste")
    ok(r["erros"] == 0 and r.get("relogins", 0) >= 1, "entra de novo no Concierge e segue sem erro")
    R.sessao_concierge = lambda: Op()

    print("Rodada de verdade")
    r = CA.rodar(True, "teste")
    ok(r["A"] == 1 and r["C"] == 2 and r["notas"] == 2, "1 A, 2 C e 2 notas internas")
    d1 = INTER_DOCS["i_01-750001"]["dados"]
    ok(d1["res_cx"]["cod"] == "ciente" and d1["res_cx"]["data"] == "2026-12-20" and d1["res_cx"]["rot"].startswith("A ·") and d1["cx"]["devolutiva"] == "Aceitou aguardar o prazo", "A gravado com a data e a devolutiva")
    ok(any(n[0] == "341000" and not n[2] and "andamento do estoque" in n[1] for n in NOTAS), "nota interna no ticket aberto (o interno não)")
    ok(any(n[0] == "338000" and n[2] for n in NOTAS), "ticket encerrado: pede para reabrir (e concluir de novo)")
    d2 = CRIADOS["i_01-750002"]["dados"]
    ok(d2["res_cx"]["cod"] == "sem_sucesso" and d2["res_cx"]["rot"].startswith("C ·") and d2["cx"]["devolutiva"] == "1°Sem sucesso", "C gravado (1ª tentativa) num pedido sem registro")
    ok(CFG_AUTO.get("ultima_dia") == HJ, "marca a rodada do dia")

    print("Não repete")
    NOTAS.clear()
    r = CA.rodar(False, "teste")
    ok(r["pendentes"] == 2 and r["notas"] == 0, "no mesmo dia: A e C saem da fila e a nota igual não repete")


if __name__ == "__main__":
    teste()
    print(f"\n{OK} verificações OK")
