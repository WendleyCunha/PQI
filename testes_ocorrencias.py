"""
testes_ocorrencias.py — RouterKing · Ocorrências e portal da transportadora SEM Firestore.

    python testes_ocorrencias.py

Cobre: caso solto pelo PQI, permissão da aba, porta única com chave (idempotente), login da transportadora com
senha inicial e troca obrigatória, transportadora vê só as dela, ciente, troca de motorista, recado, sinalizar
(baixa errada) já com nova data, fechar cumprida/descumprida (descumprida abre a reentrega ligada = reincidência),
painéis (vencidas, realinhados do dia, ranking) e a leitura da página Cargas do dia do Concierge.
"""
import copy
import os
import sys

os.environ["RK_CHAVE_RECEBER"] = "chave-teste"
os.environ.pop("CONCIERGE_EMAIL", None)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qualidade as Q  # noqa: E402
import ocorrencias as O  # noqa: E402
from datetime import date, timedelta  # noqa: E402
from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

O.CHAVE_RECEBER = "chave-teste"
BANCO: dict = {}


def _get(col, i):
    return copy.deepcopy(BANCO.get(col, {}).get(i))


def _set(col, i, d):
    BANCO.setdefault(col, {})[i] = copy.deepcopy(d)


def _listar(col):
    return [copy.deepcopy(v) for v in BANCO.get(col, {}).values()]


def ligar_memoria():
    BANCO.clear()
    Q._fs_get, Q._fs_set = _get, _set
    O._fs_get, O._fs_set, O._fs_listar = _get, _set, _listar
    O.MEM["ocs"] = None
    O.CFG["dados"] = None
    import seguranca as seg
    seg._falhas.clear()


USUARIO = {"email": "cx@ks", "nome": "Carla CX", "abas": {}}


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
    return app


OK = 0


def ok(cond, txt):
    global OK
    assert cond, txt
    OK += 1
    print("  ✓", txt)


PAGINA = """
<div class="card" id="carga-069813" style="padding:14px 16px;">
  <strong>Carga 069813</strong><span class="badge tom-ruim">No chão</span>
  <span class="muted">07:43 · TRANSPORTADORA ITIBAN LTDA · FTN6E69</span>
  <span class="muted">12 pedidos · 11 pontos</span>
  <p class="muted">Motivo: falta de motorista — Daniel Marques, 09/12 10:12</p>
  <table><tr><th>Seq</th><th>Pedido</th><th>NF</th><th>Cliente</th><th>Telefone</th><th>Bairro / cidade</th></tr>
    <tr>
      <td>000020</td><td class="mono">751892</td><td class="mono">000548655/001
      </td><td>MARIA QUITERIA DA SILVA</td><td class="mono">11946126949</td><td>Jardim Sao Bernardino · SUZANO/SP</td>
    </tr>
    <tr>
      <td>000005</td><td class="mono">753097</td><td class="mono">000548652/001</td><td>PAULO ALBERTO SILVA</td><td class="mono">979541002</td><td>Jardim Imperador · Suzano/SP</td>
    </tr>
  </table>
</div>
<div class="card" id="carga-069856" style="padding:14px 16px;">
  <strong>Carga 069856</strong><span class="badge tom-neutro">Aguardando</span>
  <span class="muted">07:34 · TRANSPORTADORA ITIBAN LTDA · ITI7897</span>
  <table><tr><td>000001</td><td>760000</td><td>1</td><td>NAO ENTRA</td><td>1</td><td>X</td></tr></table>
</div>
"""


def teste():
    ligar_memoria()
    app = montar()
    pq = TestClient(app)
    tr = TestClient(app)
    ky = TestClient(app)

    print("Permissão da aba Ocorrências")
    ok(pq.get("/api/routerking/ocorrencias").status_code == 403, "sem a aba, não vê")
    USUARIO["abas"] = {"ocorrencias": 1}
    ok(pq.get("/api/routerking/ocorrencias").status_code == 200, "Visualizar vê")
    ok(pq.post("/api/routerking/ocorrencias", json={"pedido": "1", "transportadora": "itiban"}).status_code == 403, "Visualizar não abre caso")
    USUARIO["abas"] = {"ocorrencias": 2}

    print("Caso solto")
    ok(pq.post("/api/routerking/ocorrencias", json={"pedido": "", "transportadora": "itiban"}).status_code == 400, "sem pedido recusa")
    ok(pq.post("/api/routerking/ocorrencias", json={"pedido": "1", "transportadora": "xpto"}).status_code == 400, "transportadora desconhecida recusa")
    ontem = (date.today() - timedelta(days=1)).isoformat()
    r = pq.post("/api/routerking/ocorrencias", json={"tipo": "info_cliente", "pedido": "750813", "carga": "069871", "cliente": "Cliente A",
                                                     "codigo_cliente": "8GREB8", "transportadora": "kyodai", "motorista": "Zé", "placa": "abc-1d23",
                                                     "data_combinada": ontem, "combinado": "Só depois das 14h"})
    ok(r.status_code == 200 and r.json()["ocorrencia"]["status"] == "notificada", "caso solto nasce notificado")
    ok(r.json()["ocorrencia"]["placa"] == "ABC1D23", "placa normalizada")
    solto = r.json()["ocorrencia"]["id"]
    ok(r.json()["ocorrencia"]["vencida"], "data combinada no passado = vencida")

    print("Porta única (chave)")
    casos = O.ler_cargas_html(PAGINA, "2026-12-08")
    ok(len(casos) == 2 and {c["pedido"] for c in casos} == {"751892", "753097"}, "só a carga 'No chão' vira caso, um por pedido")
    c0 = next(c for c in casos if c["pedido"] == "751892")
    ok(c0["cliente"] == "MARIA QUITERIA DA SILVA" and c0["telefone"] == "11946126949" and c0["placa"] == "FTN6E69", "cliente, telefone e placa lidos")
    ok(c0["data_combinada"] == "2026-12-10" and c0["data_sugerida"], "data = próximo dia útil depois do aviso (09/12 → 10/12), marcada como sugerida")
    ok("falta de motorista" in c0["combinado"], "motivo do Concierge vai no combinado")
    ok(O.proximo_dia_util("2026-12-11") == "2026-12-14", "sexta → segunda")
    ok(tr.post("/api/ocorrencias-receber", json={"casos": casos}).status_code == 401, "sem chave não entra")
    r = tr.post("/api/ocorrencias-receber", json={"casos": casos}, headers={"X-Chave": "chave-teste"})
    ok(r.status_code == 200 and r.json()["criadas"] == 2, "com chave cria as duas")
    r = tr.post("/api/ocorrencias-receber", json={"casos": casos}, headers={"X-Chave": "chave-teste"})
    ok(r.json()["criadas"] == 0 and r.json()["repetidas"] == 2, "segunda vez não duplica")
    oc_it = next(o for o in O.ocs().values() if o["pedido"] == "751892")
    ok(oc_it["transportadora"] == "itiban" and oc_it["origem"] == "ativo", "nome do ERP casa com a ITIBAN; origem Ativo")

    print("Portal da transportadora")
    ok(tr.get("/api/transportadora/ocorrencias").status_code == 401, "sem login não vê nada")
    ok(tr.post("/api/transportadora/login", json={"usuario": "itiban", "senha": "errada"}).status_code == 401, "senha errada")
    r = tr.post("/api/transportadora/login", json={"usuario": "ITIBAN", "senha": O.SENHA_INICIAL})
    ok(r.status_code == 200 and r.json()["trocar_senha"], "senha inicial entra e exige troca")
    ok(tr.get("/api/transportadora/ocorrencias").status_code == 403, "sem trocar a senha não vê")
    ok(tr.post("/api/transportadora/senha", json={"nova": O.SENHA_INICIAL, "repetir": O.SENHA_INICIAL}).status_code == 400, "não aceita a inicial")
    ok(tr.post("/api/transportadora/senha", json={"nova": "itiban2026", "repetir": "itiban2026"}).status_code == 200, "trocou a senha")
    d = tr.get("/api/transportadora/ocorrencias").json()
    ok({o["pedido"] for o in d["ocorrencias"]} == {"751892", "753097"}, "ITIBAN vê só as dela (o caso da Kyodai não aparece)")
    ok("ranking" not in d["resumo"], "transportadora não vê o ranking")
    ok(tr.post(f"/api/transportadora/ocorrencias/{solto}/ciente").status_code == 404, "não mexe em ocorrência de outra transportadora")
    oid = oc_it["id"]
    ok(tr.post(f"/api/transportadora/ocorrencias/{oid}/ciente").json()["ocorrencia"]["status"] == "ciente", "deu ciente")
    ok(tr.post(f"/api/transportadora/ocorrencias/{oid}/ciente").status_code == 409, "ciente duas vezes não")
    ok(tr.post(f"/api/transportadora/ocorrencias/{oid}/troca", json={}).status_code == 400, "troca vazia recusada")
    r = tr.post(f"/api/transportadora/ocorrencias/{oid}/troca", json={"motorista": "Carlos", "placa": "FHZ5B04", "nota": "caminhão quebrou"})
    ok(r.json()["ocorrencia"]["motorista"] == "Carlos" and r.json()["ocorrencia"]["placa"] == "FHZ5B04", "trocou motorista e placa")
    ok(tr.post(f"/api/transportadora/ocorrencias/{oid}/nota", json={"texto": "cliente pediu ligar antes"}).status_code == 200, "recado à King")
    ok(tr.post("/api/transportadora/ocorrencias", json={"tipo": "baixa_errada", "pedido": "740000"}).status_code == 400, "baixa errada sem data recusa")
    r = tr.post("/api/transportadora/ocorrencias", json={"tipo": "baixa_errada", "pedido": "740000", "nova_data": "15/12/2026", "nota": "baixou entregue sem entregar"})
    ok(r.status_code == 200 and r.json()["ocorrencia"]["status"] == "ciente" and r.json()["ocorrencia"]["data_combinada"] == "2026-12-15",
       "sinalizou baixa errada já com a nova data (dd/mm/aaaa aceita)")
    ok(ky.post("/api/transportadora/login", json={"usuario": "kyodai", "senha": O.SENHA_INICIAL}).status_code == 200, "kyodai entra com a inicial")

    print("King fecha")
    USUARIO["abas"] = {"ocorrencias": 1}
    ok(pq.post(f"/api/routerking/ocorrencias/{oid}/fechar", json={"resultado": "cumprida"}).status_code == 403, "Visualizar não fecha")
    USUARIO["abas"] = {"ocorrencias": 2}
    ok(pq.post(f"/api/routerking/ocorrencias/{oid}/fechar", json={"resultado": "descumprida"}).status_code == 400, "descumprida exige nova data")
    r = pq.post(f"/api/routerking/ocorrencias/{oid}/fechar", json={"resultado": "descumprida", "nova_data": "2026-12-16", "nota": "não foi"})
    ok(r.status_code == 200 and r.json()["nova"]["reincidencia"] == 1 and r.json()["nova"]["anterior"] == oid, "descumprida abre a reentrega ligada (1ª reincidência)")
    nid = r.json()["nova"]["id"]
    ok(r.json()["nova"]["transportadora"] == "itiban" and r.json()["nova"]["status"] == "notificada", "a nova vai para a mesma transportadora, aguardando ciente")
    ok(pq.post(f"/api/routerking/ocorrencias/{oid}/fechar", json={"resultado": "cumprida"}).status_code == 409, "fechada não fecha de novo")
    ok(len(pq.get(f"/api/routerking/ocorrencias/{nid}").json()["anteriores"]) == 1, "a nova mostra a anterior")
    r = pq.post(f"/api/routerking/ocorrencias/{solto}/fechar", json={"resultado": "cumprida", "nota": "cliente confirmou no ticket"})
    ok(r.json()["ocorrencia"]["status"] == "cumprida", "cumprida")
    ok(pq.post(f"/api/routerking/ocorrencias/{nid}/nota", json={"texto": "atenção ao horário"}).status_code == 200, "recado da King")

    print("Painéis")
    d = pq.get("/api/routerking/ocorrencias?status=todas").json()
    r = d["resumo"]
    ok(r["descumpridas"] == 1 and r["cumpridas"] == 1 and r["aguardando_ciente"] == 2, "contadores por situação")
    rk = {x["nome"]: x for x in r["ranking"]["transportadora"]}
    ok(rk["ITIBAN"]["descumpridas"] >= 2 and rk["ITIBAN"]["reincidencias"] == 1, "ranking conta descumprimento, baixa errada e reincidência")
    ok(len(pq.get("/api/routerking/ocorrencias?status=abertas&transp=itiban&busca=quiteria").json()["ocorrencias"]) == 1, "filtro por transportadora e busca")
    hoje_iso = O.hoje()
    pq.post("/api/routerking/ocorrencias", json={"pedido": "999", "transportadora": "kyodai", "data_combinada": hoje_iso})
    ok(any(o["pedido"] == "999" for o in pq.get("/api/routerking/ocorrencias").json()["resumo"]["realinhados_hoje"]), "realinhados de hoje")

    print("Governança [v8.25]")
    g = pq.get("/api/routerking/ocorrencias?status=todas").json()["resumo"]["governanca"]
    ok(sum(g[f] for f in O.FASES) == g["total"] == len(O.ocs()), "as fases somam o total (100%)")
    ontem = (date.fromisoformat(hoje_iso) - timedelta(days=1)).isoformat()
    v = pq.post("/api/routerking/ocorrencias", json={"pedido": "888", "transportadora": "itiban", "data_combinada": ontem}).json()["ocorrencia"]
    g2 = pq.get("/api/routerking/ocorrencias?status=todas").json()["resumo"]["governanca"]
    ok(g2["vencida"] == g["vencida"] + 1 and g2["total"] == g["total"] + 1, "data passada sem validar = vencido")
    ok(any(o["id"] == v["id"] for o in pq.get("/api/routerking/ocorrencias?status=vencida").json()["ocorrencias"]), "card Vencidos filtra")
    r = tr.post(f"/api/transportadora/ocorrencias/{v['id']}/entregue", json={"nota": "recebido pelo filho"})
    ok(r.status_code == 200 and r.json()["ocorrencia"]["status"] == "validada" and r.json()["ocorrencia"]["fase"] == "validada", "transportadora valida a entrega")
    ok(tr.post(f"/api/transportadora/ocorrencias/{v['id']}/entregue", json={}).status_code == 409, "validar duas vezes não")
    g3 = pq.get("/api/routerking/ocorrencias?status=todas").json()["resumo"]["governanca"]
    ok(g3["vencida"] == g["vencida"] and g3["validada"] == g["validada"] + 1 and sum(g3[f] for f in O.FASES) == g3["total"], "validada sai de vencidos e a soma continua fechando")
    ok(g3["respondidas"] >= 3, "conta o que a transportadora respondeu")
    ok(any(o["id"] == v["id"] for o in pq.get("/api/routerking/ocorrencias?status=respondidas").json()["ocorrencias"]), "card Confirmado pela transportadora filtra")
    ok(pq.post(f"/api/routerking/ocorrencias/{v['id']}/reabrir", json={"nova_data": hoje_iso}).status_code == 409, "aberta não reabre")
    ok(pq.post(f"/api/routerking/ocorrencias/{v['id']}/fechar", json={"resultado": "cumprida"}).status_code == 200, "King conclui a validada")
    ok(pq.post(f"/api/routerking/ocorrencias/{v['id']}/reabrir", json={}).status_code == 422, "reabrir exige nova data")
    r = pq.post(f"/api/routerking/ocorrencias/{v['id']}/reabrir", json={"nova_data": hoje_iso, "nota": "cliente diz que não recebeu"})
    ok(r.status_code == 200 and r.json()["ocorrencia"]["status"] == "descumprida" and r.json()["nova"]["status"] == "notificada"
       and r.json()["nova"]["anterior"] == v["id"] and r.json()["nova"]["tipo"] == "descumprimento", "reaberta: descumprimento do descumprimento com nova data")
    g4 = pq.get("/api/routerking/ocorrencias?status=todas").json()["resumo"]["governanca"]
    ok(sum(g4[f] for f in O.FASES) == g4["total"] == g3["total"] + 1, "depois de reabrir a soma continua fechando")
    dd = pq.get("/api/routerking/ocorrencias?status=todas").json()["resumo"]["dias"]
    ok(any(x["data"] == hoje_iso and x["pendentes"] >= 1 for x in dd) and any(x["data"] == ontem and x["feitas"] >= 1 for x in dd), "realinhados por dia: pendentes × feitas")
    ok(all(o["data_combinada"] == ontem for o in pq.get(f"/api/routerking/ocorrencias?status=todas&dia={ontem}").json()["ocorrencias"]), "aba do dia filtra o dia")
    gi = pq.get("/api/routerking/ocorrencias?status=todas&transp=kyodai").json()["resumo"]["governanca"]
    ok(gi["total"] == sum(o.get("transportadora") == "kyodai" for o in O.ocs().values()), "números seguem o filtro de transportadora")

    print("Acesso por pessoa da transportadora [v8.26]")
    ok(pq.post("/api/routerking/ocorrencias/acessos/transportadora", json={"nome": "Ana", "login": "ana@kyodai.com", "transportadora": "kyodai"}).status_code == 403, "nível 2 não cria acesso")
    USUARIO["abas"] = {"ocorrencias": 3}
    ok(pq.post("/api/routerking/ocorrencias/acessos/transportadora", json={"nome": "Ana", "login": "a b", "transportadora": "kyodai"}).status_code == 400, "login inválido recusado")
    r = pq.post("/api/routerking/ocorrencias/acessos/transportadora", json={"nome": "Ana Souza", "login": "Ana@Kyodai.com", "transportadora": "kyodai"})
    ok(r.status_code == 200 and any(x["login"] == "ana@kyodai.com" and x["trocar"] for x in r.json()["pessoas"]), "criou acesso da Ana (senha inicial)")
    ok(pq.post("/api/routerking/ocorrencias/acessos/transportadora", json={"nome": "Ana", "login": "ana@kyodai.com", "transportadora": "kyodai"}).status_code == 409, "login repetido recusado")
    an = TestClient(app)
    ok(an.post("/api/transportadora/login", json={"usuario": "ana@kyodai.com", "senha": "x"}).status_code == 401, "senha errada")
    r = an.post("/api/transportadora/login", json={"usuario": "ANA@kyodai.com", "senha": O.SENHA_INICIAL})
    ok(r.status_code == 200 and r.json()["trocar_senha"], "Ana entra com a inicial e precisa trocar")
    ok(an.post("/api/transportadora/senha", json={"nova": "ana12345", "repetir": "ana12345"}).status_code == 200, "Ana trocou a senha")
    me = an.get("/api/transportadora/me").json()
    ok(me["usuario"] == "kyodai" and "Ana Souza" in me["nome"] and "KYODAI" in me["nome"], "sessão da Ana é da KYODAI com o nome dela")
    ok(all(o["transportadora"] == "kyodai" for o in an.get("/api/transportadora/ocorrencias?status=todas").json()["ocorrencias"]), "Ana vê só as da KYODAI")
    novo = pq.post("/api/routerking/ocorrencias", json={"pedido": "777", "transportadora": "kyodai"}).json()["ocorrencia"]["id"]
    r = an.post(f"/api/transportadora/ocorrencias/{novo}/ciente")
    ok(r.json()["ocorrencia"]["ciente_por"] == "Ana Souza (KYODAI)" and r.json()["ocorrencia"]["historico"][-1]["por"] == "Ana Souza (KYODAI)", "o ciente sai com o nome da Ana")
    pq.put("/api/routerking/ocorrencias/acessos/transportadora/ana@kyodai.com", json={"ativo": False})
    ok(an.get("/api/transportadora/ocorrencias").status_code == 401, "desligar derruba a sessão")
    ok(an.post("/api/transportadora/login", json={"usuario": "ana@kyodai.com", "senha": "ana12345"}).status_code == 401, "desligada não entra")
    pq.put("/api/routerking/ocorrencias/acessos/transportadora/ana@kyodai.com", json={"ativo": True, "resetar": True})
    ok(an.post("/api/transportadora/login", json={"usuario": "ana@kyodai.com", "senha": O.SENHA_INICIAL}).json()["trocar_senha"], "religada com a senha resetada")
    pq.put("/api/routerking/ocorrencias/acessos/transportadora-geral/kyodai", json={"ativo": False})
    ok(ky.get("/api/transportadora/me").json()["logado"] is False, "login geral desligado derruba a sessão geral")
    ok(an.get("/api/transportadora/me").json()["logado"], "o acesso da pessoa continua")
    pq.put("/api/routerking/ocorrencias/acessos/transportadora-geral/kyodai", json={"ativo": True})

    print("Acesso com mais de uma transportadora [v8.27]")
    USUARIO["abas"] = {"ocorrencias": 3}
    ok(pq.post("/api/routerking/ocorrencias/acessos/transportadora", json={"nome": "Bia", "login": "bia", "transportadoras": []}).status_code == 400, "sem transportadora marcada recusa")
    r = pq.post("/api/routerking/ocorrencias/acessos/transportadora", json={"nome": "Bia Lima", "login": "bia", "transportadoras": ["kyodai", "itiban"]})
    ok(r.status_code == 200 and next(x for x in r.json()["pessoas"] if x["login"] == "bia")["transportadoras"] == ["kyodai", "itiban"], "acesso com duas transportadoras")
    bi = TestClient(app)
    bi.post("/api/transportadora/login", json={"usuario": "bia", "senha": O.SENHA_INICIAL})
    bi.post("/api/transportadora/senha", json={"nova": "bia12345", "repetir": "bia12345"})
    d = bi.get("/api/transportadora/ocorrencias?status=todas").json()
    tot = {t: sum(o.get("transportadora") == t for o in O.ocs().values()) for t in ("kyodai", "itiban")}
    ok({o["transportadora"] for o in d["ocorrencias"]} == {"kyodai", "itiban"} and len(d["ocorrencias"]) == tot["kyodai"] + tot["itiban"], "vê as duas num painel só")
    ok(len(d["transportadoras"]) == 2 and d["resumo"]["governanca"]["total"] == tot["kyodai"] + tot["itiban"], "números somam as duas")
    oi = next(o["id"] for o in d["ocorrencias"] if o["transportadora"] == "itiban" and o["status"] == "notificada")
    ok(bi.post(f"/api/transportadora/ocorrencias/{oi}/ciente").json()["ocorrencia"]["ciente_por"] == "Bia Lima (ITIBAN)", "o nome sai com a transportadora do caso")
    ok(bi.post("/api/transportadora/ocorrencias", json={"tipo": "outro", "pedido": "1"}).status_code == 400, "sinalizar com duas pede a transportadora")
    r = bi.post("/api/transportadora/ocorrencias", json={"tipo": "outro", "pedido": "1", "transportadora": "itiban"})
    ok(r.status_code == 200 and r.json()["ocorrencia"]["transportadora"] == "itiban", "sinalizou para a transportadora escolhida")
    pq.put("/api/routerking/ocorrencias/acessos/transportadora/bia", json={"transportadoras": ["itiban"]})
    ok({o["transportadora"] for o in bi.get("/api/transportadora/ocorrencias?status=todas").json()["ocorrencias"]} == {"itiban"}, "tirou a KYODAI: não vê mais")
    ok(bi.post(f"/api/transportadora/ocorrencias/{novo}/nota", json={"texto": "x"}).status_code == 404, "não mexe na que saiu do acesso")
    USUARIO["abas"] = {"ocorrencias": 2}

    print("Pedir posicionamento em lote [v8.32]")
    abertas = [o["id"] for o in O.ocs().values() if o["status"] in O.ABERTOS][:3]
    USUARIO["abas"] = {"ocorrencias": 1}
    ok(pq.post("/api/routerking/ocorrencias/pedir-posicionamento", json={"ids": abertas}).status_code == 403, "Visualizar não pede")
    USUARIO["abas"] = {"ocorrencias": 2}
    ok(pq.post("/api/routerking/ocorrencias/pedir-posicionamento", json={"ids": []}).status_code == 400, "sem marcadas recusa")
    r = pq.post("/api/routerking/ocorrencias/pedir-posicionamento", json={"ids": abertas + ["nao-existe"], "texto": "Qual a situação?"})
    ok(r.status_code == 200 and r.json()["feitas"] == len(abertas), "pediu nas marcadas (ignora a que não existe)")
    ok(all(O.ocs()[i]["posicionamento"]["texto"] == "Qual a situação?" and O.ocs()[i]["historico"][-1]["acao"] == "Pedido de posicionamento" for i in abertas), "recado na linha do tempo de cada uma")
    alvo = next(i for i in abertas if O.ocs()[i]["transportadora"] == "itiban") if any(O.ocs()[i]["transportadora"] == "itiban" for i in abertas) else None
    if alvo:
        tr.post(f"/api/transportadora/ocorrencias/{alvo}/nota", json={"texto": "vamos amanhã"})
        ok(O.ocs()[alvo]["posicionamento"].get("respondido_em"), "a resposta da transportadora baixa o pedido de posicionamento")

    print("Registro no Concierge [v8.26]")
    import raspagem as RSP
    enviados = []
    RSP.sessao_concierge = lambda: "op"
    def _nota(tk, texto, reabrir=False, op=None):
        if tk == "999" and not reabrir:
            raise RSP.TicketEncerrado("o ticket #999 está encerrado no Concierge")
        enviados.append((tk, texto, reabrir)); return {"ok": True, "ticket": tk, "reaberto": reabrir, "conferido": True}
    RSP.nota_concierge = _nota
    RSP.ticket_do_pedido = lambda op, carga, ped, datas: "555" if ped == "751892" else ""
    ok(pq.post(f"/api/routerking/ocorrencias/{novo}/concierge", json={"texto": "oi"}).status_code == 404, "sem ticket → avisa")
    O.ocs()[novo]["alinhamento"] = {"status": "combinada", "ticket": "343142"}
    r = pq.post(f"/api/routerking/ocorrencias/{novo}/concierge", json={"texto": "Cliente confirmou", "acao": "Cumprida"})
    ok(r.status_code == 200 and enviados[-1][0] == "343142" and "Cumprida" in enviados[-1][1] and "Cliente confirmou" in enviados[-1][1], "nota interna no ticket do alinhamento")
    ok(r.json()["ocorrencia"]["historico"][-1]["acao"] == "Registrado no Concierge", "fica na linha do tempo")
    oit = next(o["id"] for o in O.ocs().values() if o.get("pedido") == "751892")
    O.ocs()[oit].pop("alinhamento", None); O.ocs()[oit].pop("ticket_concierge", None)
    ok(pq.post(f"/api/routerking/ocorrencias/{oit}/concierge", json={"texto": "x"}).json()["ticket"] == "555", "acha o ticket pela carga/pedido")
    O.ocs()[novo]["alinhamento"]["ticket"] = "999"
    ok(pq.post(f"/api/routerking/ocorrencias/{novo}/concierge", json={"texto": "y"}).status_code == 409, "ticket encerrado pede confirmação")
    ok(pq.post(f"/api/routerking/ocorrencias/{novo}/concierge", json={"texto": "y", "reabrir": True}).json()["reaberto"], "com reabrir=True grava")
    USUARIO["abas"] = {"ocorrencias": 1}
    ok(pq.post(f"/api/routerking/ocorrencias/{novo}/concierge", json={"texto": "z"}).status_code == 403, "Visualizar não registra no Concierge")
    USUARIO["abas"] = {"ocorrencias": 2}

    print("Persistência")
    O.MEM["ocs"] = None
    ok(len(O.ocs()) == len(BANCO["rk_ocorrencias"]) >= 6, "recarrega tudo do banco")
    O.CFG["dados"] = None
    ok(tr.get("/api/transportadora/me").json()["logado"], "sessão da transportadora vale depois de recarregar")


if __name__ == "__main__":
    teste()
    print(f"\n{OK} verificações OK")
