"""testes_conformidade.py — [v10.0] Fluxo interno › Conformidade (python3 testes_conformidade.py)

Sem rede: a planilha e as páginas de ticket do Concierge são exemplos montados aqui (mesmo formato do Concierge).
"""
import sys
from datetime import date

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import agente as A
import conformidade as C
import raspagem as R

FALHAS = []


def ok(cond, nome):
    print(("  ✔ " if cond else "  ✘ ") + nome)
    if not cond:
        FALHAS.append(nome)


CSV = '\ufeffTicket;"Aberto em";"Aberto há (dias)";Situação;Assunto;"Quem abriu";Unidade;"Cód. cliente";Cliente;Atribuído;Destino;Motivo;Submotivo;Etapa\n' \
      '305901;"17/09/2026 11:03";96;Concluído;"Alterar Pedido";"Loja Um";ibirapuera;0EK5ON;x;"Ester Davino";CX;Pedido;"Alterar Pedido";"Alteração concluída"\n' \
      '311673;"05/10/2026 12:21";79;Concluído;"Alterar Pedido";"Loja Dois";saobernardo;;;"Maria Santos";CX;Pedido;"Alterar Pedido";"Aguardando liberação"\n' \
      '320000;"10/12/2026 10:00";13;Aberto;"Alterar Pedido";"Loja Tres";mboi;;;"Jenifer Lima";CX;Pedido;"Alterar Pedido";"Aguardando liberação"\n' \
      '320001;"20/12/2026 10:00";3;Aberto;"Alterar Pedido";"Loja Tres";mboi;;;"Jenifer Lima";CX;Pedido;"Alterar Pedido";"Aguardando cliente em loja"\n' \
      '57365;"10/10/2024 09:41";804;Encerrado;"alterar pedido";"Alexandre";;;;"Karla";TI;;;\n' \
      '400000;"10/12/2026 10:00";13;Concluído;"Cancelar";"Loja";x;;;"Ana";CX;Pedido;Cancelamento;\n'


def nota(quem, quando, texto, interna=True):
    return f'''<div {'data-nota-interna="1"' if interna else ''} style="x"><p class="muted"><b style="color:inherit;">{quem}</b>
          · {quando}{' · NOTA INTERNA' if interna else ''}
        </p><p style="margin:0;white-space:pre-line;">{texto}</p></div>'''


def pagina(*notas, pedido="715675"):
    return ('<html><body><div class="card" id="ks-card-conversa"><h2>Conversa</h2>' + "".join(notas) +
            '</div><div class="card" id="ks-card-obs-entrega"><h2>Observação para a entrega · pedido #' + pedido + '</h2></div>'
            '<div id="ks-card-responder">Macro... Etapa alterada de &quot;X&quot; para &quot;Y&quot;.</div></body></html>')


PAGINAS = {
    "305901": pagina(nota("maria", "17/09 11:03", "FLUIG:"),
                     nota("jenifer", "17/09 11:05", "Ticket classificado como &quot;Pedido / Alterar Pedido&quot;. A partir daqui só a etapa muda."),
                     nota("ester", "20/09 09:00", "Etapa alterada de &quot;Aguardando cliente em loja&quot; para &quot;Aguardando liberação&quot;."),
                     nota("ester", "28/09 16:03", "Etapa alterada de &quot;Aguardando liberação&quot; para &quot;Alteração concluída&quot;."),
                     nota("ester", "28/09 16:03", "Concluído pela equipe King Star.", False)),
    "311673": pagina(nota("maria", "05/10 12:30", "Etapa alterada de &quot;&quot; para &quot;Aguardando liberação&quot;."), pedido="722418"),
    "320000": pagina(nota("jenifer", "11/12 10:00", "Etapa alterada de &quot;Aguardando cliente em loja&quot; para &quot;Aguardando liberação&quot;."),
                     nota("jenifer", "12/12 10:00", "Etapa alterada de &quot;Aguardando liberação&quot; para &quot;Aguardando cliente em loja&quot;."),
                     nota("jenifer", "13/12 10:00", "Etapa alterada de &quot;Aguardando cliente em loja&quot; para &quot;Aguardando liberação&quot;.")),
    "320001": pagina(),
}
LIDOS = []


class Resp:
    def __init__(self, url, corpo):
        self.url, self.corpo = url, corpo

    def geturl(self):
        return self.url

    def read(self):
        return self.corpo.encode()


class Op:
    def open(self, url, timeout=0):
        if "exportar=csv" in url:
            return Resp(url, CSV if "Alterar" in url else "Ticket;Situação\n")
        tk = url.rsplit("/", 1)[-1]
        LIDOS.append(tk)
        if tk not in PAGINAS:
            raise OSError("404")
        return Resp(url, PAGINAS[tk])


def preparar():
    banco = {}
    A.P["ler"] = lambda col, i: banco.get((col, i))
    A.P["gravar"] = lambda col, i, d: banco.__setitem__((col, i), d)
    A.P["listar"] = lambda col: [v for (c, _), v in banco.items() if c == col]
    R.sessao_concierge = lambda: Op()
    R.url_concierge = lambda: "https://concierge.exemplo"
    R.concierge_liberado = lambda: True
    procs = [{"id": "P20", "dados": {"codigo": "PROC-020", "nome": "Alteração de Pedido", "area": "CX",
                                     "passos_real": [{"rotulo": "Receber a solicitação"}, {"rotulo": "Liberou?", "decisao": True}, {"rotulo": "Gerar o novo pedido"}]}},
             {"id": "P28", "dados": {"codigo": "PROC-028", "nome": "Divergência de pedido", "area": "CX"}}]

    def proc(pid):
        p = next((x for x in procs if x["id"] == pid), None)
        if not p:
            raise HTTPException(status_code=404, detail="Processo não encontrado.")
        return p
    app = FastAPI()
    C.ligar(app, procs=lambda: procs, proc=proc, eu=lambda r: {"nome": "Wendley", "email": "w@k", "admin": True},
            admin=lambda u: u.get("admin"), quem=lambda u: {"nome": u["nome"], "email": u["email"]}, rsp_mod=R)
    return TestClient(app), banco


def teste_leitura():
    print("[fonte] planilha e página do ticket")
    L = C.ler_planilha(CSV)
    ok(len(L) == 6 and L[0]["ticket"] == "305901" and L[0]["submotivo"] == "Alterar Pedido" and L[0]["aberto"] == "2026-09-17T11:03",
       "planilha do Concierge (;, BOM, aspas) vira linhas com submotivo, etapa e data")
    cfg = C._limpa_cfg(C.PADRAO["PROC-020"])
    ok([r["ticket"] for r in L if C.do_processo(r, cfg)] == ["305901", "311673", "320000", "320001"], "só os tickets do submotivo entram no processo")
    t = C.ler_ticket(PAGINAS["305901"], "2026-09-17T11:03")
    ok([m["para"] for m in t["mudancas"]] == ["Aguardando liberação", "Alteração concluída"] and t["mudancas"][1]["em"] == "2026-09-28T16:03",
       "notas 'Etapa alterada de … para …' com data e hora (o quadro Responder não conta)")
    ok(t["pedido"] == "715675" and t["classificado_em"] == "2026-09-17T11:05", "pedido do ticket e quando foi classificado")
    ok(C.data_iso("05/01 08:00", "2026-12-20T10:00") == "2027-01-05T08:00", "nota de janeiro num ticket aberto em dezembro é do ano seguinte")


def teste_regra():
    print("[regra] status, desvios e aderência")
    cfg = C._limpa_cfg(C.PADRAO["PROC-020"])
    ref = date(2026, 12, 23)
    base = {"situacao": "Concluído", "aberto": "2026-09-17T11:03", "etapa": "Alteração concluída"}
    a = C.avaliar({**base, "mudancas": C.ler_ticket(PAGINAS["305901"], base["aberto"])["mudancas"]}, cfg, ref)
    ok(a["status"] == "concluido" and a["conforme"] is True and not a["desvios"], "concluído na etapa final, na ordem → seguiu o fluxo")
    ok([c["etapa"] for c in a["caminho"]] == ["Aguardando cliente em loja", "Aguardando liberação", "Alteração concluída"], "caminho de etapas em ordem")
    b = C.avaliar({"situacao": "Concluído", "aberto": "2026-10-05T12:21", "etapa": "Aguardando liberação",
                   "mudancas": C.ler_ticket(PAGINAS["311673"], "2026-10-05T12:21")["mudancas"]}, cfg, ref)
    ok(b["status"] == "encerrado_fora" and b["conforme"] is False and any("Encerrado sem etapa final" in d for d in b["desvios"]),
       "concluído parado em 'Aguardando liberação' → encerrado fora do fluxo")
    c = C.avaliar({"situacao": "Aberto", "aberto": "2026-12-10T10:00", "etapa": "Aguardando liberação",
                   "mudancas": C.ler_ticket(PAGINAS["320000"], "2026-12-10T10:00")["mudancas"]}, cfg, ref)
    ok(c["status"] == "parado" and c["parado_dias"] == 10 and c["conforme"] is None, "aberto sem mexer há 10 dias (prazo 5) → parado; aberto não entra na aderência")
    ok(any(d.startswith("Voltou de") for d in c["desvios"]), "voltar para uma etapa anterior é desvio")
    d = C.avaliar({"situacao": "Aberto", "aberto": "2026-12-20T10:00", "etapa": "Aguardando cliente em loja", "mudancas": []}, cfg, ref)
    ok(d["status"] == "andamento" and not d["desvios"], "aberto dentro do prazo → em andamento")
    e = C.avaliar({"situacao": "Concluído", "aberto": "2026-12-01T10:00", "etapa": "Etapa Nova", "mudancas": []}, cfg, ref)
    ok(any("fora do fluxo" in x for x in e["desvios"]), "etapa que não existe no processo é apontada")
    cfg2 = {**cfg, "etapas": [{**x, "obrigatoria": x["nome"] == "Aguardando cliente em loja"} for x in cfg["etapas"]]}
    f = C.avaliar({"situacao": "Concluído", "aberto": "2026-12-01T10:00", "etapa": "Alteração concluída", "mudancas": []}, cfg2, ref)
    ok(f["conforme"] is False and any("Pulou" in x for x in f["desvios"]), "pular etapa obrigatória é desvio")
    r = C.resumo([{**base, **a, "aberto": base["aberto"]}, {**b, "aberto": "2026-10-05T12:21"}, {**c, "aberto": "2026-12-10T10:00"}, {**d, "aberto": "2026-12-20T10:00"}], cfg)
    ok(r["total"] == 4 and r["concluido"] == 1 and r["encerrado_fora"] == 1 and r["parado"] == 1 and r["andamento"] == 1, "totais por status")
    ok(r["encerrados"] == 2 and r["conformes"] == 1 and r["aderencia"] == 50, "aderência = encerrados que seguiram ÷ encerrados")
    ok(next(x for x in r["funil"] if x["etapa"] == "Aguardando liberação")["passaram"] == 3, "funil: quantos passaram por cada etapa")
    ok(C.resumo([{**d, "aberto": "2026-12-20T10:00"}, {**a, "aberto": "2026-09-17T11:03"}], cfg, de="2026-12-01")["total"] == 1, "período pela data de abertura")


def teste_rotas():
    print("[rotas] ligar, ler o Concierge, recalcular")
    cli, banco = preparar()
    L = cli.get("/api/fluxo/conformidade").json()["processos"]
    ok(L[0]["codigo"] == "PROC-020" and L[0]["ligado"] and L[0]["resumo"] is None and not L[1]["ligado"],
       "PROC-020 já vem ligado ao submotivo 'Alterar Pedido'; os outros aparecem sem medição")
    ok(cli.post("/api/fluxo/conformidade/P28/atualizar").status_code == 400, "processo sem submotivo não lê o Concierge")
    C.iniciar("P20", "Wendley", sincrono=True)
    ok(not C.ESTADO["P20"]["rodando"] and not C.ESTADO["P20"]["erro"], "leitura terminou sem erro")
    F = cli.get("/api/fluxo/conformidade/P20").json()
    casos = {c["ticket"]: c for c in F["resultado"]["casos"]}
    ok(set(casos) == {"305901", "311673", "320000", "320001"} and casos["305901"]["pedido"] == "715675", "4 casos do processo, com o pedido do ticket")
    ok(F["resultado"]["total_nao_classificados"] == 1 and F["resultado"]["nao_classificados"][0]["ticket"] == "57365", "assunto igual sem classificação fica à parte")
    ok(F["passos"] == ["Receber a solicitação", "Gerar o novo pedido"] and F["concierge_url"] == "https://concierge.exemplo", "passos do fluxo (sem decisões) para ligar às etapas")
    ok(len([k for k in banco if k[0] == C.COL]) == 1, "uma gravação por processo")
    LIDOS.clear()
    C.iniciar("P20", "Wendley", sincrono=True)
    ok(sorted(LIDOS) == ["320000", "320001"], "na leitura seguinte, ticket encerrado e sem mudança não é aberto de novo")
    cfg = {**F["cfg"], "sla_dias": 30}
    r = cli.put("/api/fluxo/conformidade/P20/cfg", json=cfg)
    ok(r.status_code == 200 and {c["ticket"]: c for c in r.json()["resultado"]["casos"]}["320000"]["status"] != "parado",
       "mudou o prazo → os casos já lidos são recalculados sem ler o Concierge")
    ok(cli.put("/api/fluxo/conformidade/P20/cfg", json={**cfg, "etapas": [{"nome": "A", "tipo": "andamento"}]}).status_code == 400,
       "sem etapa final não salva")
    L = cli.get("/api/fluxo/conformidade").json()["processos"]
    ok(L[0]["resumo"]["total"] == 4 and L[0]["lido_em"], "a lista mostra o resumo do processo")
    R.concierge_liberado = lambda: False
    ok(cli.post("/api/fluxo/conformidade/P20/atualizar").status_code == 423, "chave geral desligada: a Conformidade não lê o Concierge")
    R.concierge_liberado = lambda: True
    C.ESTADO["P20"] = {"rodando": True}
    ok(cli.post("/api/fluxo/conformidade/P20/atualizar").status_code == 409, "segundo clique enquanto lê → aguarde")
    C.ESTADO.clear()


if __name__ == "__main__":
    teste_leitura(); teste_regra(); teste_rotas()
    print("\nTUDO OK ✅" if not FALHAS else f"\n{len(FALHAS)} FALHA(S) ✘")
    sys.exit(1 if FALHAS else 0)
