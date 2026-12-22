"""[v9.4] PQI · Fluxo interno — formulário de levantamento (.docx), sem biblioteca externa.

• gerar(setor, ...)  → bytes de um .docx pronto para o setor preencher (folha A4 deitada):
  identificação, início/fim, PASSO A PASSO com "Vai para" (o caminho de cada passo), decisões e exceções,
  uma seção própria do setor (estoque e reserva, ou documentos, prazos e controles), volume, problemas e validação.
  Só o COMO É HOJE: sugestão de melhoria não entra aqui (é de outro módulo).
• texto(bytes)       → o conteúdo do .docx preenchido em texto (parágrafos e tabelas, na ordem), para a IA montar o fluxo.
"""
from __future__ import annotations

import io
import re
import zipfile
from typing import List, Optional
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
OURO, PRETO, CINZA, CLARO = "C9A227", "141414", "595959", "F2F2F2"
LARG = 15398   # A4 deitada (16838) menos margens de 720 de cada lado, em dxa

# setores que mexem com pedido e estoque ganham a seção de estoque e reserva
_RE_ESTOQUE = re.compile(r"\b(cx|customer|atendimento|log[ií]stic|estoq|armaz|expedi|compra|pcp|suprim|almox|entrega|transport|backoffice|sac)", re.I)


# ── peças do documento ────────────────────────────────────────────────────────
def _run(t: str, neg: bool = False, cor: str = "", tam: int = 0, ital: bool = False) -> str:
    pr = ("<w:b/>" if neg else "") + ("<w:i/>" if ital else "") + (f'<w:color w:val="{cor}"/>' if cor else "") + (f'<w:sz w:val="{tam}"/>' if tam else "")
    partes = str(t).split("\n")
    corpo = '<w:br/>'.join(f'<w:t xml:space="preserve">{escape(p)}</w:t>' for p in partes)
    return f"<w:r>{'<w:rPr>' + pr + '</w:rPr>' if pr else ''}{corpo}</w:r>"


def _p(conteudo: str = "", estilo: str = "", antes: int = 0, depois: int = 80, borda_ouro: bool = False, centro: bool = False) -> str:
    ppr = (f'<w:pStyle w:val="{estilo}"/>' if estilo else "") + \
          (f'<w:pBdr><w:bottom w:val="single" w:sz="12" w:space="2" w:color="{OURO}"/></w:pBdr>' if borda_ouro else "") + \
          f'<w:spacing w:before="{antes}" w:after="{depois}"/>' + ('<w:jc w:val="center"/>' if centro else "")
    return f"<w:p><w:pPr>{ppr}</w:pPr>{conteudo}</w:p>"


def _titulo(t: str) -> str:
    return _p(_run(t, neg=True, cor=PRETO, tam=26), antes=240, depois=100, borda_ouro=True)


def _txt(t: str, **k) -> str:
    return _p(_run(t, **{x: v for x, v in k.items() if x in ("neg", "cor", "tam", "ital")}), **{x: v for x, v in k.items() if x in ("antes", "depois")})


def _bullet(t: str) -> str:
    return f'<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr><w:spacing w:after="40"/></w:pPr>{_run(t)}</w:p>'


def _celula(t: str, larg: int, cab: bool = False, fundo: str = "", neg: bool = False, ital: bool = False) -> str:
    sh = f'<w:shd w:val="clear" w:color="auto" w:fill="{fundo or (PRETO if cab else "FFFFFF")}"/>'
    corpo = _run(t, neg=cab or neg, cor="FFFFFF" if cab else (CINZA if ital else ""), tam=18, ital=ital) if t else ""
    return (f'<w:tc><w:tcPr><w:tcW w:w="{larg}" w:type="dxa"/>{sh}<w:vAlign w:val="top"/></w:tcPr>'
            f'<w:p><w:pPr><w:spacing w:before="20" w:after="20"/></w:pPr>{corpo}</w:p></w:tc>')


def _tabela(cols: List[int], cab: Optional[List[str]], linhas: List[List[str]], exemplo=(), rotulos: int = 0) -> str:
    """cols em partes de LARG; cab = cabeçalho preto; linha 'exemplo' em itálico cinza; 'rotulos' = 1ª coluna em negrito."""
    tot = sum(cols)
    ws = [int(LARG * c / tot) for c in cols]
    ws[-1] = LARG - sum(ws[:-1])
    bord = "".join(f'<w:{b} w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>' for b in ("top", "left", "bottom", "right", "insideH", "insideV"))
    x = (f'<w:tbl><w:tblPr><w:tblW w:w="{LARG}" w:type="dxa"/><w:tblBorders>{bord}</w:tblBorders><w:tblLayout w:type="fixed"/>'
         f'<w:tblCellMar><w:left w:w="80" w:type="dxa"/><w:right w:w="80" w:type="dxa"/></w:tblCellMar></w:tblPr>'
         + "<w:tblGrid>" + "".join('<w:gridCol w:w="%d"/>' % w for w in ws) + "</w:tblGrid>")
    if cab:
        x += '<w:tr><w:trPr><w:tblHeader/></w:trPr>' + "".join(_celula(t, w, cab=True) for t, w in zip(cab, ws)) + "</w:tr>"
    for i, ln in enumerate(linhas):
        x += '<w:tr><w:trPr><w:trHeight w:val="380"/></w:trPr>' + "".join(
            _celula(t, w, fundo=CLARO if (rotulos and k == 0) else "", neg=bool(rotulos and k == 0), ital=(i in exemplo))
            for k, (t, w) in enumerate(zip(ln, ws))) + "</w:tr>"
    return x + "</w:tbl>" + _p(depois=60)


# ── o formulário ──────────────────────────────────────────────────────────────
def gerar(setor: str, subsetores: Optional[List[str]] = None, pessoas: Optional[List[str]] = None,
          atividades: Optional[List[dict]] = None, hoje: str = "") -> bytes:
    """atividades: [{"atividade", "subsetor", "codigo"}] — a lista do setor (uma atividade por formulário)."""
    estoque = bool(_RE_ESTOQUE.search(setor or ""))
    b = []
    b.append(_p(_run("Formulário de levantamento de processo — COMO É HOJE (AS IS)", neg=True, tam=34), depois=40))
    b.append(_p(_run(f"Setor: {setor}", neg=True, cor=OURO, tam=24) + _run(f"   ·   PQI · Fluxo interno · gerado em {hoje}", cor=CINZA, tam=18), depois=120, borda_ouro=True))
    b.append(_tabela([2, 3, 2, 3], None, [
        ["Setor", setor, "Código do processo", "PROC-____  (se o processo já existe no PQI)"],
        ["Versão", "", "Data", ""],
        ["Elaborado por", "", "Aprovado por (dono do processo)", ""]], rotulos=1))

    b.append(_titulo("1. Objetivo"))
    b.append(_txt("Registrar como o processo é feito HOJE, com as palavras de quem executa, para montar no PQI o passo a passo, "
                  "a Instrução de Trabalho (IT) e o fluxograma. Quando alguém novo assumir, é por aqui que ele aprende."))
    b.append(_titulo("2. Como preencher"))
    for t in ["Um formulário por processo. Descreva como é feito hoje, inclusive soluções informais — é retrato da realidade, não o processo ideal.",
              "Passos: cada linha é UM passo, com verbo + objeto (ex.: \"Conferir o pedido no ERP\"). Se outra pessoa ou área assume, é um novo passo.",
              "Quem faz: a área, o cargo ou a pessoa que executa — nunca o sistema. O sistema vai na coluna \"Sistema / ferramenta\".",
              "Decisão: quando houver uma escolha, escreva a pergunta e o critério (mesmo que seja \"depende do atendente\") e, em \"Vai para\", "
              "para onde segue: \"Sim → 5 / Não → 9\".",
              "Vai para: preencha só quando o próximo passo NÃO for a linha de baixo (ex.: uma exceção que volta para o passo 6, ou \"Fim\").",
              "Segue outro processo: se neste ponto a pessoa executa outro processo inteiro (ex.: \"Gerar troca\"), escreva o nome dele.",
              "Registro: onde a informação fica anotada (tela do sistema, planilha, WhatsApp, e-mail ou \"não fica registrado\").",
              "Não sabe a resposta? Escreva \"não sei\" em vez de deixar em branco.",
              "Depois de preenchido, o arquivo é carregado no PQI (Fluxo interno › processo › Escrever o processo › Carregar formulário)."]:
        b.append(_bullet(t))

    b.append(_titulo("3. Identificação do processo"))
    b.append(_tabela([3, 7], ["Campo", "Resposta"], [
        ["Nome do processo (como o time chama)", ""],
        ["Responsável pelo preenchimento", ""],
        ["Função (N1, N2, Líder, outra)", ""],
        ["Áreas que participam", ""],
        ["Sistemas e ferramentas utilizados", ""],
        ["Data do preenchimento", ""]], rotulos=1))
    ref = []
    if subsetores:
        ref.append("Subsetores de " + setor + ": " + ", ".join(subsetores))
    if pessoas:
        ref.append("Pessoas de " + setor + ": " + ", ".join(pessoas))
    for r in ref:
        b.append(_txt(r, ital=True, cor=CINZA, tam=18, depois=40))

    b.append(_titulo("4. Início, fim e escopo"))
    b.append(_tabela([4, 6], ["Pergunta", "Resposta"], [
        ["O que faz o processo começar? (gatilho)", ""],
        ["Quem pede ou origina? (cliente, loja, outra área)", ""],
        ["O que é recebido para começar? (pedido, protocolo, foto, nota)", ""],
        ["Quando o processo termina?", ""],
        ["O que é entregue no final?", ""],
        ["Quem recebe o resultado?", ""]], rotulos=1))

    b.append(_titulo("5. Passo a passo"))
    b.append(_txt("Uma linha por passo, na ordem em que acontecem. As linhas \"Ex.\" são só exemplo. Faltou linha? Acrescente.", ital=True, cor=CINZA, tam=18))
    cab = ["Nº", "O que é feito (verbo + objeto)", "Quem faz", "Sistema / ferramenta", "Tem decisão? Pergunta e critério",
           "Vai para (nº)", "Segue outro processo? Qual?", "Onde fica registrado"] + (["Mexe em estoque ou reserva? Como?"] if estoque else [])
    cols = [0.6, 3.2, 1.6, 1.6, 2.6, 1.3, 1.5, 1.6] + ([1.9] if estoque else [])
    ex = [["Ex.", "Conferir a solicitação e o pedido", "Backoffice CX", "ERP, tela de pedidos", "Sim: o pedido confere com o chamado?",
           "Sim → 3 / Não → 9", "", "Chamado no portal"] + (["Não"] if estoque else []),
          ["Ex.", "Gerar a troca", "Backoffice CX", "", "Não", "", "Gerar troca", ""] + ([""] if estoque else [])]
    vazias = [[str(i)] + [""] * (len(cab) - 1) for i in range(1, 21)]
    b.append(_tabela(cols, cab, ex + vazias, exemplo=(0, 1)))

    b.append(_titulo("6. Decisões e exceções"))
    b.append(_txt("O que acontece quando o caminho normal não funciona: cliente não responde, produto não está no estoque, outra área não atende, falta aprovação.", ital=True, cor=CINZA, tam=18))
    b.append(_tabela([3, 3.5, 1.6, 2.2, 1.8, 1.2], ["Situação ou exceção", "O que é feito", "Quem decide", "Critério usado", "Precisa de aprovação? De quem?", "Volta para o passo nº"],
                     [[""] * 6 for _ in range(6)]))

    if estoque:
        b.append(_titulo("7. Impacto em estoque e reserva"))
        b.append(_txt("Responda mesmo que a resposta seja \"não sei\".", ital=True, cor=CINZA, tam=18))
        perg = ["O produto sai fisicamente do estoque? Em qual passo?",
                "A reserva de algum pedido muda (sai de um cliente, vai para outro, é liberada)?",
                "O sistema é atualizado ao mesmo tempo que o movimento físico?",
                "Algum cliente perde a peça que estava reservada para ele?",
                "A data de entrega desse cliente é recalculada no sistema?",
                "Esse cliente é avisado? Por quem?",
                "Compras é avisada de que surgiu uma nova necessidade? Como?",
                "Algum produto volta para o estoque? Em qual situação: disponível, bloqueado, em análise, AT?",
                "É feito algum cancelamento e novo pedido para contornar o sistema?"]
    else:
        b.append(_titulo("7. Documentos, prazos e controles"))
        perg = ["Que documento ou registro o processo gera? Onde fica guardado?",
                "Há prazo ou SLA? Qual? Quem cobra?",
                "Precisa de aprovação? De quem e em qual passo?",
                "Que informação recebe de outra área? De qual?",
                "Que informação entrega para outra área? Para qual?",
                "Há valores, limites ou regras fixas (ex.: alçada, percentual, quantidade)?",
                "Existe algum controle ou conferência (checklist, dupla checagem)?"]
    b.append(_tabela([4, 6], ["Pergunta", "Resposta"], [[q, ""] for q in perg], rotulos=1))

    b.append(_titulo("8. Volume e frequência"))
    b.append(_tabela([4, 6], ["Pergunta", "Resposta"], [
        ["Quantas vezes o processo acontece por semana ou por mês?", ""],
        ["Quanto tempo leva, do início ao fim?", ""],
        ["Quais produtos, clientes ou casos aparecem com mais frequência?", ""],
        ["Em quais épocas ou situações o volume aumenta?", ""]], rotulos=1))

    b.append(_titulo("9. Dificuldades de hoje"))
    b.append(_txt("Só o que acontece hoje. Sugestões de melhoria são tratadas na Melhoria Contínua, não neste formulário.", ital=True, cor=CINZA, tam=18))
    b.append(_tabela([5, 1.3, 4], ["Dificuldade percebida", "Em qual passo (nº)", "O que ela causa (atraso, retrabalho, reclamação, erro de estoque)"],
                     [[""] * 3 for _ in range(4)]))

    b.append(_titulo("10. Validação"))
    b.append(_txt("Quem executa o processo confirma que o formulário retrata o que acontece hoje.", ital=True, cor=CINZA, tam=18))
    b.append(_tabela([5, 4, 2], ["Nome", "Função", "Data"], [[""] * 3 for _ in range(3)]))

    if atividades:
        b.append(_titulo(f"Anexo — atividades de {setor} (um formulário para cada)"))
        b.append(_tabela([5, 3, 2], ["Atividade", "Subsetor", "Processo no PQI"],
                         [[a.get("atividade", ""), a.get("subsetor", ""), a.get("codigo", "") or "ainda não tem"] for a in atividades]))

    sect = ('<w:sectPr><w:pgSz w:w="16838" w:h="11906" w:orient="landscape"/>'
            '<w:pgMar w:top="720" w:right="720" w:bottom="720" w:left="720" w:header="360" w:footer="360" w:gutter="0"/></w:sectPr>')
    doc = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="{W}"><w:body>'
           + "".join(b) + sect + "</w:body></w:document>")
    estilos = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:styles xmlns:w="{W}">'
               '<w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Arial" w:hAnsi="Arial" w:cs="Arial"/><w:sz w:val="20"/><w:lang w:val="pt-BR"/></w:rPr></w:rPrDefault>'
               '<w:pPrDefault><w:pPr><w:spacing w:after="80" w:line="259" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>'
               '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style></w:styles>')
    numeracao = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:numbering xmlns:w="{W}">'
                 '<w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText w:val="•"/>'
                 '<w:lvlJc w:val="left"/><w:pPr><w:ind w:left="360" w:hanging="240"/></w:pPr></w:lvl></w:abstractNum>'
                 '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num></w:numbering>')
    tipos = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
             '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
             '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
             '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
             '<Override PartName="/word/numbering.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/></Types>')
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
    drels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
             '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
             '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering" Target="numbering.xml"/></Relationships>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", tipos)
        z.writestr("_rels/.rels", rels)
        z.writestr("word/_rels/document.xml.rels", drels)
        z.writestr("word/document.xml", doc)
        z.writestr("word/styles.xml", estilos)
        z.writestr("word/numbering.xml", numeracao)
    return buf.getvalue()


# ── leitura do formulário preenchido ─────────────────────────────────────────
def _texto_de(el) -> str:
    """Texto de um parágrafo (quebras e tabulações viram espaço/linha)."""
    out = []
    for n in el.iter():
        if n.tag == f"{{{W}}}t" and n.text:
            out.append(n.text)
        elif n.tag in (f"{{{W}}}br", f"{{{W}}}cr"):
            out.append("\n")
        elif n.tag == f"{{{W}}}tab":
            out.append(" ")
    return "".join(out).strip()


def texto(dados: bytes, limite: int = 60000) -> str:
    """.docx → texto na ordem do documento. Tabela: uma linha por linha da tabela, células separadas por " | ";
    linhas só com o número (passo vazio) e linhas sem nada são puladas."""
    try:
        with zipfile.ZipFile(io.BytesIO(dados)) as z:
            xml = z.read("word/document.xml")
    except (zipfile.BadZipFile, KeyError) as e:
        raise ValueError("Arquivo inválido: envie o formulário em .docx (Word).") from e
    corpo = ET.fromstring(xml).find(f"{{{W}}}body")
    linhas: List[str] = []

    def tabela(tbl):
        for tr in tbl.findall(f"{{{W}}}tr"):
            cels = []
            for tc in tr.findall(f"{{{W}}}tc"):
                partes = [_texto_de(p) for p in tc.iter(f"{{{W}}}p")]
                cels.append(" ".join(x for x in partes if x).replace("\n", " ").strip())
            cheias = [c for c in cels if c]
            if not cheias or (len(cheias) == 1 and re.fullmatch(r"\d{1,3}|Ex\.?", cheias[0]) and len(cels) > 2):
                continue
            if cels and cels[0].startswith("Ex.") and len(cels) > 2:
                continue   # linha de exemplo do formulário
            linhas.append(" | ".join(cels))
        linhas.append("")

    pular = False   # as instruções de preenchimento (seções 1 e 2) não são o processo: não vão para a IA
    for el in list(corpo) if corpo is not None else []:
        if el.tag == f"{{{W}}}p":
            t = _texto_de(el)
            if re.match(r"^\d{1,2}\.\s", t):
                pular = bool(re.match(r"^(1\.\s*Objetivo|2\.\s*(Como preencher|Orienta))", t, re.I))
            if t and not pular:
                linhas.append(t)
            continue
        if pular:
            continue
        if el.tag == f"{{{W}}}tbl":
            tabela(el)
    t = "\n".join(linhas)
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    return t[:limite]


def campo(txt: str, rotulo: str) -> str:
    """Valor de uma linha 'Rótulo | valor' do texto lido (ex.: o nome do processo ou o código PROC)."""
    for ln in txt.splitlines():
        cels = [c.strip() for c in ln.split("|")]
        for i, c in enumerate(cels[:-1]):
            if c.lower().startswith(rotulo.lower()) and cels[i + 1] and not cels[i + 1].startswith("PROC-____"):
                return cels[i + 1]
    return ""


# ── [v9.5] o formulário preenchido, lido em partes (para a montagem não depender da IA para o conteúdo) ─────
_RE_SECAO = re.compile(r"^\s*(\d{1,2})\.\s+(\S.*)$")


def _celulas(linha: str) -> List[str]:
    if "\t" in linha and " | " not in linha:
        return [c.strip() for c in linha.split("\t")]
    return [c.strip() for c in linha.split("|")]


def _col(cab: List[str], *chaves: str) -> int:
    for i, c in enumerate(cab):
        n = _sem_acento(c)
        if any(k in n for k in chaves):
            return i
    return -1


def _sem_acento(s: str) -> str:
    import unicodedata
    return "".join(ch for ch in unicodedata.normalize("NFD", str(s or "").lower()) if unicodedata.category(ch) != "Mn")


def _pega(cels: List[str], i: int) -> str:
    return cels[i].strip() if 0 <= i < len(cels) else ""


def ler_estrutura(txt: str) -> Optional[dict]:
    """Texto do formulário de levantamento (lido do .docx ou colado do Word) → partes. None se não parece o formulário.
    {"passos": [{"ref": "L1", "num", "o_que", "quem", "sistema", "decisao", "vai", "outro", "registro", "estoque", "linha"}],
     "excecoes": [{"ref": "E1", "situacao", "o_que", "quem", "criterio", "aprovacao", "volta", "linha"}],
     "secoes": {nº: {"titulo", "linhas": [...]}} , "qa": {pergunta: resposta}}"""
    linhas = [l.rstrip() for l in str(txt or "").replace("\r", "").split("\n")]
    passos, excecoes, secoes, qa = [], [], {}, {}
    sec = None
    cab_p = cab_e = None
    for l in linhas:
        s = l.strip()
        m = _RE_SECAO.match(s)
        if m and "|" not in s and "\t" not in s and len(s) < 90:
            sec = int(m.group(1))
            secoes[sec] = {"titulo": m.group(2).strip(), "linhas": []}
            cab_p = cab_e = None
            continue
        if not s:
            continue
        if sec is not None:
            secoes[sec]["linhas"].append(s)
        cels = _celulas(s) if ("|" in s or "\t" in s) else []
        if len(cels) < 2:
            continue
        n0 = _sem_acento(cels[0])
        # cabeçalhos
        if n0 in ("no", "nº", "n", "n°", "numero", "#") and _col(cels, "o que e feito", "passo", "atividade") >= 0:
            cab_p = cels
            cab_e = None
            continue
        if n0.startswith("situacao") or (n0.startswith("excecao")):
            cab_e = cels
            cab_p = None
            continue
        if n0 in ("pergunta", "campo") or (len(cels) >= 4 and _sem_acento(cels[2]) == "campo"):
            cab_p = cab_e = None
            continue
        if cab_p is not None:
            if not re.fullmatch(r"\d{1,3}", cels[0]):
                continue
            ref = {k: _col(cab_p, *v) for k, v in {
                "o_que": ("o que e feito", "atividade", "passo"), "quem": ("quem faz", "quem"), "sistema": ("sistema", "ferramenta"),
                "decisao": ("decisao", "criterio"), "vai": ("vai para", "proximo"), "outro": ("outro processo", "segue outro"),
                "registro": ("registrad", "registro"), "estoque": ("estoque", "reserva")}.items()}
            o_que = _pega(cels, ref["o_que"])
            if not o_que:
                continue
            passos.append({"ref": f"L{len(passos) + 1}", "num": cels[0], **{k: _pega(cels, i) for k, i in ref.items()}, "linha": s})
            continue
        if cab_e is not None:
            ref = {k: _col(cab_e, *v) for k, v in {
                "o_que": ("o que e feito",), "quem": ("quem decide",), "criterio": ("criterio",), "aprovacao": ("aprovacao",),
                "volta": ("volta",)}.items()}
            if not cels[0]:
                continue
            excecoes.append({"ref": f"E{len(excecoes) + 1}", "situacao": cels[0], **{k: _pega(cels, i) for k, i in ref.items()}, "linha": s})
            continue
        if len(cels) == 2 and cels[0] and cels[1]:
            qa[cels[0]] = cels[1]
        elif len(cels) == 4:   # tabela de identificação em duas colunas (Campo | Informação | Campo | Informação)
            if cels[0] and cels[1]:
                qa[cels[0]] = cels[1]
            if cels[2] and cels[3]:
                qa[cels[2]] = cels[3]
    if len(passos) < 2:
        return None
    return {"passos": passos, "excecoes": excecoes, "secoes": secoes, "qa": qa}


def _resposta(f: dict, *chaves: str) -> str:
    for p, r in f["qa"].items():
        if any(k in _sem_acento(p) for k in chaves):
            return r
    return ""


def detalhe_de(f: dict, refs: List[str]) -> dict:
    """As palavras do formulário para um passo montado (pelas referências L#/E# que a IA indicou)."""
    por = {x["ref"]: x for x in f["passos"] + f["excecoes"]}
    partes, sistema, registro, estoque, num = [], "", "", "", ""
    for r in refs:
        if r == "I1":
            ini = inicio(f)
            if ini:
                partes.append("Início do formulário: " + ini)
            continue
        x = por.get(r)
        if not x:
            continue
        if r.startswith("L"):
            num = num or x["num"]
            linha = f'Passo {x["num"]} do formulário: {x["o_que"]}'
            extras = [("Quem faz", x["quem"]), ("Decisão", x["decisao"]), ("Vai para", x["vai"]), ("Segue outro processo", x["outro"]),
                      ("Registro", x["registro"]), ("Estoque/reserva", x["estoque"])]
            partes.append(linha + "".join(f" · {k}: {v}" for k, v in extras if v and _sem_acento(v) not in ("nao", "nao.", "-", "—")) )
            sistema = sistema or x["sistema"]
            registro = registro or x["registro"]
            estoque = estoque or x["estoque"]
        else:
            extras = [("O que é feito", x["o_que"]), ("Quem decide", x["quem"]), ("Critério", x["criterio"]),
                      ("Aprovação", x["aprovacao"]), ("Volta para", x["volta"])]
            partes.append(f'Exceção do formulário: {x["situacao"]}' + "".join(f" · {k}: {v}" for k, v in extras if v))
    return {"detalhe": "\n".join(partes), "sistema": sistema, "registro": registro, "estoque_txt": estoque, "num": num}


def levantamento_de(f: dict) -> dict:
    """O resumo do levantamento direto do formulário (sem IA): começo, fim, exceções, estoque, volume, dificuldades, dúvidas."""
    j = lambda *xs: " ".join(x.rstrip(".") + "." for x in xs if x)   # noqa: E731
    gat = j(_resposta(f, "o que faz o processo comecar"), ("Quem pede: " + _resposta(f, "quem pede")) if _resposta(f, "quem pede") else "",
            ("Recebe para começar: " + _resposta(f, "o que e recebido")) if _resposta(f, "o que e recebido") else "")
    ent = j(_resposta(f, "quando o processo termina"), ("Entrega: " + _resposta(f, "o que e entregue")) if _resposta(f, "o que e entregue") else "",
            ("Quem recebe: " + _resposta(f, "quem recebe")) if _resposta(f, "quem recebe") else "")
    exc = [{"situacao": x["situacao"], "o_que_faz": x["o_que"], "quem_decide": x["quem"]} for x in f["excecoes"]]
    sete = next((v for k, v in f["secoes"].items() if k == 7), None)
    estq = []
    if sete:
        for l in sete["linhas"]:
            c = _celulas(l)
            if len(c) == 2 and c[0] and c[1] and _sem_acento(c[0]) != "pergunta":
                estq.append(f"{c[0]} — {c[1]}")
    vol = " ".join(f"{p} {r}" for p, r in f["qa"].items() if any(k in _sem_acento(p) for k in ("quantas vezes", "quanto tempo", "quais produtos", "epocas")))
    nove = next((v for k, v in f["secoes"].items() if k == 9), None)
    probl = []
    if nove:
        for l in nove["linhas"]:
            c = _celulas(l)
            if len(c) >= 2 and c[0] and not _sem_acento(c[0]).startswith(("problema", "dificuldade", "so o que")):
                probl.append(c[0] + (f" (passo {c[1]})" if len(c) > 1 and c[1] else "") + (f": {c[2]}" if len(c) > 2 and c[2] else ""))
    lac = [f"{p} (respondido: {r})" for p, r in f["qa"].items() if re.search(r"\bnao sei\b|\bacredito\b|\btalvez\b", _sem_acento(r))]
    return {"gatilho": gat, "entrega": ent, "excecoes": exc, "estoque": estq, "volume": vol, "problemas": probl, "lacunas": lac}


def regras_de(txt: str) -> str:
    """O formulário inteiro como regras da IT, menos a tabela do passo a passo (que já virou os passos): nada se perde."""
    out, na_tabela = [], False
    for l in str(txt or "").replace("\r", "").split("\n"):
        s = l.strip()
        m = _RE_SECAO.match(s)
        if m and "|" not in s:
            na_tabela = m.group(1) == "5"
        if not na_tabela:
            out.append(l)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def inicio(f: dict) -> str:
    """O começo do processo como o formulário conta (gatilho, quem pede e o que recebe)."""
    return " · ".join(f"{k}: {v}" for k, v in (("O que faz começar", _resposta(f, "o que faz o processo comecar")),
                                                 ("Quem pede", _resposta(f, "quem pede")), ("Recebe", _resposta(f, "o que e recebido"))) if v)


def indice(f: dict) -> str:
    """Índice numerado do formulário para a IA citar a origem de cada passo (L# = linha do passo a passo, E# = exceção,
    I1 = o início: quem pede e como o pedido chega)."""
    ls = ["ÍNDICE DO FORMULÁRIO — cite em \"refs\" de onde vem cada passo:"]
    if inicio(f):
        ls.append("I1 = início do processo (seção 4): " + inicio(f))
    for x in f["passos"]:
        extra = "".join(f" | {k}: {v}" for k, v in (("quem faz", x["quem"]), ("decisão", x["decisao"]), ("vai para", x["vai"]),
                                                      ("segue outro processo", x["outro"])) if v)
        ls.append(f'{x["ref"]} = passo nº {x["num"]}: {x["o_que"]}{extra}')
    for x in f["excecoes"]:
        extra = "".join(f" | {k}: {v}" for k, v in (("o que é feito", x["o_que"]), ("quem decide", x["quem"]), ("critério", x["criterio"]),
                                                      ("aprovação", x["aprovacao"]), ("volta para", x["volta"])) if v)
        ls.append(f'{x["ref"]} = exceção: {x["situacao"]}{extra}')
    return "\n".join(ls)
