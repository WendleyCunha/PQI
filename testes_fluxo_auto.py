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


if __name__ == "__main__":
    teste_regras(); teste_ia(); teste_montagem(); teste_automatico(); teste_v77(); teste_v89_estoque(); teste_v94_caminhos()
    print("\n" + ("TUDO OK ✅" if not FALHAS else f"{len(FALHAS)} FALHA(S) ❌"))
    sys.exit(1 if FALHAS else 0)
