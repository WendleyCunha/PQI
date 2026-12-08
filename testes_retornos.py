import json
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
_post = cli.post
def _post_conf(url, json=None, **kw):   # os testes antigos usam dados sintéticos: entram como se a conferência tivesse sido aceita
    if url.endswith("/importar") and isinstance(json, dict) and "confirmado" not in json:
        json = {**json, "confirmado": True}
    return _post(url, json=json, **kw)
cli.post = _post_conf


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

print("Baixa por cliente e o antigo Status das cargas (OMS)")
BANCO.setdefault("ret_cad", {})["status"] = {"gz": "x"}
ok(cli.post("/api/retornos/importar", json={"fonte": "status", "linhas": [{"carga": "1"}]}).status_code == 400, "Status das cargas (OMS) não existe mais")
cli.put("/api/retornos/baixa-cliente", json={"carga": "69004", "cli": "922ecn", "st": "retorno", "motivo": "04-CLIENTE AUSENTE"})
recarregar()
d = cli.get("/api/retornos/estado").json()
ok("status" not in d and "status" not in BANCO["ret_cad"], "o documento do Status das cargas sai do banco")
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

print("Peças de retorno, avulsas e Triagem AT")
cli.put("/api/retornos/baixa-cliente", json={"itens": [{"carga": "069663", "cli": "AAA1", "st": "retorno", "motivo": "11-ENTREGA PARCIAL DO CLIENTE", "itens": [{"desc": "BAU AF SUEDE", "q": 2, "avaria": True}, {"desc": ""}]}]})
b = cli.get("/api/retornos/estado").json()["cad"]["baixas_cli"]["069663|AAA1"]
ok(b["itens"] == [{"desc": "BAU AF SUEDE", "cod": "", "q": 2, "avaria": True}], "parcial: qual item voltou, quantas e se avariado")
r = cli.post("/api/retornos/avulsa", json={"carga": "70001", "cli": "x1", "pedido": "123", "placa": "abc-1d23", "itens": [{"desc": "CMP X", "q": 1}]}).json()
av = cli.get("/api/retornos/estado").json()["avulsas"]
ok(len(av) == 1 and av[0]["carga"] == "070001" and av[0]["placa"] == "ABC1D23", "entrada avulsa registrada")
ok(cli.post("/api/retornos/avulsa", json={"carga": "1", "itens": []}).status_code == 400, "avulsa sem produto: recusada")
TXT = """Registros mais recentes
300+ (refine a busca) produto(s)

BUP079X198X37AFCRISUEDEXSUEMAR BAU AF SUEDE MARROM 079X198X37 INOV × 2
Troca liberalidade Qualidade
AT-2611-00432
Pedido 748110
Cliente 6FF3XS · CLAUDIO ROBERTO
22 - Tonalidade diferente
ITIBAN TRANSPORTES
por Daniel
ARM01
30/11 15:59
Triado em 1h

Bau af veludo aluminio com cava 138
Troca Direta
Fora do catálogo
AT-2612-00019
Pedido 0
Cliente 0
17 - Rasgado
KYODAI TRANSPORTES
por Daniel
ARMRF
07/12 15:18
Triado em 1h
"""
r = cli.post("/api/retornos/triagem", json={"texto": TXT}).json()
ok((r["lidas"], r["novas"], r["total"], r["ignorados"]) == (2, 2, 2, []), "Triagem AT: lê a colagem")
r = cli.post("/api/retornos/triagem", json={"texto": TXT}).json()
ok(r["novas"] == 0 and r["atualizadas"] == 0, "colar de novo não duplica")
recarregar()
tr = {x["at"]: x for x in cli.get("/api/retornos/estado").json()["triagem"]}
ok(tr["AT-2611-00432"]["q"] == 2 and tr["AT-2611-00432"]["arm"] == "01" and tr["AT-2611-00432"]["pedido"] == "748110" and tr["AT-2611-00432"]["data"] == "2026-11-30", "triagem: qtd, destino, pedido e data")
ok(tr["AT-2612-00019"]["catalogo"] is False and tr["AT-2612-00019"]["pedido"] == "" and tr["AT-2612-00019"]["arm"] == "RF", "fora do catálogo, pedido 0 vira vazio, RF")

print("Fase 1 (Mapa × Entregas do dia) e casos da Assistência")
r = cli.post("/api/retornos/importar", json={"fonte": "emb", "arquivo": "emb.pdf", "linhas": [
    {"carga": "069663", "data": "2026-12-05", "placa": "ARX-8E61", "transp": "KYODAI"}, {"carga": "069999", "data": "2026-12-05", "placa": "ZZZ1A11"}]}).json()
ok(r["novas"] == 2, "Entregas do dia importadas")
f1 = cli.get("/api/retornos/resumo").json()["fase1"]
ok(f1["ok"] and any(x["carga"] == "069999" for x in f1["so_emb"]), "fase 1: carga só nas Entregas do dia vira alerta")
cli.post("/api/retornos/importar", json={"fonte": "emb", "linhas": [{"carga": "069663", "data": "2026-12-05", "placa": "XXX0000"}]})
f1 = cli.get("/api/retornos/resumo").json()["fase1"]
ok(any(x["carga"] == "069663" for x in f1["placa"]), "fase 1: placa diferente vira alerta")
r = cli.put("/api/retornos/caso", json={"chave": "069663|922ECN", "etapa": "recebido", "obs": "chegou no CD", "cobrar": "transportadora", "destinos": {"069663|922ECN|CMP X": "rf"}}).json()
ok(r["caso"]["etapa"] == "recebido" and r["caso"]["destinos"] == {"069663|922ECN|CMP X": "RF"} and r["caso"]["hist"][-1]["obs"] == "chegou no CD", "caso: etapa, destino à mão, histórico")
ok(cli.put("/api/retornos/caso", json={"chave": "069663|922ECN", "etapa": "xyz"}).status_code == 400, "etapa desconhecida: recusada")
recarregar()
ok(cli.get("/api/retornos/estado").json()["casos"]["069663|922ECN"]["cobrar"] == "transportadora", "caso volta do banco")

print("Validação antes de importar")
c = cli.post("/api/retornos/conferir", json={"fonte": "mapa", "arquivo": "ARQUIVO EM PDF PARA ENTREGA EM 09.12.2026.pdf",
    "mapa": {"emissao": "2026-12-04", "hora": "10:00:00", "entrega": "2026-12-08", "cargas": {"069663": {}}, "paradas": [{"carga": "069663", "pv": "751723"}]}}).json()
ok(any("nome do arquivo" in x for x in c["bloqueia"]), "mapa: dia informado diferente do nome do arquivo bloqueia")
ok(any("outro mapa" in x for x in c["bloqueia"]), "mapa: carga que já está em outro mapa bloqueia")
r = _post("/api/retornos/importar", json={"fonte": "mapa", "mapa": {"emissao": "2026-12-04", "hora": "10:00:00", "entrega": "2026-12-08", "arquivo": "ENTREGA EM 09.12.pdf", "cargas": {"069663": {}}, "paradas": [{"carga": "069663", "pv": "1"}]}})
ok(r.status_code == 422, "servidor recusa mapa que não passou na conferência")
c = cli.post("/api/retornos/conferir", json={"fonte": "rel", "linhas": [{"carga": "069663", "cli": "ZZZ999", "data": "2026-12-05", "motivo": "CLIENTE AUSENTE"}]}).json()
ok(any("não estão nessa carga" in x for x in c["avisos"]) and any("código do motivo" in x for x in c["avisos"]), "KINR051: cliente fora da carga e motivo sem código")
c = cli.post("/api/retornos/conferir", json={"fonte": "dai", "linhas": [{"carga": "1", "pedido": "2", "data": "2030-01-01"}]}).json()
ok(any("futuro" in x for x in c["bloqueia"]), "DAI com data no futuro bloqueia")
c = cli.post("/api/retornos/conferir", json={"fonte": "sac", "linhas": [{"prot": "", "data": "nada"}]}).json()
ok(c["bloqueia"], "arquivo sem nenhuma data válida bloqueia")

a = cli.get("/api/retornos/auditoria").json()
ok("mapas" in a and a["n_mapas"] >= 1 and "dai" in a, "auditoria do que já está gravado")

PM = cli.get("/api/retornos/resumo").json()["pend_mapa"]; pm = PM["dias"]
alvo = [c["carga"] for d in pm for c in d["cargas"]]
ok(alvo and all("entrega" in d and d["tipo"] in ("dia", "soltas") for d in pm), "mapas faltando: por dia de saída, com a entrega provável")
ok(PM["total"] == PM["com_mapa"] + PM["sem_mapa"] + PM["dispensadas"] and PM["sem_mapa"] == len(alvo), "uma conta só: total = com mapa + sem mapa + dispensadas")
cg = cli.get(f"/api/retornos/carga/{alvo[0]}").json()
ok(cg["carga"] == alvo[0] and (cg["dai"] or cg["emb"]), "carga: pedidos e clientes")
cli.put("/api/retornos/sem-mapa", json={"cargas": alvo[:1], "motivo": "loja"})
pm2 = [c["carga"] for d in cli.get("/api/retornos/resumo").json()["pend_mapa"]["dias"] for c in d["cargas"]]
ok(alvo[0] not in pm2, "carga sem mapa dispensada sai da pendência")
ok(cli.put("/api/retornos/sem-mapa", json={"cargas": alvo[:1]}).status_code == 400, "dispensar exige motivo")

g = cli.get("/api/retornos/dados?de=geral").json()
ok(g["periodo"]["de"] <= "2026-12-04" and len(g["dai"]) >= 1 and "fones" not in json.dumps(g["mapas"][:1]), "período Geral: do primeiro dia do banco até hoje")

cli.put("/api/retornos/baixa-cliente", json={"itens": [{"carga": "070500", "cli": "BI1", "st": "entregue", "fonte": "BI monitorg2 · pedido 1 ENTREGUE"}]})
ok(cli.get("/api/retornos/estado").json()["cad"]["baixas_cli"]["070500|BI1"]["fonte"].startswith("BI monitorg2"), "baixa pelo BI guarda a origem")

cli.put("/api/retornos/bi-vistos", json={"itens": [{"k": "069663|ABC", "res": "pulado: FATURADO"}]})
ok(cli.get("/api/retornos/estado").json()["bi"]["069663|ABC"]["res"] == "pulado: FATURADO", "BI: guarda quem já foi conferido")

print("KSOMSR02")
dai_bx = [{"carga": "071000", "pedido": "800001", "data": "2026-12-01", "cli": "AAA111", "valor": 10}, {"carga": "071000", "pedido": "800002", "data": "2026-12-01", "cli": "BBB222", "valor": 10},
          {"carga": "071001", "pedido": "800003", "data": "2026-12-01", "cli": "CCC333", "valor": 10}]
cli.post("/api/retornos/importar", json={"fonte": "dai", "arquivo": "d.xlsx", "linhas": dai_bx})
bx = [{"carga": "071000", "seq": "10", "pedido": "800001", "data": "2026-12-02", "tipo": "01 - ENTREGA CONCLUIDA", "cli": "AAA111"},
      {"carga": "071000", "seq": "20", "pedido": "899999", "data": "2026-12-02", "tipo": "01 - ENTREGA CONCLUIDA", "cli": "ZZZ999"},
      {"carga": "071001", "seq": "10", "pedido": "800001", "data": "2026-12-03", "tipo": "04 - CLIENTE AUSENTE", "cli": "AAA111"},
      {"carga": "071000", "seq": "30", "pedido": "899998", "data": "2026-12-02", "tipo": "13 - TROCA EFETUADA", "cli": "TTT"},
      {"carga": "079999", "seq": "10", "pedido": "1", "data": "2026-12-02", "tipo": "01 - ENTREGA", "cli": "Q"}]
c = _post("/api/retornos/conferir", json={"fonte": "bx", "linhas": bx}).json()
t = " ".join(c["avisos"])
ok("sem NF no DAI" in t and "899999" in t and "899998" not in t, "KSOMSR02: pedido fora do DAI = entrega sem NF (troca 13 não entra)")
ok("outra" in t and "079999" in t, "KSOMSR02: re-entrega em outra carga e carga fora do DAI avisam")
ok(_post("/api/retornos/importar", json={"fonte": "bx", "linhas": [{**x, "tipo": "ENTREGA"} for x in bx]}).status_code == 422, "KSOMSR02 sem código do tipo: bloqueia")
r = cli.post("/api/retornos/importar", json={"fonte": "bx", "arquivo": "b.xlsx", "linhas": bx}).json()
r2 = cli.post("/api/retornos/importar", json={"fonte": "bx", "arquivo": "b.xlsx", "linhas": bx}).json()
ok(r["novas"] == 5 and r2["novas"] == 0 and r2["iguais"] == 5, "KSOMSR02: subir de novo não duplica")
d = cli.get("/api/retornos/dados?de=2026-12-01&ate=2026-12-07").json()
ok(len(d["bx"]) >= 4, "KSOMSR02 vem no /dados")
s = cli.get("/api/retornos/sem-nf").json()
ok([x["pedido"] for x in s["linhas"]] == ["899999"] and s["abertas"] == 1, "lista Sem NF")
cli.put("/api/retornos/sem-nf", json={"itens": ["071000|899999"], "nota": "NF reemitida"})
ok(cli.get("/api/retornos/sem-nf").json()["abertas"] == 0, "tratativa da entrega sem NF")
ok(cli.get("/api/retornos/resumo").json()["bx"]["linhas"] == 5 and len(cli.get("/api/retornos/carga/071000").json()["bx"]) == 3, "resumo e carga com o KSOMSR02")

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
