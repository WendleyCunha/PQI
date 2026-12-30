"""
testes_ponto_app.py — app de ponto do celular ligado ao módulo Ponto, SEM Firestore.  [v10.8]

    python testes_ponto_app.py

Simula um celular de verdade: a chave da "digital" é gerada como o celular gera (P-256),
a batida é assinada como o leitor do celular assina, e o servidor confere tudo:
login uma vez (token), quem pode usar, CORS só do endereço do app, cadastro da digital,
batida dentro/fora do raio de 200 m, sem GPS, desafio reaproveitado, assinatura falsa,
celular bloqueado, foto ligada/desligada por pessoa (vira inclusão no espelho com a foto).
"""
import base64
import hashlib
import json
import os
import sys

os.environ.setdefault("PONTO_CHAVE", base64.urlsafe_b64encode(b"k" * 32).decode())
os.environ["PONTO_APP_ORIGENS"] = "https://wendleycunha.github.io"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import testes_ponto as T  # noqa: E402  (banco na memória e login falso do módulo Ponto)
import ponto as P  # noqa: E402
import ponto_app as PA  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ORIGEM = "https://wendleycunha.github.io"
RP = "wendleycunha.github.io"
SEDE = (-23.670787, -46.705246)          # Av. das Nações Unidas, 21476
OK = 0


def ok(cond, txt):
    global OK
    if not cond:
        raise AssertionError("FALHOU: " + txt)
    OK += 1
    print("  ✓", txt)


b64 = PA.b64e

# ── login falso (o de verdade está no main.py) ──
USUARIOS = {"bruno@ks": {"email": "bruno@ks", "nome": "Bruno Lima", "senha": "certa"},
            "ana@ks": {"email": "ana@ks", "nome": "Ana Souza", "senha": "certa"}}
PEDIDOS = []


def login(email, senha, request):
    u = USUARIOS.get((email or "").strip().lower())
    if not u or u["senha"] != senha:
        raise HTTPException(401, "E-mail ou senha incorretos.")
    return u


def montar():
    T.ligar_memoria()
    T.ORG[0]["dados"]["pessoas"][0]["email"] = "ana@ks"
    app = FastAPI()
    P.ligar(app, usuario_atual=T.usuario_atual, exigir_aba=T.exigir_aba, nivel_aba=T.nivel_aba)
    PA.ligar(app, login=login, esqueci=lambda e, r: PEDIDOS.append(e) or {"codigo": "abc", "validade_horas": 24},
             esqueci_situacao=lambda c: {"status": "pendente"}, esqueci_concluir=lambda c, s, r: {"email": "x"})
    T.USUARIO.update(papel="admin", abas={})
    return TestClient(app)


class Celular:
    """Faz o que o Chrome faz com a digital do celular (navigator.credentials)."""
    def __init__(self, rp=RP, origem=ORIGEM):
        self.k = ec.generate_private_key(ec.SECP256R1())
        self.id = b64(os.urandom(16))
        self.cont = 0
        self.rp, self.origem = rp, origem

    def _auth(self, uv=True):
        self.cont += 1
        return hashlib.sha256(self.rp.encode()).digest() + bytes([0x05 if uv else 0x01]) + self.cont.to_bytes(4, "big")

    def _cd(self, tipo, desafio):
        return json.dumps({"type": tipo, "challenge": desafio, "origin": self.origem}).encode()

    def cadastrar(self, desafio, uv=True):
        pub = self.k.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        return {"id": self.id, "chave": b64(pub), "alg": -7, "client_data": b64(self._cd("webauthn.create", desafio)), "auth_data": b64(self._auth(uv))}

    def assinar(self, desafio, lat=None, lng=None, chave=None):
        cd, au = self._cd("webauthn.get", desafio), self._auth()
        sig = (chave or self.k).sign(au + hashlib.sha256(cd).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": self.id, "client_data": b64(cd), "auth_data": b64(au), "assinatura": b64(sig), "lat": lat, "lng": lng, "precisao": 12,
                "momento_aparelho": "2026-12-30T08:00:00"}


def preparar(c):
    """Unidade com GPS + Bruno ativo no ponto e liberado no app."""
    r = c.put("/api/ponto/unidades", json={"unidades": [{"nome": "Sede Nações Unidas", "cidade": "São Paulo", "uf": "SP",
                                                         "lat": "-23,670787", "lng": "-46.705246", "raio": 200}]})
    assert r.status_code == 200, r.text
    uid = r.json()[0]["id"]
    j = {"dias": [0, 1, 2, 3, 4, 5, 6], "entrada": "08:00", "saida_int": "12:00", "retorno": "13:00", "saida": "17:24"}
    r = c.put("/api/ponto/colaboradores/loja.p2", json={"cpf": "52998224725", "unidade_id": uid, "ativo": True, "jornada": j, "app": True})
    assert r.status_code == 200, r.text
    return uid


def entrar(c, email="bruno@ks"):
    r = c.post("/api/ponto-app/login", json={"email": email, "senha": "certa", "aparelho": "teste"})
    return r, {"Authorization": "Bearer " + r.json()["token"]} if r.status_code == 200 else {}


def teste_conta():
    print("Conta: login uma vez, quem pode usar, CORS")
    c = montar()
    uid = preparar(c)
    ok(c.post("/api/ponto-app/login", json={"email": "bruno@ks", "senha": "errada"}).status_code == 401, "senha errada: não entra")
    r, _ = entrar(c, "ana@ks")
    ok(r.status_code == 403 and "ativo" in r.json()["detail"], "pessoa sem cadastro ativo no Ponto: não entra")
    c.put("/api/ponto/colaboradores/loja.p2", json={"cpf": "52998224725", "unidade_id": uid, "ativo": True, "jornada": {}, "app": False})
    r, _ = entrar(c)
    ok(r.status_code == 403 and "liberado" in r.json()["detail"], "ativo mas sem 'App liberado': não entra")
    c.put("/api/ponto/colaboradores/loja.p2", json={"cpf": "52998224725", "unidade_id": uid, "ativo": True, "jornada": {}, "app": True})
    r, cab = entrar(c)
    ok(r.status_code == 200 and r.json()["token"].count(".") == 1, "liberado: entra e recebe o token do aparelho")
    tok = r.json()["token"]
    ok(tok.split(".")[1] not in json.dumps(T.BANCO.get(PA.COL_DISP)), "o banco guarda só o hash do token (nunca o token)")
    eu = c.get("/api/ponto-app/eu", headers=cab).json()
    ok(eu["nome"] == "Bruno Lima" and eu["foto"] is True and eu["digital"] is False and eu["locais"][0]["raio"] == 200, "/eu: nome, foto ligada por padrão, locais com raio")
    ok(c.get("/api/ponto-app/eu").status_code == 401, "sem token: 401")
    ok(c.get("/api/ponto-app/eu", headers={"Authorization": "Bearer " + tok[:-2] + "xx"}).status_code == 401, "token adulterado: 401")
    pre = c.options("/api/ponto-app/eu", headers={"Origin": ORIGEM, "Access-Control-Request-Method": "GET"})
    ok(pre.status_code == 204 and pre.headers.get("access-control-allow-origin") == ORIGEM, "CORS: o endereço do app é aceito")
    ok(c.options("/api/ponto-app/eu", headers={"Origin": "https://site-estranho.com"}).status_code == 403, "CORS: outro site é recusado")
    ok("access-control-allow-origin" not in c.get("/api/ponto/inicio", headers={"Origin": ORIGEM}).headers, "CORS não vale para o resto do Ponto")
    c.post("/api/ponto-app/esqueci", json={"email": "bruno@ks"})
    ok(PEDIDOS[-1] == "bruno@ks", "Esqueci minha senha do app usa o mesmo pedido do PQI (Liberações)")
    did = tok.split(".")[0]
    T.USUARIO.update(papel="usuario", abas={"cadastros": 1})
    ok(c.put(f"/api/ponto/app-aparelhos/{did}", json={"ativo": False}).status_code == 403, "bloquear celular exige Editar em Cadastros")
    T.USUARIO.update(papel="admin")
    ok(len(c.get("/api/ponto/app-aparelhos?pid=loja.p2").json()) == 1, "Cadastros lista o celular da pessoa")
    c.put(f"/api/ponto/app-aparelhos/{did}", json={"ativo": False})
    ok(c.get("/api/ponto-app/eu", headers=cab).status_code == 401, "celular bloqueado no PQI: o app para de funcionar")


def teste_digital():
    print("Digital do celular + GPS (raio de 200 m)")
    c = montar()
    preparar(c)
    _, cab = entrar(c)
    cel = Celular()
    d = c.post("/api/ponto-app/digital/desafio", headers=cab)
    ok(d.status_code == 400, "sem digital cadastrada: pede para cadastrar")
    op = c.post("/api/ponto-app/digital/opcoes", headers=cab).json()
    ok(c.post("/api/ponto-app/digital/cadastrar", headers=cab, json=Celular(rp="outro.com").cadastrar(op["challenge"])).status_code == 400,
       "digital criada para outro endereço: recusada")
    op = c.post("/api/ponto-app/digital/opcoes", headers=cab).json()
    ok(c.post("/api/ponto-app/digital/cadastrar", headers=cab, json=cel.cadastrar(op["challenge"], uv=False)).status_code == 400,
       "celular sem confirmar a digital (sem UV): recusado")
    op = c.post("/api/ponto-app/digital/opcoes", headers=cab).json()
    ok(c.post("/api/ponto-app/digital/cadastrar", headers=cab, json=cel.cadastrar(op["challenge"])).status_code == 200, "digital do celular cadastrada")
    ok("pub" in json.dumps(T.BANCO[PA.COL_DISP]) and "digitais" not in json.dumps(T.BANCO[PA.COL_DISP]), "o PQI guarda só a chave pública")
    ok(c.post("/api/ponto-app/digital/cadastrar", headers=cab, json=cel.cadastrar(op["challenge"])).status_code == 400, "desafio de cadastro não vale duas vezes")

    dentro = (SEDE[0] + 0.0009, SEDE[1])      # ~100 m
    fora = (SEDE[0] + 0.003, SEDE[1])         # ~330 m
    ds = c.post("/api/ponto-app/digital/desafio", headers=cab).json()["challenge"]
    r = c.post("/api/ponto-app/marcar", headers=cab, json=cel.assinar(ds))
    ok(r.status_code == 400 and "GPS" in r.json()["detail"], "sem GPS: recusada (pede para ligar)")
    ds = c.post("/api/ponto-app/digital/desafio", headers=cab).json()["challenge"]
    r = c.post("/api/ponto-app/marcar", headers=cab, json=cel.assinar(ds, *fora))
    ok(r.status_code == 403 and "200 m" in r.json()["detail"], f"a ~330 m: recusada ({r.json()['detail']})")
    ds = c.post("/api/ponto-app/digital/desafio", headers=cab).json()["challenge"]
    outra = ec.generate_private_key(ec.SECP256R1())
    r = c.post("/api/ponto-app/marcar", headers=cab, json=cel.assinar(ds, *dentro, chave=outra))
    ok(r.status_code == 403 and "assinatura" in r.json()["detail"], "assinatura de outra chave: recusada")
    ds = c.post("/api/ponto-app/digital/desafio", headers=cab).json()["challenge"]
    corpo = cel.assinar(ds, *dentro)
    r = c.post("/api/ponto-app/marcar", headers=cab, json=corpo)
    ok(r.status_code == 200 and r.json()["nsr"] == 1 and r.json()["tipo"] == "Entrada" and r.json()["distancia"] <= 110,
       f"a ~100 m: batida registrada (NSR {r.json().get('nsr')}, {r.json().get('distancia')} m)")
    ok(c.post("/api/ponto-app/marcar", headers=cab, json=corpo).status_code == 400, "a mesma leitura não bate duas vezes (desafio usado)")
    m = T.BANCO[P.COL_MARC]["0000000001"]
    ok(m["metodo"] == "digital_app" and m["gps"]["distancia"] <= 110 and m["terminal_id"].startswith("app:") and m["hash"],
       "batida de verdade: método digital_app, GPS gravado, selo encadeado")
    ok(P.conferir_corrente([m])["ok"], "corrente de selos íntegra com a batida do app")
    e = c.get(f"/api/ponto/espelho?pessoa=loja.p2&de={m['data']}&ate={m['data']}").json()
    ok(e["dias"][0]["batidas"] == [m["momento"][11:16]] and e["dias"][0]["marcacoes"][0]["gps"], "aparece no espelho do PQI com o GPS")


def teste_foto():
    print("Foto do comprovante (liga/desliga por pessoa)")
    c = montar()
    uid = preparar(c)
    _, cab = entrar(c)
    ontem = (P.agora().date().fromordinal(P.agora().date().toordinal() - 1)).isoformat()
    foto = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8teste").decode()
    r = c.post("/api/ponto-app/foto", headers=cab, json={"ts": f"{ontem}T08:02", "origem": "leitura", "nsr": "000123", "foto": foto, "local_id": "x1"})
    ok(r.status_code == 200 and not r.json().get("repetida"), "foto ligada (padrão): registro enviado")
    r2 = c.post("/api/ponto-app/foto", headers=cab, json={"ts": f"{ontem}T08:02", "origem": "leitura", "foto": foto})
    ok(r2.json().get("repetida"), "a mesma marcação enviada de novo não duplica")
    a = next(x for x in T.BANCO[P.COL_AJ].values() if x["id"] == r.json()["ajuste"])
    ok(a["tipo"] == "incluir" and a["horario"] == "08:02" and a["origem"] == "app" and a["foto_id"], "vira inclusão no espelho, com a foto")
    e = c.get(f"/api/ponto/espelho?pessoa=loja.p2&de={ontem}&ate={ontem}").json()
    ok("08:02" in e["dias"][0]["batidas"] and e["dias"][0]["ajustes"][0]["foto_id"], "espelho mostra o horário e o link da foto")
    ok(c.get(f"/api/ponto/app-foto/{a['foto_id']}").json()["img"] == foto, "o PQI abre a foto do comprovante")
    amanha = (P.agora().date().fromordinal(P.agora().date().toordinal() + 1)).isoformat()
    ok(c.post("/api/ponto-app/foto", headers=cab, json={"ts": f"{amanha}T08:00"}).status_code == 400, "data futura: recusada")
    c.put("/api/ponto/colaboradores/loja.p2", json={"cpf": "52998224725", "unidade_id": uid, "ativo": True, "jornada": {}, "app_foto": False})
    ok(c.get("/api/ponto-app/eu", headers=cab).json()["foto"] is False, "foto desligada no cadastro: o app fica sabendo")
    ok(c.post("/api/ponto-app/foto", headers=cab, json={"ts": f"{ontem}T12:00", "foto": foto}).status_code == 403, "foto desligada: registro recusado")
    p = c.get("/api/ponto/colaboradores").json()
    ok(next(x for x in p if x["pid"] == "loja.p2")["app"] is True, "desligar a foto não mexe no 'App liberado'")


def teste_unidades():
    print("Locais com GPS")
    c = montar()
    r = c.put("/api/ponto/unidades", json={"unidades": [{"nome": "A", "lat": "abc", "lng": "1"}]})
    ok(r.status_code == 400, "latitude que não é número: recusada")
    r = c.put("/api/ponto/unidades", json={"unidades": [{"nome": "B", "lat": "-23.67", "lng": "-46.70"}, {"nome": "C"}]})
    ok(r.status_code == 200 and r.json()[0]["raio"] == 200 and "lat" not in r.json()[1], "raio padrão 200 m; unidade sem GPS continua valendo")
    ok(len(PA.locais()) == 1, "só as unidades com GPS entram como local do app")
    ok(abs(PA.distancia_m(*SEDE, SEDE[0] + 0.0009, SEDE[1]) - 100) < 2, "conta da distância (~100 m)")


def teste_excluir_e_hoje():
    print("Excluir no app sai do PQI · Hoje mostra foto e digital com a prova")
    c = montar()
    preparar(c)
    _, cab = entrar(c)
    cel = Celular()
    op = c.post("/api/ponto-app/digital/opcoes", headers=cab).json()
    c.post("/api/ponto-app/digital/cadastrar", headers=cab, json=cel.cadastrar(op["challenge"]))
    ds = c.post("/api/ponto-app/digital/desafio", headers=cab).json()["challenge"]
    b = c.post("/api/ponto-app/marcar", headers=cab, json=cel.assinar(ds, SEDE[0] + 0.0009, SEDE[1])).json()
    hoje = P.hoje()
    f = c.post("/api/ponto-app/foto", headers=cab, json={"ts": hoje + "T07:31", "origem": "leitura", "foto": "data:image/jpeg;base64,AAAA"}).json()
    h = c.get("/api/ponto/hoje").json()
    br = next(p for p in h["pessoas"] if p["pid"] == "loja.p2")
    ok(br["batidas"][0] == "07:31" and len(br["batidas"]) == 2, "Hoje conta a foto do app junto com a digital, em ordem")
    ok(br["detalhes"][0]["foto_id"] and br["detalhes"][1]["gps"]["local_nome"] == "Sede Nações Unidas", "cada batida traz a prova (foto ou local da digital)")
    ok(c.get(f"/api/ponto/app-foto/{br['detalhes'][0]['foto_id']}").status_code == 200, "a foto abre a partir do Hoje")
    ok(c.post("/api/ponto-app/excluir", headers=cab, json={"ajuste": f["ajuste"]}).json()["ok"], "excluir a foto no app")
    ok(c.post("/api/ponto-app/excluir", headers=cab, json={"nsr": b["nsr"], "data": hoje}).json()["ok"], "excluir a digital no app")
    br = next(p for p in c.get("/api/ponto/hoje").json()["pessoas"] if p["pid"] == "loja.p2")
    ok(br["batidas"] == [], "Hoje não mostra mais o que foi excluído no app")
    ok(not [x for x in c.get("/api/ponto/hoje").json()["feed"] if x["nsr"] == b["nsr"]], "nem nas batidas em tempo real")
    aj = c.get(f"/api/ponto/ajustes?de={hoje}&ate={hoje}").json()
    ok(any("colaborador no app" in (a.get("cancelado_motivo") or a.get("motivo") or "") for a in aj), "o histórico registra que foi o colaborador, pelo app")
    ok(c.post("/api/ponto-app/excluir", headers=cab, json={"ajuste": "naoexiste"}).status_code == 404, "não exclui o que não é dele")


def teste_ferias_app():
    print("Férias pelo app")
    from datetime import date, timedelta
    c = montar()
    preparar(c)
    _, cab = entrar(c)
    P._fer = None
    T.ORG[0]["dados"]["pessoas"][1]["admissao"] = (date.fromisoformat(P.hoje()) - timedelta(days=800)).isoformat()
    P.org_pessoas(forcar=True)
    r = c.get("/api/ponto-app/ferias", headers=cab).json()
    ok(r["admissao"] and r["periodos"][0]["saldo"] == 30, "app mostra a contratação e o saldo de 30 dias")
    d = date.fromisoformat(P.hoje()) + timedelta(days=1)
    while d.weekday() != 0:
        d += timedelta(days=1)
    r = c.post("/api/ponto-app/ferias", headers=cab, json={"inicio": d.isoformat(), "dias": 3})
    ok(r.status_code == 400 and "5 a 30" in r.json()["detail"], "pedido fora da regra volta com a explicação")
    r = c.post("/api/ponto-app/ferias", headers=cab, json={"inicio": d.isoformat(), "dias": 15}).json()
    ok(r["pedidos"][0]["status"] == "pedido" and r["periodos"][0]["saldo"] == 15, "pede 15 dias: aguardando o gestor; saldo cai para 15")
    r = c.post(f"/api/ponto-app/ferias/{r['pedidos'][0]['id']}/cancelar", headers=cab).json()
    ok(r["pedidos"][0]["status"] == "cancelado" and r["periodos"][0]["saldo"] == 30, "cancela o próprio pedido; saldo volta")
    T.ORG[0]["dados"]["pessoas"][1].pop("admissao", None)


if __name__ == "__main__":
    teste_ferias_app()
    teste_excluir_e_hoje()
    teste_conta()
    teste_digital()
    teste_foto()
    teste_unidades()
    print(f"\n{OK} verificações ok.")
