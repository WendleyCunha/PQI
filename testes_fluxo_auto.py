"""
testes_fluxo_auto.py — texto da base vira fluxograma (v7.6), SEM Firestore e SEM IA externa.

    python testes_fluxo_auto.py

Cobre: leitura por regras (Etapa N — título (Responsável), decisões Sim/Não, lista numerada, "?" vira losango),
regras gerais preservadas, IA (simulada) com JSON válido/inválido, montagem do processo (raias, início/fim,
ligações Sim/Não, espelho da amarração), artigo novo vira processo sozinho, artigo antigo convertido no lote,
processo de mesmo nome é ligado sem sobrescrever, e idempotência.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.pop("AGENTE_IA", None)
os.environ.pop("GEMINI_API_KEY", None)
os.environ["FLUXO_AUTO"] = "0"

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import agente as A  # noqa: E402
import fluxo_auto as F  # noqa: E402

FALHAS = []
BANCO: dict = {}
PROCESSOS: list = []
USUARIO = {"email": "adm@ks", "nome": "Adm", "papel": "admin"}


def ok(cond, txt):
    print(("  ✔ " if cond else "  ✘ ") + txt)
    if not cond:
        FALHAS.append(txt)


def salvar_proc(pid, dados, versao, usuario):
    for i, r in enumerate(PROCESSOS):
        if r["id"] == pid:
            PROCESSOS[i] = {**r, "dados": dados, "versao": r["versao"] + 1}
            return "ok", PROCESSOS[i]
    return "nao_existe", None


def criar_proc(dados, usuario, email=None):
    reg = {"id": f"P{len(PROCESSOS) + 10}", "versao": 1, "dados": dados}
    PROCESSOS.append(reg)
    return reg


def montar():
    BANCO.clear(); PROCESSOS.clear()
    A.P.update(
        listar=lambda col: [dict(v, id=k) for k, v in BANCO.get(col, {}).items()],
        ler=lambda col, i: (dict(BANCO[col][i], id=i) if i in BANCO.get(col, {}) else None),
        gravar=lambda col, i, d: BANCO.setdefault(col, {}).__setitem__(i, {k: v for k, v in d.items() if k != "id"}),
        desde=lambda col, campo, de: [],
    )
    A.esquecer_cache()
    app = FastAPI()
    A.ligar(app, usuario_atual=lambda request: dict(USUARIO), nome_perfil=lambda u: "Administrador",
            processos=lambda: list(PROCESSOS), criar_processo=criar_proc, salvar_processo=salvar_proc)
    F.ligar(app, automatico=False)
    return TestClient(app)


KB = """# PROCEDIMENTO — Devolução de pedido MAGALU FULL já entregue

## 1. Quando este procedimento se aplica
Pedido Magalu Full entregue e PV sem baixa no Protheus.

## 4. Passo a passo

### Etapa 1 — Abrir o caso (CX) — no mesmo dia
- Abrir UM chamado por pedido.
- Registrar o prazo de 48 h.

### Etapa 2 — Obter a NF de venda (CX)
- Solicitar à Magalu o XML e a DANFE.

### Etapa 3 — Restaurar/localizar o PV (PCL/Faturamento)
- NÃO faturar pelo fluxo normal.

### Etapa 4 — Atualizar o ERP com a nota que já existe (Fiscal)
- Importar o XML com a mesma chave.

### Etapa 5 — Conferência antes da devolução (Fiscal)
- A NF de venda aparece com a chave correta?
Decisão: Conferência OK? Sim → Etapa 6 / Não → Etapa 4

### Etapa 6 — Emitir a NF-e de entrada de devolução (Fiscal)
- CFOP 1.202 ou 2.202.

### Etapa 7 — Enviar à Magalu (CX) — dentro do prazo
- DANFE + XML renomeado com a chave.

## 7. NUNCA fazer
1. NUNCA faturar o PV pelo fluxo normal.
2. NUNCA usar CC-e para mudar valor.
"""


def teste_regras():
    print("Leitura por regras")
    e = F.interpretar(KB, area_padrao="CX")
    ps = e["passos"]
    ok(e["titulo"].startswith("Devolução de pedido MAGALU"), "título vem do # do texto")
    ok([p["id"] for p in ps][:5] == ["P1", "P2", "P3", "P4", "P5"], "etapas numeradas viram passos na ordem")
    ok(ps[0]["texto"] == "Abrir o caso" and ps[0]["quem"] == "CX", "(Responsável) do título vira 'quem faz'")
    ok(ps[2]["quem"] == "PCL/Faturamento" and ps[3]["quem"] == "Fiscal", "responsáveis diferentes por etapa")
    dec = [p for p in ps if p["tipo"] == "decisao"]
    ok(len(dec) == 1 and dec[0]["texto"] == "Conferência OK?", "linha 'Decisão: …?' vira losango")
    ok(dec and dec[0]["sim"] == "P6" and dec[0]["nao"] == "P4", "Sim → Etapa 6 / Não → Etapa 4")
    ok("Registrar o prazo de 48 h" in ps[0]["detalhe"], "bullets da etapa viram detalhe do passo")
    ok("NUNCA faturar" in e["regras"] and "Quando este procedimento" in e["regras"].title() or "QUANDO" in e["regras"],
       "o que não é passo vai para as regras gerais (nada se perde)")
    simples = F.interpretar("Como trocar a senha\n1. Abra o Perfil.\n2. Clique em Senha.\n3. A senha antiga confere?\n4. Salve.", "", "TI")
    ok(len(simples["passos"]) == 4 and simples["passos"][2]["tipo"] == "decisao", "lista numerada; linha com ? vira decisão")
    ok(simples["passos"][2]["sim"] == simples["passos"][3]["id"] and simples["passos"][2]["nao"] == "FIM",
       "decisão sem ramos: Sim segue, Não vai ao fim")
    ok(all(p["quem"] == "TI" for p in simples["passos"]), "sem responsável: usa o setor do artigo")
    rep = F.normalizar({"titulo": "x", "passos": [{"id": "A", "texto": "Conferir", "tipo": "atividade", "quem": ""},
                                                   {"id": "B", "texto": "Conferir", "tipo": "atividade", "quem": ""}]})
    ok(rep["passos"][0]["texto"] != rep["passos"][1]["texto"], "nunca dois cards com a mesma frase")


def teste_ia():
    print("IA (simulada)")
    js = '```json\n{"titulo":"Trocar senha","area":"TI","passos":[{"id":"P1","texto":"Abrir o Perfil","quem":"Usuário","tipo":"atividade"},' \
         '{"id":"P2","texto":"Senha confere","quem":"Sistema","tipo":"decisao","sim":"P3","nao":"P1"},' \
         '{"id":"P3","texto":"Salvar","quem":"Usuário","tipo":"atividade"}],"regras":"Senha forte."}\n```'
    e = F.estrutura_da_ia(js, "TI")
    ok(e and len(e["passos"]) == 3, "JSON da IA (mesmo com ```) vira estrutura")
    ok(e and e["passos"][1]["texto"] == "Senha confere?" and e["passos"][1]["nao"] == "P1", "decisão ganha '?' e volta ao passo 1")
    ok(F.estrutura_da_ia("não sei", "") is None and F.estrutura_da_ia('{"passos":[]}', "") is None, "resposta inválida é descartada")
    orig = F.chamar_ia
    F.chamar_ia = lambda t: "lixo"; os.environ["GEMINI_API_KEY"] = "x"
    e2 = F.estruturar("1. Abra.\n2. Feche.", "T", "TI")
    ok(e2["origem"] == "regras" and len(e2["passos"]) == 2, "IA falhou → cai para a leitura por regras")
    F.chamar_ia = lambda t: js
    ok(F.estruturar("qualquer texto livre", "", "TI")["origem"] in ("gemini", "ia"), "IA ok → usa a estrutura da IA")
    F.chamar_ia = orig; os.environ.pop("GEMINI_API_KEY", None)


def teste_montagem():
    print("Processo + fluxograma")
    e = F.interpretar(KB, area_padrao="CX")
    d = F.montar_dados(e, "PROC-007", "art1")
    fl = d["fluxo"]["tobe"]
    nomes = [r["nome"] for r in fl["raias"]]
    ok(nomes == ["CX", "PCL/Faturamento", "Fiscal"], "uma raia por 'quem faz', na ordem em que aparece")
    ok(fl["nos"][0]["tipo"] == "inicio" and fl["nos"][-1]["tipo"] == "fim", "tem início e fim")
    ok(len([n for n in fl["nos"] if n.get("passo")]) == len(d["tobe"]["passos"]), "cada passo da IT tem seu símbolo (amarrado)")
    xs = [n["x"] for n in fl["nos"]]
    ok(xs == sorted(xs), "símbolos da esquerda para a direita, na ordem da IT")
    dec = next(n for n in fl["nos"] if n["tipo"] == "decisao")
    saidas = {l["rotulo"]: l["para"] for l in fl["ligacoes"] if l["de"] == dec["id"]}
    alvo = {n["id"]: n["texto"] for n in fl["nos"]}
    ok(set(saidas) == {"Sim", "Não"}, "losango com saídas Sim e Não")
    ok(alvo.get(saidas.get("Sim")) == "Emitir a NF-e de entrada de devolução" and alvo.get(saidas.get("Não")) == "Atualizar o ERP com a nota que já existe",
       "Sim → etapa 6 · Não → volta à etapa 4")
    esp = d["amarracao"]["tobe"]["espelho"]
    ok(d["amarracao"]["tobe"]["ativo"] and len(esp["ordem"]) == len(d["tobe"]["passos"]), "espelho da amarração pronto (abre amarrado)")
    ok(all(n["texto"] == esp["nos"][n["id"]]["texto"] for n in fl["nos"] if n.get("passo")), "texto do símbolo = nome no fluxograma")
    ok("NUNCA faturar" in d["tobe"]["regras"], "regras gerais na IT (o agente continua sabendo)")
    ok(d["codigo"] == "PROC-007" and d["nome"].startswith("Devolução"), "código e nome do processo")


def teste_automatico():
    print("Automático")
    t = montar()
    art = {"titulo": "Como trocar a senha", "setor": "TI", "passos": ["Abra o Perfil.", "Clique em Senha.", "Digite a nova e salve."],
           "palavras": "senha", "ativo": True}
    # artigo antigo, já na base antes da v7.6
    BANCO.setdefault(A.COL_ART, {})["velho"] = {"titulo": "Como importar a carteira", "setor": "Logística",
                                               "passos": ["Clique em Importar.", "Selecione a planilha.", "Confira a foto do dia."], "ativo": True}
    r = t.post("/api/agente/artigos", json=art)
    ok(r.status_code == 200, "artigo criado na ⚙️")
    import time
    for _ in range(50):
        if any((p["dados"].get("nome") == "Como trocar a senha") for p in PROCESSOS):
            break
        time.sleep(0.05)
    novo = next((p for p in PROCESSOS if p["dados"].get("nome") == "Como trocar a senha"), None)
    ok(novo is not None, "artigo novo virou processo sozinho (sem clique)")
    ok(novo and len(novo["dados"]["fluxo"]["tobe"]["nos"]) == 5, "fluxograma com início + 3 passos + fim")
    aid = r.json()["id"]
    for _ in range(50):
        if (BANCO[A.COL_ART].get(aid) or {}).get("virou_processo"):
            break
        time.sleep(0.05)
    ok(BANCO[A.COL_ART][aid].get("virou_processo") == (novo or {}).get("id"), "artigo marcado como 'virou processo'")
    ok(any(k.startswith(A.PREFIXO_MAPA) for k in BANCO[A.COL_ART]), "o agente passa a responder pela IT do processo")
    res = F.converter_todos(usar_ia=False)
    ok(res["convertidos"] == 1 and any(p["dados"].get("nome") == "Como importar a carteira" for p in PROCESSOS),
       "artigo que já estava na base vira fluxograma no lote")
    n = len(PROCESSOS)
    F.converter_todos(usar_ia=False)
    ok(len(PROCESSOS) == n, "rodar de novo não duplica (idempotente)")
    # processo de mesmo nome com IT: só liga, não sobrescreve
    PROCESSOS.append({"id": "EXIST", "versao": 3, "dados": {"codigo": "PROC-001", "nome": "Como emitir boleto",
                     "tobe": {"passos": [{"id": "z", "descricao": "Passo que já existia"}]}}})
    BANCO[A.COL_ART]["b"] = {"titulo": "Como emitir boleto", "setor": "Financeiro", "passos": ["Abra.", "Emita."], "ativo": True}
    r2 = F.converter_artigo(dict(BANCO[A.COL_ART]["b"], id="b"), usar_ia=False)
    ok(r2["acao"] == "ligou" and PROCESSOS[-1]["dados"]["tobe"]["passos"][0]["descricao"] == "Passo que já existia",
       "processo de mesmo nome com IT: só liga, nada sobrescrito")
    ok(t.get("/api/agente/fluxo/status").status_code == 200, "status para quem tem a ⚙️")
    pv = t.post("/api/agente/fluxo/previa", json={"texto": KB, "usar_ia": False}).json()
    ok(len(pv["passos"]) == 8, "prévia mostra os passos sem gravar")


if __name__ == "__main__":
    teste_regras(); teste_ia(); teste_montagem(); teste_automatico()
    print("\n" + ("TUDO OK ✅" if not FALHAS else f"{len(FALHAS)} FALHA(S) ❌"))
    sys.exit(1 if FALHAS else 0)
