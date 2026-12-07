"""
testes_retornos.py — Retornos (v8.5) SEM Firestore.

    python testes_retornos.py

Cobre: importar sem duplicar (novas, atualizadas, iguais), linha que muda de dia, mapa repetido (409) e
substituir, janela de datas do /dados (SAC antes, retorno depois), nome por placa, baixa de carga,
conferência dos parciais, configuração, permissão por aba e o catálogo de módulos.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import modulos as mods  # noqa: E402
import retornos as R  # noqa: E402

OK = 0
BANCO: dict = {}
NIVEL = {"v": 4}


def ok(cond, txt):
    global OK
    assert cond, txt
    OK += 1
    print("  ✓", txt)


def exigir(request, modulo, abas, minimo, acao):
    if NIVEL["v"] < minimo:
        raise HTTPException(403, acao)


app = FastAPI()
R.ligar(app, usuario_atual=lambda r: {"email": "ana@ks", "nome": "Ana"}, exigir_aba=exigir, nivel_aba=lambda *a: NIVEL["v"],
        fs_listar=lambda col: list(BANCO.get(col, {}).items()), fs_set=lambda col, i, d: BANCO.setdefault(col, {}).__setitem__(i, d),
        fs_del=lambda col, i: BANCO.get(col, {}).pop(i, None), agora=lambda: "2026-12-07T12:00:00+00:00")
cli = TestClient(app)


def recarregar():
    """simula o servidor reiniciando: tudo volta do 'Firestore'"""
    R.LOTES.clear(); R.CAD.clear(); R.ONDE.clear(); R.CACHE_DADOS.clear(); R._ESTADO["carregado"] = False


print("Catálogo")
m = next(x for x in mods.MODULOS if x["id"] == "retornos")
ok(m["url"] == "/retornos" and "/api/retornos" in m["apis"], "módulo cadastrado com página e API")
ok({a["id"] for a in m["abas"]} == set(R.TODAS), "abas do catálogo = abas usadas nas rotas")

print("Importar DAI sem duplicar")
dai = [{"carga": "069663", "pedido": "751723", "data": "2026-12-05", "cli": "922ECN", "valor": 100},
       {"carga": "069663", "pedido": "751667", "data": "2026-12-05", "cli": "85NALN", "valor": 200}]
r = cli.post("/api/retornos/importar", json={"fonte": "dai", "arquivo": "dai.xlsx", "linhas": dai}).json()
ok(r["novas"] == 2 and r["atualizadas"] == 0, "2 envios novos")
r = cli.post("/api/retornos/importar", json={"fonte": "dai", "arquivo": "dai.xlsx", "linhas": dai}).json()
ok(r["novas"] == 0 and r["iguais"] == 2, "subir de novo: nada novo, 2 iguais")
dai[1]["valor"] = 250
r = cli.post("/api/retornos/importar", json={"fonte": "dai", "arquivo": "dai2.xlsx", "linhas": dai + [{"carga": "069664", "pedido": "1", "data": "2026-12-06", "cli": "X"}, {"carga": "1", "pedido": "2", "data": ""}]}).json()
ok(r["novas"] == 1 and r["atualizadas"] == 1 and r["iguais"] == 1 and r["sem_data"] == 1, "período sobreposto: 1 nova, 1 atualizada, 1 igual, 1 sem data")
ok("dai_2026-12-05" in BANCO["ret_lotes"] and "dai_2026-12-06" in BANCO["ret_lotes"], "um documento por dia (compactado)")
dai[0]["data"] = "2026-12-06"
r = cli.post("/api/retornos/importar", json={"fonte": "dai", "arquivo": "x", "linhas": [dai[0]]}).json()
recarregar()
d = cli.get("/api/retornos/dados?de=2026-12-01&ate=2026-12-07").json()
ok(len(d["dai"]) == 3 and sum(1 for l in d["dai"] if l["pedido"] == "751723") == 1, "linha que mudou de dia não fica duplicada (e volta do banco)")
ok(next(l for l in d["dai"] if l["pedido"] == "751667")["valor"] == 250, "valor atualizado gravado")

print("KINR051 e SAC: janelas")
cli.post("/api/retornos/importar", json={"fonte": "rel", "linhas": [{"carga": "069663", "seq": "000010", "nfRaw": "000547686-001", "prod": "P", "item": "1", "data": "2026-12-20", "motivo": "04-CLIENTE AUSENTE"}]})
cli.post("/api/retornos/importar", json={"fonte": "sac", "linhas": [{"prot": "157651", "item": "01", "data": "2026-09-01", "acao": "SOLICITAR ANALISE TECNICA AO FABRICANTE"},
                                                                    {"prot": "100000", "item": "01", "data": "2026-06-01", "acao": "X"}]})
d = cli.get("/api/retornos/dados?de=2026-12-01&ate=2026-12-07").json()
ok(len(d["rel"]) == 1, "retorno até 30 dias depois do período entra")
ok([l["prot"] for l in d["sac"]] == ["157651"], "SAC até 120 dias antes entra; mais antigo, não")
ok(cli.post("/api/retornos/importar", json={"fonte": "xyz", "linhas": [{"a": 1}]}).status_code == 400, "fonte desconhecida é recusada")

print("Mapa")
mapa = {"emissao": "2026-12-04", "hora": "16:44:34", "entrega": "2026-12-05", "cargas": {"069663": {"num": "069663", "placa": "ARX-8E61"}}, "paradas": [{"carga": "069663", "seq": "000010", "pv": "751723", "cliente": "922ECN", "nome": "TIAGO"}]}
ok(cli.post("/api/retornos/importar", json={"fonte": "mapa", "mapa": {**mapa, "entrega": ""}}).status_code == 400, "sem dia da entrega: recusado")
ok(cli.post("/api/retornos/importar", json={"fonte": "mapa", "mapa": mapa}).status_code == 200, "mapa salvo")
ok(cli.post("/api/retornos/importar", json={"fonte": "mapa", "mapa": mapa}).status_code == 409, "o mesmo PDF de novo: 409 (já importado)")
ok(cli.post("/api/retornos/importar", json={"fonte": "mapa", "mapa": {**mapa, "entrega": "2026-12-06"}, "substituir": True}).status_code == 200, "substituir funciona")
recarregar()
d = cli.get("/api/retornos/dados?de=2026-12-01&ate=2026-12-07").json()
ok(len(d["mapas"]) == 1 and d["mapas"][0]["entrega"] == "2026-12-06", "mapa volta do banco com o dia novo")

print("Cadastros")
cli.put("/api/retornos/nome", json={"placa": "arx-8e61", "nome": "  João  Silva "})
cli.put("/api/retornos/baixa", json={"cargas": ["69664"]})
cli.put("/api/retornos/conferencia", json={"chave": "069665|000060", "volta": [0]})
cli.put("/api/retornos/config", json={"custo_tentativa": "180.5", "dias_sem_retorno": 99})
recarregar()
d = cli.get("/api/retornos/estado").json()
ok(d["cad"]["nomes"] == {"ARX8E61": "João Silva"}, "nome pela placa sem traço, espaços limpos")
ok("069664" in d["cad"]["baixas"] and d["cad"]["baixas"]["069664"]["por"] == "Ana", "carga baixada com quem fez")
ok(d["cad"]["conferencias"]["069665|000060"]["volta"] == [0], "conferência do parcial gravada")
ok(d["cad"]["custo_tentativa"] == 180.5 and d["cad"]["dias_sem_retorno"] == 30, "config: custo e prazo (limitado a 30)")
cli.put("/api/retornos/baixa", json={"cargas": ["069664"], "baixar": False})
ok("069664" not in cli.get("/api/retornos/estado").json()["cad"]["baixas"], "desfazer a baixa")

r = cli.put("/api/retornos/nomes", json={"nomes": {"emo-5810": "GUSTAVO (KS07)", "ARX8E61": "João Silva", "FIB3J44": "SAMUEL"}}).json()
ok(r["novos"] == 2 and r["alterados"] == 0, "lista: 2 novos, 1 igual")
r = cli.put("/api/retornos/nomes", json={"nomes": {"EMO5810": ""}}).json()
ok(r["apagados"] == 1 and "EMO5810" not in cli.get("/api/retornos/estado").json()["cad"]["nomes"], "nome vazio apaga")

print("Resumo, base e apagar por período")
cli.post("/api/retornos/importar", json={"fonte": "dai", "linhas": [{"carga": "069700", "pedido": "9", "data": "2026-12-08", "cli": "Z"}]})
rz = cli.get("/api/retornos/resumo").json()
ok(rz["dai"]["linhas"] == 4 and rz["dai"]["por"] == "Ana" and rz["dai"]["ultimo"] == "2026-12-08", "resumo: total, quem e último dia")
ok("2026-12-07" in rz["dai"]["buracos"], "resumo: dia útil sem DAI aparece como buraco")
ok(any("069700" in f["cargas"] for f in rz["mapa"]["falta_cargas"]), "resumo: carga do DAI sem mapa = mapa faltando")
ok(len(cli.get("/api/retornos/base/dai").json()["linhas"]) == 4 and cli.get("/api/retornos/base/mapa").json()["linhas"][0]["placa"] == "ARX-8E61", "base completa (DAI e mapa achatado)")
r = cli.delete("/api/retornos/periodo/dai?de=2026-12-08&ate=2026-12-08").json()
ok(r == {"dias": 1, "linhas": 1} and "dai_2026-12-08" not in BANCO["ret_lotes"], "apagar período: some do banco")

print("Status das cargas e baixa por cliente")
r = cli.post("/api/retornos/importar", json={"fonte": "status", "linhas": [{"carga": "68983", "status": "EM ABERTO", "data": "2026-11-17", "dtRet": ""}, {"carga": "069004", "status": "EM ABERTO", "data": "2026-11-18"}]}).json()
ok(r["abertas"] == 2, "status: 2 cargas em aberto")
r = cli.post("/api/retornos/importar", json={"fonte": "status", "linhas": [{"carga": "069004", "status": "EM ABERTO", "data": "2026-11-18"}]}).json()
ok(r["abertas"] == 1 and r["fecharam"] == 1, "a que saiu da lista é dada como fechada")
cli.put("/api/retornos/baixa-cliente", json={"carga": "69004", "cli": "922ecn", "st": "retorno", "motivo": "04-CLIENTE AUSENTE"})
recarregar()
d = cli.get("/api/retornos/estado").json()
ok(list(d["status"]["cargas"]) == ["069004"] and "068983" in d["status"]["fechadas"], "status volta do banco (abertas e fechadas)")
ok(d["cad"]["baixas_cli"]["069004|922ECN"]["motivo"] == "04-CLIENTE AUSENTE", "baixa manual do cliente com o código")

print("Motoristas: cargas por placa e apagar")
pl = cli.get("/api/retornos/placas").json()["placas"]
alg = next(k for k, v in pl.items() if v["n"] > 0)
det = cli.get(f"/api/retornos/placa/{alg}").json()["cargas"]
ok(len(det) == pl[alg]["n"] and pl[alg]["visto"], "placa: total de cargas = detalhe, com data do último import")
ok(any(c["clientes"] for c in det), "placa: clientes dentro da carga")
cli.put("/api/retornos/nome", json={"placa": alg, "nome": "TESTE"})
cli.put("/api/retornos/ocultar", json={"placa": alg})
d = cli.get("/api/retornos/estado").json()["cad"]
ok(alg not in d["nomes"] and alg in d["ocultas"], "apagar motorista: some o nome e a placa fica oculta")
cli.put("/api/retornos/nome", json={"placa": alg, "nome": "VOLTOU"})
ok(alg not in cli.get("/api/retornos/estado").json()["cad"]["ocultas"], "dar nome de novo tira da lista de ocultas")

print("Desempenho e limites")
r1 = cli.get("/api/retornos/dados?de=2026-12-01&ate=2026-12-07")
et = r1.headers.get("etag")
ok(et and cli.get("/api/retornos/dados?de=2026-12-01&ate=2026-12-07", headers={"If-None-Match": et}).status_code == 304, "/dados sem mudança: 304 (nada trafega)")
cli.post("/api/retornos/importar", json={"fonte": "dai", "linhas": [{"carga": "069800", "pedido": "1", "data": "2026-12-03", "cli": "Q"}]})
r2 = cli.get("/api/retornos/dados?de=2026-12-01&ate=2026-12-07", headers={"If-None-Match": et})
ok(r2.status_code == 200 and any(x["carga"] == "069800" for x in r2.json()["dai"]), "importou: o cache cai e vem o dado novo")
ok(all("linhas" not in l and "mapa" not in l for l in R.LOTES.values()), "na memória os lotes ficam só compactados")
ok("gz" in BANCO["ret_cad"]["cad"] and "nomes" not in BANCO["ret_cad"]["cad"], "cadastro gravado compactado (longe do limite de 1 MB)")
cli.post("/api/retornos/importar", json={"fonte": "dai", "linhas": [{"carga": "069800", "pedido": "1", "data": "2026-12-04", "cli": "Q"}]})
d3 = cli.get("/api/retornos/dados?de=2026-12-01&ate=2026-12-07").json()["dai"]
ok(sum(x["carga"] == "069800" for x in d3) == 1 and "dai_2026-12-03" not in BANCO["ret_lotes"], "linha que mudou de dia sai do dia antigo (e o dia vazio sai do banco)")

print("Permissão")
NIVEL["v"] = 1
ok(cli.get("/api/retornos/dados").status_code == 200, "Visualizar: vê")
ok(cli.post("/api/retornos/importar", json={"fonte": "dai", "linhas": dai}).status_code == 403, "Visualizar: não importa")
ok(cli.put("/api/retornos/nome", json={"placa": "A1", "nome": "x"}).status_code == 403, "Visualizar: não dá nome")
NIVEL["v"] = 3
ok(cli.delete("/api/retornos/lotes/dai_2026-12-05").status_code == 403, "Editar: não exclui dados importados (só Excluir)")
NIVEL["v"] = 4
ok(cli.delete("/api/retornos/lotes/dai_2026-12-05").status_code == 200 and "dai_2026-12-05" not in BANCO["ret_lotes"], "Excluir: apaga o dia")
ok(cli.get("/api/retornos/dados", headers={"Accept-Encoding": "gzip"}).headers.get("content-encoding") == "gzip", "/dados vem compactado")

print(f"\n{OK} verificações OK")
