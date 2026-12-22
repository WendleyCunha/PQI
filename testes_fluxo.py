"""
testes_fluxo.py — Fluxo interno v8 (fluxo.py), SEM Firestore e SEM IA externa (IA simulada).

    python testes_fluxo.py

Cobre: base única (setores, pessoas, atividades ligadas a processos), processo novo com texto (atividade criada,
passos, IT, fluxograma em raias), editar dados (setor dono → raia), corrigir o texto (refaz, nova revisão),
atividades com pessoas (renomear leva o processo junto), reunião → IA propõe ajuste e processo novo →
dono aprova → administrador aplica, e excluir processo (com a atividade).
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.pop("AGENTE_IA", None)
os.environ.pop("GEMINI_API_KEY", None)
os.environ["FLUXO_AUTO"] = "0"

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import agente as A  # noqa: E402
import fluxo as FL  # noqa: E402
import fluxo_auto as F  # noqa: E402

FALHAS = []
BANCO: dict = {}
PROCS: list = []
INV: dict = {}
USUARIO = {"email": "adm@ks", "nome": "Adm", "papel": "admin"}
SETORES = [{"id": "cx", "dados": {"nome": "CX", "subsetores": ["N1"], "pessoas": [
              {"id": "p1", "nome": "Ana Lima", "cargo": "Analista", "subsetor": "N1", "email": "ana@ks"},
              {"id": "p2", "nome": "Beto Reis", "cargo": "Coordenador", "email": "beto@ks"}]}},
           {"id": "fis", "dados": {"nome": "Fiscal", "pessoas": [{"id": "p3", "nome": "Caio Dias", "cargo": "Analista fiscal", "email": "caio@ks"}]}},
           {"id": "mkt", "dados": {"nome": "Marketplace", "pessoas": []}}]


def ok(cond, txt):
    print(("  ✔ " if cond else "  ✘ ") + txt)
    if not cond:
        FALHAS.append(txt)


def salvar(pid, dados, versao, usuario):
    for i, r in enumerate(PROCS):
        if r["id"] == pid:
            if versao is not None and versao != r["versao"]:
                return "conflito", r
            PROCS[i] = {**r, "dados": json.loads(json.dumps(dados)), "versao": r["versao"] + 1}
            return "ok", PROCS[i]
    return "nao_existe", None


def criar(dados, usuario, email=None):
    n = max([int(r["id"][1:]) for r in PROCS if str(r["id"])[1:].isdigit()] + [len(PROCS)]) + 1   # id único mesmo depois de excluir
    reg = {"id": f"P{n}", "versao": 1, "dados": json.loads(json.dumps(dados))}
    PROCS.append(reg)
    return reg


def excluir(pid, usuario):
    n = len(PROCS)
    PROCS[:] = [p for p in PROCS if p["id"] != pid]
    return len(PROCS) != n


def montar():
    BANCO.clear(); PROCS.clear(); INV.clear()
    A.P.update(listar=lambda col: [dict(v, id=k) for k, v in BANCO.get(col, {}).items()],
               ler=lambda col, i: (dict(BANCO[col][i], id=i) if i in BANCO.get(col, {}) else None),
               gravar=lambda col, i, d: BANCO.setdefault(col, {}).__setitem__(i, {k: v for k, v in d.items() if k != "id"}),
               desde=lambda col, campo, de: [])
    A.esquecer_cache()
    app = FastAPI()
    usuario = lambda request: dict(USUARIO)   # noqa: E731
    A.ligar(app, usuario_atual=usuario, nome_perfil=lambda u: "Administrador", setores=lambda: SETORES,
            usuarios=lambda: {"ana@ks": {"ativo": True}, "beto@ks": {"ativo": True}, "caio@ks": {"ativo": True}},
            processos=lambda: list(PROCS), criar_processo=criar, salvar_processo=salvar)
    F.ligar(app, automatico=False)
    FL.ligar(app, usuario_atual=usuario, setores_do=lambda u: SETORES,
             inventario_ler=lambda dep, sec: json.loads(json.dumps(INV.get(dep, []))),
             inventario_salvar=lambda dep, sec, dados, quem: INV.__setitem__(dep, json.loads(json.dumps(dados))),
             processos=lambda: list(PROCS), criar_processo=criar, salvar_processo=salvar, excluir_processo=excluir,
             nome=lambda request: "Adm", nivel_aba=lambda request, mod, aba: 3)
    return TestClient(app)


TEXTO = """1. Receber a solicitação de troca de empenho do cliente (CX)
2. Conferir o pedido e o empenho atual no Protheus (CX)
3. Verificar a nota fiscal do pedido (Fiscal)
4. A nota está correta? Sim → 5 / Não → 3
5. Trocar o empenho e avisar o cliente (CX)

Regras: nunca trocar empenho de pedido já faturado."""


def esperar_job(t, job, limite=5.0):
    """[v9.6] a montagem roda em segundo plano: espera terminar."""
    import time as _t
    fim = _t.time() + limite
    while job and _t.time() < fim:
        st = t.get(f"/api/fluxo/montagem/{job['id']}").json()
        if st.get("status") != "rodando":
            return st
        _t.sleep(0.05)
    return None


def teste_processos(t):
    print("Processos")
    INV["cx"] = [{"atividade": "Atender o cliente", "subsetor": "N1", "executores": "Ana Lima"}]
    b = t.get("/api/fluxo/base").json()
    ok([s["nome"] for s in b["setores"]] == ["CX", "Fiscal", "Marketplace"] and b["eu"]["admin"], "base: áreas, pessoas e eu")
    ok(b["atividades"]["cx"][0]["pessoas"] == ["Ana Lima"], "atividade com as pessoas ligadas")
    r = t.post("/api/fluxo/processos?esperar=1", json={"nome": "Troca de empenho", "dep": "cx", "dono": "Beto Reis", "texto": TEXTO})
    ok(r.status_code == 200, f"processo novo com texto ({r.status_code} {r.text[:120]})")
    p = r.json()
    ok(p["passos"] == 5 and p["fluxo_nos"] >= 7 and p["it"]["codigo"].startswith("IT-PROC-") and p["it"]["versao"] == "1",
       "o texto virou passos, IT rev. 1 e fluxograma")
    ok(set(p["raias"]) == {"CX", "Fiscal"}, "passo do Fiscal na raia do Fiscal")
    ok(p["dono"] == "Beto Reis" and p["area"] == "CX" and p["auto"], "setor dono e responsável gravados; gerado do texto")
    b = t.get("/api/fluxo/base").json()
    at = next((a for a in b["atividades"]["cx"] if a["atividade"] == "Troca de empenho"), None)
    ok(at and at["processo_id"] == p["id"], "o processo entrou na lista de atividades da área (amarrado)")
    ok(t.post("/api/fluxo/processos", json={"nome": "Troca de empenho", "dep": "cx", "texto": TEXTO}).status_code == 409, "nome repetido recusado")
    fi = t.get(f"/api/fluxo/processos/{p['id']}").json()
    ok([l for l in fi["texto"].splitlines() if l.strip()] == [l for l in TEXTO.splitlines() if l.strip()] and fi["texto_de"] == "fonte" and "Receber a solicitação" in fi["texto_passos"]
       and not fi["editado_a_mao"] and fi["montagem"] is not None, "[v9.5] ficha mostra o texto ORIGINAL (refazer parte dele), não o resumo da IA")
    ok(len(fi["passos_it"]) == 5 and "nunca trocar" in (fi["it_dados"]["regras"] + json.dumps(fi["passos_it"], ensure_ascii=False)),
       "ficha: texto, IT (as regras não se perdem)")
    # [v8.2] Como é hoje: detalhe de um passo salvo sozinho; o nome muda o símbolo do fluxograma junto
    x0 = fi["passos_real"][0]
    r = t.put(f"/api/fluxo/processos/{p['id']}/passos/{x0['id']}", json={"descricao": "Receber a solicitação pelo WhatsApp e conferir o pedido", "rotulo": "Receber pedido"})
    reg = next(x for x in PROCS if x["id"] == p["id"])
    no = next((n for n in reg["dados"]["fluxo"]["asis"]["nos"] if n.get("passo") == x0["id"]), None)
    ok(r.status_code == 200 and r.json()["passo"]["rotulo"] == "Receber pedido" and no and no["texto"] == "Receber pedido",
       "passo editado: detalhe salvo e o símbolo amarrado mudou de nome junto")
    fi2 = t.get(f"/api/fluxo/processos/{p['id']}").json()
    ok([l for l in fi2["texto"].splitlines() if l.strip()] == [l for l in TEXTO.splitlines() if l.strip()] and fi2["editado_a_mao"] and "pelo WhatsApp" in fi2["texto_passos"],
       "[v9.5] passo ajustado à mão: o texto original continua, a ficha avisa e oferece o passo a passo de hoje")
    ok(t.put(f"/api/fluxo/processos/{p['id']}/passos/nao-existe", json={"descricao": "x"}).status_code == 404, "passo que não existe: 404")
    # [v8.35] o fluxograma grava por /api/mapa (fora daqui): a próxima gravação do Fluxo interno NÃO pode voltar a cópia velha
    t.get("/api/fluxo/base")   # deixa a cópia na memória
    i = next(k for k, r in enumerate(PROCS) if r["id"] == p["id"])
    d = json.loads(json.dumps(PROCS[i]["dados"])); d["marca_fluxograma"] = "ajuste feito no fluxograma"
    PROCS[i] = {**PROCS[i], "dados": d, "versao": PROCS[i]["versao"] + 1}
    r = t.put(f"/api/fluxo/processos/{p['id']}", json={"objetivo": "teste do fluxograma"})
    reg = next(r2 for r2 in PROCS if r2["id"] == p["id"])
    ok(r.status_code == 200 and reg["dados"].get("marca_fluxograma") == "ajuste feito no fluxograma" and reg["dados"].get("objetivo") == "teste do fluxograma",
       "ajuste do fluxograma não some quando outra parte do processo é gravada")
    # corrigir o texto → refaz
    r = t.put(f"/api/fluxo/processos/{p['id']}/texto?esperar=1", json={"texto": TEXTO.replace("5. Trocar", "5. Registrar o motivo da troca (CX)\n6. Trocar"), "motivo": "teste"})
    ok(r.status_code == 200 and r.json()["passos"] == 6 and r.json()["it"]["versao"] == "2", "corrigiu o texto → 6 passos, IT rev. 2")
    # setor dono → Marketplace (raia acompanha)
    r = t.put(f"/api/fluxo/processos/{p['id']}", json={"dep": "mkt"})
    ok(r.status_code == 200 and r.json()["area"] == "Marketplace" and "Marketplace" in r.json()["raias"] and "CX" not in r.json()["raias"],
       "trocar o setor dono renomeia a raia do dono")
    # processo feito à mão vira gerado do texto
    FL.esquecer()
    man = criar({"codigo": "PROC-050", "nome": "Manual", "area": "CX", "passos_real": [{"id": "a", "descricao": "Fazer algo", "quem": "CX"}]}, "x")
    velho = criar({"codigo": "PROC-051", "nome": "Antigo", "area": "CX", "origem": None, "passos_real": [{"id": "b", "descricao": "Passo", "quem": "CX"}]}, "x")
    r = t.put(f"/api/fluxo/processos/{velho['id']}", json={"nome": "Antigo renomeado"})
    ok(r.status_code == 200 and r.json()["nome"] == "Antigo renomeado", "renomear processo antigo com origem vazia (era erro 500)")
    fi = t.get(f"/api/fluxo/processos/{man['id']}").json()
    ok(fi["texto_de"] == "passos" and "Fazer algo" in fi["texto"], "processo à mão: texto montado dos passos")
    r = t.put(f"/api/fluxo/processos/{man['id']}/texto?esperar=1", json={"texto": "1. Abrir (CX)\n2. Conferir (Fiscal)\n3. Fechar (CX)"})
    ok(r.status_code == 200 and r.json()["auto"] and r.json()["passos"] == 3, "salvar texto num processo à mão: passa a ser gerado do texto")
    return p


def teste_atividades(t, p):
    print("Atividades")
    r = t.post("/api/fluxo/atividades", json={"dep": "cx", "atividade": "Fechar o caixa", "pessoas": ["Ana Lima", "Beto Reis"]})
    ok(r.status_code == 200 and any(a["atividade"] == "Fechar o caixa" and a["executores"] == "Ana Lima, Beto Reis" for a in INV["cx"]),
       "nova atividade com pessoas")
    ok(t.post("/api/fluxo/atividades", json={"dep": "cx", "atividade": "fechar o CAIXA"}).status_code == 409, "atividade repetida recusada")
    # a atividade do processo foi para o Marketplace junto com o setor dono
    ok(any(a["atividade"] == "Troca de empenho" for a in INV.get("mkt", [])), "processo mudou de setor dono → atividade criada na área nova")
    r = t.put("/api/fluxo/atividades", json={"dep": "mkt", "original": "Troca de empenho", "atividade": "Troca de empenho de pedido", "pessoas": ["Beto Reis"]})
    reg = next(x for x in PROCS if x["id"] == p["id"])
    ok(r.status_code == 200 and reg["dados"]["origem"]["atividade"] == "Troca de empenho de pedido", "renomear a atividade leva o processo junto")
    ok(t.delete("/api/fluxo/atividades", params={"dep": "cx", "atividade": "Fechar o caixa"}).status_code == 200
       and not any(a["atividade"] == "Fechar o caixa" for a in INV["cx"]), "excluir atividade")
    # [v8.4] mover a atividade (com o processo) para outro setor
    r = t.post("/api/fluxo/atividades/mover", json={"dep": "mkt", "atividade": "Troca de empenho de pedido", "para": "fis"})
    reg = next(x for x in PROCS if x["id"] == p["id"])
    ok(r.status_code == 200 and any(a["atividade"] == "Troca de empenho de pedido" for a in INV.get("fis", []))
       and not any(a["atividade"] == "Troca de empenho de pedido" for a in INV.get("mkt", []))
       and reg["dados"]["area"] == "Fiscal" and reg["dados"]["origem"]["dep"] == "fis", "mover atividade: vai para o setor novo com o processo")
    ok(t.post("/api/fluxo/atividades/mover", json={"dep": "fis", "atividade": "Troca de empenho de pedido", "para": "fis"}).status_code == 400, "mover para o mesmo setor recusado")


def teste_reuniao(t, p):
    print("Reunião → IA → validação")
    r = t.post("/api/fluxo/reunioes", json={"titulo": "Alinhamento CX × Fiscal", "data": "2026-12-03", "texto": "Ficou combinado que o Fiscal confere a nota antes; e vamos criar um processo de devolução."})
    ok(r.status_code == 200, "reunião anotada")
    rid = r.json()["id"]
    cod = next(x for x in PROCS if x["id"] == p["id"])["dados"]["codigo"]
    FL.esquecer()
    respostas = iter([json.dumps({"propostas": [
        {"tipo": "ajuste", "processo": cod, "resumo": "Fiscal confere antes", "mudancas": "o Fiscal confere a nota antes de trocar"},
        {"tipo": "novo", "nome": "Devolução de pedido", "setor": "Fiscal", "resumo": "processo novo",
         "texto": "1. Receber a devolução (CX)\n2. Emitir a nota de entrada (Fiscal)\n3. Avisar o cliente (CX)"}]}),
        "1. Receber a solicitação (CX)\n2. O Fiscal confere a nota antes (Fiscal)\n3. Trocar o empenho (Marketplace)"])
    FL.ia = lambda sistema, texto, max_tokens=4000: next(respostas)
    r = t.post(f"/api/fluxo/reunioes/{rid}/analisar")
    ok(r.status_code == 200 and r.json()["n"] == 2, "a IA propôs 1 ajuste e 1 processo novo")
    vs = {v["tipo"]: v for v in t.get("/api/fluxo/validacoes").json()["validacoes"]}
    aj, nv = vs.get("ajuste"), vs.get("novo")
    ok(aj and aj["status"] == "dono" and aj["dono"]["email"] == "beto@ks", "ajuste vai primeiro ao dono do processo")
    ok(nv and nv["status"] == "admin", "processo novo vai direto ao administrador")
    ok("Fiscal confere" in aj["texto_novo"] and "Receber a solicitação" in aj["texto_atual"], "proposta com o texto atual e o novo")
    r = t.post(f"/api/fluxo/validacoes/{aj['id']}/dono", json={"acao": "aprovar", "obs": "ok"})
    ok(r.status_code == 200 and r.json()["status"] == "admin", "dono aprovou → vai ao administrador")
    r = t.post(f"/api/fluxo/validacoes/{aj['id']}/admin", json={"acao": "aplicar"})
    esperar_job(t, r.json().get("job"))
    reg = next(x for x in PROCS if x["id"] == p["id"])
    ok(r.status_code == 200 and r.json()["status"] == "aplicada" and any("Fiscal confere" in x["descricao"] for x in reg["dados"]["passos_it"])
       and reg["dados"]["it"]["versao"] == "3", "administrador aplicou → IT rev. 3 com o alinhamento, fluxograma refeito")
    r = t.post(f"/api/fluxo/validacoes/{nv['id']}/admin", json={"acao": "aplicar", "dep": "fis"})
    st = esperar_job(t, r.json().get("job"))
    novo = next((x for x in PROCS if x["dados"].get("nome") == "Devolução de pedido"), None)
    ok(r.status_code == 200 and novo and novo["dados"]["area"] == "Fiscal" and any(a["atividade"] == "Devolução de pedido" for a in INV.get("fis", [])),
       "processo novo criado no setor escolhido, com a atividade")
    ok(st and st["status"] == "ok" and len(novo["dados"].get("passos_real") or []) >= 2, "[v9.6] e montado em segundo plano a partir do texto alinhado")
    ok(not [v for v in t.get("/api/fluxo/validacoes").json()["validacoes"]], "nada mais aberto")
    ok(t.get(f"/api/fluxo/processos/{p['id']}").json()["validacoes"], "a ficha mostra as validações do processo")


def teste_excluir(t, p):
    print("Excluir")
    reg = next(x for x in PROCS if x["id"] == p["id"])
    dep, at = reg["dados"]["origem"]["dep"], reg["dados"]["origem"]["atividade"]
    r = t.delete(f"/api/fluxo/processos/{p['id']}", params={"atividade": 1})
    ok(r.status_code == 200 and not any(x["id"] == p["id"] for x in PROCS), "processo excluído")
    ok(not any(a["atividade"] == at for a in INV.get(dep, [])), "e a atividade junto (quando pedido)")
    fonte = next(a for a in BANCO[A.COL_ART].values() if a.get("titulo") == "Troca de empenho")
    ok(fonte.get("ativo") and fonte.get("sem_fluxo"), "o texto volta a responder no agente e não vira fluxo de novo")


def teste_timbrado(t):
    print("[v9.0] Timbrado dos PDFs")
    r = t.get("/api/fluxo/timbrado").json()
    ok(r["ativo"] is False and r["cor1"] == "#1B2436", "padrão: desligado, cores da empresa")
    img = "data:image/png;base64,iVBORw0KGgo="
    r = t.put("/api/fluxo/timbrado", json={"ativo": True, "cabecalho": img, "rodape": img, "cor1": "#002366", "cor2": "#C9A84C"})
    ok(r.status_code == 200 and r.json()["ativo"] and r.json()["cabecalho"] == img, "admin liga e salva as imagens")
    ok(t.get("/api/fluxo/timbrado").json()["cor2"] == "#C9A84C", "lê o que foi salvo")
    ok(t.put("/api/fluxo/timbrado", json={"cabecalho": "javascript:alert(1)"}).status_code == 400, "recusa imagem que não é data URL")
    ok(t.put("/api/fluxo/timbrado", json={"cor1": "azul"}).status_code == 400, "recusa cor inválida")
    ok(t.put("/api/fluxo/timbrado", json={"rodape": "data:image/png;base64," + "A" * 700000}).status_code == 400, "recusa imagem grande demais")
    r = t.put("/api/fluxo/timbrado", json={"ativo": False}).json()
    ok(r["ativo"] is False and r["cabecalho"] == img, "desligar mantém as imagens guardadas")
    antes = dict(USUARIO); USUARIO.update(email="ze@ks", papel="usuario")
    try:
        FL_admin = FL._admin
        FL._admin = lambda u: False
        ok(t.put("/api/fluxo/timbrado", json={"ativo": True}).status_code == 403, "quem não é admin não muda o timbrado")
    finally:
        FL._admin = FL_admin; USUARIO.clear(); USUARIO.update(antes)


def teste_formulario(t):
    print("[v9.4] Formulário de levantamento (.docx)")
    import base64, io, zipfile
    r = t.get("/api/fluxo/formulario?dep=cx")
    ok(r.status_code == 200 and r.headers["content-type"].startswith("application/vnd.openxmlformats") and "Formulario de levantamento - CX.docx" in r.headers.get("content-disposition", ""),
       "baixa o formulário do setor em .docx")
    doc = zipfile.ZipFile(io.BytesIO(r.content)).read("word/document.xml").decode()
    ok("Setor: CX" in doc and "Vai para (nº)" in doc and "Impacto em estoque e reserva" in doc and "Ana Lima" in doc, "pré-preenchido: setor, coluna 'Vai para', seção de estoque (CX) e pessoas")
    ok("Sugestão" not in doc, "sem sugestão de melhoria (fica na Melhoria Contínua)")
    ok(t.get("/api/fluxo/formulario?dep=xx").status_code == 404, "setor inexistente")
    fis = zipfile.ZipFile(io.BytesIO(t.get("/api/fluxo/formulario?dep=fis").content)).read("word/document.xml").decode()
    ok("Documentos, prazos e controles" in fis and "Impacto em estoque" not in fis, "setor sem estoque ganha a seção de documentos e prazos")
    # preenche e lê de volta
    cheio = r.content.replace(b"x", b"x")
    z_in, buf = zipfile.ZipFile(io.BytesIO(cheio)), io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for it in z_in.infolist():
            d = z_in.read(it.filename)
            if it.filename == "word/document.xml":
                d = d.decode()
                k = d.index("Nome do processo (como o time chama)")
                vazio = '<w:spacing w:before="20" w:after="20"/></w:pPr></w:p>'
                m = d.index(vazio, k)
                d = (d[:m] + '<w:spacing w:before="20" w:after="20"/></w:pPr><w:r><w:t>TROCA DE EMPENHO</w:t></w:r></w:p>' + d[m + len(vazio):]).encode()
            z.writestr(it, d)
    r = t.post("/api/fluxo/formulario/ler", json={"nome": "f.docx", "base64": "data:x;base64," + base64.b64encode(buf.getvalue()).decode()})
    j = r.json()
    ok(r.status_code == 200 and "5. Passo a passo" in j["texto"] and "Como preencher" not in j["texto"], "lê o .docx em texto (sem as instruções de preenchimento)")
    ok(j["nome"] == "TROCA DE EMPENHO" and j["codigo"] == "", "pega o nome do processo escrito no formulário")
    ok(t.post("/api/fluxo/formulario/ler", json={"base64": base64.b64encode(b"nao e docx").decode()}).status_code == 400, "arquivo que não é .docx é recusado")


def teste_v96_fila(t):
    print("[v9.6] Montagem em segundo plano (sem atropelar)")
    import time as _t
    r = t.post("/api/fluxo/processos", json={"nome": "Processo em fila", "dep": "cx", "texto": TEXTO})
    j = r.json()
    ok(r.status_code == 200 and j["job"] and j["job"]["status"] in ("rodando", "ok"), "criar com texto: o processo nasce na hora e a montagem segue em segundo plano")
    for _ in range(100):
        st = t.get(f"/api/fluxo/montagem/{j['job']['id']}").json()
        if st["status"] != "rodando":
            break
        _t.sleep(0.05)
    ok(st["status"] == "ok" and t.get(f"/api/fluxo/processos/{j['id']}").json()["passos"] == 5, "a página acompanha o andamento até ficar pronto")
    # duas montagens do mesmo processo ao mesmo tempo: a segunda é recusada
    orig = F.estruturar
    def lenta(*a, **k):
        _t.sleep(0.6)
        return orig(*a, **k)
    F.estruturar = lenta
    try:
        r1 = t.put(f"/api/fluxo/processos/{j['id']}/texto", json={"texto": TEXTO})
        r2 = t.put(f"/api/fluxo/processos/{j['id']}/texto", json={"texto": TEXTO})
        ok(r1.status_code == 200 and r2.status_code == 409 and "já está sendo montado" in r2.json()["detail"], "2º clique durante a montagem é recusado (não atropela a 1ª)")
        fi = t.get(f"/api/fluxo/processos/{j['id']}").json()
        ok(fi["montando"] and fi["montando"]["status"] == "rodando", "a ficha mostra a montagem em andamento (para quem recarregar a página)")
        for _ in range(100):
            if t.get(f"/api/fluxo/montagem/{r1.json()['job']['id']}").json()["status"] != "rodando":
                break
            _t.sleep(0.05)
    finally:
        F.estruturar = orig
    # IA falhou: o processo continua como estava e o erro chega à página
    antes = t.get(f"/api/fluxo/processos/{j['id']}").json()
    def falha(*a, **k):
        raise F.IAFalhou("A IA não respondeu agora.")
    F.estruturar = falha
    try:
        r = t.put(f"/api/fluxo/processos/{j['id']}/texto", json={"texto": "1. Outra coisa (CX)\n2. Mais uma (CX)\n3. Fim (CX)"})
        for _ in range(100):
            st = t.get(f"/api/fluxo/montagem/{r.json()['job']['id']}").json()
            if st["status"] != "rodando":
                break
            _t.sleep(0.05)
    finally:
        F.estruturar = orig
    depois = t.get(f"/api/fluxo/processos/{j['id']}").json()
    ok(st["status"] == "erro" and "não respondeu" in st["erro"] and "texto ficou salvo" in st["erro"], "IA falhou: a página recebe o motivo")
    ok([x["id"] for x in depois["passos_real"]] == [x["id"] for x in antes["passos_real"]] and "Outra coisa" in depois["texto"],
       "IA falhou: o fluxo continua como estava (o texto novo fica guardado para tentar de novo)")


if __name__ == "__main__":
    t = montar()
    p = teste_processos(t); teste_atividades(t, p); teste_reuniao(t, p); teste_excluir(t, p); teste_timbrado(t); teste_formulario(t); teste_v96_fila(t)
    print("\n" + ("TUDO OK ✅" if not FALHAS else f"{len(FALHAS)} FALHA(S) ❌"))
    sys.exit(1 if FALHAS else 0)
