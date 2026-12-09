"""
testes_amarracao.py — Amarração da fase 1 (Programação × Mapa × DAI × Baixa) SEM Firestore.

    python testes_amarracao.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import retornos as R  # noqa: E402

OK = 0
BANCO: dict = {}


def ok(cond, txt):
    global OK
    assert cond, txt
    OK += 1
    print("  ✓", txt)


def exigir(request, modulo, abas, minimo, acao):
    return None


app = FastAPI()
R.ligar(app, usuario_atual=lambda r: {"email": "ana@ks", "nome": "Ana"}, exigir_aba=exigir, nivel_aba=lambda *a: 4,
        fs_listar=lambda col: list(BANCO.get(col, {}).items()), fs_set=lambda col, i, d: BANCO.setdefault(col, {}).__setitem__(i, d),
        fs_del=lambda col, i: BANCO.get(col, {}).pop(i, None), agora=lambda: "2026-11-20T12:00:00+00:00")
cli = TestClient(app)
imp = lambda corpo: cli.post("/api/retornos/importar", json={**corpo, "confirmado": True})

print("Amarração · fase 1")
# programação (Carga Embarcada) do dia 10/11: A, B (loja, veículo não definido), C, D
imp({"fonte": "emb", "arquivo": "emb.pdf", "linhas": [
    {"carga": "100001", "data": "2026-11-10", "placa": "ABC1D23", "tipo": "Normal"},
    {"carga": "100002", "data": "2026-11-10", "placa": "000-0010", "tipo": "Loja", "local": "ROTA SP ZL 082", "pontos": 3},
    {"carga": "100003", "data": "2026-11-10", "placa": "XYZ9A88", "tipo": "Normal"},
    {"carga": "100004", "data": "2026-11-10", "placa": "XYZ9A89", "tipo": "Normal"}]})
# mapa (entrega 11/11): A, C (sem NF), E (fora da programação)
imp({"fonte": "mapa", "mapa": {"emissao": "2026-11-10", "hora": "16:00:00", "entrega": "2026-11-11", "arquivo": "ENTREGA EM 11.11.pdf",
     "cargas": {"100001": {"num": "100001", "placa": "ABC1D23"}, "100003": {"num": "100003"}, "100005": {"num": "100005"}},
     "paradas": [{"carga": "100001", "seq": "000010", "pv": "500001", "cliente": "C1", "nome": "ANA", "classe": "Entrega"},
                 {"carga": "100003", "seq": "000010", "pv": "500003", "cliente": "C3", "nome": "BIA", "classe": "Entrega"},
                 {"carga": "100003", "seq": "000020", "pv": "500033", "cliente": "C33", "nome": "CAIO", "classe": "Troca"},
                 {"carga": "100005", "seq": "000010", "pv": "500005", "cliente": "C5", "nome": "DUDA", "classe": "Entrega"}]}})
# DAI (NF) do dia 10/11: A, D, E
imp({"fonte": "dai", "arquivo": "dai.xlsx", "linhas": [
    {"carga": "100001", "pedido": "500001", "data": "2026-11-10", "cli": "C1", "valor": 100},
    {"carga": "100004", "pedido": "500004", "data": "2026-11-10", "cli": "C4", "valor": 100},
    {"carga": "100005", "pedido": "500005", "data": "2026-11-10", "cli": "C5", "valor": 100}]})
# baixa do sistema: só A
imp({"fonte": "bx", "arquivo": "ksom.xlsx", "linhas": [{"carga": "100001", "seq": "000010", "pedido": "500001", "cli": "C1", "data": "2026-11-11", "tipo": "01 - ENTREGA CONCLUIDA"}]})

r = cli.get("/api/retornos/amarracao?de=2026-11-01&ate=2026-11-15").json()
sit = {x["carga"]: x["sit"] for x in r["cargas"]}
ok(sit.get("100001") == "ok", "programada + mapa + NF + baixa = completa")
ok(sit.get("100002") == "prog_sem_mapa_nf", "programada sem mapa e sem NF (carga que não existe?)")
ok(sit.get("100003") == "mapa_sem_nf", "mapa sem NF: gravíssimo")
ok(sit.get("100004") == "prog_sem_mapa", "programada e faturada sem mapa")
ok(sit.get("100005") == "mapa_sem_prog", "mapa sem programação")
ok(r["total"] == 5 and sum(r["cont"].values()) == 5, "a conta fecha: cada carga em uma situação")
ped = [(x["carga"], x["pv"]) for x in r["mapa_sem_nf"]]
ok(ped == [("100003", "500003")], "pedido de ENTREGA do mapa sem NF (a troca não conta)")
b = next(x for x in r["cargas"] if x["carga"] == "100002")
ok(b["tipo"] == "Loja" and b["placa"] == "" and b["pontos"] == 3, "carga traz tipo, pontos e veículo não definido")
cli.put("/api/retornos/baixa", json={"carga": "100004", "obs": "x"})
r = cli.get("/api/retornos/amarracao?de=2026-11-01&ate=2026-11-15").json()
ok(next(x for x in r["cargas"] if x["carga"] == "100004")["baixa"] == ["fechada"], "baixa da carga inteira aparece como fechada")
r = cli.get("/api/retornos/amarracao?de=2026-11-20&ate=2026-11-25").json()
ok(r["total"] == 0, "fora do período não entra")
# dia sem DAI importado: não acusa erro, pede importação
imp({"fonte": "emb", "arquivo": "emb2.pdf", "linhas": [{"carga": "100009", "data": "2026-11-18", "placa": "ABC1D23", "tipo": "Normal"}]})
r = cli.get("/api/retornos/amarracao?de=2026-11-16&ate=2026-11-19").json()
ok(r["cargas"][0]["sit"] == "falta_importar" and "DAI" in r["cargas"][0]["falta"], "dia sem DAI/mapa importado = falta importar, não erro")

print("Triagem AT · CSV")
cab = 'Protocolo;Lançamento;Chegada;"Início da triagem";"Minutos de triagem (início → registro)";Transportadora;Carga;Motorista;Pedido;"Filial pedido";"Código do cliente";Loja;"Nome do cliente";"Código do produto";Produto;"Grupo do produto";Modelo;Medida;Tamanho;"Fora do catálogo";"Categoria do motivo";Motivo;Origem;Qtd;Embalagem;Status;Condição;"Ocorrência TQUAL04";Recuperado;Destino;"Armazém Protheus";"Troca autorizada";Observação;"Obs. triagem";"Registrado em";"Registrado por";"Triado em";"Triado por";"Horas até triagem";"Editado em";"Editado por";"Código piloto"'
l1 = 'AT-2610-00006;5;"14/10/2026 13:43";;;"KYODAI TRANSPORTES LDTA";067622;Cristofer;732677;01;83MKED;99;"CAMILA AGUIAR";BXP079;"BOX SUEDE CINZA";Box;Suede;079x198x25;;Não;Troca;"Troca por adaptação";Cliente;2;Danificada;Triado;Avariada;"17 - Rasgado";Sim;ARM01;01;Não;;;"14/10/2026 13:48";"Roger";"14/10/2026 13:48";"Roger";0,1;;;'
l2 = 'AT-2610-00007;6;"14/10/2026 14:00";;;"KYODAI";;Cesar;;01;;;"";CMP;"COLCHAO";Colchão;;;;Sim;Estoque;"Avaria no estoque";Estoque;1;Íntegra;Triado;Avariada;"20 - Sujo";Não;ARMRF;RF;Sim;"obs";;"14/10/2026 14:05";"Ana";"14/10/2026 14:05";"Ana";0,2;;;'
r = cli.post("/api/retornos/triagem", json={"texto": "\ufeff" + "\n".join([cab, l1, l2])}).json()
ok(r["formato"] == "csv" and r["lidas"] == 2 and r["novas"] == 2, "CSV da Triagem AT: lê as linhas")
T = R.EXTRA["triagem"]
a6, a7 = T["AT-2610-00006"], T["AT-2610-00007"]
ok(a6["carga"] == "067622" and a6["pedido"] == "732677" and a6["cli"] == "83MKED" and a6["q"] == 2 and a6["arm"] == "01" and a6["data"] == "2026-10-14" and a6["hora"] == "13:43", "CSV: carga, pedido, cliente, qtd, armazém e chegada")
ok(a7["arm"] == "RF" and a7["catalogo"] is False and a7["troca_aut"] is True and a7["pedido"] == "" and a7["horas"] == 0.2, "CSV: RF, fora do catálogo, troca autorizada e horas")
r = cli.post("/api/retornos/triagem", json={"texto": "\n".join([cab, l1, l2])}).json()
ok(r["novas"] == 0 and r["atualizadas"] == 0, "subir o mesmo CSV de novo não duplica")

print(f"\n{OK} verificações OK")
