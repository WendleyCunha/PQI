"""
testes_ponto_ferias.py — férias: data de contratação (Organograma), regras da CLT, pedido → gestor → RH,
dias travados no ponto.   [v10.15]

    python testes_ponto_ferias.py
"""
import base64
import os
import sys
from datetime import date, timedelta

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


def prox(dia_semana: int, depois: str) -> str:
    """Próxima data (a partir de 'depois') no dia da semana pedido (0 = segunda)."""
    d = date.fromisoformat(depois) + timedelta(days=1)
    while d.weekday() != dia_semana:
        d += timedelta(days=1)
    return d.isoformat()


def main():
    P._fer = None
    T.ORG[0]["dados"]["pessoas"][1]["admissao"] = ""
    T.ligar_memoria()
    c = T.cliente()
    T.USUARIO.update(papel="admin", abas={})
    uid = c.put("/api/ponto/unidades", json={"unidades": [{"nome": "Loja", "cidade": "SP", "uf": "SP"}]}).json()[0]["id"]
    j = {"dias": [0, 1, 2, 3, 4], "entrada": "08:00", "saida_int": "12:00", "retorno": "13:00", "saida": "17:00"}
    assert c.put("/api/ponto/colaboradores/loja.p2", json={"cpf": "52998224725", "unidade_id": uid, "ativo": True, "jornada": j}).status_code == 200
    hoje = P.hoje()
    seg = prox(0, hoje)

    print("Data de contratação")
    r = c.post("/api/ponto/ferias", json={"pessoa": "loja.p2", "inicio": seg, "dias": 10})
    ok(r.status_code == 400 and "contratação" in r.json()["detail"], "sem a data de contratação no Organograma: avisa")
    T.ORG[0]["dados"]["pessoas"][1]["admissao"] = (date.fromisoformat(hoje) - timedelta(days=200)).isoformat()
    P.org_pessoas(forcar=True)
    ok(P.pessoa("loja.p2")["admissao"], "a data vem do Organograma")
    r = c.post("/api/ponto/ferias", json={"pessoa": "loja.p2", "inicio": seg, "dias": 10})
    ok(r.status_code == 400 and "12 meses" in r.json()["detail"], "antes de 12 meses de casa: recusa e diz a partir de quando")
    T.ORG[0]["dados"]["pessoas"][1]["admissao"] = (date.fromisoformat(hoje) - timedelta(days=365 * 2 + 40)).isoformat()
    P.org_pessoas(forcar=True)

    print("Regras da CLT")
    T.USUARIO.update(papel="usuario", abas={"tratamento": 4, "espelho": 1, "hoje": 1})
    sexta = prox(4, hoje)
    r = c.post("/api/ponto/ferias", json={"pessoa": "loja.p2", "inicio": sexta, "dias": 10})
    ok(r.status_code == 400 and "2 dias antes de folga" in r.json()["detail"], "não começa nos 2 dias antes da folga (sexta)")
    r = c.post("/api/ponto/ferias", json={"pessoa": "loja.p2", "inicio": seg, "dias": 4})
    ok(r.status_code == 400, "parte com menos de 5 dias: recusa")
    f1 = c.post("/api/ponto/ferias", json={"pessoa": "loja.p2", "inicio": seg, "dias": 10}).json()
    ok(f1["status"] == "aprovado" and f1["periodo"] == 1, "RH lança 10 dias (1º período, já aprovado)")
    seg2 = prox(0, f1["fim"])
    r = c.post("/api/ponto/ferias", json={"pessoa": "loja.p2", "inicio": seg2, "dias": 18})
    ok(r.status_code == 400 and "Sobrariam 2" in r.json()["detail"], "sobrariam 2 dias: recusa e explica")
    r = c.post("/api/ponto/ferias", json={"pessoa": "loja.p2", "inicio": seg2, "dias": 7})
    ok(r.status_code == 400 and "14 dias" in r.json()["detail"], "uma parte precisa ter 14 dias ou mais")
    r = c.post("/api/ponto/ferias", json={"pessoa": "loja.p2", "inicio": (date.fromisoformat(seg) + timedelta(days=2)).isoformat(), "dias": 14})
    ok(r.status_code == 400 and "Já existe" in r.json()["detail"], "não sobrepõe férias já marcadas")
    f2 = c.post("/api/ponto/ferias", json={"pessoa": "loja.p2", "inicio": seg2, "dias": 20}).json()
    ok(f2["periodo"] == 1, "completa o 1º período (10 + 20)")
    s = c.get("/api/ponto/ferias/saldo/loja.p2").json()
    ok(s["periodos"][0]["usados"] == 30 and s["periodos"][1]["usados"] == 0, "saldo por período aquisitivo")

    print("Pedido → gestor → RH")
    seg3 = prox(0, f2["fim"])
    ped = P.criar_ferias(P.pessoa("loja.p2"), seg3, 15, "Bruno", "app")
    ok(ped["status"] == "pedido" and ped["periodo"] == 2, "pedido do app entra aguardando o gestor (2º período)")
    T.USUARIO.update(papel="usuario", abas={"tratamento": 3})
    ok(c.post(f"/api/ponto/ferias/{ped['id']}/acao", json={"acao": "aprovar"}).status_code == 403, "gestor (nível Editar) não faz a aprovação final")
    ok(c.post(f"/api/ponto/ferias/{ped['id']}/acao", json={"acao": "gestor_ok"}).json()["status"] == "gestor_ok", "gestor aprova → aguardando o RH")
    T.USUARIO.update(papel="usuario", abas={"tratamento": 4, "espelho": 1, "hoje": 1})
    ok(c.post(f"/api/ponto/ferias/{ped['id']}/acao", json={"acao": "recusar"}).status_code == 400, "recusar sem motivo: pede o motivo")
    x = c.post(f"/api/ponto/ferias/{ped['id']}/acao", json={"acao": "aprovar"}).json()
    ok(x["status"] == "aprovado" and len(x["historico"]) == 3, "RH aprova; histórico com pediu, gestor, RH")
    lst = c.get("/api/ponto/ferias").json()
    ok(lst["contagem"]["aprovado"] == 3, "lista com contagem por situação")

    print("Dias travados")
    ini = (date.fromisoformat(hoje) - timedelta(days=(date.fromisoformat(hoje).weekday()))).isoformat()   # segunda desta semana
    if ini == hoje:
        ini = (date.fromisoformat(hoje) - timedelta(days=7)).isoformat()
    fh = c.post("/api/ponto/ferias", json={"pessoa": "loja.p2", "inicio": ini, "dias": 5, "retroativo": True}).json()
    ok(fh.get("status") == "aprovado", "RH lança férias que já começaram (retroativo)")
    d = c.get(f"/api/ponto/espelho?pessoa=loja.p2&de={ini}&ate={ini}").json()["dias"][0]
    ok(d["ferias"] and d["previsto"] == 0 and not d["falta"] and not d["pendentes"], "dia de férias: sem previsto, sem falta, sem pendência")
    h = c.get("/api/ponto/hoje").json()
    ok(next(p for p in h["pessoas"] if p["pid"] == "loja.p2")["status"] == "ferias" and h["kpis"]["ferias"] == 1, "Hoje mostra 'de férias'")
    T.USUARIO.update(papel="admin", abas={})
    r = c.post("/api/ponto/marcar", json={"metodo": "teste", "pessoa": "loja.p2", "momento_aparelho": hoje + "T08:00:00"})
    ok(r.status_code == 403 and "férias" in r.json()["detail"], "de férias não bate ponto")
    x = c.post(f"/api/ponto/ferias/{fh['id']}/acao", json={"acao": "cancelar", "motivo": "voltou antes"}).json()
    ok(x["status"] == "cancelado", "RH cancela as férias (com motivo)")
    ok(not c.get(f"/api/ponto/espelho?pessoa=loja.p2&de={ini}&ate={ini}").json()["dias"][0]["ferias"], "cancelada: o dia volta ao normal")
    T.ORG[0]["dados"]["pessoas"][1].pop("admissao", None)
    print(f"\n{OK} verificações ok.")


if __name__ == "__main__":
    main()
