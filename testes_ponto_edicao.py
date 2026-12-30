"""
testes_ponto_edicao.py — editar / excluir / restaurar batida no Espelho (Admin da aba Tratamento).  [v10.9]

    python testes_ponto_edicao.py

A batida registrada nunca muda: editar = desconsiderar + incluir o horário certo; excluir = desconsiderar;
restaurar = desfazer o ajuste. Tudo fica no histórico com autor e motivo.
"""
import base64
import os
import sys

os.environ.setdefault("PONTO_CHAVE", base64.urlsafe_b64encode(b"k" * 32).decode())
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import testes_ponto as T  # noqa: E402
import ponto as P  # noqa: E402

OK = 0


def ok(cond, txt):
    global OK
    if not cond:
        raise AssertionError("FALHOU: " + txt)
    OK += 1
    print("  ✓", txt)


def main():
    T.ligar_memoria()
    c = T.cliente()
    T.USUARIO.update(papel="admin", abas={})
    r = c.put("/api/ponto/unidades", json={"unidades": [{"nome": "Loja", "cidade": "SP", "uf": "SP"}]})
    uid = r.json()[0]["id"]
    j = {"dias": [0, 1, 2, 3, 4, 5, 6], "entrada": "08:00", "saida_int": "12:00", "retorno": "13:00", "saida": "17:00"}
    assert c.put("/api/ponto/colaboradores/loja.p2", json={"cpf": "52998224725", "unidade_id": uid, "ativo": True, "jornada": j}).status_code == 200
    hoje = P.hoje()
    c.post("/api/ponto/marcar", json={"metodo": "teste", "pessoa": "loja.p2", "momento_aparelho": hoje + "T08:03:00"}).json()
    c.post("/api/ponto/marcar", json={"metodo": "teste", "pessoa": "loja.p2", "momento_aparelho": hoje + "T08:20:00"}).json()
    esp = lambda: c.get(f"/api/ponto/espelho?pessoa=loja.p2&de={hoje}&ate={hoje}&teste=true").json()["dias"][0]
    n0 = len(esp()["marcacoes"])
    ok(n0 >= 1, f"há batidas no dia ({n0})")
    nsr = esp()["marcacoes"][0]["nsr"]
    hora0 = esp()["marcacoes"][0]["hora"]

    print("Permissão")
    T.USUARIO.update(papel="usuario", abas={"tratamento": 3, "espelho": 1})
    r = c.post("/api/ponto/batidas/editar", json={"pessoa": "loja.p2", "data": hoje, "nsr": nsr, "horario": "08:00", "motivo": "relógio adiantado"})
    ok(r.status_code == 403, "nível Editar em Tratamento NÃO edita batida (precisa Admin)")
    T.USUARIO.update(papel="usuario", abas={"tratamento": 4, "espelho": 1})

    print("Editar")
    r = c.post("/api/ponto/batidas/editar", json={"pessoa": "loja.p2", "data": hoje, "nsr": nsr, "horario": "08:00", "motivo": "x"})
    ok(r.status_code == 400 and "motivo" in r.json()["detail"], "sem motivo: recusa")
    r = c.post("/api/ponto/batidas/editar", json={"pessoa": "loja.p2", "data": hoje, "nsr": nsr, "horario": hora0, "motivo": "mesmo horário"})
    ok(r.status_code == 400, "horário igual ao atual: recusa")
    r = c.post("/api/ponto/batidas/editar", json={"pessoa": "loja.p2", "data": hoje, "nsr": nsr, "horario": "07:59", "motivo": "relógio adiantado"})
    ok(r.status_code == 200 and r.json()["depois"] == "07:59", "Admin edita a batida")
    d = esp()
    ok(next(m for m in d["marcacoes"] if m["nsr"] == nsr)["desconsiderada"], "original fica guardada, riscada")
    inc = [a for a in d["ajustes"] if a["tipo"] == "incluir"]
    ok(len(inc) == 1 and inc[0]["horario"] == "07:59" and inc[0]["substitui"] == f"NSR {nsr}", "horário certo entra no lugar (marcado como edição)")
    ok("07:59" in d["batidas"] and hora0 not in d["batidas"], "espelho conta 07:59, não o horário antigo")
    marc_antes = [m for m in P.marcacoes(hoje, hoje) if m["nsr"] == nsr][0]
    ok(marc_antes["momento"][11:16] == hora0, "a batida registrada (NSR/selo) não foi alterada")
    r = c.post("/api/ponto/batidas/editar", json={"pessoa": "loja.p2", "data": hoje, "nsr": nsr, "horario": "08:01", "motivo": "de novo"})
    ok(r.status_code == 400, "não edita duas vezes a original já excluída (edita a nova)")

    print("Editar e excluir a batida incluída")
    r = c.post("/api/ponto/batidas/editar", json={"pessoa": "loja.p2", "data": hoje, "ajuste": inc[0]["id"], "horario": "07:58", "motivo": "corrigindo a correção"})
    ok(r.status_code == 200, "edita a batida incluída")
    d = esp()
    inc2 = [a for a in d["ajustes"] if a["tipo"] == "incluir"]
    ok(len(inc2) == 1 and inc2[0]["horario"] == "07:58", "fica só a versão nova no espelho")
    r = c.post("/api/ponto/batidas/editar", json={"pessoa": "loja.p2", "data": hoje, "ajuste": inc2[0]["id"], "motivo": "não era batida"})
    ok(r.status_code == 200 and not [a for a in esp()["ajustes"] if a["tipo"] == "incluir"], "exclui a batida incluída")

    print("Excluir e restaurar a registrada")
    if len(esp()["marcacoes"]) > 1:
        nsr2 = esp()["marcacoes"][1]["nsr"]
        r = c.post("/api/ponto/batidas/editar", json={"pessoa": "loja.p2", "data": hoje, "nsr": nsr2, "motivo": "bateu duas vezes"})
        ok(r.status_code == 200 and next(m for m in esp()["marcacoes"] if m["nsr"] == nsr2)["desconsiderada"], "exclui a batida registrada")
    dx = next(a for a in esp()["ajustes"] if a["tipo"] == "desconsiderar" and a["nsr"] == nsr)
    ok(c.post(f"/api/ponto/ajustes/{dx['id']}/desfazer", json={"motivo": "ok"}).status_code == 400, "desfazer sem motivo: recusa")
    r = c.post(f"/api/ponto/ajustes/{dx['id']}/desfazer", json={"motivo": "excluída por engano"})
    ok(r.status_code == 200 and not next(m for m in esp()["marcacoes"] if m["nsr"] == nsr)["desconsiderada"], "restaura a batida")
    ok(c.post(f"/api/ponto/ajustes/{dx['id']}/desfazer", json={"motivo": "outra vez"}).status_code == 404, "não desfaz duas vezes")
    hist = c.get(f"/api/ponto/ajustes?de={hoje}&ate={hoje}").json()
    ok(any(a.get("cancelado") and "engano" in a.get("cancelado_motivo", "") for a in hist), "histórico mostra o que foi desfeito, com motivo")
    ok(len(hist) >= 3, f"tudo ficou no histórico ({len(hist)} registros)")

    print("Tratamento no formato do Espelho + Ajustar em lote")
    T.USUARIO.update(papel="usuario", abas={"tratamento": 4, "espelho": 1})
    from datetime import date, timedelta
    ontem = (date.fromisoformat(hoje) - timedelta(days=1)).isoformat()
    anteontem = (date.fromisoformat(hoje) - timedelta(days=2)).isoformat()
    r = c.get(f"/api/ponto/tratamento/dias?de={anteontem}&ate={hoje}").json()
    ok(all(l["pendentes"] for l in r["linhas"]) and any(l["data"] == ontem for l in r["linhas"]), "Todos: só os dias com problema")
    r1 = c.get(f"/api/ponto/tratamento/dias?de={anteontem}&ate={hoje}&pessoa=loja.p2&todos_dias=true").json()
    ok([l["data"] for l in r1["linhas"]] == [anteontem, ontem, hoje], "um colaborador: todos os dias do período, como no Espelho")
    ok(r1["linhas"][0]["padrao"] == ["08:00", "12:00", "13:00", "17:00"], "cada dia traz os horários da jornada")
    T.USUARIO.update(papel="usuario", abas={"tratamento": 3, "espelho": 1})
    ok(c.post("/api/ponto/tratamento/padrao", json={"itens": [{"pessoa": "loja.p2", "data": ontem}], "motivo": "acerto do mês"}).status_code == 403,
       "ajuste em lote exige Admin")
    T.USUARIO.update(papel="usuario", abas={"tratamento": 4, "espelho": 1})
    x = c.post("/api/ponto/tratamento/padrao", json={"itens": [{"pessoa": "loja.p2", "data": ontem}, {"pessoa": "loja.p2", "data": anteontem},
                                                              {"pessoa": "loja.p2", "data": hoje}], "motivo": "acerto do mês"}).json()
    ok(x["ajustados"] == 2 and len(x["pulados"]) == 1, "ajusta os dias passados; hoje fica de fora (em andamento)")
    d = c.get(f"/api/ponto/espelho?pessoa=loja.p2&de={ontem}&ate={ontem}").json()["dias"][0]
    ok(d["batidas"] == ["08:00", "12:00", "13:00", "17:00"] and not d["pendentes"] and d["saldo"] == 0, "dia fica OK: batidas da jornada, sem ocorrência")
    r2 = c.get(f"/api/ponto/tratamento/dias?de={anteontem}&ate={ontem}").json()
    ok(not r2["linhas"], "os dias ajustados saem da lista de pendências")
    T.ORG[0]["dados"]["pessoas"][0]["email"] = "ana@ks"
    print(f"\n{OK} verificações ok.")


if __name__ == "__main__":
    main()
