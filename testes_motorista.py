"""
testes_motorista.py — testes do app do motorista e do painel ao vivo SEM Firestore.

    python testes_motorista.py

Cobre: login pela placa com a senha inicial e troca obrigatória, escolha do motorista,
só carga VALIDADA aparece, a palavra nunca sai no app, palavra ligada/desligada por
motorista, bloqueio depois de N erros e liberação pelo PCL, retorno com motivo e foto
obrigatória, parcial, reenvio offline sem duplicar, correção em 15 min, chegada no CD,
painel ao vivo (contadores, palavra, baixa no ERP), reset da senha derrubando a sessão,
GPS e permissão por aba.
"""
import copy
import os
import sys

os.environ.setdefault("RK_SISTEMICA_DESLIGADA", "1")   # [v8.40] o vigia não roda sozinho no teste
os.environ.setdefault("MOTORISTA_GEO", "0")   # [v6.1] nos testes nada sai para a internet (OpenStreetMap/BrasilAPI)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qualidade as Q  # noqa: E402
import motorista as M  # noqa: E402
from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

# ── banco na memória ──────────────────────────────────────────────────────
BANCO: dict = {}


def _get(col, i):
    return copy.deepcopy(BANCO.get(col, {}).get(i))


def _set(col, i, d):
    BANCO.setdefault(col, {})[i] = copy.deepcopy(d)


def _periodo(col, campo, de, ate):
    return [copy.deepcopy(v) for v in BANCO.get(col, {}).values() if de <= v.get(campo, "") <= ate]


def _abertos(col):
    return [copy.deepcopy(v) for v in BANCO.get(col, {}).values() if v.get("aberta")]


def ligar_memoria():
    BANCO.clear()
    Q._fs_get, Q._fs_set, Q._fs_periodo, Q._fs_status_abertos = _get, _set, _periodo, _abertos
    M._fs_get, M._fs_set = _get, _set
    Q.buscar_na_carteira = lambda pvs: {}
    Q.CARGAS.clear()
    Q._CARREGADO.update(ok=False, desde="")
    for k in Q.CAD:
        Q.CAD[k] = None
    M.APP["dados"] = None
    M.AV_TTL = 0   # o teste mexe direto na memória (simula o tempo passando): sem o Ao vivo guardado
    M.GPS.clear()
    import seguranca as seg
    seg._falhas.clear()


# ── PQI de teste com login falso (mesma regra de aba do main.py) ─────────
USUARIO = {"email": "pcl@ks", "nome": "Ana PCL", "abas": {}}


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
    M.ligar(app)
    return app


OK = 0


def ok(cond, txt):
    global OK
    assert cond, txt
    OK += 1
    print("  ✓", txt)


def importar(numero, placa, pvs):
    peds = [{"seq": str(i + 1), "tipo": "VENDA", "pv": pv, "nf": f"9{i}", "cliente": f"C{i}", "nome": nome, "endereco": "Rua A, 1",
             "bairro": "Centro", "cidade": "SAO PAULO", "entregar": [{"desc": "CMP TESTE 138", "qtd": qtd}], "obs": []}
            for i, (pv, nome, qtd) in enumerate(pvs)]
    return Q.importar_mapa({"data_mapa": Q.datetime.now().strftime("%d/%m/%Y"), "arquivo": "teste.pdf",
                            "cargas": [{"numero": numero, "placa": placa, "transportadora": "KYODAI", "pedidos": peds}]},
                           {"por": "PCL", "email": "pcl@ks"})


FOTO = "data:image/jpeg;base64," + "A" * 200


# ══════════════════════════════════════════════════════════════════════════
def teste_fluxo():
    ligar_memoria()
    Q.placas()["ABC1D23"] = {"motorista": "João Ferreira"}
    importar("064201", "ABC1D23", [("739812", "Ana Rocha", 1), ("739835", "Carlos Dias", 2), ("739840", "Fernanda Melo", 1), ("739851", "Roberto Nunes", 3)])
    importar("064299", "XYZ9K87", [("740001", "Outra Placa", 1)])
    app = montar()
    mot = TestClient(app)      # celular do motorista
    pq = TestClient(app)       # PQI (login falso)

    print("Login pela placa")
    r = mot.post("/api/motorista/login", json={"placa": "abc-1d23", "senha": "errada"})
    ok(r.status_code == 401, "senha errada não entra")
    r = mot.post("/api/motorista/login", json={"placa": "ZZZ0Z00", "senha": M.SENHA_INICIAL})
    ok(r.status_code == 401, "placa que não existe não entra nem com a senha inicial")
    r = mot.post("/api/motorista/login", json={"placa": "abc-1d23", "senha": M.SENHA_INICIAL})
    ok(r.status_code == 200 and r.json()["trocar_senha"], "senha inicial entra e exige troca (placa digitada com traço e minúscula)")
    ok([m["nome"] for m in r.json()["motoristas"]] == ["João Ferreira"], "o nome do Cadastros → placa já aparece para escolher")
    ok(mot.get("/api/motorista/cargas").status_code == 403, "sem trocar a senha não vê carga")
    ok(mot.post("/api/motorista/senha", json={"nova": M.SENHA_INICIAL, "repetir": M.SENHA_INICIAL}).status_code == 400, "não aceita a própria senha inicial")
    ok(mot.post("/api/motorista/senha", json={"nova": "abc", "repetir": "abc"}).status_code == 400, "senha curta recusada")
    r = mot.post("/api/motorista/senha", json={"nova": "rota2026", "repetir": "rota2026"})
    ok(r.status_code == 200, "trocou a senha")
    ok(mot.get("/api/motorista/cargas").json()["motorista"]["nome"] == "João Ferreira", "trocou a senha e já entra nas entregas do motorista da placa (sem escolher)")
    mid_joao = r.json()["motoristas"][0]["id"]
    ok(mot.post("/api/motorista/quem", json={"id": "m00000000"}).status_code == 404, "motorista de outra placa não serve")
    r = mot.post("/api/motorista/quem", json={"nome_novo": "Marcos Lima"})
    ok(r.status_code == 403 and not any(m["nome"] == "Marcos Lima" for m in M.app_cfg()["motoristas"].values()),
       "app NÃO cadastra motorista novo: o nome vem da placa no PQI")
    ok(mot.post("/api/motorista/quem", json={"id": mid_joao}).status_code == 200, "João assume a placa")

    print("Cargas e palavra")
    r = mot.get("/api/motorista/cargas").json()
    ok([c["numero"] for c in r["cargas"]] == ["064201"], "só a carga VALIDADA da própria placa aparece")
    txt = str(r)
    palavras = BANCO[Q.COL_CARGAS]["064201"]["rua"]["palavras"]
    ok(len(set(palavras.values())) == 4, "cada pedido ganhou uma palavra diferente")
    ok(not any(w in txt for w in palavras.values()), "nenhuma palavra sai na resposta do app")
    ok(r["cargas"][0]["palavra_ligada"] is False, "palavra desligada por padrão")
    USUARIO["abas"] = {"motoristas": 3, "aovivo": 2}
    ms = pq.get("/api/routerking/motoristas").json()
    joao = next(m for m in ms["motoristas"] if m["nome"] == "João Ferreira")
    r = pq.put(f"/api/routerking/motoristas/{joao['id']}", json={"nome": "João Ferreira", "placas": joao["placas"], "palavra": True})
    ok(r.status_code == 200 and r.json()["palavra"] is True, "PCL liga a palavra só para o João")
    ok(mot.get("/api/motorista/cargas").json()["cargas"][0]["palavra_ligada"] is True, "app do João passa a pedir a palavra")

    print("Baixas na rua")
    r = mot.post("/api/motorista/cargas/064201/pedido/739812", json={"desfecho": "entregue"})
    ok(r.json()["resultado"] == "pede_palavra", "ENTREGUE sem palavra: o app pede a palavra")
    r = mot.post("/api/motorista/cargas/064201/pedido/739812", json={"desfecho": "entregue", "palavra": "naoexiste"})
    ok(r.json()["resultado"] == "palavra_errada" and r.json()["restam"] == 4, "palavra errada conta tentativa")
    w = palavras[Q.num_chave("739812")]
    r = mot.post("/api/motorista/cargas/064201/pedido/739812", json={"desfecho": "entregue", "palavra": w.lower() + " ", "cid": "a1", "lat": -23.5, "lng": -46.6})
    ok(r.json()["resultado"] == "ok", "palavra certa (minúscula, com espaço) libera ENTREGUE")
    r = mot.post("/api/motorista/cargas/064201/pedido/739812", json={"desfecho": "entregue", "palavra": w, "cid": "a1"})
    ok(r.json()["resultado"] == "ok", "reenvio do mesmo registro (sem sinal) não duplica nem dá erro")
    ok(mot.post("/api/motorista/cargas/064201/pedido/739812", json={"desfecho": "retorno", "motivo": "Cliente ausente", "cid": "x9"}).status_code == 409,
       "outro registro no mesmo pedido é recusado")
    for _ in range(5):
        mot.post("/api/motorista/cargas/064201/pedido/739835", json={"desfecho": "entregue", "palavra": "chute"})
    ok(mot.post("/api/motorista/cargas/064201/pedido/739835", json={"desfecho": "entregue", "palavra": palavras[Q.num_chave("739835")]}).status_code == 423,
       "depois de 5 erros trava até o PCL liberar (nem a palavra certa passa)")
    r = mot.post("/api/motorista/cargas/064201/pedido/739835/liberacao", json={"motivo": "Cliente não recebeu a mensagem"})
    ok(r.status_code == 200 and r.json()["pedidos"][1]["liberacao"] == "pendente", "motorista pede liberação")
    av = pq.get("/api/routerking/ao-vivo").json()
    ok(av["kpi"]["liberacoes"] == 1, "painel ao vivo mostra o pedido de liberação")
    r = pq.put("/api/routerking/cargas/064201/liberacao/739835", json={"acao": "liberar", "nota": "cliente confirmou por telefone"})
    ok(r.status_code == 200 and r.json()["liberacao"]["status"] == "liberada", "PCL libera")
    r = mot.post("/api/motorista/cargas/064201/pedido/739835", json={"desfecho": "entregue", "cid": "b1"})
    ok(r.json()["resultado"] == "ok", "liberado pelo PCL: registra ENTREGUE sem palavra")
    ok(BANCO[Q.COL_CARGAS]["064201"]["rua"]["pedidos"][Q.num_chave("739835")]["palavra_ok"] is False, "fica registrado que entrou SEM palavra")
    ok(mot.post("/api/motorista/cargas/064201/pedido/739840", json={"desfecho": "retorno"}).status_code == 400, "retorno exige motivo")
    ok(mot.post("/api/motorista/cargas/064201/pedido/739840", json={"desfecho": "retorno", "motivo": "Avaria no transporte"}).status_code == 400,
       "retorno exige foto")
    r = mot.post("/api/motorista/cargas/064201/pedido/739840", json={"desfecho": "retorno", "motivo": "Avaria no transporte", "foto": FOTO, "cid": "c1"})
    ok(r.json()["resultado"] == "ok" and len(BANCO[M.COL_FOTOS]) == 1, "retorno com avaria grava a foto")
    ok(mot.post("/api/motorista/cargas/064201/chegada", json={}).status_code == 409, "não fecha a carga com pedido sem registro")
    r = mot.post("/api/motorista/cargas/064201/pedido/739851", json={"desfecho": "parcial", "motivo": "Cliente ausente", "palavra": palavras[Q.num_chave("739851")],
                                                                     "linhas": [{"i": 0, "qtd": 2}], "cid": "d1"})
    ok(r.status_code == 400, "parcial sem foto é recusado (foto obrigatória)")
    r = mot.post("/api/motorista/cargas/064201/pedido/739851", json={"desfecho": "parcial", "motivo": "Cliente ausente", "palavra": palavras[Q.num_chave("739851")],
                                                                     "linhas": [{"i": 0, "qtd": 2}], "cid": "d1", "foto": FOTO})
    ok(r.json()["resultado"] == "ok", "entrega PARCIAL: 2 de 3 peças voltam")
    ok(sum(1 for x in BANCO[Q.COL_CARGAS]["064201"]["retorno"]["itens"] if x["fonte"] == "app") == 3, "Retorno já recebe as peças do app (1 do retorno + 2 do parcial)")
    r = mot.post("/api/motorista/cargas/064201/pedido/739851/desfazer")
    ok(r.status_code == 200 and not r.json()["pedidos"][3]["desfecho"], "motorista corrige o próprio registro em até 15 min")
    ok(sum(1 for x in BANCO[Q.COL_CARGAS]["064201"]["retorno"]["itens"] if x["fonte"] == "app") == 1, "corrigir tira do Retorno as peças daquele registro")
    mot.post("/api/motorista/cargas/064201/pedido/739851", json={"desfecho": "parcial", "motivo": "Cliente ausente", "palavra": palavras[Q.num_chave("739851")],
                                                                "linhas": [{"i": 0, "qtd": 2}], "cid": "d2", "foto": FOTO})

    print("GPS e painel ao vivo")
    ok(mot.post("/api/motorista/gps", json={"lat": -23.56, "lng": -46.64, "prec": 12}).json()["ok"], "GPS recebido")
    av = pq.get("/api/routerking/ao-vivo").json()
    c = av["cargas"][0]
    ok(c["fase"] == "rua" and c["pos"]["lat"] == -23.56, "carga aparece NA RUA com a posição ao vivo")
    ok(c["cont"] == {**c["cont"], "entregue": 2, "retorno": 1, "parcial": 1, "pendente": 0}, "contadores batem (2 entregues, 1 retorno, 1 parcial)")
    ok(c["cont"]["pecas_esperadas"] == 3 and c["cont"]["pecas_recebidas"] == 0, "3 peças esperadas no CD, nenhuma recebida ainda")
    ok(c["pedidos"][0]["palavra"] == w, "o PCL vê a palavra (suporte)")
    ok(c["cont"]["sem_baixa_erp"] == 3, "3 pedidos entregues/parciais esperando baixa no ERP")
    ok(pq.put("/api/routerking/cargas/064201/baixa-erp/739840", json={"feito": True}).status_code == 409, "retorno não recebe baixa de entrega")
    r = pq.put("/api/routerking/cargas/064201/baixa-erp/739812", json={"feito": True})
    ok(r.status_code == 200 and r.json()["baixa_erp"]["por"] == "Ana PCL", "PCL marca a baixa no ERP com o nome dele")
    ok(mot.post("/api/motorista/cargas/064201/pedido/739812/desfazer").status_code == 409, "depois da baixa no ERP o motorista não corrige mais")
    r = mot.post("/api/motorista/cargas/064201/chegada", json={})
    ok(r.status_code == 200 and r.json()["chegada"], "Cheguei no CD fecha a rua")
    ok(mot.post("/api/motorista/cargas/064201/pedido/739812/desfazer").status_code == 409, "depois da chegada, só o PCL corrige")
    ok(pq.get("/api/routerking/ao-vivo").json()["cargas"][0]["fase"] == "chegou", "painel mostra a carga no CD")
    cg = BANCO[Q.COL_CARGAS]["064201"]
    ok(cg["status"] == "em_retorno" and all(not x["recebido"] for x in cg["retorno"]["itens"]), "a carga já está Em retorno, com as peças informadas aguardando o CD")
    ok(any("motorista" in h["por"] for h in cg["historico"]), "histórico da carga registra o motorista e a placa")
    pal = pq.get("/api/routerking/palavras").json()
    ok(any(x["pv"] == "739812" and x["palavra"] == w and x["exigida"] for x in pal), "lista de palavras do dia para o ERP")

    print("Senha, reset e permissões")
    USUARIO["abas"] = {"aovivo": 1}
    ok(pq.post("/api/routerking/placas/ABC1D23/resetar").status_code == 403, "só quem tem a aba Motoristas (Editar) reseta")
    ok(pq.put("/api/routerking/cargas/064201/baixa-erp/739835", json={"feito": True}).status_code == 403, "Visualizar não marca baixa")
    USUARIO["abas"] = {"motoristas": 3}
    ok(pq.post("/api/routerking/placas/ABC1D23/resetar").status_code == 200, "reset da senha")
    ok(mot.get("/api/motorista/cargas").status_code == 401, "reset derruba o celular logado")
    r = mot.post("/api/motorista/login", json={"placa": "ABC1D23", "senha": "rota2026"})
    ok(r.status_code == 401, "senha antiga não vale mais")
    r = mot.post("/api/motorista/login", json={"placa": "ABC1D23", "senha": M.SENHA_INICIAL})
    ok(r.status_code == 200 and r.json()["trocar_senha"], "volta a entrar com a inicial e precisa trocar")
    USUARIO["abas"] = {}
    ok(pq.get("/api/routerking/ao-vivo").status_code == 403, "sem a aba, sem painel ao vivo")
    for _ in range(5):
        mot.post("/api/motorista/login", json={"placa": "ABC1D23", "senha": "x"})
    ok(mot.post("/api/motorista/login", json={"placa": "ABC1D23", "senha": M.SENHA_INICIAL}).status_code == 429, "5 erros bloqueiam a placa por alguns minutos")


def entrar(cli, placa, nome, senha_nova="rota2026", iniciar=False):
    r = cli.post("/api/motorista/login", json={"placa": placa, "senha": M.SENHA_INICIAL})
    assert r.status_code == 200, r.text
    r = cli.post("/api/motorista/senha", json={"nova": senha_nova, "repetir": senha_nova})
    ms = {m["nome"]: m["id"] for m in r.json()["motoristas"]}
    r = cli.post("/api/motorista/quem", json={"id": ms[nome]})
    assert r.status_code == 200, r.text
    if iniciar:   # [v6.6] os dados das entregas só descem para o celular depois do "Iniciar rota"
        for c in cli.get("/api/motorista/cargas").json()["cargas"]:
            cli.post(f"/api/motorista/cargas/{c['numero']}/saida", json={})


def teste_placas():
    """Placa sem traço em tudo, login de placa vinda do PDF com traço, troca de placa e volta para a montagem."""
    print("Placa sem traço, troca de placa e volta para a montagem")
    ligar_memoria()
    # dados como estavam em produção: cadastro e carga com traço, motorista de teste só no cadastro do app
    BANCO.setdefault(Q.COL_CAD, {})["placas"] = {"itens": {"FIB-3J44": {"motorista": "Samuel Martins", "em": "2026-11-01T08:00:00"}}}
    BANCO[Q.COL_CAD][M.DOC_APP] = {"placas": {}, "motoristas": {"m1234abcd": {"nome": "Wendley Cunha", "placas": ["FHZ-5B04"], "palavra": False, "ativo": True}}}
    importar("068600", "FIB-3J44", [("800001", "Cliente Um", 1), ("800002", "Cliente Dois", 1), ("800003", "Cliente Tres", 1)])
    importar("068601", "EQO-3572", [("800010", "Cliente Dez", 1)])
    BANCO[Q.COL_CARGAS]["068601"]["placa"] = "EQO-3572"   # gravada pela versão antiga, com traço
    Q.CARGAS.clear(); Q._CARREGADO.update(ok=False, desde=""); Q.CAD["placas"] = None; M.APP["dados"] = None
    app = montar()
    sam, wen, sam2, pq = TestClient(app), TestClient(app), TestClient(app), TestClient(app)

    ok(Q.carga("068600")["placa"] == "FIB3J44", "PDF com traço (FIB-3J44) → carga gravada sem traço")
    ok(Q.carga("068601")["placa"] == "EQO3572", "carga antiga com traço passa para sem traço ao carregar")
    ok(list(Q.placas()) == ["FIB3J44"] and list(BANCO[Q.COL_CAD]["placas"]["itens"]) == ["FIB3J44"], "cadastro de placas migrado para sem traço")
    ok(Q.carga("068600")["motorista"] == "Samuel Martins", "a placa do PDF já traz o motorista do cadastro")
    ok(M.app_cfg()["motoristas"]["m1234abcd"]["placas"] == ["FHZ5B04"], "placas do cadastro de motoristas do app sem traço")

    entrar(sam, "FIB-3J44", "Samuel Martins")
    ok([c["numero"] for c in sam.get("/api/motorista/cargas").json()["cargas"]] == ["068600"], "Samuel entra com FIB-3J44 e vê a carga do PDF")
    ok(sam2.post("/api/motorista/login", json={"placa": "fib 3j44", "senha": "rota2026"}).status_code == 200, "entra também digitando fib 3j44")
    entrar(wen, "FHZ5B04", "Wendley Cunha")
    ok(wen.get("/api/motorista/cargas").json()["cargas"] == [], "placa só no cadastro de motoristas (FHZ5B04) também entra")

    ok(sam.post("/api/motorista/cargas/068600/saida", json={}).status_code == 200, "Samuel inicia a rota")
    r = sam.post("/api/motorista/cargas/068600/pedido/800001", json={"desfecho": "entregue", "cid": "x1"})
    ok(r.status_code == 200, "Samuel entrega o 1º pedido")

    USUARIO["abas"] = {"retorno": 3}
    ok(pq.put("/api/routerking/cargas/068600/placa", json={"placa": "FHZ5B04"}).status_code == 403, "trocar placa exige PCL ou Ao vivo")
    USUARIO["abas"] = {"aovivo": 2}
    ok(pq.put("/api/routerking/cargas/068600/placa", json={"placa": "FIB3J44"}).status_code == 400, "mesma placa recusada")
    r = pq.put("/api/routerking/cargas/068600/placa", json={"placa": "fhz-5b04", "motivo": "caminhão quebrou"})
    ok(r.status_code == 200 and r.json()["placa"] == "FHZ5B04" and r.json()["pendentes"] == 2, "PCL troca a placa: 2 entregas pendentes passam para FHZ5B04")
    c = Q.carga("068600")
    ok(c["trocas_placa"][0]["de"] == "FIB3J44" and c["trocas_placa"][0]["motivo"] == "caminhão quebrou", "troca fica no histórico da carga")
    ok(not c["rua"].get("saida"), "a rota volta a esperar o motorista novo iniciar")
    ok(sam.get("/api/motorista/cargas").json()["cargas"] == [], "a placa antiga deixa de ver a carga")
    ok(sam.post("/api/motorista/cargas/068600/pedido/800002", json={"desfecho": "entregue", "cid": "x2"}).status_code == 404, "placa antiga não registra mais nada")
    cs = wen.get("/api/motorista/cargas").json()["cargas"]
    ok([x["numero"] for x in cs] == ["068600"], "a placa nova assume a carga")
    ok(wen.post("/api/motorista/cargas/068600/saida", json={}).status_code == 200, "motorista novo inicia a rota")
    ok(wen.post("/api/motorista/cargas/068600/pedido/800002", json={"desfecho": "entregue", "cid": "y1"}).status_code == 200, "placa nova registra as pendentes")
    ok(Q.carga("068600")["rua"]["pedidos"][Q.num_chave("800001")]["desfecho"] == "entregue", "o que o Samuel registrou continua na carga")
    viva = next(g for g in pq.get("/api/routerking/ao-vivo").json()["cargas"] if g["numero"] == "068600")
    ok(viva["placa"] == "FHZ5B04", "Ao vivo mostra a placa nova")

    print("Voltar para a montagem")
    USUARIO["abas"] = {"pcl": 3, "cadastros": 3}
    ok(pq.post("/api/qualidade/montagem/voltar", json={"numeros": ["068601"]}).status_code == 409, "com a fase 1 ligada não volta (voltaria sozinha ao Retorno)")
    ok(pq.put("/api/qualidade/cadastros/listas", json={"exigir_conferencia": True}).status_code == 200, "liga a fase 2")
    ok(pq.get("/api/qualidade/cargas/068601").json()["volta_montagem"] is True, "detalhe avisa que a carga pode voltar")
    r = pq.post("/api/qualidade/montagem/voltar", json={"de": Q.hoje()}).json()
    ok(r["voltaram"] == ["068601"], "lote leva para a montagem a carga sem retorno nem app")
    ok(any(x["numero"] == "068600" for x in r["puladas"]), "carga já na rua fica onde está")
    ok(Q.carga("068601")["status"] == "importada", "carga volta para Aguardando montagem")
    Q.CARGAS.clear(); Q._CARREGADO.update(ok=False, desde="")
    ok(Q.carga("068601")["status"] == "importada", "continua na montagem depois de recarregar do banco")

    print("PDF novo depois da troca")
    r = importar("068600", "FIB-3J44", [("800001", "Cliente Um", 1), ("800002", "Cliente Dois", 1), ("800004", "Cliente Quatro", 1)])
    ok("068600" in r["bloqueadas"] and Q.carga("068600")["status"] == "validada", "carga na rua não é trocada por PDF novo")
    ok(pq.put("/api/qualidade/cargas/068601/placa", json={"placa": "FHZ5B04"}).status_code == 200, "troca a placa de uma carga ainda na montagem")
    importar("068601", "EQO-3572", [("800010", "Cliente Dez", 1), ("800011", "Cliente Onze", 1)])
    ok(Q.carga("068601")["placa"] == "FHZ5B04", "PDF novo com a placa antiga não desfaz a troca")
    importar("068601", "GHI-7J88", [("800010", "Cliente Dez", 1)])
    ok(Q.carga("068601")["placa"] == "GHI7J88", "PDF novo com outra placa manda")
    wen.post("/api/motorista/cargas/068600/pedido/800003", json={"desfecho": "entregue", "cid": "y2"})
    ok(wen.post("/api/motorista/cargas/068600/chegada", json={}).status_code == 200, "motorista novo registra a chegada")
    ok(pq.put("/api/qualidade/cargas/068600/placa", json={"placa": "FIB3J44"}).status_code == 409, "depois da chegada não troca mais a placa")


def teste_chat():
    """[v5.5] Chat motorista ↔ frota por cliente: motivo na 1ª vez, Voltar não encerra, frota responde e encerra; fica gravado."""
    print("Chat motorista ↔ frota (Ao vivo)")
    ligar_memoria()
    Q.placas()["ABC1D23"] = {"motorista": "João Ferreira"}
    importar("064501", "ABC1D23", [("739812", "Ana Rocha", 1), ("739835", "Carlos Dias", 2)])
    app = montar()
    mot, pq = TestClient(app), TestClient(app)
    entrar(mot, "ABC1D23", "João Ferreira", iniciar=True)
    base = "/api/motorista/cargas/064501/pedido/739812/chat"
    r = mot.get(base).json()
    ok(r["atual"] is None and r["motivos"] == ["Ausente", "Avaria", "Escadas"], "sem chat aberto: o app mostra os 3 motivos padrão")
    ok(mot.post(base, json={"texto": "oi"}).status_code == 400, "não abre sem escolher o motivo")
    ok(mot.post(base, json={"motivo": "Inventado"}).status_code == 400, "motivo fora da lista recusado")
    r = mot.post(base, json={"motivo": "Ausente"}).json()
    ok(r["atual"]["motivo"] == "Ausente", "motorista escolhe Ausente e abre o atendimento")
    ok(r["atual"]["prazo_min"] == 15 and 14 * 60 < r["atual"]["restante_seg"] <= 15 * 60, "contagem regressiva de 15 min começa ao escolher o motivo")
    mot.post(base, json={"texto": "Cliente não atende o interfone"})
    r = mot.get(base).json()
    ok(r["atual"]["motivo"] == "Ausente" and r["atual"]["msgs"][-1]["txt"] == "Cliente não atende o interfone", "Voltar e entrar de novo: continua o mesmo chat, sem pedir motivo")

    USUARIO["abas"] = {"aovivo": 2}
    av = pq.get("/api/routerking/ao-vivo").json()
    ped = next(p for p in av["cargas"][0]["pedidos"] if p["pv"] == "739812")
    ok(ped["chat"]["aberto"] and ped["chat"]["nao_lidas"] == 1 and av["kpi"]["chats_abertos"] == 1, "Ao vivo mostra o chat aberto e 1 mensagem nova")
    ok(14 * 60 < ped["chat"]["restante_seg"] <= 15 * 60, "Ao vivo mostra a mesma contagem regressiva")
    a = BANCO[Q.COL_CARGAS]["064501"]["rua"]["chats"]["739812"]["atendimentos"][0]
    a["prazo_ts"] -= 16 * 60; Q.CARGAS["064501"]["rua"]["chats"]["739812"]["atendimentos"][0]["prazo_ts"] -= 16 * 60
    ok(pq.get("/api/routerking/ao-vivo").json()["cargas"][0]["pedidos"][0]["chat"]["restante_seg"] < 0, "prazo estourado fica negativo (tela mostra em vermelho)")
    cli = pq.get("/api/routerking/cargas/064501/pedido/739812").json()
    ok(cli["nome"] == "Ana Rocha" and cli["endereco"] == "Rua A, 1" and cli["itens"][0]["desc"] == "CMP TESTE 138", "frota vê o cliente completo (endereço e peças)")
    ok(cli["palavra"] and cli["palavra"] == BANCO[Q.COL_CARGAS]["064501"]["rua"]["palavras"]["739812"], "frota vê a palavra-chave do cliente")
    ok(cli["chat"]["atual"]["msgs"][-1]["de"] == "motorista", "frota vê a conversa")
    ok(pq.get("/api/routerking/ao-vivo").json()["cargas"][0]["pedidos"][0]["chat"]["nao_lidas"] == 0, "abrir o cliente marca como lido")
    ok(pq.post("/api/routerking/cargas/064501/pedido/739812/chat", json={"texto": "Aguarde 10 min e tente de novo"}).status_code == 200, "frota responde")
    cs = mot.get("/api/motorista/cargas").json()["cargas"][0]["pedidos"]
    ok(next(p for p in cs if p["pv"] == "739812")["chat"]["nao_lidas"] == 1, "app mostra 1 resposta nova da frota")
    ok(mot.get(base).json()["atual"]["msgs"][-1]["de"] == "frota", "motorista lê a resposta")
    ok(mot.get("/api/motorista/cargas").json()["cargas"][0]["pedidos"][0]["chat"]["nao_lidas"] == 0, "lida pelo motorista")
    ok(pq.post("/api/routerking/cargas/064501/pedido/739835/chat", json={"texto": "x"}).status_code == 409, "frota não escreve em cliente sem chat aberto")
    USUARIO["abas"] = {"aovivo": 1}
    ok(pq.post("/api/routerking/cargas/064501/pedido/739812/chat", json={"texto": "x"}).status_code == 403, "só Visualizar no Ao vivo não responde")
    USUARIO["abas"] = {"aovivo": 2}
    r = pq.post("/api/routerking/cargas/064501/pedido/739812/chat/encerrar", json={"texto": "reagendado"}).json()
    ok(r["atual"] is None and r["atendimentos"][0]["fechado_por"], "frota encerra o atendimento")
    ok(mot.get(base).json()["atual"] is None, "depois de encerrado, o app pede o motivo de novo")
    c = BANCO[Q.COL_CARGAS]["064501"]
    at = c["rua"]["chats"]["739812"]["atendimentos"][0]
    ok(len(at["msgs"]) == 4 and any(h["acao"] == "chat com a frota aberto" for h in c["historico"]), "conversa inteira gravada na carga (cliente) e no histórico")

    USUARIO["abas"] = {"motoristas": 3}
    ok(pq.put("/api/routerking/cfg", json={"motivos_chat": []}).status_code == 400, "não deixa a lista de motivos vazia")
    r = pq.put("/api/routerking/cfg", json={"motivos_chat": ["Ausente", "Avaria", "Escadas", "Endereço não encontrado", "ausente"]}).json()
    ok(r["motivos_chat"] == ["Ausente", "Avaria", "Escadas", "Endereço não encontrado"] and r["tentativas"] == 5, "PQI adiciona motivo (sem repetir) e mantém as tentativas")
    ok("Endereço não encontrado" in mot.get(base).json()["motivos"], "app passa a mostrar o motivo novo")
    r = pq.put("/api/routerking/cfg", json={"motivos_chat": ["Ausente", "Escadas"]}).json()
    ok(r["motivos_chat"] == ["Ausente", "Escadas"], "PQI remove motivos")
    ok(pq.put("/api/routerking/cfg", json={"chat_minutos": 0}).status_code == 400, "prazo fora de 1–120 min recusado")
    ok(pq.put("/api/routerking/cfg", json={"chat_minutos": 20}).json()["chat_minutos"] == 20, "PQI ajusta o prazo do atendimento")
    ok(mot.post(base, json={"motivo": "Avaria"}).status_code == 400, "motivo removido não abre mais chat")
    r = mot.post(base, json={"motivo": "Escadas"}).json()
    ok(r["atual"]["prazo_min"] == 20, "o próximo atendimento já usa o prazo novo")


def teste_excluir_motorista():
    """[v5.6] Excluir motorista: o celular sai; só volta quando a placa aparecer de novo num PDF importado."""
    print("Excluir motorista")
    ligar_memoria()
    Q.placas()["ABC1D23"] = {"motorista": "João Ferreira"}
    importar("064601", "ABC1D23", [("739812", "Ana Rocha", 1)])
    app = montar()
    mot, pq = TestClient(app), TestClient(app)
    entrar(mot, "ABC1D23", "João Ferreira")
    USUARIO["abas"] = {"motoristas": 3}
    ms = pq.get("/api/routerking/motoristas").json()["motoristas"]
    mid = next(m["id"] for m in ms if m["nome"] == "João Ferreira")
    ok(pq.delete(f"/api/routerking/motoristas/{mid}").status_code == 403, "excluir exige o nível Excluir na aba")
    USUARIO["abas"] = {"motoristas": 4}
    ok(pq.delete(f"/api/routerking/motoristas/{mid}").json()["excluido"] == "João Ferreira", "PQI exclui o motorista")
    ok(mot.get("/api/motorista/cargas").status_code == 403, "o celular do motorista excluído perde as cargas (volta para a escolha do motorista)")
    ok(all(m["nome"] != "João Ferreira" for m in pq.get("/api/routerking/motoristas").json()["motoristas"]), "não volta sozinho pelo cadastro da placa")
    for e in M.app_cfg()["excluidos"].values():
        e["em"] = "2000-01-02T00:00:00"   # a exclusão foi antes do PDF novo (no teste tudo acontece no mesmo segundo)
    Q.CARGAS["064601"]["versoes"][-1]["em"] = "2000-01-01T00:00:00"
    importar("064602", "ABC-1D23", [("739999", "Beto Lima", 1)])
    ok(any(m["nome"] == "João Ferreira" for m in pq.get("/api/routerking/motoristas").json()["motoristas"]), "volta quando a placa aparece de novo num PDF")


def teste_sem_sinal_e_cotacao():
    """[v5.10] Baixa feita sem sinal (palavra conferida no envio; errada → frota valida) e COTAÇÃO (UF ≠ SP ou Rua da Aviação, 350)."""
    print("Sem sinal e cotação")
    ligar_memoria()
    Q.placas()["ABC1D23"] = {"motorista": "João Ferreira"}
    importar("064701", "ABC1D23", [("830001", "Ana Rocha", 1), ("830002", "Beto Lima", 1), ("830003", "Caio Reis", 1)])
    c = Q.carga("064701")
    c["pedidos"][1]["cep"] = "30140-071"                  # Belo Horizonte (MG)
    c["pedidos"][2]["endereco"] = "RUA DA AVIACAO, 350"   # transportadora de cotação, em SP
    Q.gravar(c)
    app = montar()
    mot, pq = TestClient(app), TestClient(app)
    entrar(mot, "ABC1D23", "João Ferreira", iniciar=True)
    USUARIO["abas"] = {"motoristas": 3}
    mid = next(m["id"] for m in pq.get("/api/routerking/motoristas").json()["motoristas"] if m["nome"] == "João Ferreira")
    pq.put(f"/api/routerking/motoristas/{mid}", json={"nome": "João Ferreira", "placas": ["ABC1D23"], "palavra": True, "ativo": True})
    car = mot.get("/api/motorista/cargas").json()["cargas"][0]
    cot = {p["pv"]: p["cotacao"] for p in car["pedidos"]}
    ok(cot["830001"] is None, "cliente em SP: entrega normal")
    ok(cot["830002"]["uf"] == "MG", "CEP de MG: COTAÇÃO (MG) no app")
    ok("AVIACAO" in cot["830003"]["motivo"].upper(), "Rua da Aviação, 350: COTAÇÃO no app")
    ok(car["pedidos"][0]["nf"] and "obs" in car["pedidos"][0], "app recebe os dados completos da entrega (NF, observações)")
    pal = BANCO[Q.COL_CARGAS]["064701"]["rua"]["palavras"]
    base = "/api/motorista/cargas/064701/pedido/"
    r = mot.post(base + "830001", json={"desfecho": "entregue", "palavra": pal["830001"], "cid": "o1", "offline_em": "2026-11-06T10:15:00"}).json()
    ok(r["resultado"] == "ok" and not r["validar_palavra"], "sem sinal com a palavra CERTA: baixa normal quando o sinal volta")
    r = mot.post(base + "830002", json={"desfecho": "entregue", "palavra": "ERRADA", "cid": "o2", "offline_em": "2026-11-06T10:40:00"}).json()
    ok(r["resultado"] == "ok" and r["validar_palavra"], "sem sinal com a palavra ERRADA: entrega enviada e sinalizada para a frota")
    ok(mot.post(base + "830002", json={"desfecho": "entregue", "palavra": "ERRADA", "cid": "o2", "offline_em": "2026-11-06T10:40:00"}).json()["resultado"] == "ok",
       "reenvio do mesmo registro não duplica")
    ok(mot.post(base + "830003", json={"desfecho": "entregue", "palavra": "ERRADA", "cid": "x3"}).json()["resultado"] == "palavra_errada",
       "COM sinal, palavra errada continua barrando (como antes)")
    USUARIO["abas"] = {"aovivo": 2}
    ped = {p["pv"]: p for p in pq.get("/api/routerking/ao-vivo").json()["cargas"][0]["pedidos"]}
    ok(ped["830002"]["validar_palavra"]["status"] == "pendente" and ped["830002"]["validar_palavra"]["digitada"] == "ERRADA", "Ao vivo mostra para a frota validar")
    ok(ped["830002"]["cotacao"]["uf"] == "MG" and ped["830001"]["offline_em"] == "2026-11-06T10:15:00", "Ao vivo mostra a cotação e a hora registrada sem sinal")
    ok(pq.put("/api/routerking/cargas/064701/validar-palavra/830001", json={"acao": "aceitar"}).status_code == 409, "nada a validar quando a palavra conferiu")
    r = pq.put("/api/routerking/cargas/064701/validar-palavra/830002", json={"acao": "aceitar"}).json()
    ok(r["status"] == "aceita", "frota valida a entrega")
    ev = BANCO[Q.COL_CARGAS]["064701"]["rua"]["pedidos"]["830002"]
    ok(ev["desfecho"] == "entregue" and ev["palavra_ok"] is False and ev["liberacao"]["status"] == "liberada", "fica como entregue liberado pela frota")
    mot.post(base + "830003", json={"desfecho": "entregue", "palavra": "OUTRA", "cid": "o3", "offline_em": "2026-11-06T11:00:00"})
    r = pq.put("/api/routerking/cargas/064701/validar-palavra/830003", json={"acao": "reabrir"}).json()
    ok(r["status"] == "reaberta" and not BANCO[Q.COL_CARGAS]["064701"]["rua"]["pedidos"]["830003"].get("desfecho"), "frota reabre: o motorista registra de novo")
    d = pq.get("/api/routerking/cargas/064701/pedido/830002").json()
    ok(d["cotacao"]["uf"] == "MG" and d["evento"]["validar_palavra"]["status"] == "aceita", "ficha/PDF trazem a cotação e a validação")
    ok(Q.cotacao({"cep": "09580-500", "endereco": "RUA DA AVIACAO, 3500"}) is None and Q.uf_do_cep("88010-000") == "SC", "regra: só o número 350; UF pelo CEP")

    print("Cotação configurável (Motoristas e app → Cotação)")
    USUARIO["abas"] = {"motoristas": 2}
    ok(pq.put("/api/routerking/cfg", json={"cotacao": {"ufs_locais": ["SP"], "enderecos": []}}).status_code == 403, "só quem edita Motoristas e app muda a regra")
    USUARIO["abas"] = {"motoristas": 3}
    ok(pq.put("/api/routerking/cfg", json={"cotacao": {"ufs_locais": [], "enderecos": []}}).status_code == 400, "precisa de pelo menos uma UF de entrega direta")
    r = pq.put("/api/routerking/cfg", json={"cotacao": {"ufs_locais": ["sp", "MG"], "enderecos": [{"rua": "Av. das Nações Unidas", "numero": "12.901"}]}}).json()
    ok(r["cotacao"] == {"ufs_locais": ["MG", "SP"], "enderecos": [{"rua": "AV. DAS NAÇÕES UNIDAS", "numero": "12901"}]}, "grava UFs e endereços (Rua da Aviação removida)")
    ok(Q.cotacao({"cep": "30140-071"}) is None, "MG virou entrega direta: deixa de ser cotação")
    ok(Q.cotacao({"cep": "06000-000", "endereco": "RUA DA AVIACAO, 350"}) is None, "endereço removido deixa de ser cotação")
    ok(Q.cotacao({"cep": "04794-000", "endereco": "AVENIDA DAS NACOES UNIDAS, 12901"})["uf"] == "SP", "endereço novo (escrito diferente) vira cotação")
    ok(Q.cotacao({"cep": "88010-000"})["uf"] == "SC", "UF fora da lista continua cotação")
    car = mot.get("/api/motorista/cargas").json()["cargas"][0]
    ok(next(p for p in car["pedidos"] if p["pv"] == "830002")["cotacao"] is None, "o app já reflete a regra nova")


def teste_chegou_e_fotos():
    """[v6.1] Pendente → CHEGOU conferindo latitude/longitude do endereço; foto no chat; resposta da frota acende o aviso."""
    print("Chegou no cliente, foto no chat e aviso da frota")
    ligar_memoria()
    M.GEO_FILA.clear()
    Q.placas()["ABC1D23"] = {"motorista": "João Ferreira"}
    importar("064601", "ABC1D23", [("750001", "Ana Rocha", 1), ("750002", "Carlos Dias", 1), ("750003", "Sem Mapa", 1)])
    consultas = []

    def geo_falso(p):
        consultas.append(p["pv"])
        return None if p["pv"] == "750003" else {"lat": -23.550000, "lng": -46.633000, "fonte": "endereço"}
    orig = M.geocodificar
    M.geocodificar = geo_falso
    try:
        app = montar()
        mot, pq = TestClient(app), TestClient(app)
        entrar(mot, "ABC1D23", "João Ferreira", iniciar=True)
        mot.get("/api/motorista/cargas")
        ok(len(M.GEO_FILA) == 3, "ao abrir as cargas, os endereços entram na fila de coordenadas")
        M._geo_trabalhar()
        mot.get("/api/motorista/cargas")
        ok(sorted(consultas) == ["750001", "750002", "750003"] and not M.GEO_FILA, "cada endereço é consultado uma vez só")
        car = mot.get("/api/motorista/cargas").json()["cargas"][0]
        ps = {p["pv"]: p for p in car["pedidos"]}
        ok(ps["750001"]["destino"] == {"lat": -23.55, "lng": -46.633, "fonte": "endereço"} and ps["750003"]["destino"] is None, "app recebe a coordenada do endereço (ou nada, se não achou)")
        ok(car["raio_chegada_m"] == M.RAIO_CHEGADA_M and ps["750001"]["chegou"] is None, "raio de chegada vai para o app; pedido segue Pendente")
        ok(len(consultas) == 3, "abrir de novo não consulta outra vez (fica guardado)")

        base = "/api/motorista/cargas/064601/pedido/"
        ok(mot.post(base + "750001/chegou", json={"auto": True}).status_code == 400, "sem GPS não marca chegada")
        ok(mot.post(base + "750001/chegou", json={"lat": -23.5600, "lng": -46.6330, "auto": True}).status_code == 409, "automático a ~1,1 km NÃO vira Chegou")
        r = mot.post(base + "750001/chegou", json={"lat": -23.5512, "lng": -46.6330, "prec": 20, "auto": True}).json()
        k = r["chegou"]
        ok(k["conferido"] and 100 <= k["dist_m"] <= 150 and k["auto"], "a ~130 m do endereço vira CHEGOU conferido pelo GPS")
        ok(next(p for p in r["carga"]["pedidos"] if p["pv"] == "750001")["chegou"]["em"], "o app já recebe o pedido como Chegou")
        ok(mot.post(base + "750001/chegou", json={"lat": 0, "lng": 0}).json()["chegou"]["em"] == k["em"], "marcar de novo não muda a primeira chegada")
        k2 = mot.post(base + "750002/chegou", json={"lat": -23.5700, "lng": -46.6330}).json()["chegou"]
        ok(not k2["conferido"] and k2["dist_m"] > 2000, "botão Cheguei longe do endereço registra, mas como NÃO conferido")
        k3 = mot.post(base + "750003/chegou", json={"lat": -23.5, "lng": -46.6}).json()["chegou"]
        ok(k3["sem_endereco"] and k3["dist_m"] is None and not k3["conferido"], "endereço sem coordenada: registra pelo GPS do motorista")
        c = BANCO[Q.COL_CARGAS]["064601"]
        ok(any(h["acao"] == "chegou no cliente" and "LONGE" in str(h) for h in c["historico"]), "chegada fica no histórico da carga")
        USUARIO["abas"] = {"aovivo": 2}
        av = pq.get("/api/routerking/ao-vivo").json()["cargas"][0]
        ok(av["pedidos"][0]["chegou"]["conferido"] and av["cont"]["chegou"] == 3, "Ao vivo da frota mostra quem já CHEGOU")
        mot.post(base + "750001", json={"cid": "x1", "desfecho": "entregue"})
        ok(pq.get("/api/routerking/ao-vivo").json()["cargas"][0]["cont"]["chegou"] == 2, "depois do Entregue sai da conta de Chegou")

        ch = base + "750002/chat"
        mot.post(ch, json={"motivo": "Ausente"})
        ok(mot.post(ch, json={"foto": "data:image/gif;base64,AAAA"}).status_code == 413, "foto inválida recusada no chat")
        r = mot.post(ch, json={"foto": FOTO}).json()
        m = r["atual"]["msgs"][-1]
        ok(m["foto"] and m["txt"] == "📷 Foto" and m["de"] == "motorista", "motorista manda foto pela câmera do chat")
        ok(mot.get(f"/api/motorista/foto/{m['foto']}").status_code == 200, "o app abre a foto do chat")
        ok(pq.get(f"/api/routerking/foto/{m['foto']}").status_code == 200, "a frota abre a foto do chat")
        cli = pq.get("/api/routerking/cargas/064601/pedido/750002").json()
        ok(cli["chat"]["atual"]["msgs"][-1].get("foto") == m["foto"], "a frota vê a foto na conversa")
        outro = TestClient(app)
        Q.placas()["XYZ9K87"] = {"motorista": "Pedro"}
        entrar(outro, "XYZ9K87", "Pedro")
        ok(outro.get(f"/api/motorista/foto/{m['foto']}").status_code == 404, "outra placa NÃO abre a foto")
        ok(mot.get("/api/motorista/foto/nao-existe").status_code == 404, "foto inexistente: 404")
        pq.post(ch.replace("/api/motorista", "/api/routerking"), json={"texto": "Pode voltar"})
        ps = {p["pv"]: p for p in mot.get("/api/motorista/cargas").json()["cargas"][0]["pedidos"]}
        ok(ps["750002"]["chat"]["nao_lidas"] == 1, "resposta da frota acende o aviso (balão piscando) no app")
    finally:
        M.geocodificar = orig
    ok(M.distancia_m(-23.55, -46.633, -23.55, -46.633) == 0 and 1100 <= M.distancia_m(-23.55, -46.633, -23.56, -46.633) <= 1120, "distância em metros (haversine)")
    M.APP["dados"] = None
    ok(M.raio_chegada() == M.RAIO_CHEGADA_M, "raio padrão de 250 m")


def teste_chat_frota():
    """[v6.5] A frota chama o motorista dentro do cliente; presença de quem está na conversa e responsável pelo caso."""
    print("Frota chama o motorista · presença · responsável")
    ligar_memoria()
    Q.placas()["ABC1D23"] = {"motorista": "João Ferreira"}
    importar("064601", "ABC1D23", [("739812", "Ana Rocha", 1), ("739835", "Carlos Dias", 2)])
    app = montar()
    mot, pq = TestClient(app), TestClient(app)
    entrar(mot, "ABC1D23", "João Ferreira", iniciar=True)
    USUARIO.update(email="ana@ks", nome="Ana PCL", abas={"aovivo": 2})
    rk = "/api/routerking/cargas/064601/pedido/739835"
    ok(pq.post(rk + "/chat", json={"texto": "oi"}).status_code == 409, "sem 'iniciar' continua sem escrever em cliente sem chat")
    ok(pq.post(rk + "/chat", json={"texto": "oi", "iniciar": True, "motivo": "Inventado"}).status_code == 400, "motivo fora da lista recusado")
    st = Q.CARGAS["064601"]["status"]
    Q.CARGAS["064601"]["status"] = "baixada"
    ok(pq.post(rk + "/chat", json={"texto": "oi", "iniciar": True}).status_code == 409, "carga que não está na rua: não chama (o app não mostraria)")
    Q.CARGAS["064601"]["status"] = st
    r = pq.post(rk + "/chat", json={"texto": "João, o cliente pediu para entregar depois das 14h", "iniciar": True})
    ok(r.status_code == 200 and r.json()["atual"]["aberto_por"] == "frota" and r.json()["atual"]["motivo"] == M.FROTA_MOTIVO, "frota chama o motorista (Contato da frota)")
    ok(r.json()["atual"]["assumido"]["por"] == "Ana PCL", "quem chamou fica como responsável pelo caso")
    ps = {p["pv"]: p for p in mot.get("/api/motorista/cargas").json()["cargas"][0]["pedidos"]}
    ok(ps["739835"]["chat"]["aberto"] and ps["739835"]["chat"]["nao_lidas"] == 1, "o app do motorista acende o aviso da mensagem da frota")
    r = mot.get("/api/motorista/cargas/064601/pedido/739835/chat").json()
    ok(r["atual"]["msgs"][-1]["de"] == "frota", "motorista abre e lê a mensagem da frota (sem escolher motivo)")
    mot.post("/api/motorista/cargas/064601/pedido/739835/chat", json={"texto": "Ok, combinado"})
    ok(M.motivo_do_chat(Q.CARGAS["064601"], Q.CARGAS["064601"]["pedidos"][1]) == "", "'Contato da frota' não vira motivo de retorno")

    print("Presença (mais de uma pessoa na conversa)")
    ok(pq.get(rk).json()["presenca"][0]["por"] == "Ana PCL", "Ana abriu o cliente: aparece como presente")
    USUARIO.update(email="bia@ks", nome="Bia Frota")
    d = pq.get(rk).json()
    ok([x["por"] for x in d["presenca"]] == ["Ana PCL", "Bia Frota"] and d["eu"]["email"] == "bia@ks", "Bia entra junto e vê que a Ana já está na conversa")
    av = pq.get("/api/routerking/ao-vivo").json()
    ch = next(p for p in av["cargas"][0]["pedidos"] if p["pv"] == "739835")["chat"]
    ok(ch["assumido"]["por"] == "Ana PCL" and ch["ult_txt"] == "Ok, combinado" and ch["ult_de"] == "motorista", "lista mostra responsável e prévia da última mensagem")
    ok(len(ch["presenca"]) == 2 and av["eu"]["email"] == "bia@ks", "Ao vivo mostra quem está na conversa e quem sou eu")
    pq.post(rk + "/chat", json={"texto": "Bia aqui, acompanhando"})
    ok(pq.get(rk).json()["chat"]["atual"]["assumido"]["por"] == "Ana PCL", "responder depois não troca o responsável")
    ok(len(pq.post(rk + "/presenca", json={"sair": True}).json()["presenca"]) == 1, "Bia fecha a conversa: some da presença")
    k = M._pres_chave("064601", "739835")
    M.PRESENCA[k]["ana@ks"]["t"] -= M.PRESENCA_SEG + 1
    ok(M.presentes("064601", "739835") == [], "sem renovar por 25 s sai sozinho")
    USUARIO.update(abas={"aovivo": 1})
    ok(pq.post(rk + "/chat", json={"texto": "x", "iniciar": True}).status_code == 403, "só Visualizar no Ao vivo não chama o motorista")
    pq.post(rk + "/chat/encerrar", json={})
    USUARIO.update(abas={"aovivo": 2})
    pq.post(rk + "/chat/encerrar", json={})
    ch = next(p for p in pq.get("/api/routerking/ao-vivo").json()["cargas"][0]["pedidos"] if p["pv"] == "739835")["chat"]
    ok(not ch["aberto"] and ch["ult_motivo"] == M.FROTA_MOTIVO and ch["fechado_por"] == "Bia Frota", "encerrada continua na lista com o último motivo e quem encerrou")
    USUARIO.update(email="pcl@ks", nome="Ana PCL", abas={})


def teste_link_cliente():
    """[v6.6] Link do cliente (cliente + CEP), entregar ao vizinho, distância em km com cores e posição sem GPS."""
    print("Link do cliente, vizinho e distância")
    ligar_memoria()
    Q.placas()["ABC1D23"] = {"motorista": "João Ferreira"}
    importar("064901", "ABC1D23", [("900001", "Maria Souza", 1), ("900002", "Maria Souza", 1), ("900003", "Maria Souza", 2), ("900004", "Pedro Alves", 1)])
    c = Q.carga("064901")
    for i, (cli, cep) in enumerate([("C9", "04001-000"), ("C9", "04001000"), ("C9", "05002-000"), ("C7", "04001-000")]):
        c["pedidos"][i]["cliente"], c["pedidos"][i]["cep"] = cli, cep
    Q.gravar(c)
    app = montar()
    mot, pq, cli = TestClient(app), TestClient(app), TestClient(app)
    entrar(mot, "ABC1D23", "João Ferreira")
    USUARIO["abas"] = {"aovivo": 2, "motoristas": 3}
    mid = next(m["id"] for m in pq.get("/api/routerking/motoristas").json()["motoristas"] if m["nome"] == "João Ferreira")
    pq.put(f"/api/routerking/motoristas/{mid}", json={"nome": "João Ferreira", "placas": ["ABC1D23"], "palavra": True, "ativo": True})
    ps = {p["pv"]: p for p in pq.get("/api/routerking/ao-vivo").json()["cargas"][0]["pedidos"]}
    ok(ps["900001"]["link"] and ps["900001"]["link"] == ps["900002"]["link"], "mesmo cliente e MESMO CEP (com ou sem traço): um link só")
    ok(ps["900003"]["link"] != ps["900001"]["link"], "mesmo cliente com CEP diferente: outro link")
    ok(ps["900004"]["link"] not in (ps["900001"]["link"], ps["900003"]["link"]), "outro cliente no mesmo CEP: link próprio")
    ok(len(ps["900001"]["link"]) >= 12, "código do link difícil de adivinhar")
    t1, t3, t4 = ps["900001"]["link"], ps["900003"]["link"], ps["900004"]["link"]
    ok(cli.get("/api/entrega/naoexiste123").status_code == 404, "código errado não abre nada")
    e = cli.get(f"/api/entrega/{t1}").json()
    pal = BANCO[Q.COL_CARGAS]["064901"]["rua"]["palavras"]
    ok([p["pv"] for p in e["pedidos"]] == ["900001", "900002"], "o link mostra os 2 pedidos do mesmo endereço")
    ok(e["pedidos"][0]["palavra"] == pal["900001"] and e["pedidos"][1]["palavra"] == pal["900002"], "o link mostra a palavra-chave de cada pedido")
    ok(e["fase"] == "aguardando" and e["km"] is None, "antes do Iniciar rota: sem km")
    ok(e["nome"] == "Maria" and "Rua A" in e["endereco"], "cumprimenta pelo primeiro nome e mostra o endereço")
    car = mot.get("/api/motorista/cargas").json()["cargas"][0]
    ok(car["pedidos"] == [] and car["total"] == 4, "app: os dados das entregas só aparecem depois do Iniciar rota")
    ok(not any(w in str(car) for w in pal.values()), "o app continua sem nenhuma palavra")

    print("Entregar ao vizinho")
    ok(cli.post(f"/api/entrega/{t1}/vizinho", json={"nome": "Ana", "tel": ""}).status_code == 400, "vizinho exige o número da casa")
    e = cli.post(f"/api/entrega/{t1}/vizinho", json={"nome": "Clara Mendes", "tel": "(11) 98888-7777", "numero": "125"}).json()
    ok(e["pedidos"][0]["vizinho"]["numero"] == "125" and e["pedidos"][0]["palavra"] == "", "o cliente pede o vizinho: a palavra antiga some do link")
    ps = {p["pv"]: p for p in pq.get("/api/routerking/ao-vivo").json()["cargas"][0]["pedidos"]}
    ok(ps["900001"]["palavra"] == "Clara Mendes" and ps["900001"]["palavra_original"] == pal["900001"], "Ao vivo: a palavra passa a ser o nome do vizinho (mostra a original)")
    mot.post("/api/motorista/cargas/064901/saida", json={})
    car = mot.get("/api/motorista/cargas").json()["cargas"][0]
    app_p = {p["pv"]: p for p in car["pedidos"]}
    ok(len(car["pedidos"]) == 4, "depois do Iniciar rota o app recebe as entregas")
    ok(app_p["900001"]["vizinho"] == {"numero": "125", "tel": "11988887777", "sem_palavra": False}, "app vê ENTREGAR AO VIZINHO (número e telefone)")
    ok("Clara" not in str(car), "o nome do vizinho (que é a palavra) não vai para o app")
    r = mot.post("/api/motorista/cargas/064901/pedido/900001", json={"desfecho": "entregue", "palavra": pal["900001"]}).json()
    ok(r["resultado"] == "palavra_errada", "a palavra antiga deixa de valer")
    r = mot.post("/api/motorista/cargas/064901/pedido/900001", json={"desfecho": "entregue", "palavra": "clara", "cid": "v1"}).json()
    ok(r["resultado"] == "ok", "o nome do vizinho (o primeiro nome basta) libera a entrega")
    ok(cli.post(f"/api/entrega/{t4}/vizinho", json={"nome": "", "numero": "apto 12"}).status_code == 200, "vizinho sem nome")
    r = mot.post("/api/motorista/cargas/064901/pedido/900004", json={"desfecho": "entregue", "cid": "v2"}).json()
    ok(r["resultado"] == "ok", "vizinho sem nome: entrega sem palavra")
    e = cli.post(f"/api/entrega/{t1}/vizinho", json={"cancelar": True}).json()
    ok(e["pedidos"][1]["vizinho"] is None and e["pedidos"][1]["palavra"] == pal["900002"], "cliente cancela o vizinho: volta a palavra original no que falta")
    ok(cli.post(f"/api/entrega/{t4}/vizinho", json={"numero": "1"}).status_code == 409, "depois da entrega não muda mais")
    ok(any("vizinho" in h["acao"] for h in BANCO[Q.COL_CARGAS]["064901"]["historico"]), "o pedido do cliente fica no histórico da carga")

    print("Distância (km) e posição sem GPS")
    c = Q.carga("064901")
    geo = M.rua(c).setdefault("geo", {})
    for k in ("900001", "900002", "900003", "900004"):
        geo[k] = {"lat": -23.550000, "lng": -46.630000, "fonte": "endereço"}
    Q.gravar(c)
    mot.post("/api/motorista/gps", json={"lat": -23.550000 - 0.09, "lng": -46.630000, "prec": 10})   # ~10 km
    e = cli.get(f"/api/entrega/{t1}").json()
    ok(e["fase"] == "rua" and 9.5 < e["km"] < 10.5 and e["km_cor"] == "normal", "depois do Iniciar rota: km aparece (10 km = cor normal)")
    mot.post("/api/motorista/gps", json={"lat": -23.550000 - 0.045, "lng": -46.630000, "prec": 10})   # ~5 km
    ok(cli.get(f"/api/entrega/{t1}").json()["km_cor"] == "laranja", "menos de 7 km: laranja")
    mot.post("/api/motorista/gps", json={"lat": -23.550000 - 0.012, "lng": -46.630000, "prec": 10})   # ~1,3 km
    ok(cli.get(f"/api/entrega/{t1}").json()["km_cor"] == "vermelho", "menos de 2 km: vermelho")
    p3 = next(p for p in pq.get("/api/routerking/ao-vivo").json()["cargas"][0]["pedidos"] if p["pv"] == "900003")
    ok(p3["km_cor"] == "vermelho" and p3["km"] < 2, "o Ao vivo mostra o mesmo km com a cor")
    # [v8.21] como no WROUTER: perto (faixa laranja/vermelha) o cliente vê o mapa; com a regra desligada, só o km
    ok(cli.get(f"/api/entrega/{t1}").json()["mapa"]["motorista"]["lat"] is not None, "perto: o cliente vê o mapa com o motorista")
    pq.put("/api/routerking/cfg", json={"cliente_mapa": False})
    ok("lat" not in str(cli.get(f"/api/entrega/{t1}").json()), "regra 'cliente vê o mapa' desligada: só o km")
    pq.put("/api/routerking/cfg", json={"cliente_mapa": True})
    mot.post("/api/motorista/gps", json={"lat": -23.550000 - 0.090, "lng": -46.630000, "prec": 10})   # ~10 km
    ok("lat" not in str(cli.get(f"/api/entrega/{t1}").json()), "longe: o cliente vê só o km, não a posição do caminhão")
    mot.post("/api/motorista/gps", json={"lat": -23.550000 - 0.012, "lng": -46.630000, "prec": 10})   # volta para ~1,3 km
    mot.post("/api/motorista/gps", json={"lat": -23.560000, "lng": -46.630000, "prec": 900, "fonte": "rede"})
    g = pq.get("/api/routerking/ao-vivo").json()["cargas"][0]
    ok(g["pos"]["fonte"] == "rede" and g["pos"]["aprox"], "GPS desligado: posição pela rede, marcada como aproximada")
    M.GPS.clear()
    c = Q.carga("064901"); M.rua(c).pop("gps", None); M.rua(c)["saida"]["lat"] = None; Q.gravar(c)
    for k in ("900001", "900004"):
        M.rua(c)["pedidos"][k]["lat"] = None
    M.rua(c)["pedidos"]["900001"]["em"] = (M.datetime.now() - M.timedelta(minutes=20)).isoformat(timespec="seconds")
    M.rua(c)["pedidos"]["900004"]["em"] = M.agora()
    ok(mot.post("/api/motorista/sinal", json={"gps": "negado"}).json()["ok"], "app sem GPS avisa que está com internet")
    g = pq.get("/api/routerking/ao-vivo").json()["cargas"][0]
    ok(g["pos"]["fonte"] == "estimada" and "Pedro Alves" in g["pos"]["ref"], "sem GPS nem rede: posição ESTIMADA pelo último cliente atendido")
    ok(g["sinal"]["gps"] == "negado" and g["sinal"]["ha_seg"] < 5, "Ao vivo vê que o app está com internet e o GPS desligado")
    ok(cli.get(f"/api/entrega/{t3}").json()["km"] == 0.0, "e o km continua saindo (estimado)")

    print("Link para o ERP e validade")
    lst = pq.get("/api/routerking/palavras").json()
    x = next(i for i in lst if i["pv"] == "900002")
    ok(x["link"].endswith("/entrega/" + t1) and x["link"].startswith("http"), "a ponte do ERP recebe o link completo de cada pedido")
    c = Q.carga("064901"); c["data_iso"] = "2020-01-01"; Q.gravar(c)
    ok(cli.get(f"/api/entrega/{t1}").status_code == 410, "link de carga antiga expira")
    USUARIO.update(abas={})


def teste_baixa_sistemica():
    """[v8.40] O servidor vê pelo GPS que o motorista chegou e ficou no local; sem baixa no app em 1 h → ENTREGUE sistêmica."""
    print("Baixa sistêmica")
    ligar_memoria()
    M.GEO_FILA.clear()
    Q.placas()["ABC1D23"] = {"motorista": "João Ferreira"}
    importar("064701", "ABC1D23", [("760001", "Ana Rocha", 1), ("760002", "Carlos Dias", 1)])
    orig = M.geocodificar
    M.geocodificar = lambda p: {"lat": -23.550000, "lng": -46.633000, "fonte": "endereço"} if p["pv"] == "760001" else {"lat": -23.600000, "lng": -46.700000, "fonte": "endereço"}
    try:
        app = montar()
        mot, pq = TestClient(app), TestClient(app)
        entrar(mot, "ABC1D23", "João Ferreira", iniciar=True)
        mot.get("/api/motorista/cargas")
        M._geo_trabalhar()
        USUARIO["abas"] = {"aovivo": 2, "historico": 1}
        k1 = Q.num_chave("760001")
        ok(mot.post("/api/motorista/gps", json={"lat": -23.5800, "lng": -46.6330, "prec": 10}).json()["ok"], "GPS longe do cliente")
        ev = lambda: M.rua(BANCO[Q.COL_CARGAS]["064701"])["pedidos"].get(k1) or {}
        ok(not ev().get("chegou"), "longe: não chega")
        mot.post("/api/motorista/gps", json={"lat": -23.5502, "lng": -46.6331, "prec": 10})
        ok(ev().get("chegou", {}).get("servidor") and ev()["chegou"]["conferido"], "dentro do raio: o SERVIDOR marca CHEGOU (sem depender da tela do app)")
        ok(not ev()["presenca"].get("ok"), "presença começa a contar")
        ok(M.baixas_sistemicas() == 0, "sem a permanência, nada de baixa")
        # passa a permanência (15 min = prazo do atendimento)
        with M.TRAVA:
            c = M.rk_carga("064701"); M.rua(c)["pedidos"][k1]["presenca"]["t"] -= M.permanencia_min() * 60 + 1; M.rk_gravar(c)
        mot.post("/api/motorista/gps", json={"lat": -23.5501, "lng": -46.6332, "prec": 10})
        ok(ev()["presenca"]["ok"] and ev()["presenca"]["min"] == 15, "15 min no local: presença confirmada")
        ok(M.baixas_sistemicas() == 0, "antes de 1 h do CHEGOU, ainda espera a baixa do app")
        with M.TRAVA:
            c = M.rk_carga("064701")
            M.rua(c)["pedidos"][k1]["chegou"]["em"] = (M.datetime.fromisoformat(M.agora()) - M.timedelta(minutes=61)).isoformat(timespec="seconds")
            M.rk_gravar(c)
        ok(M.baixas_sistemicas() == 1 and ev()["desfecho"] == "entregue" and ev()["fonte"] == "sistema" and ev()["sistemica"]["apos_min"] >= 61,
           "1 h depois do CHEGOU sem baixa no app: ENTREGUE com baixa sistêmica")
        ok(M.baixas_sistemicas() == 0, "não repete")
        app_c = mot.get("/api/motorista/cargas").json()["cargas"][0]
        ok([p["pv"] for p in app_c["pedidos"]] == ["760002"] and app_c["sistemicas"] == 1 and app_c["feitos"] == 1, "some da tela do app (conta como feita)")
        av = pq.get("/api/routerking/ao-vivo").json()
        ok(av["kpi"]["sistemica"] == 1 and av["kpi"]["sistemica_validar"] == 1 and av["kpi"]["entregues"] == 1, "Ao vivo conta como entregue e mostra que falta validar")
        ok(any(h["acao"] == "BAIXA SISTÊMICA (entregue)" for h in BANCO[Q.COL_CARGAS]["064701"]["historico"]), "fica no histórico da carga")
        r = pq.get("/api/routerking/sistemicas").json()
        ok(r["total"] == 1 and r["a_validar"] == 1 and r["por_placa"][0]["nome"] == "ABC1D23", "relatório por placa/motorista/transportadora")
        ok(pq.post("/api/routerking/cargas/064701/pedido/760002/sistemica").status_code == 409, "só valida o que é sistêmica")
        ok(pq.post("/api/routerking/cargas/064701/pedido/760001/sistemica").status_code == 200, "PCL confirma a baixa sistêmica")
        ok(pq.get("/api/routerking/sistemicas").json()["itens"][0]["situacao"] == "confirmada", "relatório mostra confirmada")
        # outra: chega, sai antes de 15 min → não conta
        k2 = Q.num_chave("760002")
        mot.post("/api/motorista/gps", json={"lat": -23.6001, "lng": -46.7001, "prec": 10})
        mot.post("/api/motorista/gps", json={"lat": -23.6400, "lng": -46.7400, "prec": 10})
        pr = M.rua(BANCO[Q.COL_CARGAS]["064701"])["pedidos"][k2]["presenca"]
        ok(pr.get("saiu") and not pr.get("ok"), "passou e saiu antes do tempo: presença NÃO confirmada")
        r = pq.put("/api/routerking/cargas/064701/pedido/760001/desfecho", json={"desfecho": "retorno", "motivo": "Cliente ausente"})
        ok(r.status_code == 200 and pq.get("/api/routerking/sistemicas").json()["itens"][0]["situacao"] == "confirmada", "validada não muda de situação depois")
        M.app_cfg()["cfg"]["baixa_sistemica"] = False
        ok(M.baixas_sistemicas() == 0, "dá para desligar em Motoristas e app")
    finally:
        M.geocodificar = orig


def teste_paginas():
    print("Páginas do app")
    app = montar()
    t = TestClient(app)
    ok(t.get("/entrega/abcdefghijkl").status_code == 200, "/entrega/<código> abre a página do cliente")
    for rota in ("/motorista/", "/motorista/sw.js", "/motorista/manifest.webmanifest", "/motorista/icone-192.png", "/motorista/icone-512.png"):
        ok(t.get(rota).status_code == 200, f"{rota} abre")
    for rota in ("/qualidade-app/sw.js", "/qualidade-app/manifest.webmanifest", "/qualidade-app/icone-192.png", "/qualidade-app/icone-512.png"):
        ok(t.get(rota).status_code == 200, f"{rota} abre (app da Qualidade)")
    ok(t.get("/qualidade-app/sw.js").headers.get("service-worker-allowed") == "/qualidade", "service worker cobre a tela /qualidade")
    import json as _j
    mf = _j.loads(t.get("/qualidade-app/manifest.webmanifest").text)
    ok(mf["scope"] == "/qualidade" and mf["display"] == "standalone", "manifesto do app da Qualidade")
    r = t.get("/motorista", follow_redirects=False)
    ok(r.status_code == 307 and r.headers["location"] == "/motorista/", "/motorista leva para /motorista/")


if __name__ == "__main__":
    teste_fluxo()
    teste_placas()
    teste_chat()
    teste_chat_frota()
    teste_excluir_motorista()
    teste_sem_sinal_e_cotacao()
    teste_chegou_e_fotos()
    teste_link_cliente()
    teste_baixa_sistemica()
    teste_paginas()
    print(f"\n{OK} verificações ok.")
