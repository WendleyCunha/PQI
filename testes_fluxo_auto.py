"""
testes_fluxo_auto.py — texto da base vira fluxograma (v7.6), SEM Firestore e SEM IA externa.

    python testes_fluxo_auto.py

Cobre: leitura por regras (Etapa N — título (Responsável), decisões Sim/Não, lista numerada, "?" vira losango),
regras gerais preservadas, IA (simulada) com JSON válido/inválido, montagem do processo (raias, início/fim,
ligações Sim/Não, espelho da amarração), artigo novo vira processo sozinho, artigo antigo convertido no lote,
processo de mesmo nome é ligado sem sobrescrever, e idempotência.
"""
import json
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
    F.chamar_ia = lambda t, *a, **k: "lixo"; os.environ["GEMINI_API_KEY"] = "x"
    try:
        F.estruturar("1. Abra.\n2. Feche.", "T", "TI"); falhou = False
    except F.IAFalhou:
        falhou = True
    ok(falhou, "[v9.6] IA configurada que falha: NÃO monta sem ela (não troca um fluxo bom por um pior) — avisa")
    os.environ.pop("GEMINI_API_KEY", None)
    ok(F.estruturar("1. Abra.\n2. Feche.", "T", "TI")["origem"] == "regras", "sem IA configurada: leitura por regras")
    os.environ["GEMINI_API_KEY"] = "x"
    F.chamar_ia = lambda t, *a, **k: js
    ok(F.estruturar("qualquer texto livre", "", "TI")["origem"] in ("gemini", "ia"), "IA ok → usa a estrutura da IA")
    F.chamar_ia = orig; os.environ.pop("GEMINI_API_KEY", None)


def teste_v94_caminhos():
    print("[v9.4] montagem: caminho principal reto, galhos abaixo, próximo da atividade, conectores e nº do formulário")
    E = {"titulo": "Eliminação", "area": "CX", "regras": "", "passos": [
        {"id": "P1", "texto": "Solicitar a eliminação", "quem": "Loja", "tipo": "atividade", "num": "1"},
        {"id": "P2", "texto": "Conferir a solicitação", "quem": "CX", "tipo": "atividade", "num": "2"},
        {"id": "D1", "texto": "Pedido confere?", "quem": "CX", "tipo": "decisao", "sim": "D2", "nao": "P7"},
        {"id": "D2", "texto": "Pedido faturado?", "quem": "CX", "tipo": "decisao", "sim": "X1", "nao": "P3"},
        {"id": "X1", "texto": "Aguardar o retorno ao CD", "quem": "CX", "tipo": "atividade", "proximo": "P3", "num": "3"},
        {"id": "P3", "texto": "Estornar o pedido", "quem": "CX", "tipo": "atividade", "num": "3"},
        {"id": "D3", "texto": "Retirada na loja?", "quem": "CX", "tipo": "decisao", "sim": "P4", "nao": "P7"},
        {"id": "P4", "texto": "Gerar a NCC", "quem": "CX", "tipo": "atividade", "proximo": "P7", "num": "4"},
        {"id": "D4", "texto": "Cliente desistiu?", "quem": "CX", "tipo": "decisao", "sim": "P6", "nao": "P7"},
        {"id": "P6", "texto": "Notificar o cliente", "quem": "CX", "tipo": "atividade", "proximo": "P7", "num": "6"},
        {"id": "P7", "texto": "Responder ao emissor", "quem": "CX", "tipo": "atividade", "num": "7"},
        {"id": "D5", "texto": "Eliminou o PV errado?", "quem": "CX", "tipo": "decisao", "sim": "X2", "nao": "FIM"},
        {"id": "X2", "texto": "Restaurar o pedido", "quem": "TI", "tipo": "atividade", "proximo": "P3"}]}
    for x in E["passos"]:
        x.setdefault("detalhe", "")
    e = F.normalizar(E, "CX")
    ok(e["passos"][7]["proximo"] == "P7" and e["passos"][4]["proximo"] == "P3", "atividade guarda para onde vai")
    d = F.montar_dados(e, "PROC-050")
    fl = d["fluxo"]["asis"]
    pas = {x["id"]: x for x in d["passos_real"]}
    no_p = {n["passo"]: n for n in fl["nos"] if n.get("passo")}
    rot = {x["rotulo"]: no_p[x["id"]] for x in d["passos_real"]}
    ok(all(x["num"] == y for x, y in zip(d["passos_real"], ["1", "2", "", "", "3", "3", "", "4", "", "6", "7", "", ""])), "nº do formulário guardado no passo")
    ok(rot["Aguardar o retorno ao CD"]["ry"] > rot["Estornar o pedido"]["ry"], "a exceção fica abaixo do caminho principal")
    ok(rot["Pedido faturado?"]["ry"] == rot["Estornar o pedido"]["ry"] - 17, "o caminho principal corre reto (decisão alinhada aos passos)")
    ida = {(l["de"], l["para"]) for l in fl["ligacoes"]}
    ok((rot["Gerar a NCC"]["id"], rot["Responder ao emissor"]["id"]) in ida, "o galho volta para onde a atividade diz (não para o próximo da lista)")
    ok((rot["Gerar a NCC"]["id"], rot["Cliente desistiu?"]["id"]) not in ida, "o galho não cai na decisão seguinte por engano")
    cons = [n for n in fl["nos"] if n["tipo"] == "conector"]
    ok(cons and len(cons) % 2 == 0 and all(sum(1 for m in cons if m["texto"] == c["texto"]) == 2 for c in cons), "linha que volta vira par de conectores com o mesmo número")
    restaurar = rot["Restaurar o pedido"]["id"]
    c1 = next(l["para"] for l in fl["ligacoes"] if l["de"] == restaurar)
    num = next(n["texto"] for n in cons if n["id"] == c1)
    c2 = next(n["id"] for n in cons if n["texto"] == num and n["id"] != c1)
    ok(next(l["para"] for l in fl["ligacoes"] if l["de"] == c2) == rot["Estornar o pedido"]["id"], "a restauração do TI volta para o estorno (conector)")
    ok(fl["nos"][0]["tipo"] == "inicio" and fl["nos"][-1]["tipo"] == "fim", "início primeiro, fim por último")


def teste_montagem():
    print("Processo + fluxograma")
    e = F.interpretar(KB, area_padrao="CX")
    d = F.montar_dados(e, "PROC-007", "art1")
    fl = d["fluxo"]["asis"]
    nomes = [r["nome"] for r in fl["raias"]]
    ok(nomes == ["CX", "PCL/Faturamento", "Fiscal"], "uma raia por 'quem faz', na ordem em que aparece")
    ok(fl["nos"][0]["tipo"] == "inicio" and fl["nos"][-1]["tipo"] == "fim", "tem início e fim")
    ok(fl.get("organizar") is True, "fluxograma novo sai marcado para o editor organizar as linhas (conectores + alinhamento)")
    ok(len([n for n in fl["nos"] if n.get("passo")]) == len(d["passos_real"]), "cada passo de hoje tem seu símbolo (amarrado)")
    ok(not d["tobe"]["passos"] and not d["fluxo"]["tobe"]["nos"], "TO BE fica livre para a Melhoria Contínua")
    ok(len(d["passos_it"]) == len(d["passos_real"]) and all(r["it_ref"] == i["id"] and r["aderencia"] == "Conforme"
       for r, i in zip(d["passos_real"], d["passos_it"])), "IT atual criada e cada passo de hoje ligado a ela (Conforme)")
    ok(d["it"]["codigo"] == "IT-PROC-007" and d["it"]["versao"] == "1", "IT automática: IT-<código>, revisão 1")
    xs = [n["x"] for n in fl["nos"]]
    ok(xs == sorted(xs), "símbolos da esquerda para a direita, na ordem da IT")
    dec = next(n for n in fl["nos"] if n["tipo"] == "decisao")
    saidas = {l["rotulo"]: l["para"] for l in fl["ligacoes"] if l["de"] == dec["id"]}
    alvo = {n["id"]: n["texto"] for n in fl["nos"]}
    # [v9.4] linha que volta para trás vira par de conectores: segue o par até o destino
    tipo = {n["id"]: n["tipo"] for n in fl["nos"]}
    def destino(i):
        if tipo.get(i) != "conector":
            return i
        par = next(n["id"] for n in fl["nos"] if n["tipo"] == "conector" and n["texto"] == alvo[i] and n["id"] != i)
        return next(l["para"] for l in fl["ligacoes"] if l["de"] == par)
    saidas = {k: destino(v) for k, v in saidas.items()}
    ok(set(saidas) == {"Sim", "Não"}, "losango com saídas Sim e Não")
    ok(alvo.get(saidas.get("Sim")) == "Emitir a NF-e de entrada de devolução" and alvo.get(saidas.get("Não")) == "Atualizar o ERP com a nota que já existe",
       "Sim → etapa 6 · Não → volta à etapa 4")
    ok(any(n["tipo"] == "conector" for n in fl["nos"]), "a volta à etapa 4 é feita por um par de conectores")
    esp = d["amarracao"]["asis"]["espelho"]
    ok(d["amarracao"]["asis"]["ativo"] and len(esp["ordem"]) == len(d["passos_real"]), "espelho da amarração pronto (abre amarrado)")
    ok(all(n["texto"] == esp["nos"][n["id"]]["texto"] for n in fl["nos"] if n.get("passo")), "texto do símbolo = nome no fluxograma")
    ok("NUNCA faturar" in d["it"]["regras"], "regras gerais na IT (o agente continua sabendo)")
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
    ok(novo and len(novo["dados"]["fluxo"]["asis"]["nos"]) == 5, "fluxograma (como é hoje) com início + 3 passos + fim")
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
    BANCO[A.COL_ART]["b"] = {"titulo": "Como emitir boleto", "setor": "Financeiro", "passos": ["Abra.", "Emita.", "Envie."], "ativo": True}
    r2 = F.converter_artigo(dict(BANCO[A.COL_ART]["b"], id="b"), usar_ia=False)
    ok(r2["acao"] == "ligou" and PROCESSOS[-1]["dados"]["tobe"]["passos"][0]["descricao"] == "Passo que já existia",
       "processo de mesmo nome com IT: só liga, nada sobrescrito")
    ok(t.get("/api/agente/fluxo/status").status_code == 200, "status para quem tem a ⚙️")
    pv = t.post("/api/agente/fluxo/previa", json={"texto": KB, "usar_ia": False}).json()
    ok(len(pv["passos"]) == 8, "prévia mostra os passos sem gravar")


def esperar(cond, n=80):
    import time
    for _ in range(n):
        if cond():
            return True
        time.sleep(0.05)
    return False


def teste_v77():
    print("v7.7 — AS IS, setor dono, refazer, excluir, pendência ao dono")
    t = montar()
    # pergunta/definição curta não vira processo
    r = t.post("/api/agente/artigos", json={"titulo": "O que é troca em empenho", "passos": ["É quando o pedido troca de empenho."], "ativo": True})
    ok(r.status_code == 200, "artigo curto salvo")
    import time; time.sleep(0.3)
    ok(not PROCESSOS, "pergunta/definição curta NÃO vira processo (fica só no agente)")
    ok(F.nao_vira_fluxo({"titulo": "x", "passos": ["a", "b", "c"], "fluxo": False}), "artigo marcado para não virar fluxo")
    # setores: raia = setor do organograma
    org = [("Logística", ["Expedição", "Estoque"]), ("CX", ["N1"]), ("TI", [])]
    ok(F.setor_de("Expedição", org) == "Logística" and F.setor_de("Analista de logistica", org) == "Logística"
       and F.setor_de("Fiscal", org) == "Fiscal", "subsetor/função vira o setor; setor de fora do organograma fica")
    # processo completo
    texto = KB.split("\n")
    r = t.post("/api/agente/artigos", json={"titulo": "Magalu Full", "setor": "CX", "passos": texto, "ativo": True})
    aid = r.json()["id"]
    ok(esperar(lambda: any(p["dados"].get("nome") == "Magalu Full" for p in PROCESSOS)), "artigo completo virou processo")
    reg = next(p for p in PROCESSOS if p["dados"].get("nome") == "Magalu Full")
    d = reg["dados"]
    raias = [x["nome"] for x in d["fluxo"]["asis"]["raias"]]
    ok("Fiscal" in raias and "CX" in raias, "passo do Fiscal fica na raia do Fiscal; o resto na do setor dono")
    ok(d["area"] == "CX" and d["it"]["versao"] == "1", "setor dono = setor do artigo; IT rev. 1")
    # troca do setor dono à mão (CX → Marketplace)
    d2 = __import__("json").loads(__import__("json").dumps(d)); d2["area"] = "Marketplace"
    F.trocar_raia(d2, "CX", "Marketplace"); salvar_proc(reg["id"], d2, None, "x")
    ok("Marketplace" in [x["nome"] for x in d2["fluxo"]["asis"]["raias"]] and "CX" not in [x["nome"] for x in d2["fluxo"]["asis"]["raias"]],
       "trocar o setor dono renomeia a raia dele")
    # editar o artigo → tudo se refaz, mantendo o setor dono
    art = BANCO[A.COL_ART][aid]
    novo_txt = [l.replace("Importar o XML com a mesma chave.", "Importar o XML pelo monitor fiscal.") for l in art["passos"]]
    r = t.put(f"/api/agente/artigos/{aid}", json={"titulo": "Magalu Full", "setor": "CX", "passos": novo_txt, "ativo": False, "fluxo": True})
    ok(r.status_code == 200, "texto de origem editado na ⚙️ (mesmo desativado)")
    ok(esperar(lambda: next(p for p in PROCESSOS if p["id"] == reg["id"])["dados"]["it"]["versao"] == "2"), "IT ganhou a revisão 2 sozinha")
    d3 = next(p for p in PROCESSOS if p["id"] == reg["id"])["dados"]
    ok(any("monitor fiscal" in x["descricao"] for x in d3["passos_it"]) and any("monitor fiscal" in x["descricao"] for x in d3["passos_real"]),
       "IT e 'como é feito hoje' refeitos com o texto novo")
    ok(d3["area"] == "Marketplace" and "Marketplace" in [x["nome"] for x in d3["fluxo"]["asis"]["raias"]],
       "refazer mantém o setor dono trocado à mão (e a raia dele)")
    ok(len([n for n in d3["fluxo"]["asis"]["nos"] if n.get("passo")]) == len(d3["passos_real"]), "fluxograma refeito e amarrado")
    # ajuste DE→PARA numa resposta do processo → corrige o texto de origem e refaz
    mapa_id = A.PREFIXO_MAPA + reg["id"]
    ok(BANCO[A.COL_ART][mapa_id]["origem"].get("fonte_artigo_id") == aid, "o artigo da IT sabe qual texto o gerou")
    r = t.post("/api/agente/ajustar", json={"artigo_id": mapa_id, "de": "CFOP 1.202 ou 2.202", "para": "CFOP 1.202 (SP) ou 2.202 (fora de SP)"})
    ok(r.status_code == 200 and "refeito" in r.json().get("onde", ""), "ajuste na resposta corrige o texto e refaz o processo")
    d4 = next(p for p in PROCESSOS if p["id"] == reg["id"])["dados"]
    ok(d4["it"]["versao"] == "3" and any("fora de SP" in x["descricao"] for x in d4["passos_it"]), "ajuste chegou na IT (rev. 3)")
    # excluir o processo → artigo volta a responder e não vira fluxo de novo
    A.remover_processo(reg["id"]); PROCESSOS[:] = [p for p in PROCESSOS if p["id"] != reg["id"]]
    a5 = BANCO[A.COL_ART][aid]
    ok(a5.get("ativo") and a5.get("sem_fluxo") and not a5.get("virou_processo"), "processo excluído: o texto volta a responder no agente")
    n = len(PROCESSOS); F.converter_todos(usar_ia=False); F.converter_artigo(dict(a5, id=aid), usar_ia=False)
    ok(len(PROCESSOS) == n, "e não vira processo de novo sozinho")
    # migração v7.6 (só TO BE) → AS IS
    velho = F.montar_dados(F.interpretar(KB, area_padrao="CX"), "PROC-050", "zz")
    v76 = {**velho, "passos_it": [], "passos_real": [], "tobe": {"passos": velho["passos_real"], "regras": "R"},
           "fluxo": {"tobe": velho["fluxo"]["asis"], "asis": {"raias": [], "nos": [], "ligacoes": []}}}
    PROCESSOS.append({"id": "V76", "versao": 1, "dados": v76})
    ok(F.migrar_tobe_para_asis() == 1, "processo da v7.6 migrado")
    dm = next(p for p in PROCESSOS if p["id"] == "V76")["dados"]
    ok(len(dm["passos_real"]) == len(velho["passos_real"]) and dm["fluxo"]["asis"]["nos"] and not dm["fluxo"]["tobe"]["nos"]
       and {n["passo"] for n in dm["fluxo"]["asis"]["nos"] if n.get("passo")} == {x["id"] for x in dm["passos_real"]},
       "passou para o AS IS amarrado, com IT atual")
    ok(F.migrar_tobe_para_asis() == 0, "migração não repete")


def teste_v89_estoque():
    print("\n[v8.9] levantamento: efeito no estoque por passo + lacunas")
    e = F.interpretar("1. Atender a SSAC no Call Center (CX)\n2. Gerar novo pedido com os itens (CX)\n"
                      "3. Remover o documento de saída do doador (CX)\n4. Cancelar o pedido antigo (CX)")
    ok([p["estoque"] for p in e["passos"]] == ["", "consome", "transfere", "libera"], "sem IA: palavras dão o efeito no estoque")
    ok(len(e["levantamento"]["lacunas"]) >= 5, "sem IA: perguntas padrão do levantamento")
    r = ('{"titulo":"T","passos":[{"id":"P1","texto":"Atender SSAC","quem":"CX","estoque":"Libera","registro":"SSAC"},'
         '{"id":"P2","texto":"Gerar pedido","quem":"CX","estoque":"qualquer"}],'
         '"levantamento":{"gatilho":"retorno","lacunas":["a?",""],"excecoes":[{"situacao":"s","o_que_faz":"f"},"solta"]}}')
    e = F.estrutura_da_ia(r)
    ok(e["passos"][0]["estoque"] == "libera" and e["passos"][1]["estoque"] == "", "IA: efeito normalizado (inválido vira vazio)")
    ok(e["levantamento"]["lacunas"] == ["a?"] and len(e["levantamento"]["excecoes"]) == 2, "IA: levantamento validado")
    d = F.montar_dados(e, "PROC-9")
    ok(d["passos_real"][0]["estoque"] == "libera" and d["passos_real"][0]["registro"] == "SSAC" and d["levantamento"]["gatilho"] == "retorno",
       "processo guarda estoque, registro e levantamento")
    alvo = {"nome": "T", "area": "CX", "it": {}, "fluxo": {}}
    F._aplicar_gerado(alvo, d)
    ok(alvo["levantamento"]["lacunas"] == ["a?"] and alvo["gatilho"] == "retorno", "refazer leva o levantamento e preenche o gatilho vazio")


FORM = """3. Identificação do processo
Campo | Resposta
Nome do processo (como o time chama) | TROCA SIMPLES
4. Início, fim e escopo
Pergunta | Resposta
O que faz o processo começar? (gatilho) | Pedido de troca do cliente.
Quem pede ou origina? (cliente, loja, outra área) | Cliente, pelo WhatsApp.
5. Passo a passo
Nº | O que é feito (verbo + objeto) | Quem faz | Sistema / ferramenta | Tem decisão? Pergunta e critério | Vai para (nº) | Segue outro processo? Qual? | Onde fica registrado | Mexe em estoque ou reserva? Como?
1 | Receber a solicitação | Time CX | Portal | Não. |  |  | Chamado | Não.
2 | Conferir o pedido | Time CX | ERP | Sim: o pedido confere? | Sim → 3 / Não → 4 |  | Chamado | Não.
3 | Lançar a troca | Time CX | ERP | Não. | Fim |  | ERP | Sim: usa saldo do armazém 01.
4 | Avisar o cliente | Time CX | WhatsApp | Não. | Fim |  | WhatsApp | Não.
6. Decisões e exceções
Situação ou exceção | O que é feito | Quem decide | Critério usado | Precisa de aprovação? De quem? | Volta para o passo nº
Produto de medida especial. | Não há troca. | Atendente | Contrato | Não. | Fim
7. Impacto em estoque e reserva
Pergunta | Resposta
O sistema é atualizado ao mesmo tempo que o movimento físico? | Não sei.
8. Volume e frequência
Pergunta | Resposta
Quantas vezes o processo acontece por semana ou por mês? | 40 por mês."""


def teste_v95_montagem():
    print("[v9.5] montagem robusta: formulário lido, IA só desenha o caminho, PQI confere e pede correção")
    import formulario as FO
    f = FO.ler_estrutura(FORM)
    ok(f and [x["num"] for x in f["passos"]] == ["1", "2", "3", "4"] and f["passos"][1]["vai"] == "Sim → 3 / Não → 4"
       and len(f["excecoes"]) == 1 and f["excecoes"][0]["volta"] == "Fim", "formulário lido em partes (passos, 'Vai para', exceções)")
    ok(FO.ler_estrutura("1. Abra a tela\n2. Feche") is None, "texto livre não é tratado como formulário")
    ok("I1 = início" in FO.indice(f) and "L2 = passo nº 2: Conferir o pedido" in FO.indice(f) and "E1 = exceção: Produto de medida especial." in FO.indice(f),
       "índice L#/E#/I1 para a IA citar a origem de cada símbolo")
    # sem IA: as colunas do formulário já viram o caminho
    e = F.do_formulario(f, FORM, "CX")
    tx_ = {p["id"]: p for p in e["passos"]}
    ok(tx_["D2"]["texto"] == "o pedido confere?" and tx_["D2"]["sim"] == "L3" and tx_["D2"]["nao"] == "L4" and tx_["L3"]["proximo"] == "FIM",
       "sem IA: decisão e 'Vai para' do formulário montam o caminho")
    v = F.validar_estrutura(e, f)
    ok(any("Produto de medida especial" in m for m in v["erros"]), "sem IA: exceção sem lugar no caminho vira pendência (não some)")
    ok("Passo 3 do formulário: Lançar a troca" in tx_["L3"]["detalhe"] and tx_["L3"]["estoque"] == "consome" and tx_["L3"]["sistema"] == "ERP",
       "as palavras do formulário entram no passo (detalhe literal, sistema, estoque)")
    ok("Pedido de troca do cliente" in e["levantamento"]["gatilho"] and any("não sei" in x.lower() for x in e["levantamento"]["lacunas"])
       and "40 por mês" in e["levantamento"]["volume"], "levantamento sai do formulário (início, volume, 'não sei' vira dúvida)")
    ok("5. Passo a passo" not in e["regras"] and "TROCA SIMPLES" in e["regras"] and "40 por mês" in e["regras"], "regras da IT = o formulário inteiro (menos a tabela de passos)")
    # IA: 1ª resposta ruim (passo solto, passo inventado, exceção esquecida) → PQI pede correção → 2ª resposta boa
    ruim = {"passos": [{"id": "P1", "texto": "Receber a solicitação", "tipo": "atividade", "quem": "CX", "refs": ["L1"]},
                       {"id": "P2", "texto": "Conferir o pedido", "tipo": "atividade", "quem": "CX", "refs": ["L2"]},
                       {"id": "P3", "texto": "Lançar a troca", "tipo": "atividade", "quem": "CX", "refs": ["L3"], "proximo": "P9"},
                       {"id": "P4", "texto": "Avisar o cliente", "tipo": "atividade", "quem": "CX", "refs": ["L4"], "proximo": "P9"},
                       {"id": "P9", "texto": "Finalizar processo", "tipo": "atividade", "quem": "CX", "proximo": "FIM"}]}
    bom = {"passos": [{"id": "P0", "texto": "Enviar o pedido de troca", "tipo": "atividade", "quem": "Cliente", "refs": ["I1"]},
                      {"id": "P1", "texto": "Receber a solicitação", "tipo": "atividade", "quem": "CX", "refs": ["L1"]},
                      {"id": "M1", "texto": "Produto de medida especial?", "tipo": "decisao", "quem": "CX", "sim": "X1", "nao": "P2", "refs": ["E1"]},
                      {"id": "X1", "texto": "Informar que não há troca", "tipo": "atividade", "quem": "CX", "proximo": "FIM", "refs": ["E1"]},
                      {"id": "P2", "texto": "Conferir o pedido", "tipo": "atividade", "quem": "CX", "refs": ["L2"]},
                      {"id": "D2", "texto": "O pedido confere?", "tipo": "decisao", "quem": "CX", "sim": "P3", "nao": "P4", "refs": ["L2"]},
                      {"id": "P3", "texto": "Lançar a troca", "tipo": "atividade", "quem": "CX", "refs": ["L3"], "proximo": "FIM"},
                      {"id": "P4", "texto": "Avisar o cliente", "tipo": "atividade", "quem": "CX", "refs": ["L4"], "proximo": "FIM"}]}
    pedidos = []
    def falsa(texto, instrucao=""):
        pedidos.append((texto, instrucao))
        return json.dumps(ruim if len(pedidos) == 1 else bom)
    orig = (F.chamar_ia, F.gemini_ligado, F.setores_da_empresa)
    F.chamar_ia, F.gemini_ligado, F.setores_da_empresa = falsa, (lambda: True), (lambda: [])
    try:
        e = F.estruturar(FORM, "Troca simples", "CX")
    finally:
        F.chamar_ia, F.gemini_ligado, F.setores_da_empresa = orig
    ok(len(pedidos) == 2 and "ÍNDICE DO FORMULÁRIO" in pedidos[0][0] and "Pense com calma" in pedidos[0][1], "1º pedido: índice + formulário, com a instrução de desenhar o caminho")
    probs = pedidos[1][0].split("PROBLEMAS A CORRIGIR:")[1]
    ok("CORREÇÃO" in pedidos[1][1] and "Finalizar processo" in probs and "(E1) não aparece" in probs and "vai para Sim → 3 / Não → 4" in probs,
       "a conferência achou: passo inventado, exceção esquecida e 'Vai para' desrespeitado — e pediu correção")
    ok(e["montagem"]["rodadas"] == 1 and e["montagem"]["pendencias"] == [] and len(e["passos"]) == 8, "a versão corrigida foi a usada (sem pendência)")
    d = F.montar_dados(e, "PROC-090")
    ok(d["montagem"]["assinatura"] == F.assinatura(d["passos_real"]) and d["montagem"]["formulario"], "montagem guardada no processo, com a assinatura do passo a passo")
    ok([x["num"] for x in d["passos_real"] if x["rotulo"] == "Lançar a troca"] == ["3"], "nº do formulário vem da linha citada")
    # IA que não corrige: o que sobrar vira pendência (nada é escondido)
    pedidos.clear()
    F.chamar_ia, F.gemini_ligado, F.setores_da_empresa = (lambda t, i="": (pedidos.append(1), json.dumps(ruim))[1]), (lambda: True), (lambda: [])
    try:
        e = F.estruturar(FORM, "Troca simples", "CX")
    finally:
        F.chamar_ia, F.gemini_ligado, F.setores_da_empresa = orig
    ok(len(pedidos) == 1 + F.RODADAS_CORRECAO and e["montagem"]["pendencias"] and any("Finalizar" in m for m in e["montagem"]["pendencias"]),
       "IA não corrigiu em 2 tentativas: os problemas ficam como pendência da montagem")
    # texto livre: mesma conferência
    livre = {"passos": [{"id": "A", "texto": "Abrir a tela", "tipo": "atividade"}, {"id": "B", "texto": "Fechar a tela", "tipo": "atividade", "proximo": "FIM"},
                        {"id": "C", "texto": "Conferir sobra", "tipo": "atividade", "proximo": "FIM"}]}
    e = F.estrutura_da_ia(json.dumps(livre))
    ok(any("Conferir sobra" in m and "não é alcançado" in m for m in F.validar_estrutura(e)["erros"]), "texto livre: passo solto também é apontado")
    e = F.estrutura_da_ia(json.dumps({"passos": [{"id": "A", "texto": "Abrir", "tipo": "atividade", "proximo": "ZZ"}, {"id": "B", "texto": "Fechar", "tipo": "atividade"}]}))
    ok(any("ZZ" in m for m in F.validar_estrutura(e)["erros"]), "alvo que não existe é apontado (não some calado)")
    # Groq: modo JSON recusado → tenta de novo sem ele; nada de IA → None
    import urllib.error, io as _io
    chamadas = []
    def http(url, corpo, cab, timeout=40):
        chamadas.append(corpo)
        if "response_format" in corpo:
            raise urllib.error.HTTPError(url, 400, "json", {}, _io.BytesIO(b"json mode"))
        return {"choices": [{"message": {"content": "{\"passos\": []}"}}]}
    orig2 = (A._http_json, A.provedor, os.environ.get("GROQ_API_KEY"))
    A._http_json, A.provedor = http, (lambda: "groq"); os.environ["GROQ_API_KEY"] = "x"
    try:
        r = F._groq_fluxo("instr", "texto")
    finally:
        A._http_json, A.provedor = orig2[0], orig2[1]
        os.environ.pop("GROQ_API_KEY", None)
    ok(r == '{"passos": []}' and len(chamadas) == 2 and chamadas[1]["reasoning_effort"] == "high" and chamadas[0]["max_tokens"] >= 16000 and "response_format" not in chamadas[-1],
       "Groq na montagem: raciocínio alto e resposta longa; se o modo JSON é recusado, tenta sem ele")
    chamadas.clear()
    def http2(url, corpo, cab, timeout=40):
        chamadas.append(corpo)
        if corpo["max_tokens"] > 9000:
            raise urllib.error.HTTPError(url, 413, "grande", {}, _io.BytesIO(f"Request too large: Limit 14000, Requested {corpo['max_tokens'] + 5000}".encode()))
        return {"choices": [{"message": {"content": "ok"}}]}
    A._http_json, A.provedor = http2, (lambda: "groq"); os.environ["GROQ_API_KEY"] = "x"
    try:
        r = F._groq_fluxo("instr", "texto")
    finally:
        A._http_json, A.provedor = orig2[0], orig2[1]
        os.environ.pop("GROQ_API_KEY", None)
    ok(r == "ok" and chamadas[1]["max_tokens"] == 8700 and chamadas[1]["reasoning_effort"] == "medium",
       "pedido maior que o limite do plano: ajusta o tamanho da resposta pelo limite informado e tenta de novo")


def teste_v97_ordem():
    print("[v9.7] condição antes da ação, etiqueta só com número, processo do catálogo")
    import formulario as FO
    form_txt = """5. Passo a passo
Nº | O que é feito (verbo + objeto) | Quem faz | Sistema / ferramenta | Tem decisão? Qual critério? | Onde fica registrado
1 | Gerar o novo pedido | CX | ERP | Não. | ERP
2 | Fazer a troca de empenho | CX | ERP | Sim: só quando o pedido perde o empenho. | ERP
3 | Agendar a entrega | CX | ERP | Não. | ERP"""
    f = FO.ler_estrutura(form_txt)
    errado = F.normalizar({"passos": [
        {"id": "P1", "texto": "Gerar o novo pedido", "tipo": "atividade", "quem": "CX", "refs": ["L1"], "num": "I1"},
        {"id": "P2", "texto": "Fazer a troca de empenho", "tipo": "atividade", "quem": "CX", "refs": ["L2"], "num": "E3"},
        {"id": "D1", "texto": "Pedido perdeu o empenho?", "tipo": "decisao", "quem": "CX", "sim": "P3", "nao": "P3", "refs": ["L2"]},
        {"id": "P3", "texto": "Agendar a entrega", "tipo": "atividade", "quem": "CX", "refs": ["L3"], "proximo": "FIM"}]}, "CX")
    v = F.validar_estrutura(errado, f)
    ok(any("só acontece às vezes" in m and "passo 2" in m for m in v["erros"]), "ação feita ANTES da decisão que a condiciona é apontada (como no PROC-028)")
    certo = F.normalizar({"passos": [
        {"id": "P1", "texto": "Gerar o novo pedido", "tipo": "atividade", "quem": "CX", "refs": ["L1"]},
        {"id": "D1", "texto": "Pedido perdeu o empenho?", "tipo": "decisao", "quem": "CX", "sim": "P2", "nao": "P3", "refs": ["L2"]},
        {"id": "P2", "texto": "Fazer a troca de empenho", "tipo": "atividade", "quem": "CX", "refs": ["L2"]},
        {"id": "P3", "texto": "Agendar a entrega", "tipo": "atividade", "quem": "CX", "refs": ["L3"], "proximo": "FIM"}]}, "CX")
    ok(not F.validar_estrutura(certo, f)["erros"], "decisão antes da ação: sem erro")
    e = F._com_formulario(errado, f, form_txt)
    ok([p["num"] for p in e["passos"]] == ["1", "2", "", "3"], "etiqueta só com o nº do passo (nada de I1/E3)")
    orig = A.H.get("processos")
    A.H["processos"] = lambda: [{"id": "X20", "dados": {"codigo": "PROC-020", "nome": "Alteração de Pedido"}}]
    try:
        cat = F.catalogo()
        ctx = F._contexto([], "CX", cat)
        e = F.normalizar({"passos": [{"id": "P1", "texto": "Receber o chamado", "tipo": "atividade", "quem": "CX", "detalhe": ""},
                                     {"id": "P2", "texto": "Executar processo de Alteração de Pedido (PROC-020)", "tipo": "predefinido", "quem": "CX", "proximo": "FIM", "detalhe": ""}]}, "CX")
        e["catalogo"] = {c: i for i, c, _ in cat}
        d = F.montar_dados(e, "PROC-099")
    finally:
        if orig:
            A.H["processos"] = orig
        else:
            A.H.pop("processos", None)
    ok("CATÁLOGO" in ctx and "PROC-020 · Alteração de Pedido" in ctx, "a IA recebe o catálogo dos processos que já existem")
    sub = [n for n in d["fluxo"]["asis"]["nos"] if n["tipo"] == "subprocesso"]
    ok(sub and sub[0].get("proc") == "X20", "processo pré-definido já ligado ao PROC-020 (botão Abrir este processo)")


if __name__ == "__main__":
    teste_regras(); teste_ia(); teste_montagem(); teste_automatico(); teste_v77(); teste_v89_estoque(); teste_v94_caminhos(); teste_v95_montagem(); teste_v97_ordem()
    print("\n" + ("TUDO OK ✅" if not FALHAS else f"{len(FALHAS)} FALHA(S) ❌"))
    sys.exit(1 if FALHAS else 0)
