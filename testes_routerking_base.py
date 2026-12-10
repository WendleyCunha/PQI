"""
testes_routerking_base.py — [v8.8] Base do RouterKing = Ativo › Cargas do dia (Concierge), SEM Firestore.

Cobre: cargas do Concierge viram cargas do RouterKing (sem apagar o que a rua fez), entram no Ao vivo, o motorista
entra pela placa e dá baixa, o PQI corrige a baixa (com registro de quem e do que era), a transportadora vê 100% das
entregas dela e ajusta placa + motorista (a raspagem seguinte não desfaz), placas do Concierge aparecem em Motoristas.
"""
import copy
import os
import sys

os.environ["RK_RASPAGEM_DESLIGADA"] = "1"
os.environ["RK_CHAVE_RECEBER"] = "chave-teste"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qualidade as Q  # noqa: E402
import motorista as M  # noqa: E402
import ocorrencias as O  # noqa: E402
import raspagem as R  # noqa: E402
from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

BANCO: dict = {}


def _get(col, i):
    return copy.deepcopy(BANCO.get(col, {}).get(i))


def _set(col, i, d):
    BANCO.setdefault(col, {})[i] = copy.deepcopy(d)


def _periodo(col, campo, de, ate):
    return [copy.deepcopy(v) for v in BANCO.get(col, {}).values() if de <= v.get(campo, "") <= ate]


def _abertos(col):
    return [copy.deepcopy(v) for v in BANCO.get(col, {}).values() if v.get("aberta")]


def _listar(col):
    return [copy.deepcopy(v) for v in BANCO.get(col, {}).values()]


def ligar_memoria():
    BANCO.clear()
    Q._fs_get, Q._fs_set, Q._fs_periodo, Q._fs_status_abertos = _get, _set, _periodo, _abertos
    M._fs_get, M._fs_set = _get, _set
    O._fs_get, O._fs_set, O._fs_listar = _get, _set, _listar
    Q.buscar_na_carteira = lambda pvs: {}
    Q.CARGAS.clear()
    Q._CARREGADO.update(ok=False, desde="")
    for k in Q.CAD:
        Q.CAD[k] = None
    M.APP["dados"] = None
    M.GPS.clear()
    O.MEM["ocs"] = None
    O.CFG["dados"] = None
    R.MEM["cargas"] = None
    R.MEM["simpli"] = {}
    R.MEM["simpli_idx"] = {}
    import seguranca as seg
    seg._falhas.clear()


USUARIO = {"email": "pcl@ks", "nome": "Ana PCL", "abas": {"aovivo": 3, "motoristas": 3, "ocorrencias": 3, "configuracoes": 3}}


def usuario_atual(request: Request):
    return USUARIO


def nivel_aba(request, mod, aba):
    return int(USUARIO["abas"].get(aba, 0))


def exigir_aba(request, mod, abas, minimo, acao):
    abas = [abas] if isinstance(abas, str) else abas
    if not any(nivel_aba(request, mod, a) >= minimo for a in abas):
        raise HTTPException(403, f"{acao}: sem permissão")


def montar():
    app = FastAPI()
    Q.ligar(app, usuario_atual=usuario_atual, exigir_aba=exigir_aba, nivel_aba=nivel_aba)
    O.ligar(app)
    M.ligar(app)
    return app


OK = 0


def ok(cond, txt):
    global OK
    assert cond, txt
    OK += 1
    print("  ✓", txt)


def prog(hoje, placa="FTN6E69", status="embarcada"):
    ontem = R.dia_util_anterior(hoje)
    return [
        {"numero": "069813", "data_carga": ontem, "data_entrega": hoje, "transportadora": "TRANSPORTADORA ITIBAN LTDA", "placa": placa,
         "status": status, "hora": "07:43", "pedidos": [
             {"seq": "000020", "pedido": "751892", "nf": "548655", "cliente": "MARIA QUITERIA", "telefone": "11946126949", "bairro": "Jd Sao Bernardino", "cidade": "SUZANO/SP"},
             {"seq": "000005", "pedido": "753097", "nf": "548652", "cliente": "PAULO ALBERTO", "telefone": "979541002", "bairro": "Jd Imperador", "cidade": "SUZANO/SP"}]},
        {"numero": "069900", "data_carga": hoje, "data_entrega": R.dia_util_seguinte(hoje), "transportadora": "KYODAI TRANSPORTES", "placa": "KYO1A23",
         "status": "aguardando", "pedidos": [{"seq": "1", "pedido": "760001", "nf": "1", "cliente": "JOSE", "bairro": "Centro", "cidade": "SP"}]},
    ]


def teste():
    ligar_memoria()
    app = montar()
    pq, mot, tr = TestClient(app), TestClient(app), TestClient(app)
    hoje = R.hoje()

    print("Concierge → cargas do RouterKing")
    r = R.materializar(prog(hoje))
    ok(r["novas"] == 2 and r["atualizadas"] == 0, "duas cargas novas")
    ok(R.materializar(prog(hoje)) == {"novas": 0, "atualizadas": 0}, "raspar de novo não duplica nem regrava")
    c = M.rk_carga("069813")
    ok(c["fonte"] == "concierge" and c["placa"] == "FTN6E69" and len(c["pedidos"]) == 2, "carga com placa e pedidos")
    ok(c["pedidos"][0]["pv"] == "751892" and c["pedidos"][0]["cidade"] == "SUZANO/SP", "pedido no formato do RouterKing")
    ok(any(x["numero"] == "069813" for x in M.rk_todas()), "entra na lista única de cargas")
    ok(M.rk_carga("069813")["numero"] == "069813" and BANCO["rk_cargas"]["069813"]["data_entrega"] == hoje, "gravada no banco com a data de entrega")
    try:
        M.rk_carga("999999")
        ok(False, "carga inexistente")
    except HTTPException as e:
        ok(e.status_code == 404, "carga inexistente → 404")

    print("Motoristas: placas do Concierge")
    d = pq.get("/api/routerking/motoristas").json()
    pls = {p["placa"]: p for p in d.get("placas") or []}
    ok("FTN6E69" in pls and "KYO1A23" in pls, "placas do Concierge aparecem em Motoristas")

    print("App do motorista na carga do Concierge")
    r = mot.post("/api/motorista/login", json={"placa": "FTN6E69", "senha": M.SENHA_INICIAL})
    ok(r.status_code == 200, "entra pela placa da carga do Concierge")
    mot.post("/api/motorista/senha", json={"nova": "rota2026", "repetir": "rota2026"})
    ok(mot.get("/api/motorista/me").json().get("logado"), "sessão do app aberta (o nome do motorista vem do PQI/transportadora)")
    vivo = pq.get("/api/routerking/ao-vivo").json()
    nums = [x["numero"] for x in vivo.get("cargas") or []]
    ok("069813" in nums, "carga do Concierge aparece no Ao vivo")
    cv = next(x for x in vivo["cargas"] if x["numero"] == "069813")
    ok(cv.get("fonte") == "concierge" and cv.get("data_entrega") == hoje, "Ao vivo sabe a fonte e a data de entrega")

    print("PQI corrige a baixa do app")
    c = M.rk_carga("069813")
    M.rua(c)["pedidos"]["751892"] = {"desfecho": "entregue", "em": "2026-12-10T10:00:00", "por": "Daniel Marques", "fonte": "app"}
    M.rk_gravar(c)
    ok(pq.put("/api/routerking/cargas/069813/pedido/751892/desfecho", json={"desfecho": "xx"}).status_code == 400, "desfecho inválido recusa")
    ok(pq.put("/api/routerking/cargas/069813/pedido/751892/desfecho", json={"desfecho": "retorno"}).status_code == 400, "retorno sem motivo recusa")
    r = pq.put("/api/routerking/cargas/069813/pedido/751892/desfecho", json={"desfecho": "retorno", "motivo": "Cliente ausente"})
    ok(r.status_code == 200 and r.json()["desfecho"] == "retorno", "PQI muda entregue → retorno")
    ev = M.rua(M.rk_carga("069813"))["pedidos"]["751892"]
    ok(ev["fonte"] == "pqi" and "(PQI)" in ev["por"] and ev["corrigidos"][0]["desfecho"] == "entregue", "fica quem corrigiu e o que era")
    ok(BANCO["rk_cargas"]["069813"]["rua"]["pedidos"]["751892"]["desfecho"] == "retorno", "correção gravada na carga do Concierge")
    r = pq.put("/api/routerking/cargas/069813/pedido/751892/desfecho", json={"desfecho": "pendente"})
    ok(r.status_code == 200 and not M.rua(M.rk_carga("069813"))["pedidos"]["751892"].get("desfecho"), "volta a pendente")
    USUARIO["abas"]["aovivo"] = 1
    ok(pq.put("/api/routerking/cargas/069813/pedido/751892/desfecho", json={"desfecho": "entregue"}).status_code == 403, "só visualizar não corrige")
    USUARIO["abas"]["aovivo"] = 3

    print("Correção pode (ou não) gerar pendência na transportadora")
    n0 = len(O.ocs())
    pq.put("/api/routerking/cargas/069813/pedido/753097/desfecho", json={"desfecho": "entregue"})
    ok(len(O.ocs()) == n0, "correção sem pendência fica só no PQI")
    ok(pq.put("/api/routerking/cargas/069813/pedido/753097/desfecho", json={"desfecho": "retorno", "motivo": "Ausente", "pendencia": {"tipo": "reentrega"}}).status_code == 400,
       "pendência sem o que fazer é recusada")
    r = pq.put("/api/routerking/cargas/069813/pedido/753097/desfecho", json={"desfecho": "retorno", "motivo": "Cliente não recebeu",
               "pendencia": {"tipo": "baixa_errada", "combinado": "Reentregar amanhã e registrar no app", "data": "2030-01-02"}}).json()
    oc = O.ocs().get(r["pendencia"])
    ok(oc and oc["transportadora"] == "itiban" and oc["pedido"] == "753097" and oc["tipo"] == "baixa_errada" and oc["data_combinada"] == "2030-01-02",
       "gera a pendência para a transportadora da carga")
    ok(M.rua(M.rk_carga("069813"))["pedidos"]["753097"]["pendencia"] == r["pendencia"], "a correção guarda o número da pendência")
    pq.put("/api/routerking/cargas/069813/pedido/753097/desfecho", json={"desfecho": "pendente"})

    print("Portal da transportadora: 100% das entregas + placa e motorista")
    ok(tr.get("/api/transportadora/entregas").status_code == 401, "sem login não vê")
    tr.post("/api/transportadora/login", json={"usuario": "itiban", "senha": O.SENHA_INICIAL})
    tr.post("/api/transportadora/senha", json={"nova": "itiban2026", "repetir": "itiban2026"})
    ok(any(o["pedido"] == "753097" for o in tr.get("/api/transportadora/ocorrencias?status=todas").json()["ocorrencias"]), "a pendência aparece no portal")
    d = tr.get("/api/transportadora/entregas").json()
    nums = [x["numero"] for x in d["cargas"]]
    ok(nums == ["069813"], "vê só as cargas dela (ontem e hoje)")
    ok(len(d["cargas"][0]["pedidos"]) == 2, "vê todos os pedidos da carga")
    ok(tr.put("/api/transportadora/entregas/069900/placa", json={"placa": "ABC1D23", "motorista": "X"}).status_code == 404, "não mexe na carga de outra")
    ok(tr.put("/api/transportadora/entregas/069813/placa", json={"placa": "ABC1D23", "motorista": ""}).status_code == 400, "pede o nome do motorista")
    r = tr.put("/api/transportadora/entregas/069813/placa", json={"placa": "abc-1d23", "motorista": "Carlos Souza", "motivo": "troca de caminhão"})
    ok(r.status_code == 200 and r.json()["placa"] == "ABC1D23" and r.json()["motorista"] == "Carlos Souza", "troca placa e motorista")
    c = M.rk_carga("069813")
    ok(c["placa_editada"] and c["trocas_placa"][-1]["por"].endswith("(transportadora)"), "fica registrado que foi a transportadora")
    ok(not M.rua(c).get("saida"), "placa nova: o motorista entra de novo no app")
    R.materializar(prog(hoje, status="em_rota"))
    c = M.rk_carga("069813")
    ok(c["placa"] == "ABC1D23" and c["placa_concierge"] == "FTN6E69" and c["conc"]["status"] == "em_rota",
       "raspagem seguinte atualiza o status mas não desfaz a placa ajustada")
    ok(tr.get("/api/transportadora/entregas").json()["cargas"][0]["motorista"] == "Carlos Souza", "portal mostra o motorista novo")
    r = mot.post("/api/motorista/login", json={"placa": "ABC1D23", "senha": M.SENHA_INICIAL})
    ok(r.status_code == 200, "motorista entra com a placa nova")

    print("PQI troca a placa da carga do Concierge")
    r = pq.put("/api/routerking/cargas/069900/placa", json={"placa": "KYO9Z99", "motorista": "Lucas", "motivo": "teste"})
    ok(r.status_code == 200 and M.rk_carga("069900")["placa"] == "KYO9Z99", "PQI troca placa e motorista")

    print("SimpliRoute (só leitura): andamento quando o app ainda não registrou")
    R.MEM["simpli"][hoje] = {"lida_em": "x1", "visitas": [
        {"title": "ABC1D23|069813|04KIB3|PAULO ALBERTO", "status": "completed", "checkout_time": f"{hoje}T15:07:52Z",
         "address": "RUA CATUMBI, 1213,03021000,Catumbi,Sao Paulo,SP", "chaves": []},
        {"title": "ABC1D23|069813|0XYZ9|OUTRA PESSOA", "status": "failed", "checkout_time": "", "address": "", "chaves": []}]}
    R.MEM.get("simpli_idx", {}).pop(hoje, None)
    vivo = pq.get("/api/routerking/ao-vivo").json()
    cv = next(x for x in vivo["cargas"] if x["numero"] == "069813")
    pa = next(p for p in cv["pedidos"] if p["pv"] == "753097")
    ok(pa["desfecho"] == "entregue" and pa["fonte"] == "simpli" and pa["em"] == f"{hoje}T12:07:52", "casa por carga + nome; hora em Brasília")
    ok(cv["cont"]["entregue"] == 1 and cv["cont"]["sem_baixa_erp"] == 0 and cv["fase"] == "rua", "conta no card, sem virar 'sem baixa ERP'")
    pm = next(p for p in cv["pedidos"] if p["pv"] == "751892")
    ok(not pm["desfecho"], "cliente sem visita no SimpliRoute fica pendente")
    det = pq.get("/api/routerking/cargas/069813/pedido/753097").json()
    ok(det["endereco"] == "RUA CATUMBI, 1213" and det["cep"] == "03021-000" and det["cliente"] == "04KIB3", "endereço e código do cliente vêm do SimpliRoute")
    c = M.rk_carga("069813")
    M.rua(c)["pedidos"]["753097"] = {"desfecho": "retorno", "motivo": "Ausente", "em": f"{hoje}T16:00:00", "por": "app", "fonte": "app"}
    M.rk_gravar(c)
    pa = next(p for p in next(x for x in pq.get("/api/routerking/ao-vivo").json()["cargas"] if x["numero"] == "069813")["pedidos"] if p["pv"] == "753097")
    ok(pa["desfecho"] == "retorno" and pa["fonte"] == "app", "o app manda sobre o SimpliRoute")
    d = tr.get("/api/transportadora/entregas").json()
    ok(sum(1 for p in d["cargas"][0]["pedidos"] if p["desfecho"]) == 1, "portal também mostra o andamento")

    print("Placa nova digitada pela transportadora → conferência no PQI")
    pls = tr.get("/api/transportadora/placas").json()["placas"]
    ok(any(x["placa"] == "ABC1D23" and x["minha"] for x in pls) and "KYO9Z99" in [x["placa"] for x in pls], "lista as placas cadastradas (as dela primeiro)")
    r = tr.put("/api/transportadora/entregas/069813/placa", json={"placa": "ZZZ9Z99", "motorista": "Novo Motorista"}).json()
    ok(r["conferir"] is True, "placa inexistente salva e vai para conferência")
    cv = next(x for x in pq.get("/api/routerking/ao-vivo").json()["cargas"] if x["numero"] == "069813")
    ok(cv["placa_conferir"]["placa"] == "ZZZ9Z99" and cv["placa"] == "ZZZ9Z99", "PQI vê a placa a conferir")
    ok(tr.get("/api/transportadora/entregas").json()["cargas"][0]["placa_conferir"] is True, "portal mostra 'aguardando conferência'")
    ok(pq.put("/api/routerking/cargas/069813/placa/conferida").status_code == 200, "PQI confere")
    ok(not M.rk_carga("069813").get("placa_conferir"), "conferida sai da lista")
    ok(pq.put("/api/routerking/cargas/069813/placa/conferida").status_code == 409, "conferir de novo não")
    r = tr.put("/api/transportadora/entregas/069813/placa", json={"placa": "ABC1D23", "motorista": "Carlos Souza"}).json()
    ok(r["conferir"] is False, "placa cadastrada não pede conferência")

    print("Data combinada lida do ticket do Concierge")
    def bloco(quem, hora, txt, nota=False):
        return (f'<div {"data-nota-interna=\"1\"" if nota else ""} style="x"><p class="muted">\n <b style="color:inherit;">{quem}</b>\n · 10/12 {hora} {"· NOTA INTERNA" if nota else ""}\n </p>\n'
                f'<p style="margin:0;white-space:pre-line;">{txt}</p></div>\n')
    aviso = bloco("daniel@ks", "10:49", "Olá! ... A nova data é <b>11/12/2026</b>. Se esse dia não funcionar...")
    pag = lambda corpo: f'<div id="ks-card-conversa">{corpo}</div><div id="ks-card-responder">4. Falar com a equipe DATA COMBINADA: 01/01</div>'
    L = lambda corpo: R.ler_alinhamento(R._texto_html(R._so_conversa(pag(corpo))), "2026-12-10")
    ok(L(aviso)["status"] == "sugerida" and L(aviso)["data"] == "2026-12-11", "só o aviso: data sugerida")
    ok(L(aviso + bloco("JONATHAN (cliente)", "11:00", "Posso receber"))["status"] == "combinada", "cliente aceitou: combinada")
    bot = aviso + bloco("Julio (cliente)", "10:53", "Preciso de outra data") + bloco("Atendimento automático", "10:53", "Escolha:\n1. Sábado, 12/12\n4. Falar com a equipe") \
        + bloco("Julio (cliente)", "10:54", "Quarta, 16/12") + bloco("Atendimento automático", "10:54", "Cliente escolheu a nova data 16/12/2026 pelo bot. FALTA ALTERAR A DATA NO PROTHEUS.", True)
    ok(L(bot)["data"] == "2026-12-16" and "bot" in L(bot)["origem"], "escolha do bot: 16/12")
    falar = aviso + bloco("SILVIA (cliente)", "10:51", "Falar com a equipe") + bloco("SILVIA (cliente)", "10:51", "Bom dia")
    ok(L(falar)["status"] == "aguardando", "falar com a equipe: aguardando")
    eq = L(falar + bloco("ana@ks", "12:00", "DATA COMBINADA: 18/12", True))
    ok(eq["status"] == "combinada" and eq["data"] == "2026-12-18" and "equipe" in eq["origem"], "nota DATA COMBINADA: 18/12")
    o = O.nova({"tipo": "reentrega", "pedido": "750813", "carga": "069871", "transportadora": "itiban", "data_combinada": "2026-12-11",
                "data_sugerida": True, "origem": "ativo", "chave": "ativo:069871:750813:2026-12-09"}, "king", "Coleta")
    O.gravar(o)
    ok(O.aplicar_alinhamento(o["id"], {**L(bot), "ticket": "343139"}) and O.ocs()[o["id"]]["data_combinada"] == "2026-12-16"
       and not O.ocs()[o["id"]]["data_sugerida"], "ocorrência recebe a data real")
    ok(not O.aplicar_alinhamento(o["id"], {**L(bot), "ticket": "343139"}), "mesma leitura não regrava")
    O.aplicar_alinhamento(o["id"], {**L(falar), "ticket": "343139"})
    ok(not O.vencida(O.ocs()[o["id"]]), "aguardando alinhamento não vence")
    oc = next(x for x in tr.get("/api/transportadora/ocorrencias?status=todas").json()["ocorrencias"] if x["id"] == o["id"])
    ok(oc["alinhamento"]["status"] == "aguardando", "portal da transportadora vê o alinhamento")

    print("Conversas › Geral (padrão) e Ao vivo guardado")
    from datetime import date as _d, timedelta as _td
    velha = (_d.fromisoformat(hoje) - _td(days=4)).isoformat()
    R.materializar([{"numero": "060001", "data_carga": velha, "data_entrega": velha, "transportadora": "KYODAI", "placa": "OLD1A11",
                     "status": "embarcada", "pedidos": [{"seq": "1", "pedido": "700001", "cliente": "ANTIGO", "bairro": "B", "cidade": "SP"}]}])
    cv = M.rk_carga("060001"); M.rua(cv)["chegada"] = {"em": velha + "T18:00:00"}
    M.rua(cv)["chats"] = {"700001": {"atual": None, "atendimentos": [{"id": "x", "motivo": "Outro", "msgs": [{"de": "frota", "nome": "Ana", "txt": "oi", "em": velha + "T10:00:00"}]}]}}
    M.rk_gravar(cv)
    ok("060001" not in [x["numero"] for x in pq.get("/api/routerking/ao-vivo").json()["cargas"]], "Ao vivo do dia: carga antiga não entra")
    rg = pq.get("/api/routerking/ao-vivo?data=geral")
    ok("060001" in [x["numero"] for x in rg.json()["cargas"]] and rg.json()["geral"] is True, "Geral: entra a carga antiga com conversa")
    M.AV_TTL = 60
    r1 = pq.get("/api/routerking/ao-vivo"); r2 = pq.get("/api/routerking/ao-vivo")
    ok(r2.headers["x-rk-cache"] == "guardado" and r1.json()["cargas"] == r2.json()["cargas"], "segunda consulta sai do guardado")
    c = M.rk_carga("069813"); M.rua(c)["pedidos"]["751892"] = {"desfecho": "entregue", "em": hoje + "T15:00:00", "por": "app", "fonte": "app"}; M.rk_gravar(c)
    r3 = pq.get("/api/routerking/ao-vivo")
    p3 = next(p for p in next(x for x in r3.json()["cargas"] if x["numero"] == "069813")["pedidos"] if p["pv"] == "751892")
    ok(r3.headers["x-rk-cache"] == "novo" and p3["desfecho"] == "entregue", "gravou → refaz na hora")
    M.AV_TTL = 8

    print("Motorista cadastrado na placa aparece no card")
    R.materializar([{"numero": "069950", "data_carga": hoje, "data_entrega": R.dia_util_seguinte(hoje), "transportadora": "KYODAI", "placa": "EFW7255",
                     "status": "aguardando", "pedidos": [{"seq": "1", "pedido": "770001", "cliente": "X", "bairro": "B", "cidade": "SP"}]}])
    ok(next(x for x in pq.get("/api/routerking/ao-vivo").json()["cargas"] if x["numero"] == "069950")["motorista"] == "", "sem cadastro: a definir")
    M.ligar_motorista_placa("Nilton Manoel", "EFW7255", "teste")
    ok(next(x for x in pq.get("/api/routerking/ao-vivo").json()["cargas"] if x["numero"] == "069950")["motorista"] == "Nilton Manoel",
       "cadastrado em Configurações: nome no card")

    print("Tela nova do Concierge (código, endereço e itens) + trava de segurança")
    h = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "testes_concierge_novo.html"), encoding="utf-8").read()
    cs = R.ler_programacao(h, hoje)
    p2 = cs[0]["pedidos"][1]
    ok(len(cs[0]["pedidos"]) == 2 and p2["cod_cliente"] == "8C2B7I" and p2["cep"] == "18640-000" and p2["endereco"].startswith("ROD CASTELO"),
       "lê código do cliente, rua e CEP")
    ok(cs[0]["pedidos"][0]["itens"][1] == {"qtd": 2, "desc": "BOX SUEDE PRETO 079X198X25 INOV"}, "lê os itens")
    ok(len(O.ler_cargas_html(h, hoje)) == 2, "carga no chão da tela nova vira ocorrência")
    R.materializar(cs)
    pk = M.rk_carga("069901")["pedidos"][1]
    ok(pk["cliente"] == "8C2B7I/99" and pk["entregar"][0]["qtd"] == 1 and pk["endereco"].startswith("ROD"), "vai para o RouterKing (app do motorista)")
    vazia = [{**cs[0], "pedidos": []}]
    R.materializar(vazia)
    ok(len(M.rk_carga("069901")["pedidos"]) == 2, "leitura vazia não apaga os pedidos")
    try:
        class Op:
            def open(self, *a, **k):
                class Rr:
                    def geturl(s): return "x"
                    def read(s): return h.replace('<table', '<tabela').encode()
                return Rr()
        R.sessao_concierge = lambda: Op()
        R.raspar_concierge([hoje])
        ok(False, "tela mudou")
    except RuntimeError as e:
        ok("mudou" in str(e), "tela mudou: raspagem para e mantém os dados")

    print("Senha da placa definida pelo PQI e regras do app")
    ok(pq.put("/api/routerking/placas/ABC1D23/senha", json={"senha": "123"}).status_code == 400, "senha curta é recusada")
    ok(pq.put("/api/routerking/placas/ABC1D23/senha", json={"senha": "Nova@2027"}).status_code == 200, "PQI grava a senha")
    m2 = TestClient(app)
    ok(m2.post("/api/motorista/login", json={"placa": "ABC1D23", "senha": "Nova@2027"}).status_code == 200, "motorista entra com a senha nova")
    ok(TestClient(app).post("/api/motorista/login", json={"placa": "ABC1D23", "senha": M.SENHA_INICIAL}).status_code != 200, "a senha antiga não vale mais")
    pl = next(x for x in pq.get("/api/routerking/motoristas").json()["placas"] if x["placa"] == "ABC1D23")
    ok(pl["acesso"] == "propria" and pl["senha_por"], "Configurações mostra quem definiu")
    ok(pq.put("/api/routerking/cfg", json={"km_laranja": 1, "km_vermelho": 3}).status_code == 400, "vermelho maior que laranja é recusado")
    r = pq.put("/api/routerking/cfg", json={"raio_chegada_m": 300, "km_laranja": 5, "km_vermelho": 1.5}).json()
    ok(r["raio_chegada_m"] == 300 and r["km_laranja"] == 5 and M.cor_km(4) == "laranja" and M.cor_km(1) == "vermelho" and M.raio_chegada() == 300,
       "raio e faixas de distância valem na hora")

    print("Link do cliente: mapa quando o motorista está perto")
    pq.put("/api/routerking/cfg", json={"km_laranja": 7, "km_vermelho": 2, "cliente_mapa": True})
    cm = M.rk_carga("069813"); pv0 = cm["pedidos"][0]["pv"]; k0 = M.chave_pv(pv0)
    M.rua(cm)["pedidos"].pop(k0, None)
    M.rua(cm)["saida"] = {"em": hoje + "T08:00:00", "nome": "Carlos Souza"}
    M.rua(cm).setdefault("geo", {})[k0] = {"lat": -23.55, "lng": -46.63, "fonte": "endereço"}
    M.rk_gravar(cm)
    tok = next(t for t, v in M.rua(cm)["links"].items() if k0 in v["pvs"])
    M.GPS[M.norm_placa(cm["placa"])] = {"lat": -23.50, "lng": -46.63, "prec": 10, "em": M.agora(), "t": M.time.time(), "fonte": "gps"}
    d1 = TestClient(app).get(f"/api/entrega/{tok}").json()
    ok(d1["km"] and d1["km"] > 2 and d1["mapa"] and d1["mapa"]["destino"]["lat"] == -23.55, "na faixa laranja o cliente recebe o mapa")
    M.GPS[M.norm_placa(cm["placa"])] = {"lat": -23.20, "lng": -46.63, "prec": 10, "em": M.agora(), "t": M.time.time(), "fonte": "gps"}
    ok(TestClient(app).get(f"/api/entrega/{tok}").json()["mapa"] is None, "longe: sem mapa, só o km")
    pq.put("/api/routerking/cfg", json={"cliente_mapa": False})
    M.GPS[M.norm_placa(cm["placa"])] = {"lat": -23.50, "lng": -46.63, "prec": 10, "em": M.agora(), "t": M.time.time(), "fonte": "gps"}
    ok(TestClient(app).get(f"/api/entrega/{tok}").json()["mapa"] is None, "regra desligada: sem mapa")
    pq.put("/api/routerking/cfg", json={"cliente_mapa": True})

    print("Tentativas de login aparecem em Configurações (com o motivo)")
    TestClient(app).post("/api/motorista/login", json={"placa": "ABC1D23", "senha": "errada!!"})
    TestClient(app).post("/api/motorista/login", json={"placa": "QQQ0Q00", "senha": M.SENHA_INICIAL})
    tl = pq.get("/api/routerking/motoristas").json()
    ok(tl["tentativas_login"][0]["placa"] == "QQQ0Q00" and "sem carga" in tl["tentativas_login"][0]["motivo"], "placa desconhecida: motivo claro")
    ok("senha própria" in tl["tentativas_login"][1]["motivo"], "senha errada: motivo claro")
    ok(tl["senha_inicial"] == M.SENHA_INICIAL and M.DURACAO_SESSAO == 30 * 86400, "senha inicial visível para quem edita; login dura 30 dias")

    print(f"\n{OK} verificações OK")


if __name__ == "__main__":
    teste()
