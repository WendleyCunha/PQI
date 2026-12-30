"""
ponto_app.py — o APP DE PONTO do celular (antes só no celular, dentro do PratoDieta) ligado ao módulo Ponto.  [v10.8]

O app continua igual para quem usa e continua guardando tudo no celular. O que muda:
  • ENTRA UMA VEZ com o login e a senha do PQI. Daí em diante o aparelho fica com uma
    chave própria (token) — não precisa digitar de novo. A senha nunca fica guardada no celular.
    Esqueci minha senha / conta bloqueada por senha errada → aparece em Segurança › Liberações,
    igual ao login do PQI (o mesmo pedido, a mesma liberação).
  • BATER COM A DIGITAL: é o leitor do próprio celular (WebAuthn / passkey). O celular guarda a
    chave privada, protegida pela digital; o PQI guarda só a chave PÚBLICA — nenhuma digital,
    nenhuma imagem sai do aparelho. O servidor confere a assinatura de cada batida.
    Só vale com o GPS ligado e DENTRO do raio de um local cadastrado (Cadastros › Unidades:
    latitude, longitude e raio, padrão 200 m). Fora do raio a batida é recusada.
    Vira BATIDA de verdade (pto_marc): NSR, selo encadeado, hora oficial do servidor.
  • FOTO DO COMPROVANTE continua valendo (liga/desliga por pessoa em Cadastros). A hora é a do
    relógio da loja (lida no comprovante), então NÃO é batida: entra no espelho como inclusão
    (pto_ajustes, tipo "incluir", origem "app"), com a foto guardada em pto_app_foto.
  • Quem pode usar: só quem estiver com "App de ponto liberado" no cadastro do ponto (Cadastros ›
    Colaboradores), ativo, e com o mesmo e-mail do login no Organograma.

O app mora no GitHub Pages (outro endereço): estas rotas são as ÚNICAS que aceitam pedido de lá
(CORS só para PONTO_APP_ORIGENS, sem cookie — quem não tem o token não faz nada).

Coleções novas: pto_app_disp (aparelhos: token em hash + chave pública) e pto_app_foto (fotos).
"""
import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import threading
import time
import uuid
from typing import Callable, Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

import ponto as P

try:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
except Exception:  # pragma: no cover
    serialization = None

COL_DISP = "pto_app_disp"
COL_FOTO = "pto_app_foto"
RAIO_PADRAO = 200
FOTO_MAX = 700_000          # caracteres do data URL (cabe no limite de 1 MB do documento)
ORIGENS = [o.strip().rstrip("/") for o in os.environ.get("PONTO_APP_ORIGENS", "https://wendleycunha.github.io").split(",") if o.strip()]

router = APIRouter(prefix="/api/ponto-app")
H: dict = {}
TRAVA = threading.RLock()
_desafios: dict = {}        # desafio → (aparelho_id, tipo, expira)


def ligar(app, login: Callable, esqueci: Callable, esqueci_situacao: Callable, esqueci_concluir: Callable) -> None:
    """login(email, senha, request) → usuário ou HTTPException (mesmas travas do login do PQI);
    esqueci*: as mesmas funções do "Esqueci minha senha" da tela de login (vão para Liberações)."""
    H.update(login=login, esqueci=esqueci, esqueci_situacao=esqueci_situacao, esqueci_concluir=esqueci_concluir)
    app.include_router(router)

    @app.middleware("http")
    async def _cors_app(request: Request, call_next):   # só /api/ponto-app/ e só do endereço do app
        if not request.url.path.startswith("/api/ponto-app/"):
            return await call_next(request)
        origem = (request.headers.get("origin") or "").rstrip("/")
        cab = {"Access-Control-Allow-Origin": origem, "Vary": "Origin", "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
               "Access-Control-Allow-Headers": "Authorization, Content-Type", "Access-Control-Max-Age": "600"} if origem in ORIGENS else {}
        if request.method == "OPTIONS":
            return Response(status_code=204 if cab else 403, headers=cab)
        resp = await call_next(request)
        for k, v in cab.items():
            resp.headers[k] = v
        return resp


# ══════════════════════════════════════════════════════════════════════════
# Utilidades
# ══════════════════════════════════════════════════════════════════════════
def b64d(s: str) -> bytes:
    s = str(s or "")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def distancia_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Distância em metros entre dois pontos (fórmula de haversine)."""
    r = 6371000.0
    f1, f2 = math.radians(lat1), math.radians(lat2)
    df, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(df / 2) ** 2 + math.cos(f1) * math.cos(f2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def locais() -> list:
    """Unidades com GPS cadastrado (Cadastros › Unidades)."""
    saida = []
    for u in P.cfg()["unidades"]:
        try:
            lat, lng = float(u.get("lat")), float(u.get("lng"))
        except (TypeError, ValueError):
            continue
        saida.append({"id": u["id"], "nome": u.get("nome") or "", "lat": lat, "lng": lng, "raio": int(u.get("raio") or RAIO_PADRAO)})
    return saida


def local_mais_perto(lat: float, lng: float) -> Optional[dict]:
    ls = [{**l, "distancia": round(distancia_m(lat, lng, l["lat"], l["lng"]))} for l in locais()]
    return min(ls, key=lambda l: l["distancia"] - l["raio"]) if ls else None


def pid_do_email(email: str) -> str:
    e = (email or "").strip().lower()
    if not e:
        return ""
    for pid, c in P.colabs().items():          # [v10.9] e-mail de login guardado no cadastro do ponto
        if str(c.get("email_login") or "").strip().lower() == e:
            return pid
    for pid, o in P.org_pessoas().items():
        if str(o.get("email") or "").strip().lower() == e:
            return pid
    return ""


def liberado(pid: str) -> dict:
    """Confere se a pessoa pode usar o app. Devolve o cadastro do ponto dela."""
    if not pid:
        raise HTTPException(403, "Seu e-mail não está no Organograma. Peça ao RH para conferir o seu cadastro.")
    c = P.colabs().get(pid) or {}
    if not c or not c.get("ativo"):
        raise HTTPException(403, "Você ainda não está ativo no Ponto. Fale com o RH ou com o seu gestor.")
    if not c.get("app"):
        raise HTTPException(403, "O app de ponto ainda não foi liberado para você. Fale com o RH ou com o seu gestor.")
    return c


def _origem_ok(origem: str) -> str:
    origem = (origem or "").rstrip("/")
    if origem not in ORIGENS:
        raise HTTPException(403, "Endereço do app não reconhecido.")
    return origem


def rp_id(origem: str) -> str:
    return re.sub(r"^https?://", "", origem).split(":")[0].split("/")[0]


# ══════════════════════════════════════════════════════════════════════════
# Aparelho (token) — o celular guarda o token; o PQI guarda só o hash
# ══════════════════════════════════════════════════════════════════════════
def _disp(did: str) -> Optional[dict]:
    return P._fs_get(COL_DISP, did)


def _gravar_disp(did: str, d: dict) -> None:
    P._fs_set(COL_DISP, did, d)


def aparelho(request: Request) -> dict:
    """Quem está chamando: Authorization: Bearer <aparelho>.<segredo>."""
    cab = request.headers.get("authorization") or ""
    tok = cab[7:].strip() if cab.lower().startswith("bearer ") else ""
    did, _, seg = tok.partition(".")
    d = _disp(did) if did and seg else None
    if not d or not hmac.compare_digest(d.get("token_hash") or "", hashlib.sha256(seg.encode()).hexdigest()):
        raise HTTPException(401, "Este celular não está conectado ao PQI. Entre com o seu login de novo.")
    if not d.get("ativo", True):
        raise HTTPException(401, "Este celular foi bloqueado no PQI. Fale com o RH ou com o seu gestor.")
    d["_id"] = did
    agora = P.agora().isoformat(timespec="seconds")
    if (d.get("ultimo_uso") or "")[:16] != agora[:16]:
        d["ultimo_uso"] = agora
        _gravar_disp(did, {k: v for k, v in d.items() if k != "_id"})
    return d


def publico_disp(did: str, d: dict) -> dict:
    return {"id": did, "pid": d.get("pid"), "email": d.get("email"), "nome": d.get("nome"), "aparelho": d.get("aparelho") or "",
            "ativo": d.get("ativo", True), "criado_em": d.get("criado_em"), "ultimo_uso": d.get("ultimo_uso"),
            "digital": bool((d.get("cred") or {}).get("id")), "digital_em": (d.get("cred") or {}).get("em")}


# ══════════════════════════════════════════════════════════════════════════
# WebAuthn (digital do celular) — confere com a biblioteca cryptography (já usada no Ponto)
# ══════════════════════════════════════════════════════════════════════════
def novo_desafio(did: str, tipo: str) -> str:
    agora = time.time()
    with TRAVA:
        for k in [k for k, v in _desafios.items() if v[2] < agora]:
            _desafios.pop(k, None)
        d = b64e(secrets.token_bytes(32))
        _desafios[d] = (did, tipo, agora + 180)
        return d


def gastar_desafio(d: str, did: str, tipo: str) -> None:
    with TRAVA:
        v = _desafios.pop(d, None)
    if not v or v[0] != did or v[1] != tipo or v[2] < time.time():
        raise HTTPException(400, "A leitura expirou. Toque de novo para bater o ponto.")


def conferir_cliente(client_data_b64: str, tipo: str, did: str) -> dict:
    try:
        cd = json.loads(b64d(client_data_b64))
    except Exception:
        raise HTTPException(400, "Leitura da digital inválida.")
    if cd.get("type") != tipo:
        raise HTTPException(400, "Leitura da digital inválida (tipo).")
    gastar_desafio(cd.get("challenge") or "", did, tipo)
    cd["_origem"] = _origem_ok(cd.get("origin"))
    return cd


def conferir_dados_autenticador(auth: bytes, origem: str) -> int:
    """rpIdHash, presença e verificação do usuário (digital/senha do celular). Devolve o contador."""
    if len(auth) < 37 or auth[:32] != hashlib.sha256(rp_id(origem).encode()).digest():
        raise HTTPException(400, "Leitura da digital de outro endereço — não aceita.")
    flags = auth[32]
    if not flags & 0x01 or not flags & 0x04:
        raise HTTPException(400, "O celular não confirmou a digital. Toque de novo e use a digital.")
    return int.from_bytes(auth[33:37], "big")


def conferir_assinatura(pub_der: bytes, alg: int, assinatura: bytes, dados: bytes) -> None:
    if serialization is None:
        raise HTTPException(503, "Falta a biblioteca cryptography no servidor.")
    chave = serialization.load_der_public_key(pub_der)
    try:
        if alg == -7 and isinstance(chave, ec.EllipticCurvePublicKey):
            chave.verify(assinatura, dados, ec.ECDSA(hashes.SHA256()))
        elif alg == -257 and isinstance(chave, rsa.RSAPublicKey):
            chave.verify(assinatura, dados, padding.PKCS1v15(), hashes.SHA256())
        else:
            raise HTTPException(400, "Tipo de chave do celular não aceito.")
    except InvalidSignature:
        raise HTTPException(403, "A assinatura da digital não confere. Batida não registrada.")


# ══════════════════════════════════════════════════════════════════════════
# ROTAS — conta (login uma vez, esqueci minha senha)
# ══════════════════════════════════════════════════════════════════════════
class Entrar(BaseModel):
    email: str
    senha: str
    aparelho: str = ""


def eu_publico(d: dict) -> dict:
    pid = d.get("pid") or ""
    c = P.colabs().get(pid) or {}
    p = P.pessoa(pid) if pid else {}
    return {"nome": p.get("nome") or d.get("nome") or "", "pid": pid, "email": d.get("email"),
            "liberado": bool(c.get("app") and c.get("ativo")), "foto": bool(c.get("app_foto", True)),
            "digital": bool((d.get("cred") or {}).get("id")), "cred_id": (d.get("cred") or {}).get("id") or "",
            "locais": [{k: l[k] for k in ("id", "nome", "lat", "lng", "raio")} for l in locais()],
            "setor": p.get("setor") or "", "cargo": p.get("cargo") or ""}


@router.post("/login")
def r_login(e: Entrar, request: Request):
    u = H["login"](e.email, e.senha, request)          # mesmas travas do PQI (senha errada bloqueia → Liberações)
    pid = pid_do_email(u.get("email"))
    liberado(pid)
    did, seg = uuid.uuid4().hex[:16], secrets.token_urlsafe(32)
    d = {"email": u["email"], "nome": u.get("nome") or u["email"], "pid": pid, "ativo": True,
         "token_hash": hashlib.sha256(seg.encode()).hexdigest(), "aparelho": str(e.aparelho or request.headers.get("user-agent") or "")[:160],
         "criado_em": P.agora().isoformat(timespec="seconds"), "ultimo_uso": P.agora().isoformat(timespec="seconds")}
    _gravar_disp(did, d)
    return {"token": f"{did}.{seg}", "eu": eu_publico(d)}


@router.get("/eu")
def r_eu(request: Request):
    d = aparelho(request)
    liberado(d.get("pid"))
    return eu_publico(d)


@router.post("/sair")
def r_sair(request: Request):
    d = aparelho(request)
    did = d.pop("_id")
    d.update(ativo=False, saiu_em=P.agora().isoformat(timespec="seconds"))
    _gravar_disp(did, d)
    return {"ok": True}


class Email(BaseModel):
    email: str


class SenhaNova(BaseModel):
    senha: str


@router.post("/esqueci")
def r_esqueci(e: Email, request: Request):
    return H["esqueci"](e.email, request)


@router.get("/esqueci/{codigo}")
def r_esqueci_situacao(codigo: str):
    return H["esqueci_situacao"](codigo)


@router.post("/esqueci/{codigo}/senha")
def r_esqueci_concluir(codigo: str, s: SenhaNova, request: Request):
    H["esqueci_concluir"](codigo, s.senha, request)
    return {"ok": True}


# ══════════════════════════════════════════════════════════════════════════
# ROTAS — digital do celular
# ══════════════════════════════════════════════════════════════════════════
@router.post("/digital/opcoes")
def r_digital_opcoes(request: Request):
    """Para cadastrar a digital deste celular (uma vez)."""
    d = aparelho(request)
    liberado(d.get("pid"))
    return {"challenge": novo_desafio(d["_id"], "webauthn.create"), "user_id": b64e(hashlib.sha256((d.get("email") or "").encode()).digest()[:16]),
            "nome": d.get("email"), "exibir": d.get("nome")}


class CadDigital(BaseModel):
    id: str
    chave: str                 # SPKI (DER) em base64url — response.getPublicKey()
    alg: int
    client_data: str
    auth_data: str             # response.getAuthenticatorData()


@router.post("/digital/cadastrar")
def r_digital_cadastrar(c: CadDigital, request: Request):
    d = aparelho(request)
    liberado(d.get("pid"))
    cd = conferir_cliente(c.client_data, "webauthn.create", d["_id"])
    cont = conferir_dados_autenticador(b64d(c.auth_data), cd["_origem"])
    if c.alg not in (-7, -257):
        raise HTTPException(400, "Este celular usa um tipo de chave que o PQI não aceita.")
    try:
        serialization.load_der_public_key(b64d(c.chave))
    except Exception:
        raise HTTPException(400, "Chave do celular inválida.")
    did = d.pop("_id")
    d["cred"] = {"id": c.id, "pub": c.chave, "alg": c.alg, "cont": cont, "origem": cd["_origem"], "em": P.agora().isoformat(timespec="seconds")}
    _gravar_disp(did, d)
    return {"ok": True}


@router.post("/digital/desafio")
def r_digital_desafio(request: Request):
    d = aparelho(request)
    liberado(d.get("pid"))
    if not (d.get("cred") or {}).get("id"):
        raise HTTPException(400, "Cadastre a digital deste celular primeiro.")
    return {"challenge": novo_desafio(d["_id"], "webauthn.get"), "cred_id": d["cred"]["id"]}


class BatidaApp(BaseModel):
    id: str
    client_data: str
    auth_data: str
    assinatura: str
    lat: Optional[float] = None
    lng: Optional[float] = None
    precisao: Optional[float] = None
    momento_aparelho: str = ""


@router.post("/marcar")
def r_marcar(b: BatidaApp, request: Request):
    d = aparelho(request)
    liberado(d.get("pid"))
    cred = d.get("cred") or {}
    if not cred.get("id") or b.id != cred["id"]:
        raise HTTPException(400, "Esta digital não é a cadastrada neste celular.")
    cd = conferir_cliente(b.client_data, "webauthn.get", d["_id"])
    auth = b64d(b.auth_data)
    cont = conferir_dados_autenticador(auth, cd["_origem"])
    conferir_assinatura(b64d(cred["pub"]), int(cred["alg"]), b64d(b.assinatura), auth + hashlib.sha256(b64d(b.client_data)).digest())
    if cont and cred.get("cont") and cont <= int(cred["cont"]):
        raise HTTPException(403, "A digital deste celular parece copiada (contador voltou). Batida não registrada — fale com o RH.")
    # GPS: a digital só vale DENTRO do raio de um local cadastrado
    if b.lat is None or b.lng is None:
        raise HTTPException(400, "Ligue o GPS (localização) do celular para bater com a digital.")
    if not locais():
        raise HTTPException(400, "Nenhum local com GPS cadastrado no PQI ainda. Fale com o RH.")
    perto = local_mais_perto(b.lat, b.lng)
    if perto["distancia"] > perto["raio"]:
        raise HTTPException(403, f"Você está a {perto['distancia']} m de {perto['nome']}. A digital só vale até {perto['raio']} m do local.")
    p = P.pessoa(d["pid"])
    m = P.registrar_marcacao(p, "app:" + d["_id"], perto["id"], "digital_app", None, b.momento_aparelho, {"email": d.get("email")},
                             extra={"gps": {"lat": round(b.lat, 6), "lng": round(b.lng, 6), "precisao": round(b.precisao or 0),
                                            "distancia": perto["distancia"], "local": perto["id"]}})
    if cont:
        did = d.pop("_id")
        d["cred"] = {**cred, "cont": cont}
        _gravar_disp(did, d)
    return {"nsr": m["nsr"], "nome": p["nome"], "hora": m["momento"][11:16], "data": m["data"], "momento": m["momento"],
            "tipo": P.tipo_da_batida(m), "local": perto["nome"], "distancia": perto["distancia"], "hash": m["hash"][:16]}


# ══════════════════════════════════════════════════════════════════════════
# ROTAS — foto do comprovante (entra no espelho como inclusão, com a foto)
# ══════════════════════════════════════════════════════════════════════════
class FotoApp(BaseModel):
    ts: str                          # AAAA-MM-DDTHH:MM (lido do comprovante ou conferido)
    origem: str = "leitura"          # leitura | conferida | manual
    nsr: str = ""                    # NSR do relógio (do comprovante)
    foto: str = ""                   # data URL JPEG (reduzida no celular)
    local_id: str = ""               # id da marcação no celular (para não duplicar)


@router.post("/foto")
def r_foto(f: FotoApp, request: Request):
    d = aparelho(request)
    colab = liberado(d.get("pid"))
    if not colab.get("app_foto", True):
        raise HTTPException(403, "O registro por foto está desligado para você. Use a digital.")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", f.ts or ""):
        raise HTTPException(400, "Data/hora inválida.")
    data, hora = f.ts[:10], f.ts[11:16]
    if data > P.hoje() or not P.hm_ok(hora):
        raise HTTPException(400, "Data/hora inválida.")
    if f.foto and (len(f.foto) > FOTO_MAX or not f.foto.startswith("data:image/")):
        raise HTTPException(400, "Foto grande demais ou inválida.")
    pid = d["pid"]
    with P.TRAVA:
        lista = P.ajustes()
        igual = next((a for a in lista if a.get("pid") == pid and a.get("data") == data and a.get("horario") == hora
                      and a.get("tipo") == "incluir" and not a.get("cancelado")), None)
        if igual:
            return {"ok": True, "ajuste": igual["id"], "repetida": True}
        foto_id = ""
        if f.foto:
            foto_id = uuid.uuid4().hex
            P._fs_set(COL_FOTO, foto_id, {"pid": pid, "data": data, "horario": hora, "img": f.foto, "nsr_relogio": str(f.nsr or "")[:20],
                                          "aparelho": d["_id"], "em": P.agora().isoformat(timespec="seconds")})
        motivo = ("Comprovante do relógio (foto no app de ponto)" if f.origem in ("leitura", "conferida") and foto_id
                  else "Digitada no app de ponto (sem comprovante)")
        reg = {"id": uuid.uuid4().hex, "pid": pid, "data": data, "tipo": "incluir", "horario": hora, "motivo": motivo,
               "por": d.get("nome") or d.get("email"), "email": d.get("email"), "criado_em": P.agora().isoformat(timespec="seconds"),
               "origem": "app", "foto_id": foto_id, "nsr_relogio": str(f.nsr or "")[:20], "leitura": f.origem, "aparelho": d["_id"]}
        P._fs_set(P.COL_AJ, reg["id"], reg)
        lista.append(reg)
    return {"ok": True, "ajuste": reg["id"]}


# ══════════════════════════════════════════════════════════════════════════
# [v10.10] EXCLUIR NO APP — o que a pessoa apaga no celular também sai do PQI
# ══════════════════════════════════════════════════════════════════════════
class ExcluirApp(BaseModel):
    nsr: Optional[int] = None       # batida pela digital do celular
    ajuste: str = ""                # marcação por foto / digitada (inclusão)
    data: str = ""


@router.post("/excluir")
def r_excluir(e: ExcluirApp, request: Request):
    d = aparelho(request)
    liberado(d.get("pid"))
    pid, agora_iso = d["pid"], P.agora().isoformat(timespec="seconds")
    por = d.get("nome") or d.get("email")
    with P.TRAVA:
        lista = P.ajustes()
        if e.ajuste:
            a = next((x for x in lista if x.get("id") == e.ajuste and x.get("pid") == pid), None)
            if not a:
                raise HTTPException(404, "Marcação não encontrada no PQI.")
            if a.get("cancelado"):
                return {"ok": True, "ja": True}
            if a.get("origem") != "app":
                raise HTTPException(403, "Essa marcação foi ajustada pelo RH. Para mudar, fale com o RH.")
            a.update(cancelado=True, cancelado_por=por, cancelado_email=d.get("email"), cancelado_em=agora_iso,
                     cancelado_motivo="Excluída pelo colaborador no app de ponto")
            P._fs_set(P.COL_AJ, a["id"], {k: v for k, v in a.items()})
            return {"ok": True}
        if e.nsr is not None:
            m = next((x for x in P.marcacoes(e.data, e.data) if x["nsr"] == e.nsr and x["pid"] == pid), None) if e.data else None
            if not m:
                raise HTTPException(404, "Batida não encontrada no PQI.")
            if m.get("metodo") != "digital_app":
                raise HTTPException(403, "Só dá para excluir pelo app a batida feita pela digital do celular.")
            if any(a["tipo"] == "desconsiderar" and a.get("nsr") == e.nsr for a in P.ajustes_do(pid, e.data)):
                return {"ok": True, "ja": True}
            reg = {"id": uuid.uuid4().hex, "pid": pid, "data": e.data, "tipo": "desconsiderar", "nsr": e.nsr, "origem": "app",
                   "motivo": "Excluída pelo colaborador no app de ponto", "por": por, "email": d.get("email"), "criado_em": agora_iso}
            P._fs_set(P.COL_AJ, reg["id"], reg)
            lista.append(reg)
            return {"ok": True}
    raise HTTPException(400, "Diga qual marcação excluir.")



# ══════════════════════════════════════════════════════════════════════════
# [v10.15] FÉRIAS pelo app — a pessoa vê o saldo, pede e acompanha (gestor aprova, depois o RH)
# ══════════════════════════════════════════════════════════════════════════
class FeriasPedido(BaseModel):
    inicio: str
    dias: int
    obs: str = ""
    abono: int = 0             # dias vendidos (abono pecuniário, até 1/3)
    adiantar_13: bool = False  # adiantar a 1ª parcela do 13º junto com as férias


def _minhas_ferias(pid: str) -> dict:
    p = P.pessoa(pid)
    pers = P.periodos_ferias(p)
    return {"admissao": p.get("admissao") or "", "hoje": P.hoje(),
            "periodos": [{**x, "saldo": 30 - x["usados"]} for x in pers], "venda_max": 10,
            "pedidos": [P.ferias_publica(f) for f in reversed(P.ferias_todas()) if f.get("pid") == pid],
            "jornada_dias": (p.get("jornada") or {}).get("dias") or [0, 1, 2, 3, 4],
            "feriados": [f.get("data") for f in P.cfg()["feriados"]]}


@router.get("/ferias")
def r_ferias(request: Request):
    d = aparelho(request)
    liberado(d.get("pid"))
    return _minhas_ferias(d["pid"])


@router.post("/ferias")
def r_ferias_pedir(f: FeriasPedido, request: Request):
    d = aparelho(request)
    liberado(d.get("pid"))
    P.criar_ferias(P.pessoa(d["pid"]), f.inicio, f.dias, d.get("nome") or d.get("email"), "app", f.obs, abono=f.abono, adiantar_13=f.adiantar_13)
    return _minhas_ferias(d["pid"])


@router.post("/ferias/{fid}/cancelar")
def r_ferias_cancelar(fid: str, request: Request):
    d = aparelho(request)
    liberado(d.get("pid"))
    with P.TRAVA:
        f = next((x for x in P.ferias_todas() if x.get("id") == fid and x.get("pid") == d["pid"]), None)
        if not f:
            raise HTTPException(404, "Pedido não encontrado.")
        if f.get("status") not in ("pedido", "gestor_ok"):
            raise HTTPException(400, "Férias já aprovadas só o RH pode cancelar.")
        f["status"] = "cancelado"
        f.setdefault("historico", []).append({"em": P.agora().isoformat(timespec="seconds"), "por": d.get("nome") or d.get("email"), "acao": "cancelou o pedido (app)"})
        P._fer_gravar(f)
    return _minhas_ferias(d["pid"])
