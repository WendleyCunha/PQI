"""
testes_raspagem.py — RouterKing · Configurações › Raspagem SEM Firestore e SEM rede.

    python testes_raspagem.py

Cobre: leitura completa da página Cargas do dia (status, transportadora, placa, kg, valor, retiradas, motivo,
pedidos), regra de datas (carga de hoje = entrega do próximo dia útil; sexta → segunda), raspagem com login falso
(só GET depois do login) que guarda a programação e gera as ocorrências "No chão", configuração (senha e token
nunca voltam para a tela; em branco mantém), permissão da aba Configurações, programação por dia de entrega
casando com o RouterKing e com o SimpliRoute (só GET), e SimpliRoute sem token = fica de fora.
"""
import copy
import os
import sys

os.environ["RK_CHAVE_RECEBER"] = "chave-teste"
os.environ["RK_RASPAGEM_DESLIGADA"] = "1"
for k in ("CONCIERGE_EMAIL", "CONCIERGE_SENHA", "SIMPLIROUTE_TOKEN"):
    os.environ.pop(k, None)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qualidade as Q  # noqa: E402
import ocorrencias as O  # noqa: E402
import raspagem as R  # noqa: E402
from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

BANCO: dict = {}
_get = lambda col, i: copy.deepcopy(BANCO.get(col, {}).get(i))  # noqa: E731
_set = lambda col, i, d: BANCO.setdefault(col, {}).__setitem__(i, copy.deepcopy(d))  # noqa: E731
_listar = lambda col: [copy.deepcopy(v) for v in BANCO.get(col, {}).values()]  # noqa: E731
USUARIO = {"email": "wendley@ks", "nome": "Wendley", "abas": {}}
OK = 0


def ok(cond, txt):
    global OK
    assert cond, txt
    OK += 1
    print("  ✓", txt)


PAGINA = """
<div class="kpi"><small>No chão</small><b>1</b></div>
<div class="card" id="carga-069871" style="padding:14px 16px;">
  <strong>Carga 069871</strong> <span class="badge tom-ruim">No chão</span>
  <span class="muted">08:07 · KYODAI TRANSPORTES LTDA · DAS4570</span> <span class="muted">12 pedidos · 12 pontos · 552 kg · R$ 39.023</span>
  <p class="muted">Motivo: falta de motorista — Daniel Marques, 10/12 10:47</p>
  <form method="post" action="/operacao/cargas/status"><select name="status"><option value="no_chao" selected>No chão (pede motivo)</option></select></form>
  <details><summary>Pedidos e clientes (2)</summary><table>
    <tr><th>Seq</th><th>Pedido</th><th>NF</th><th>Cliente</th><th>Telefone</th><th>Bairro / cidade</th></tr>
    <tr> <td>000005</td> <td class="mono">750813</td> <td class="mono">000549037/001 </td> <td>JULIO CEZAR</td> <td class="mono">11960966420</td> <td>Varzea da Barra Funda · SAO PAULO/SP</td> </tr>
    <tr> <td>000010</td> <td class="mono">755274</td> <td class="mono">000549038/001 </td> <td>JONATHAN BUENO</td> <td class="mono">11959307335</td> <td>Consolacao · Sao Paulo/SP</td> </tr>
  </table></details>
</div>
<div class="card" id="carga-069856" style="padding:14px 16px;">
  <strong>Carga 069856</strong> <span class="badge tom-neutro">Aguardando</span>
  <span class="muted">07:34 · TRANSPORTADORA ITIBAN LTDA · EFU9G63</span> <span class="muted">15 pedidos · 13 pontos · 1.819 kg · R$ 46.362</span>
  <span class="badge tom-azul" title="Pedidos com NF série RET: retirada de troca">1 retirada</span>
  <details><summary>Pedidos e clientes (1)</summary><table>
    <tr><th>Seq</th><th>Pedido</th><th>NF</th><th>Cliente</th><th>Telefone</th><th>Bairro / cidade</th></tr>
    <tr> <td>000005</td> <td class="mono">753524</td> <td class="mono">000549138/001 </td> <td>GUILHERME S MORAES</td> <td class="mono">11982043754</td> <td>COND NINHO VERDE 2 · PARDINHO/SP</td> </tr>
  </table></details>
</div>
"""


class Resp:
    def __init__(self, url, corpo=""):
        self._url, self._corpo = url, corpo

    def geturl(self):
        return self._url

    def read(self):
        return self._corpo.encode()


class OpenerFalso:
    """Concierge de mentira: login devolve a /operacao/meu-dia; cargas devolve a PAGINA. Registra tudo o que foi pedido."""
    def __init__(self, aceita=True):
        self.aceita, self.pedidos = aceita, []

    def open(self, url, data=None, timeout=0):
        self.pedidos.append(("POST" if data else "GET", url))
        if url.endswith("/operacao/login"):
            return Resp(url, '<input type="hidden" name="_token" value="tok123">')
        if url.endswith("/operacao/login/senha"):
            return Resp(url.replace("/login/senha", "/meu-dia") if self.aceita else url.replace("/senha", ""))
        return Resp(url, PAGINA)


def montar():
    BANCO.clear()
    Q._fs_get, Q._fs_set = _get, _set
    Q._fs_periodo, Q._fs_status_abertos = (lambda col, campo, de, ate: []), (lambda col: [])
    Q.CARGAS.clear()
    Q._CARREGADO.update(ok=False, desde="")
    O._fs_get, O._fs_set, O._fs_listar = _get, _set, _listar
    R._fs_get, R._fs_set = _get, _set
    O.MEM["ocs"], O.CFG["dados"] = None, None
    R.MEM.update(cfg=None, prog={}, simpli={}, chave=None)
    for e in R.ESTADO.values():
        e.update(rodando=False, ultima="", resultado="", erro="", proxima="")
    app = FastAPI()
    Q.ligar(app, usuario_atual=lambda r: USUARIO, exigir_aba=exigir_aba, nivel_aba=lambda r, m, a: int(USUARIO["abas"].get(a, 0)))
    O.ligar(app)
    R.ligar(app)
    return TestClient(app)


def exigir_aba(request, mod, abas, minimo, acao):
    abas = [abas] if isinstance(abas, str) else abas
    if not any(int(USUARIO["abas"].get(a, 0)) >= minimo for a in abas):
        raise HTTPException(403, f"{acao}: sem permissão")


def teste():
    print("Leitura da página Cargas do dia")
    cs = R.ler_programacao(PAGINA, "2026-12-09")
    ok(len(cs) == 2, "duas cargas")
    a, b = cs
    ok(a["numero"] == "069871" and a["status"] == "no_chao" and a["placa"] == "DAS4570" and a["transportadora"].startswith("KYODAI"), "status, placa e transportadora")
    ok(a["motivo"] == "falta de motorista" and a["motivo_por"] == "Daniel Marques" and a["motivo_em"] == "10/12 10:47", "motivo do No chão")
    ok(a["n_pedidos"] == 12 and a["n_pontos"] == 12 and a["kg"] == 552 and a["valor"] == 39023, "pedidos, pontos, kg e valor")
    ok(b["status"] == "aguardando" and b["retiradas"] == 1 and b["kg"] == 1819, "aguardando, retirada e kg com milhar")
    ok([p["pedido"] for p in a["pedidos"]] == ["750813", "755274"] and a["pedidos"][0]["bairro"] == "Varzea da Barra Funda" and a["pedidos"][0]["cidade"] == "SAO PAULO/SP", "pedidos com bairro e cidade")
    ok(a["data_carga"] == "2026-12-09" and a["data_entrega"] == "2026-12-10", "carga de quarta = entrega de quinta")

    print("Datas (dia útil)")
    ok(R.dia_util_seguinte("2026-12-11") == "2026-12-14", "carga de sexta = entrega de segunda")
    ok(R.dia_util_anterior("2026-12-14") == "2026-12-11", "na segunda, as entregas do dia são as cargas de sexta")
    ok(R.datas_para_ler("2026-12-10") == ["2026-12-09", "2026-12-10"], "lê ontem (na rua hoje) e hoje (próxima saída)")

    pq = montar()
    print("Permissão e configuração")
    ok(pq.get("/api/routerking/raspagem").status_code == 403, "sem a aba Configurações não vê")
    USUARIO["abas"] = {"motoristas": 1, "aovivo": 1}
    d = pq.get("/api/routerking/raspagem").json()
    ok(not d["pode_editar"] and not d["concierge"]["tem_senha"] and not d["simpliroute"]["tem_token"], "vê sem poder editar; nada configurado")
    ok(pq.put("/api/routerking/raspagem", json={"concierge": {"email": "x"}}).status_code == 403, "nível 1 não altera")
    USUARIO["abas"] = {"motoristas": 3, "aovivo": 1, "ocorrencias": 2}
    r = pq.put("/api/routerking/raspagem", json={"concierge": {"email": "servico@ks", "senha": "S3gredo!", "min_raspar": 30},
                                                "simpliroute": {"min_puxar": 10}}).json()
    ok(r["concierge"]["tem_senha"] and "senha" not in r["concierge"] and r["concierge"]["email"] == "servico@ks", "senha guardada e nunca volta para a tela")
    ok(BANCO["qld_cadastros"]["rk_raspagem"]["concierge"]["senha"] == "S3gredo!", "fica só no servidor")
    pq.put("/api/routerking/raspagem", json={"concierge": {"senha": "", "min_raspar": 2}})
    ok(R.credenciais()[1] == "S3gredo!" and R.cfg()["concierge"]["min_raspar"] == 5, "senha em branco mantém; intervalo mínimo 5 min")
    ok(pq.post("/api/routerking/raspagem/testar?qual=simpliroute").json()["ok"] is False, "SimpliRoute sem token: fica de fora")
    ok(not R.concierge_liberado() and not R._pode("concierge"), "[v8.40] chave geral começa DESLIGADA: nada entra no Concierge")
    try:
        R.sessao_concierge(); ok(False, "sessão bloqueada com a chave desligada")
    except RuntimeError as e:
        ok("DESLIGADAS" in str(e), "sessão bloqueada com a chave desligada (vale para Carteira, Ocorrências e Conformidade)")
    R.mudar_chave_geral(True, "admin@ks")
    ok(BANCO["qld_cadastros"][R.DOC_CHAVE]["ligado"] is True and R.concierge_liberado(), "ligar grava a chave (quem e quando)")
    ok(not R._pode("simpliroute") and R._pode("concierge"), "laço automático só roda com credencial")

    print("Raspagem (login falso, só leitura)")
    falso = OpenerFalso()
    R.urllib.request.build_opener = lambda *a, **k: falso
    t = pq.post("/api/routerking/raspagem/testar").json()
    ok(t["ok"] and "2 carga(s)" in t["msg"], "testar login")
    falso.pedidos.clear()
    r = pq.post("/api/routerking/raspagem/agora").json()
    ok(r["ok"] and "no chão" in r["msg"], "raspar agora")
    posts = [u for m, u in falso.pedidos if m == "POST" and not u.endswith("/operacao/cliente/buscar")]   # a Busca de cliente é consulta
    ok(posts == [f"{R.url_concierge()}/operacao/login/senha"], "o único POST (fora a Busca de cliente) é o login — nada é gravado no Concierge")
    ok(sorted(BANCO["rk_programacao"]) == sorted(R.datas_para_ler()), "programação guardada por dia de carga")
    ocs = O.ocs().values()
    ok(len(ocs) == 2 and all(o["carga"] == "069871" for o in ocs), "cargas No chão viraram ocorrências (um login só)")
    pq.post("/api/routerking/raspagem/agora")
    ok(len(O.ocs()) == 2, "raspar de novo não duplica ocorrência")
    ok(O.estado_coleta()["ligada"] and O.estado_coleta()["resultado"], "aba Ocorrências mostra a coleta ligada")
    R.urllib.request.build_opener = lambda *a, **k: OpenerFalso(aceita=False)
    r = pq.post("/api/routerking/raspagem/agora").json()
    ok(not r["ok"] and "recusou o login" in r["msg"], "login recusado aparece na tela, sem derrubar nada")

    print("Programação no Ao vivo (+ RouterKing + SimpliRoute)")
    Q.CARGAS["069856"] = {"numero": "069856", "status": "validada", "placa": "EFU9G63", "data_iso": R.hoje(), "pedidos": []}
    R.MEM["simpli"][R.hoje()] = {"lida_em": "x", "visitas": [{"status": "completed", "checkout_time": "2026-12-10T11:05:00", "chaves": ["753524"]}]}
    R.cfg()["simpliroute"]["token"] = "tok"
    p = pq.get("/api/routerking/raspagem/programacao").json()
    ok(p["entrega"] == R.hoje() and p["data_carga"] == R.dia_util_anterior(R.hoje()), "entregas de hoje = cargas do dia útil anterior")
    g = {c["numero"]: c for c in p["cargas"]}
    ok(g["069856"]["no_routerking"] and not g["069871"]["no_routerking"] and p["kpi"]["fora_do_rk"] == 1, "marca o que já está no RouterKing")
    ok(g["069856"]["pedidos"][0]["simpli"]["status"] == "completed", "status da visita no SimpliRoute pelo nº do pedido")
    ok(p["kpi"]["no_chao"] == 1 and p["kpi"]["pedidos"] == 3, "contadores")
    USUARIO["abas"] = {"motoristas": 3}
    ok(pq.get("/api/routerking/raspagem/programacao").status_code == 403, "programação respeita a aba Ao vivo")

    print("SimpliRoute (só GET)")
    metodos = []

    class U:
        def __init__(self, j):
            self.j = j

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            import json
            return json.dumps(self.j).encode()

    def urlopen(req, timeout=0):
        metodos.append(req.get_method())
        ok(req.headers.get("Authorization") == "Token tok", "manda o token no cabeçalho") if len(metodos) == 1 else None
        if "page=2" in req.full_url:
            return U({"results": [{"id": 2, "reference": "PV 755274", "status": "failed"}], "next": None})
        return U({"results": [{"id": 1, "reference": "753524", "title": "GUILHERME", "status": "completed"}],
                  "next": "https://api.simpliroute.com/v1/routes/visits/paginated/?page=2"})
    R.urllib.request.urlopen = urlopen
    r = R.puxar_simpli("2026-12-10")
    ok(r["visitas"] == 2 and r["por_status"] == {"completed": 1, "failed": 1}, "segue a paginação")
    ok(set(metodos) == {"GET"}, "nunca altera nada no SimpliRoute")
    ok(R.simpli_do_dia("2026-12-10")["idx"]["755274"]["status"] == "failed", "acha a visita pelo pedido dentro da referência")


    print("Nota interna no Concierge [v8.26]")
    ABERTO = """<div id="ks-card-conversa">oi</div><div id="ks-card-responder"><form method="post" action="/operacao/caixa/304343/responder" id="ks-form-resp">
      <input type="hidden" name="_token" value="TOK1"><input type="radio" name="publica" value="1" checked><input type="radio" name="publica" value="0">
      <textarea name="texto"></textarea></form></div>
      <form method="post" action="/operacao/caixa/304343/concluir" id="ks-tab-form"><input type="hidden" name="_token" value="TOK3">
      <select name="problema" id="ks-tab-motivo" disabled><option value="Logística" selected>Logística</option></select>
      <span class="muted"> · atual: Apurar</span><select name="etapa"><option value="">— sem etapa —</option></select>
      <input type="text" name="sem_resposta_motivo" value=""><button id="ks-btn-concluir">Concluir</button></form>"""
    FECHADO = """<div id="ks-card-conversa">x</div><form method="post" action="https://portal.kingstarcolchoes.com.br/operacao/caixa/304343/reabrir"><input type="hidden" name="_token" value="TOK2"><button>Reabrir</button></form>"""
    class Op:
        def __init__(self, fechado):
            self.fechado, self.posts, self.nota = fechado, [], ""
        def open(self, url, data=None, timeout=0):
            if data is not None:
                self.posts.append((url, R.urllib.parse.parse_qs(data.decode())))
                if url.endswith("/reabrir"):
                    self.fechado = False
                elif url.endswith("/concluir"):
                    self.fechado = True
                else:
                    self.nota = R.urllib.parse.parse_qs(data.decode())["texto"][0]
            h = (FECHADO if self.fechado else ABERTO).replace("oi</div>", "oi " + self.nota + "</div>")
            class Rsp:
                def read(s2): return h.encode()
                def geturl(s2): return url
            return Rsp()
    op = Op(False)
    r = R.nota_concierge("304343", "[PQI] *Cumprida* ok", op=op)
    u, d = op.posts[0]
    ok(u.endswith("/operacao/caixa/304343/responder") and d["publica"] == ["0"] and d["_token"] == ["TOK1"], "usa o formulário Responder › Nota interna (publica=0)")
    ok(r["conferido"] and not r["reaberto"], "confere a nota na conversa")
    op = Op(True)
    try:
        R.nota_concierge("304343", "x", op=op); ok(False, "encerrado sem reabrir devia parar")
    except R.TicketEncerrado:
        ok(not op.posts, "ticket encerrado: não mexe sem confirmação")
    r = R.nota_concierge("304343", "nota depois de reabrir", reabrir=True, op=op)
    ok([p[0].rsplit("/", 1)[1] for p in op.posts] == ["reabrir", "responder", "concluir"] and r["reaberto"], "com confirmação: Reabrir, a nota e Concluir de novo")
    ok(r["reconcluido"] and not r["aviso"], "voltou para concluído")
    dc = op.posts[2][1]
    ok(dc["etapa"] == ["Apurar"] and "sem_resposta_motivo" in dc and "problema" not in dc, "conclui mantendo a etapa atual e a tabulação")


    print("Endereço do cadastro do cliente [v8.30]")
    e = R.ler_endereco_cadastro("Rua da Fonte, 139, apto 12 · Jardim Bela Vista · SANTO ANDRE - SP · CEP 09040270")
    ok(e["endereco"] == "Rua da Fonte, 139, apto 12" and e["bairro"] == "Jardim Bela Vista" and e["cidade"] == "SANTO ANDRE/SP" and e["cep"] == "09040-270", "lê rua, bairro, cidade e CEP do cadastro")
    import motorista as MT
    hj = R.hoje()
    R.MEM["cargas"] = {"070001": {"numero": "070001", "fonte": "concierge", "data_iso": hj, "rua": {"geo": {"756238": {"lat": 1, "lng": 1, "fonte": "bairro"}}},
                                  "pedidos": [{"pv": "756238", "cliente": "824YEI/99", "bairro": "Jardim Bela Vista", "cidade": "SANTO ANDRE/SP"},
                                              {"pv": "756239", "cliente": "111AAA/01", "endereco": "RUA A, 1", "cep": "01000-000"},
                                              {"pv": "756240", "cliente": "222BBB/01"}]}}
    R.MEM["end"] = {}
    chamadas = []
    class OpC:
        def open(self, req, data=None, timeout=0):
            url = req.full_url if hasattr(req, "full_url") else req
            chamadas.append((url, data is not None))
            if url.endswith("/operacao/cliente") and data is None:
                h = '<form method="post" action="/operacao/cliente/buscar"><input type="hidden" name="_token" value="T9"></form>'
            elif url.endswith("/cliente/buscar"):
                pv = R.urllib.parse.parse_qs(data.decode())["busca"][0]
                h = '<a href="/operacao/caixa/342791">x</a>' if pv == "756238" else "sem atendimentos"
            elif url.endswith("/342791/cadastro"):
                h = json.dumps({"cadastro": {"endereco": "Rua da Fonte, 139 · Jardim Bela Vista · SANTO ANDRE - SP · CEP 09040-270"}})
            else:
                h = ""
            class Rsp:
                def read(s2): return h.encode()
                def geturl(s2): return url
            return Rsp()
    import json
    n = R.completar_enderecos(OpC())
    c = R.cargas_rk()["070001"]
    p0 = c["pedidos"][0]
    ok(n == 1 and p0["endereco"] == "Rua da Fonte, 139" and p0["cep"] == "09040-270" and p0["end_fonte"] == "cadastro", "completou rua e CEP pelo cadastro")
    ok("756238" not in c["rua"]["geo"], "ponto aproximado apagado para localizar de novo pela rua")
    ok(not any("756239" in str(x) for x in chamadas), "quem já tem rua e CEP não é buscado")
    ok(R.enderecos()["222BBB/01"].get("sem") and R.enderecos()["824YEI/99"]["cep"] == "09040-270", "guarda por código (inclusive quem não tem cadastro)")
    antes = len(chamadas)
    R.completar_enderecos(OpC())
    ok(len(chamadas) == antes, "não repete a busca (cache por código; sem cadastro só tenta de novo depois)")
    ok(all(not d or "/cliente/buscar" in u for u, d in chamadas), "no Concierge só consulta (o único POST é a Busca de cliente)")


if __name__ == "__main__":
    teste()
    print(f"\n{OK} verificações OK")
