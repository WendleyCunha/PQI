"""
db_diario.py — Diário de Bordo
Módulo de acesso ao Firestore (projeto: wendleydesenvolvimento).

Mesmo projeto Firestore do Lila Closet Atelier (`database.py` de lá), mas
com coleção EXCLUSIVA deste projeto — `diario_atividades` — pra nunca
encostar nos dados do `lila_*`. É o mesmo banco, só que cada projeto usa a
sua própria "gaveta" dentro dele (igual o Firestore já organiza tudo por
coleção).

──────────────────────────────────────────────────────────────────────────
DIFERENÇAS DELIBERADAS em relação ao database.py do Lila Closet (aquele é
Streamlit, este é FastAPI puro — os dois frameworks pedem abordagens
diferentes pro mesmo problema):

  1. SEM `st.cache_data` — no Streamlit, isso existe porque o script inteiro
     reexecuta a cada clique, então sem cache a mesma tela relê o Firestore
     dezenas de vezes por minuto. No FastAPI, cada rota já roda só quando é
     chamada de verdade (um request = uma execução) — não existe esse
     problema de "rerun". Por isso as funções abaixo não têm TTL nenhum.

  2. CREDENCIAL — [AJUSTADO] o app roda no Streamlit Cloud (que sobe o
     FastAPI como app ASGI), e nesse modo os Secrets NÃO chegam como
     variável de ambiente. Por isso `get_db()` agora procura, nesta ordem:
       a) variável de ambiente FIRESTORE_KEY_JSON (Render, local etc.)
       b) st.secrets["FIRESTORE_KEY_JSON"] ou st.secrets["textkey"]
          (painel Settings → Secrets do Streamlit Cloud — pode colar o
          MESMO secret do Lila Closet, do mesmo jeito que está lá)
       c) arquivo firestore_key.json nesta pasta (só desenvolvimento local,
          NUNCA vai pro Git — ver `.gitignore`)

  3. SEM `st.session_state` — isso também é exclusivo do Streamlit (é por
     sessão de navegador). Aqui o equivalente de "conectar uma vez só" é um
     singleton de módulo (uma variável global comum, `_db_client`).

O resto do ESPÍRITO é o mesmo do arquivo do Lila Closet: nunca usar
`.order_by()` do Firestore pra ordenar (mesma armadilha do bug v17 de lá —
excluiria silenciosamente qualquer atividade sem o campo usado pra
ordenar) — sempre buscar tudo e ordenar em Python.
"""

import re
import os
import json
import datetime
from typing import Optional

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from google.oauth2 import service_account

PROJETO_FIRESTORE = "wendleydesenvolvimento"
COLECAO = "diario_atividades"
COLECAO_ACOES = "diario_acoes"        # [NOVO v2.3] ações dentro de cada atividade
COLECAO_ARQUIVOS = "diario_arquivos"  # [NOVO v2.3] evidências enviadas como arquivo

# [NOVO v2.3] Limite de tamanho do arquivo de evidência. O Firestore aceita
# no máximo 1 MB por documento; 900 KB deixa folga pros outros campos.
# Arquivo maior que isso → usar o modo "Link" (Drive, OneDrive etc.).
LIMITE_ARQUIVO_BYTES = 900 * 1024

# [NOVO] Tempo máximo (segundos) de cada chamada ao Firestore. Sem isso, uma
# conexão travada deixa o request esperando PARA SEMPRE ("carregando
# infinito"); com isso, vira um erro claro no log depois de 20s.
TIMEOUT_FS = 20

_db_client: Optional[firestore.Client] = None
_db_pid: Optional[int] = None  # [NOVO] processo que criou a conexão


def _ler_secret_streamlit() -> Optional[dict]:
    """[NOVO] Lê a credencial do st.secrets (painel Secrets do Streamlit
    Cloud). Aceita as chaves FIRESTORE_KEY_JSON ou textkey, salvas como
    texto JSON ('''{...}''') OU como seção TOML ([textkey] com os campos)."""
    try:
        import streamlit as st
        for chave in ("FIRESTORE_KEY_JSON", "textkey"):
            if chave in st.secrets:
                valor = st.secrets[chave]
                if isinstance(valor, str):
                    # strict=False tolera quebras de linha reais dentro da
                    # private_key (acontece se o secret usou aspas duplas).
                    return json.loads(valor, strict=False)
                return dict(valor)
    except Exception:
        pass
    return None


def get_db() -> firestore.Client:
    """Conecta uma única vez por processo (equivalente ao 'uma vez por
    sessão' do Streamlit, só que aqui é 'uma vez por vida do servidor')."""
    global _db_client, _db_pid
    # [NOVO] Se o processo foi duplicado (fork) depois da conexão ser criada,
    # a conexão gRPC herdada fica morta e trava qualquer consulta. Comparar o
    # PID detecta isso e força uma conexão nova no processo atual.
    if _db_client is not None and _db_pid != os.getpid():
        _db_client = None
    if _db_client is None:
        key_dict = None

        chave_json = os.environ.get("FIRESTORE_KEY_JSON")
        if chave_json:
            key_dict = json.loads(chave_json, strict=False)

        if key_dict is None:
            key_dict = _ler_secret_streamlit()

        if key_dict is None:
            caminho_local = os.path.join(os.path.dirname(os.path.abspath(__file__)), "firestore_key.json")
            if os.path.exists(caminho_local):
                with open(caminho_local, encoding="utf-8") as f:
                    key_dict = json.load(f)

        if key_dict is None:
            raise RuntimeError(
                "Credencial do Firestore não encontrada. Cadastre em Settings → Secrets "
                "do Streamlit Cloud a chave 'textkey' (ou FIRESTORE_KEY_JSON) com o JSON "
                "da service account, ou coloque um arquivo firestore_key.json nesta pasta."
            )

        creds = service_account.Credentials.from_service_account_info(key_dict)
        _db_client = firestore.Client(credentials=creds, project=PROJETO_FIRESTORE)
        _db_pid = os.getpid()
    if pqi_no_banco_novo():
        novo = _banco_novo()
        if novo is not None:
            return novo
    return _db_client


# ══════════════════════════════════════════════════════════════════════════
# [v8.5] BANCO PRÓPRIO DO PQI — sai do projeto que divide a cota com o hub da Wendley.
# Render: FIRESTORE_KEY_JSON_NOVO = chave do projeto novo  ·  PQI_BANCO = novo
# Na 1ª vez, copia TODAS as coleções do PQI (mesmos ids) do banco de sempre para o novo, confere as quantidades
# e marca _migracao/pqi. Se a cópia falhar (ex.: cota do banco de sempre acabou), continua no banco de sempre e
# tenta de novo em 10 min. O banco de sempre fica intacto (é o backup); para voltar, apague PQI_BANCO.
# ══════════════════════════════════════════════════════════════════════════
PREFIXOS_PQI = ("diario_", "cartas_", "carteira_", "pqi_", "diagnostico", "mapa_processos", "organograma_", "agente_",
                "melhoria_", "qld_", "pto_", "fluxo_")
_novo = {"cli": None, "pid": None, "pronto": False, "tentou": 0.0, "erro": "", "copia": {}}


def pqi_no_banco_novo() -> bool:
    return os.environ.get("PQI_BANCO", "").strip().lower() == "novo" and bool(os.environ.get("FIRESTORE_KEY_JSON_NOVO", "").strip())


def colecoes_pqi(cli) -> list:
    return sorted(c.id for c in cli.collections() if c.id.startswith(PREFIXOS_PQI))


def _copiar_para_o_novo(velho, novo) -> dict:
    """Copia as coleções do PQI (mesmos ids). Lotes por tamanho (o Firestore recusa lote acima de ~10 MB) e
    coleção que já está completa no novo é pulada — se parar no meio, a próxima tentativa continua."""
    contas = {}
    contar = lambda cli, nome: cli.collection(nome).count().get(timeout=120)[0][0].value
    for nome in colecoes_pqi(velho):
        total = contar(velho, nome)
        contas[nome] = total
        if total and contar(novo, nome) >= total:
            continue
        lote, n, tam = novo.batch(), 0, 0
        for d in velho.collection(nome).stream(timeout=600):
            dados = d.to_dict() or {}
            t = len(json.dumps(dados, default=str, ensure_ascii=False).encode("utf-8")) + 1024
            if n and (n >= 200 or tam + t > 4_000_000):
                lote.commit(timeout=180); lote, n, tam = novo.batch(), 0, 0
            lote.set(novo.collection(nome).document(d.id), dados)
            n += 1; tam += t
        if n:
            lote.commit(timeout=180)
    for nome, n in contas.items():
        if n and contar(novo, nome) < n:
            raise RuntimeError(f"cópia não conferiu em {nome}")
    return contas


def _banco_novo():
    """Cliente do banco novo — só depois que a cópia terminou e conferiu. None = ainda no banco de sempre."""
    import threading
    import time as _t
    if _novo["cli"] is not None and _novo["pid"] != os.getpid():
        _novo["cli"] = None
    if _novo["cli"] is None:
        info = json.loads(os.environ["FIRESTORE_KEY_JSON_NOVO"], strict=False)
        cred = service_account.Credentials.from_service_account_info(info)
        _novo["cli"], _novo["pid"] = firestore.Client(credentials=cred, project=info["project_id"]), os.getpid()
    if _novo["pronto"]:
        return _novo["cli"]
    if _t.time() - _novo["tentou"] < 600:
        return None
    trava = _novo.setdefault("trava", threading.Lock())
    if not trava.acquire(blocking=False):
        return None
    try:
        _novo["tentou"] = _t.time()
        marca = _novo["cli"].collection("_migracao").document("pqi")
        if not marca.get(timeout=30).exists:
            _novo["copia"] = _copiar_para_o_novo(_db_client, _novo["cli"])
            marca.set({"feito_em": _now_iso(), "colecoes": _novo["copia"]}, timeout=30)
        _novo["pronto"], _novo["erro"] = True, ""
        print(f"[db] PQI agora no banco próprio ({_novo['cli'].project}).")
        return _novo["cli"]
    except Exception as e:  # noqa: BLE001
        _novo["erro"] = f"{type(e).__name__}: {str(e)[:200]}"
        print(f"[db] cópia para o banco novo do PQI falhou (segue no de sempre): {_novo['erro']}")
        return None
    finally:
        trava.release()


def estado_banco() -> dict:
    return {"banco_novo_ligado": pqi_no_banco_novo(), "no_banco_novo": bool(_novo["pronto"]), "erro": _novo["erro"],
            "copia": _novo["copia"], "projeto": (_novo["cli"].project if _novo["cli"] is not None else PROJETO_FIRESTORE)}


def _col():
    return get_db().collection(COLECAO)


def _col_acoes():
    return get_db().collection(COLECAO_ACOES)


def _col_arquivos():
    return get_db().collection(COLECAO_ARQUIVOS)


def _doc_to_dict(doc) -> dict:
    d = doc.to_dict() or {}
    d["id"] = doc.id
    return d


def _now_iso() -> str:
    return datetime.datetime.now().isoformat()


# ──────────────────────────────────────────────────────────────────────────
# ATIVIDADES
# ──────────────────────────────────────────────────────────────────────────

def atividades_listar(excluido: bool = False) -> list[dict]:
    """Busca TODOS os documentos com aquele valor de `excluido` — sem
    order_by (mesmo motivo do database.py do Lila: um order_by exclui
    silenciosamente qualquer documento sem o campo preenchido). Ordena por
    `prazo` em Python, como o restante do sistema já faz em outras listas."""
    docs = _col().where(filter=FieldFilter("excluido", "==", excluido)).stream(timeout=TIMEOUT_FS)
    linhas = [_doc_to_dict(d) for d in docs]
    linhas.sort(key=lambda r: r.get("prazo") or "")

    # [NOVO v2.3] Mesmos dois campos que o SQLite calculava: quantas ações
    # cada atividade tem, e se alguma delas tem lembrete vencido/de hoje
    # ainda aberto (é o que acende o selo piscante na tela).
    hoje = datetime.date.today().isoformat()
    qtd: dict = {}
    pendentes: set = set()
    for a in _col_acoes().stream(timeout=TIMEOUT_FS):
        d = a.to_dict() or {}
        aid = d.get("atividade_id")
        qtd[aid] = qtd.get(aid, 0) + 1
        lem = d.get("lembrete")
        if lem and lem <= hoje and not d.get("lembrete_encerrado"):
            pendentes.add(aid)
    for linha in linhas:
        linha["qtd_acoes"] = qtd.get(linha["id"], 0)
        linha["tem_lembrete_pendente"] = linha["id"] in pendentes
    return linhas


def atividade_existe(atividade_id: str) -> bool:
    return _col().document(atividade_id).get(timeout=TIMEOUT_FS).exists


def atividades_inserir(dados: dict) -> str:
    dados = dict(dados)
    dados.setdefault("excluido", False)
    dados["_criado_em"] = _now_iso()
    _, ref = _col().add(dados, timeout=TIMEOUT_FS)
    return ref.id


def atividades_status_atualizar(atividade_id: str, status: str) -> bool:
    """Retorna False se o documento não existir ou já estiver excluído
    (mesma regra que já existia no main.py com SQLite)."""
    ref = _col().document(atividade_id)
    doc = ref.get(timeout=TIMEOUT_FS)
    if not doc.exists or doc.to_dict().get("excluido"):
        return False
    ref.update({"status": status}, timeout=TIMEOUT_FS)
    return True


def atividades_excluir(atividade_id: str) -> bool:
    """Exclusão LÓGICA — mesmo espírito do resto do sistema (nunca apagar
    de verdade, só marcar `excluido=True`, pra manter rastreabilidade)."""
    ref = _col().document(atividade_id)
    if not ref.get(timeout=TIMEOUT_FS).exists:
        return False
    ref.update({"excluido": True}, timeout=TIMEOUT_FS)
    return True


def init_dados_exemplo() -> None:
    """Popula a coleção com os 6 exemplos originais, SÓ se ela estiver
    vazia — mesmo comportamento que o init_db() do SQLite tinha."""
    if next(_col().limit(1).stream(timeout=TIMEOUT_FS), None) is not None:
        return  # já tem dado — não sobrescreve nada

    exemplos = [
        {"nome": "Reconciliar divergências de estoque", "area": "Logística", "resp": "Wendley", "prio": "Alta", "status": "Em Andamento", "prazo": "2026-10-06", "bloqueio": "—", "mes": "10"},
        {"nome": "Revisar contrato de fornecedor X", "area": "Jurídico", "resp": "Tiago", "prio": "Média", "status": "Aprovação", "prazo": "2026-10-03", "bloqueio": "Aprovação pendente", "mes": "10"},
        {"nome": "Homologar planilha de indicadores", "area": "PQI", "resp": "Guilherme", "prio": "Baixa", "status": "Planejamento", "prazo": "2026-10-12", "bloqueio": "—", "mes": "10"},
        {"nome": "Corrigir SLA de resposta ao cliente", "area": "Customer Experience", "resp": "Wendley", "prio": "Alta", "status": "Bloqueado", "prazo": "2026-09-29", "bloqueio": "Sistema/ferramenta indisponível", "mes": "09"},
        {"nome": "Auditoria de compliance trimestral", "area": "Compliance", "resp": "Tiago", "prio": "Média", "status": "Iniciar", "prazo": "2026-10-20", "bloqueio": "—", "mes": "10"},
        {"nome": "Levantamento de custo logístico", "area": "Compras", "resp": "Guilherme", "prio": "Baixa", "status": "Concluído", "prazo": "2026-09-25", "bloqueio": "—", "mes": "09"},
    ]
    for dados in exemplos:
        atividades_inserir(dados)


# ──────────────────────────────────────────────────────────────────────────
# [NOVO v2.3] AÇÕES — sub-registros dentro de uma atividade (mesma regra
# que o SQLite tinha: ligadas por `atividade_id`, exclusão de verdade).
# ──────────────────────────────────────────────────────────────────────────

def acoes_listar(atividade_id: str) -> list[dict]:
    docs = _col_acoes().where(filter=FieldFilter("atividade_id", "==", atividade_id)).stream(timeout=TIMEOUT_FS)
    linhas = [_doc_to_dict(d) for d in docs]
    linhas.sort(key=lambda r: r.get("_criado_em") or "")
    return linhas


def acoes_inserir(atividade_id: str, descricao: str, lembrete: Optional[str], criado_por_email: Optional[str] = None) -> str:
    _, ref = _col_acoes().add({
        "atividade_id": atividade_id,
        "criado_por_email": criado_por_email,
        "descricao": descricao,
        "lembrete": lembrete or None,
        "lembrete_encerrado": False,
        "_criado_em": _now_iso(),
    }, timeout=TIMEOUT_FS)
    return ref.id


def acoes_excluir(acao_id: str) -> bool:
    ref = _col_acoes().document(acao_id)
    if not ref.get(timeout=TIMEOUT_FS).exists:
        return False
    ref.delete(timeout=TIMEOUT_FS)
    return True


def acoes_encerrar_lembrete(acao_id: str) -> bool:
    ref = _col_acoes().document(acao_id)
    if not ref.get(timeout=TIMEOUT_FS).exists:
        return False
    ref.update({"lembrete_encerrado": True}, timeout=TIMEOUT_FS)
    return True


def acoes_listar_todas() -> list[dict]:
    """Relatório de Ações: todas as ações, já com nome/responsável/status
    da atividade-mãe (o JOIN que o SQLite fazia, aqui feito em Python)."""
    atividades = {d.id: (d.to_dict() or {}) for d in _col().stream(timeout=TIMEOUT_FS)}
    linhas = []
    for a in _col_acoes().stream(timeout=TIMEOUT_FS):
        d = _doc_to_dict(a)
        mae = atividades.get(d.get("atividade_id"))
        if mae is None:
            continue  # mesma regra do JOIN: ação sem atividade não aparece
        d["atividade_nome"] = mae.get("nome")
        d["atividade_resp"] = mae.get("resp")
        d["atividade_status"] = mae.get("status")
        linhas.append(d)
    linhas.sort(key=lambda r: r.get("_criado_em") or "", reverse=True)
    return linhas


# ──────────────────────────────────────────────────────────────────────────
# [NOVO v2.3] ARQUIVOS DE EVIDÊNCIA — guardados no próprio Firestore.
# O disco do Render Free é apagado a cada reinício, então salvar em pasta
# (como o SQLite fazia em ./uploads) perderia os arquivos.
# ──────────────────────────────────────────────────────────────────────────

def arquivos_salvar(nome: str, tipo: str, conteudo: bytes) -> str:
    _, ref = _col_arquivos().add({
        "nome": nome,
        "tipo": tipo or "application/octet-stream",
        "tamanho": len(conteudo),
        "conteudo": conteudo,
        "_criado_em": _now_iso(),
    }, timeout=TIMEOUT_FS)
    return ref.id


def arquivos_ler(arquivo_id: str) -> Optional[dict]:
    doc = _col_arquivos().document(arquivo_id).get(timeout=TIMEOUT_FS)
    return doc.to_dict() if doc.exists else None


# ──────────────────────────────────────────────────────────────────────────
# [NOVO v2.4] DIAGNÓSTICO N2 — armazenamento GENÉRICO por seção.
#
# Mesmo formato do mod_diagnostico.py (Streamlit): coleção "diagnostico",
# um documento por seção (inventario, diario, matriz…), conteúdo inteiro
# no campo "dados". O servidor NÃO conhece os campos — quem decide o que
# vai dentro de "dados" é o diagnostico.html. Campo novo = só mexer no HTML.
# ──────────────────────────────────────────────────────────────────────────
COLECAO_DIAGNOSTICO = os.environ.get("DIAG_COLECAO", "diagnostico")


def _col_diag():
    return get_db().collection(COLECAO_DIAGNOSTICO)


def diag_ler_todos() -> dict:
    return {d.id: (d.to_dict() or {}).get("dados") for d in _col_diag().stream(timeout=TIMEOUT_FS)}


def diag_ler(secao: str):
    doc = _col_diag().document(secao).get(timeout=TIMEOUT_FS)
    return (doc.to_dict() or {}).get("dados") if doc.exists else None


def diag_salvar(secao: str, dados) -> None:
    brt = datetime.timezone(datetime.timedelta(hours=-3))
    _col_diag().document(secao).set(
        {"dados": dados, "atualizado_em": datetime.datetime.now(brt).isoformat()},
        timeout=TIMEOUT_FS,
    )


# ──────────────────────────────────────────────────────────────────────────
# [NOVO v3.0] USUÁRIOS — coleção própria "pqi_usuarios" (não mistura com
# nada do Lila Closet). Documento = e-mail em minúsculas. A senha NUNCA é
# gravada: só o hash (ver seguranca.py).
# ──────────────────────────────────────────────────────────────────────────
COLECAO_USUARIOS = "pqi_usuarios"


def _col_usuarios():
    return get_db().collection(COLECAO_USUARIOS)


def usuario_ler(email: str) -> Optional[dict]:
    doc = _col_usuarios().document(email).get(timeout=TIMEOUT_FS)
    return doc.to_dict() if doc.exists else None


def usuarios_listar() -> list[dict]:
    linhas = [d.to_dict() or {} for d in _col_usuarios().stream(timeout=TIMEOUT_FS)]
    linhas.sort(key=lambda u: (u.get("nome") or u.get("email") or "").lower())
    return linhas


def usuario_criar(email: str, dados: dict) -> bool:
    """False se o e-mail já existir (create() falha se o documento existe)."""
    try:
        _col_usuarios().document(email).create(dados, timeout=TIMEOUT_FS)
        return True
    except Exception as e:
        if "already exists" in str(e).lower() or "409" in str(e):
            return False
        raise


def usuario_atualizar(email: str, campos: dict) -> None:
    _col_usuarios().document(email).update(campos, timeout=TIMEOUT_FS)


def usuario_excluir(email: str) -> None:
    _col_usuarios().document(email).delete(timeout=TIMEOUT_FS)


# ──────────────────────────────────────────────────────────────────────────
# [NOVO v3.1] MAPA DIGITAL KING STAR — um documento por PROCESSO na coleção
# "mapa_processos". Igual ao Diagnóstico, o servidor não conhece os campos:
# tudo vai dentro de "dados" e quem decide é o mapa.html. O servidor só
# cuida de: versão (pra duas pessoas não sobrescreverem uma à outra),
# quem alterou/quando, e exclusão lógica.
# ──────────────────────────────────────────────────────────────────────────
COLECAO_MAPA = "mapa_processos"


def _col_mapa():
    return get_db().collection(COLECAO_MAPA)


def _mapa_publico(doc_id: str, d: dict) -> dict:
    return {"id": doc_id, "dados": d.get("dados") or {}, "versao": int(d.get("versao", 1)),
            "atualizado_por": d.get("atualizado_por"), "atualizado_em": d.get("atualizado_em"),
            "criado_por": d.get("criado_por"), "criado_em": d.get("criado_em")}


def mapa_listar() -> list[dict]:
    saida = []
    for doc in _col_mapa().stream(timeout=TIMEOUT_FS):
        d = doc.to_dict() or {}
        if not d.get("excluido"):
            saida.append(_mapa_publico(doc.id, d))
    return saida


def mapa_criar(dados: dict, usuario: str, email: Optional[str] = None) -> dict:
    agora = _now_iso()
    ref = _col_mapa().document()
    registro = {"dados": dados, "versao": 1, "excluido": False, "criado_por": usuario, "criado_por_email": email,
                "criado_em": agora, "atualizado_por": usuario, "atualizado_em": agora}
    ref.set(registro, timeout=TIMEOUT_FS)
    return _mapa_publico(ref.id, registro)


def mapa_salvar(processo_id: str, dados: dict, versao_esperada: Optional[int], usuario: str):
    """Grava com controle de versão, dentro de uma transação do Firestore.
    Retorna ("ok", registro) | ("conflito", registro_atual) | ("nao_existe", None).
    versao_esperada=None grava por cima (usado no "manter a minha versão")."""
    ref = _col_mapa().document(processo_id)
    transacao = get_db().transaction()

    @firestore.transactional
    def _tx(t):
        snap = ref.get(transaction=t)
        if not snap.exists or (snap.to_dict() or {}).get("excluido"):
            return "nao_existe", None
        atual = snap.to_dict() or {}
        versao_atual = int(atual.get("versao", 1))
        if versao_esperada is not None and versao_esperada != versao_atual:
            return "conflito", _mapa_publico(processo_id, atual)
        novo = {"dados": dados, "versao": versao_atual + 1, "atualizado_por": usuario, "atualizado_em": _now_iso()}
        t.update(ref, novo)
        # [v8.35] guarda a versão ANTERIOR do processo (dá para recuperar um ajuste que foi perdido)
        t.set(get_db().collection(COLECAO_MAPA_VERSOES).document(f"{processo_id}__{versao_atual:05d}"),
              {"processo_id": processo_id, "versao": versao_atual, "dados": atual.get("dados") or {},
               "atualizado_por": atual.get("atualizado_por"), "atualizado_em": atual.get("atualizado_em"), "substituida_por": usuario,
               "substituida_em": novo["atualizado_em"]})
        return "ok", _mapa_publico(processo_id, {**atual, **novo})

    return _tx(transacao)


COLECAO_MAPA_VERSOES = "mapa_processos_versoes"


def mapa_versoes(processo_id: str, limite: int = 40) -> list[dict]:
    lst = [d.to_dict() or {} for d in get_db().collection(COLECAO_MAPA_VERSOES).where("processo_id", "==", processo_id).stream(timeout=TIMEOUT_FS)]
    lst.sort(key=lambda x: int(x.get("versao") or 0), reverse=True)
    return lst[:limite]


def mapa_excluidos() -> list[dict]:
    """[v7.6] Lixeira: processos excluídos (a exclusão só marca; nada é apagado)."""
    saida = []
    for doc in _col_mapa().stream(timeout=TIMEOUT_FS):
        d = doc.to_dict() or {}
        if d.get("excluido"):
            saida.append({**_mapa_publico(doc.id, d), "excluido_por": d.get("excluido_por"), "excluido_em": d.get("excluido_em")})
    saida.sort(key=lambda x: x.get("excluido_em") or "", reverse=True)
    return saida


def mapa_restaurar(processo_id: str, usuario: str) -> Optional[dict]:
    """[v7.6] Desfaz a exclusão: o processo volta exatamente como estava (mesmo id, passos, fluxograma e IT)."""
    ref = _col_mapa().document(processo_id)
    snap = ref.get(timeout=TIMEOUT_FS)
    if not snap.exists or not (snap.to_dict() or {}).get("excluido"):
        return None
    atual = snap.to_dict() or {}
    dados = dict(atual.get("dados") or {})
    codigo = str(dados.get("codigo") or "").strip()
    mudou = {"excluido": False, "restaurado_por": usuario, "restaurado_em": _now_iso()}
    codigo_anterior = None
    # Já existe processo ATIVO com o mesmo código → o restaurado ganha o próximo número livre
    # (o maior número entre todos, inclusive os da lixeira, para não colidir depois).
    ativos, maior = set(), 0
    for doc in _col_mapa().stream(timeout=TIMEOUT_FS):
        if doc.id == processo_id:
            continue
        d = doc.to_dict() or {}
        c = str((d.get("dados") or {}).get("codigo") or "").strip()
        m = re.search(r"(\d+)$", c)
        if m:
            maior = max(maior, int(m.group(1)))
        if c and not d.get("excluido"):
            ativos.add(c.upper())
    m = re.search(r"(\d+)$", codigo)
    if m:
        maior = max(maior, int(m.group(1)))
    if codigo and codigo.upper() in ativos:
        codigo_anterior = codigo
        prefixo = re.sub(r"\d+$", "", codigo) or "PROC-"
        dados["codigo"] = f"{prefixo}{maior + 1:03d}"
        mudou.update({"dados": dados, "codigo_anterior": codigo_anterior,
                      "versao": int(atual.get("versao", 1)) + 1, "atualizado_por": usuario, "atualizado_em": _now_iso()})
    ref.update(mudou, timeout=TIMEOUT_FS)
    reg = _mapa_publico(processo_id, ref.get(timeout=TIMEOUT_FS).to_dict() or {})
    if codigo_anterior:
        reg["codigo_anterior"] = codigo_anterior
    return reg


def mapa_apagar_definitivo(processo_id: str) -> bool:
    """[v8.4] Lixeira › Apagar de vez: só o que já está na lixeira (excluído) sai do banco para sempre."""
    ref = _col_mapa().document(processo_id)
    snap = ref.get(timeout=TIMEOUT_FS)
    if not snap.exists or not (snap.to_dict() or {}).get("excluido"):
        return False
    ref.delete(timeout=TIMEOUT_FS)
    return True


def mapa_excluir(processo_id: str, usuario: str) -> bool:
    ref = _col_mapa().document(processo_id)
    if not ref.get(timeout=TIMEOUT_FS).exists:
        return False
    ref.update({"excluido": True, "excluido_por": usuario, "excluido_em": _now_iso()}, timeout=TIMEOUT_FS)
    return True


# ──────────────────────────────────────────────────────────────────────────
# [NOVO v3.2] DOCUMENTOS GENÉRICOS COM VERSÃO — mesma lógica do Mapa Digital,
# mas servindo qualquer coleção (usado pelo Organograma: um documento por
# setor). O servidor não conhece os campos: quem decide é o HTML.
# ──────────────────────────────────────────────────────────────────────────
def docs_listar(colecao: str) -> list[dict]:
    saida = []
    for doc in get_db().collection(colecao).stream(timeout=TIMEOUT_FS):
        d = doc.to_dict() or {}
        if not d.get("excluido"):
            saida.append(_mapa_publico(doc.id, d))
    return saida


def docs_criar(colecao: str, dados: dict, usuario: str, email: Optional[str] = None) -> dict:
    agora = _now_iso()
    ref = get_db().collection(colecao).document()
    registro = {"dados": dados, "versao": 1, "excluido": False, "criado_por": usuario, "criado_por_email": email, "criado_em": agora,
                "atualizado_por": usuario, "atualizado_em": agora}
    ref.set(registro, timeout=TIMEOUT_FS)
    return _mapa_publico(ref.id, registro)


def docs_salvar(colecao: str, doc_id: str, dados: dict, versao_esperada: Optional[int], usuario: str):
    ref = get_db().collection(colecao).document(doc_id)
    transacao = get_db().transaction()

    @firestore.transactional
    def _tx(t):
        snap = ref.get(transaction=t)
        if not snap.exists or (snap.to_dict() or {}).get("excluido"):
            return "nao_existe", None
        atual = snap.to_dict() or {}
        versao_atual = int(atual.get("versao", 1))
        if versao_esperada is not None and versao_esperada != versao_atual:
            return "conflito", _mapa_publico(doc_id, atual)
        novo = {"dados": dados, "versao": versao_atual + 1, "atualizado_por": usuario, "atualizado_em": _now_iso()}
        t.update(ref, novo)
        return "ok", _mapa_publico(doc_id, {**atual, **novo})

    return _tx(transacao)


def docs_excluir(colecao: str, doc_id: str, usuario: str) -> bool:
    ref = get_db().collection(colecao).document(doc_id)
    if not ref.get(timeout=TIMEOUT_FS).exists:
        return False
    ref.update({"excluido": True, "excluido_por": usuario, "excluido_em": _now_iso()}, timeout=TIMEOUT_FS)
    return True


def docs_ler(colecao: str, doc_id: str) -> Optional[dict]:
    """Um documento (com versão e autor) — None se não existir ou estiver excluído."""
    doc = get_db().collection(colecao).document(doc_id).get(timeout=TIMEOUT_FS)
    if not doc.exists:
        return None
    d = doc.to_dict() or {}
    if d.get("excluido"):
        return None
    return {**_mapa_publico(doc_id, d), "criado_por_email": d.get("criado_por_email")}


# ──────────────────────────────────────────────────────────────────────────
# [NOVO v3.3] PERFIS DE ACESSO + HISTÓRICO DE ALTERAÇÕES DE PERMISSÃO
# ──────────────────────────────────────────────────────────────────────────
COLECAO_PERFIS = "pqi_perfis"
COLECAO_LOG_PERMISSOES = "pqi_permissoes_log"


def perfis_listar() -> list[dict]:
    linhas = [{**(d.to_dict() or {}), "id": d.id} for d in get_db().collection(COLECAO_PERFIS).stream(timeout=TIMEOUT_FS)]
    linhas.sort(key=lambda p: (p.get("ordem", 99), (p.get("nome") or "").lower()))
    return linhas


def perfil_ler(perfil_id: str) -> Optional[dict]:
    doc = get_db().collection(COLECAO_PERFIS).document(perfil_id).get(timeout=TIMEOUT_FS)
    return {**(doc.to_dict() or {}), "id": doc.id} if doc.exists else None


def perfil_gravar(perfil_id: str, campos: dict) -> None:
    get_db().collection(COLECAO_PERFIS).document(perfil_id).set(campos, merge=True, timeout=TIMEOUT_FS)


def perfis_semear(padroes: list) -> int:
    """Cria os perfis padrão SÓ se a coleção estiver vazia (nunca sobrescreve ajustes)."""
    col = get_db().collection(COLECAO_PERFIS)
    if any(True for _ in col.limit(1).stream(timeout=TIMEOUT_FS)):
        return 0
    for i, p in enumerate(padroes):
        col.document(p["id"]).set({"nome": p["nome"], "descricao": p["descricao"], "niveis": p["niveis"],
                                   "arquivado": False, "ordem": i, "padrao": True,
                                   "criado_em": _now_iso(), "criado_por": "sistema"}, timeout=TIMEOUT_FS)
    return len(padroes)


def log_permissao(registro: dict) -> None:
    get_db().collection(COLECAO_LOG_PERMISSOES).add({**registro, "em": _now_iso()}, timeout=TIMEOUT_FS)


def log_permissoes_listar(limite: int = 200) -> list[dict]:
    linhas = [d.to_dict() or {} for d in get_db().collection(COLECAO_LOG_PERMISSOES).stream(timeout=TIMEOUT_FS)]
    linhas.sort(key=lambda r: r.get("em") or "", reverse=True)
    return linhas[:limite]


# ──────────────────────────────────────────────────────────────────────────
# [NOVO v3.3] DIAGNÓSTICO POR DEPARTAMENTO — coleção "diagnostico_dep",
# um documento por (departamento, seção): id = "<departamento>__<seção>".
# O departamento é o SETOR do Organograma (mesmo id), então os dois
# sistemas falam do mesmo departamento.
# A coleção antiga "diagnostico" (sem departamento) fica intacta: ela pode
# ser trazida uma vez para um departamento (diagdep_importar_legado).
# ──────────────────────────────────────────────────────────────────────────
COLECAO_DIAG_DEP = "diagnostico_dep"


def _col_diag_dep():
    return get_db().collection(COLECAO_DIAG_DEP)


def diagdep_ler_todos(dep: str) -> dict:
    docs = _col_diag_dep().where(filter=FieldFilter("dep", "==", dep)).stream(timeout=TIMEOUT_FS)
    return {(d.to_dict() or {}).get("secao"): (d.to_dict() or {}).get("dados") for d in docs}


def diagdep_ler(dep: str, secao: str):
    doc = _col_diag_dep().document(f"{dep}__{secao}").get(timeout=TIMEOUT_FS)
    return (doc.to_dict() or {}).get("dados") if doc.exists else None


def diagdep_salvar(dep: str, secao: str, dados, usuario: str) -> None:
    _col_diag_dep().document(f"{dep}__{secao}").set(
        {"dep": dep, "secao": secao, "dados": dados, "atualizado_em": _now_iso(), "atualizado_por": usuario},
        timeout=TIMEOUT_FS)


def diagdep_todos() -> dict:
    """{departamento: {secao: dados}} de todos os departamentos (o agente lê tudo de uma vez)."""
    out: dict = {}
    for d in _col_diag_dep().stream(timeout=TIMEOUT_FS):
        x = d.to_dict() or {}
        if x.get("dep") and x.get("secao"):
            out.setdefault(x["dep"], {})[x["secao"]] = x.get("dados")
    return out


def diagdep_checklists() -> dict:
    """{departamento: dados do checklist} — usado para mostrar o andamento."""
    docs = _col_diag_dep().where(filter=FieldFilter("secao", "==", "checklist")).stream(timeout=TIMEOUT_FS)
    return {(d.to_dict() or {}).get("dep"): (d.to_dict() or {}).get("dados") for d in docs}


def diag_legado_resumo() -> dict:
    """O diagnóstico antigo (sem departamento): quantas seções têm dados e se já foi importado."""
    secoes, importado = 0, None
    for d in _col_diag().stream(timeout=TIMEOUT_FS):
        x = d.to_dict() or {}
        if x.get("importado_para"):
            importado = x.get("importado_para")
        if x.get("dados") not in (None, [], {}, ""):
            secoes += 1
    return {"secoes": secoes, "importado_para": importado}


def diagdep_importar_legado(dep: str, usuario: str) -> int:
    """Copia o diagnóstico antigo para o departamento (sem sobrescrever seção que
    já tenha dados lá) e marca o antigo como importado. Devolve quantas seções vieram."""
    n = 0
    for d in _col_diag().stream(timeout=TIMEOUT_FS):
        x = d.to_dict() or {}
        dados = x.get("dados")
        if dados in (None, [], {}, ""):
            continue
        if diagdep_ler(dep, d.id) not in (None, [], {}, ""):
            continue
        diagdep_salvar(dep, d.id, dados, usuario)
        n += 1
    for d in _col_diag().stream(timeout=TIMEOUT_FS):
        d.reference.update({"importado_para": dep, "importado_em": _now_iso(), "importado_por": usuario}, timeout=TIMEOUT_FS)
    return n


def atividade_dono(atividade_id: str) -> Optional[str]:
    doc = _col().document(atividade_id).get(timeout=TIMEOUT_FS)
    return (doc.to_dict() or {}).get("criado_por_email") if doc.exists else None


def acao_dono(acao_id: str) -> Optional[str]:
    doc = _col_acoes().document(acao_id).get(timeout=TIMEOUT_FS)
    return (doc.to_dict() or {}).get("criado_por_email") if doc.exists else None


# ──────────────────────────────────────────────────────────────────────────
# [NOVO v3.7] DIÁRIO DE GESTÃO — diário PESSOAL: log, cobranças, feedbacks,
# ATAs e o plano de cada dia. Um documento por registro (dados._tipo diz o
# que é). Cada pessoa só enxerga e altera o que ela mesma criou.
# ──────────────────────────────────────────────────────────────────────────
COLECAO_DIARIO_GESTAO = "diario_gestao"


def _col_dg():
    return get_db().collection(COLECAO_DIARIO_GESTAO)


def dg_listar(email: str) -> list[dict]:
    saida = []
    for doc in _col_dg().where(filter=FieldFilter("criado_por_email", "==", email)).stream(timeout=TIMEOUT_FS):
        d = doc.to_dict() or {}
        if not d.get("excluido"):
            saida.append(_mapa_publico(doc.id, d))
    return saida


def dg_dono(doc_id: str) -> Optional[str]:
    """E-mail de quem criou o registro (None se não existir ou estiver excluído)."""
    snap = _col_dg().document(doc_id).get(timeout=TIMEOUT_FS)
    if not snap.exists:
        return None
    d = snap.to_dict() or {}
    return None if d.get("excluido") else d.get("criado_por_email")


# ──────────────────────────────────────────────────────────────────────────
# [NOVO v4.0] CARTEIRA DE ENCOMENDAS — foto diária da carteira (planilhas do
# BI unidas por loja+pedido). A foto vai compactada (gzip+base64) em partes,
# para caber no limite de 1 MB por documento. A meta (resumo do dia) fica
# separada, para o histórico carregar rápido sem ler as fotos.
# Tratativas (classificação → setor) e configuração usam docs_* genéricos.
# ──────────────────────────────────────────────────────────────────────────
COLECAO_CART_DIAS = "carteira_dias"
COLECAO_CART_PARTES = "carteira_partes"
COLECAO_CART_TRATATIVAS = "carteira_tratativas"
COLECAO_CART_CONFIG = "carteira_config"


def cart_dias_listar() -> list[dict]:
    saida = []
    for doc in get_db().collection(COLECAO_CART_DIAS).stream(timeout=TIMEOUT_FS):
        d = doc.to_dict() or {}
        d["data"] = doc.id
        saida.append(d)
    saida.sort(key=lambda x: x["data"])
    return saida


def _cart_id_parte(data: str, envio: str, i: int) -> str:
    return f"{data}__{envio}__{i}" if envio else f"{data}__{i}"


def cart_dia_ler(data: str) -> Optional[dict]:
    db_ = get_db()
    snap = db_.collection(COLECAO_CART_DIAS).document(data).get(timeout=TIMEOUT_FS)
    if not snap.exists:
        return None
    meta = snap.to_dict() or {}
    envio = meta.get("envio") or ""
    partes = []
    for i in range(int(meta.get("partes") or 0)):
        ps = db_.collection(COLECAO_CART_PARTES).document(_cart_id_parte(data, envio, i)).get(timeout=TIMEOUT_FS)
        partes.append((ps.to_dict() or {}).get("conteudo", "") if ps.exists else "")
    meta["data"] = data
    return {"meta": meta, "partes": partes}


# [v4.1] envio em pedaços: cada parte chega numa requisição pequena, com um
# "envio" próprio; a foto só passa a valer no fechamento (cart_dia_fechar).
# Se o envio cair no meio, a foto anterior do dia continua intacta.
def cart_parte_salvar(data: str, envio: str, i: int, conteudo: str) -> None:
    get_db().collection(COLECAO_CART_PARTES).document(_cart_id_parte(data, envio, i)).set(
        {"data": data, "envio": envio, "ordem": i, "conteudo": conteudo, "criado_em": _now_iso()})


def cart_dia_fechar(data: str, meta: dict, envio: str, n: int, usuario: str, email: str) -> dict:
    db_ = get_db()
    for i in range(n):   # confere se todas as partes chegaram antes de trocar a foto
        if not db_.collection(COLECAO_CART_PARTES).document(_cart_id_parte(data, envio, i)).get(timeout=TIMEOUT_FS).exists:
            raise ValueError(f"A parte {i + 1} de {n} não chegou ao servidor. Envie de novo.")
    ref = db_.collection(COLECAO_CART_DIAS).document(data)
    antigo = ref.get(timeout=TIMEOUT_FS)
    velho = antigo.to_dict() or {} if antigo.exists else {}
    registro = {**meta, "partes": n, "envio": envio, "importado_por": usuario, "importado_por_email": email,
                "importado_em": _now_iso(), "substituiu": bool(antigo.exists)}
    ref.set(registro)
    if antigo.exists and (velho.get("envio") or "") != envio:   # apaga as partes da foto substituída
        for i in range(int(velho.get("partes") or 0)):
            db_.collection(COLECAO_CART_PARTES).document(_cart_id_parte(data, velho.get("envio") or "", i)).delete()
    registro["data"] = data
    return registro


def cart_dia_excluir(data: str) -> bool:
    """[v4.2] Apaga a foto de um dia (meta + partes). Só o administrador chega aqui."""
    db_ = get_db()
    ref = db_.collection(COLECAO_CART_DIAS).document(data)
    snap = ref.get(timeout=TIMEOUT_FS)
    if not snap.exists:
        return False
    meta = snap.to_dict() or {}
    for i in range(int(meta.get("partes") or 0)):
        db_.collection(COLECAO_CART_PARTES).document(_cart_id_parte(data, meta.get("envio") or "", i)).delete()
    ref.delete()
    return True


# ──────────────────────────────────────────────────────────────────────────
# [v4.4] RESERVA DE PEDIDO NA TRIAGEM — um pedido nunca fica com duas pessoas.
# Quem abre o pedido "pega" a reserva (transação: só pega se estiver livre,
# vencida ou já for sua). A reserva vence sozinha depois de alguns minutos sem
# atividade, para nada ficar travado se alguém fechar a tela.
# ──────────────────────────────────────────────────────────────────────────
COLECAO_CART_RESERVAS = "carteira_reservas"
RESERVA_MINUTOS = 20


def _agora_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def cart_reservar(chave: str, nome: str, email: str) -> tuple:
    db_ = get_db()
    ref = db_.collection(COLECAO_CART_RESERVAS).document(chave)
    agora = _agora_utc()

    @firestore.transactional
    def _tx(t):
        snap = ref.get(transaction=t)
        if snap.exists:
            d = snap.to_dict() or {}
            if (d.get("email") or "").lower() != email.lower() and str(d.get("expira") or "") > agora.isoformat():
                return False, d
        novo = {"chave": chave, "por": nome, "email": email, "em": agora.isoformat(),
                "expira": (agora + datetime.timedelta(minutes=RESERVA_MINUTOS)).isoformat()}
        t.set(ref, novo)
        return True, novo

    return _tx(db_.transaction())


def cart_reserva_ativa(chave: str) -> Optional[dict]:
    snap = get_db().collection(COLECAO_CART_RESERVAS).document(chave).get(timeout=TIMEOUT_FS)
    if not snap.exists:
        return None
    d = snap.to_dict() or {}
    return d if str(d.get("expira") or "") > _agora_utc().isoformat() else None


def cart_reservas_ativas() -> list[dict]:
    agora = _agora_utc().isoformat()
    return [d for d in (doc.to_dict() or {} for doc in get_db().collection(COLECAO_CART_RESERVAS).stream(timeout=TIMEOUT_FS))
            if str(d.get("expira") or "") > agora]


def cart_liberar(chave: str, email: str, admin: bool = False) -> bool:
    ref = get_db().collection(COLECAO_CART_RESERVAS).document(chave)
    snap = ref.get(timeout=TIMEOUT_FS)
    if not snap.exists:
        return False
    if admin or (snap.to_dict() or {}).get("email", "").lower() == email.lower():
        ref.delete()
        return True
    return False
