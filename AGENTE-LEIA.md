# Agente IA do PQI (v6.0)

Botão **Agente** no topo do Painel (ao lado de Expandir e Tema). Abre um popup de conversa:
a pessoa pergunta e recebe o **passo a passo oficial**, com a fonte (artigo, versão, data e quem atualizou) e 👍 / 👎.

## Quem faz o quê
- **Qualquer pessoa logada**: pergunta e avalia a resposta.
- **Administrador e perfil "Gerente"**: veem a ⚙️ dentro do popup → Artigos, Pendências, Histórico e Painel.
  Para incluir outros perfis, use a variável `AGENTE_PERFIS_ALIMENTAM` no Render (ex.: `Gerente, Gestor`).

## Como o agente "aprende"
1. Pergunta sem resposta na base, ou resposta marcada com 👎, vira **pendência**.
2. Quem alimenta responde a pendência → vira **artigo** (ou nova versão do artigo).
3. Na hora, o agente passa a responder com o conteúdo novo.

### Atribuir a uma pessoa do Organograma
Na pendência, **👤 Atribuir a alguém** lista as pessoas do Organograma (por setor). A pessoa precisa ter, no
Organograma, o **mesmo e-mail do login do PQI** — quem não tem aparece desabilitado ("sem login no PQI" /
"sem e-mail no Organograma"). Ela vê um 📥 no agente e o número no botão, escreve a resposta e envia;
quem alimenta **revisa e publica** (ou **devolve** com um recado). O histórico registra quem escreveu.

Nada do que as pessoas escrevem entra na base sozinho: só o que passa pela ⚙️.
Toda alteração fica no **Histórico**, e cada artigo guarda as últimas 20 versões (botão "Voltar a esta").

## Custo
- **Padrão: sem IA externa (custo zero).** O agente procura na base e devolve o passo a passo do artigo certo.
- **Opcional:** para a IA escrever a resposta (sempre usando só os artigos), configure no Render:
  - `AGENTE_IA=groq` + `GROQ_API_KEY` (plano gratuito do Groq), ou
  - `AGENTE_IA=anthropic` (usa a mesma `ANTHROPIC_API_KEY` do resumo do Diagnóstico — é pago).
  Se a IA falhar ou estiver fora do ar, o agente volta a responder pela base.

## Arquivos
- `agente.py` — rotas `/api/agente/*` e regras.
- `pqi-agente.js` — botão e popup (carregado pelo `index.html` depois do login).
- `testes_agente.py` — `python testes_agente.py`.
- Firestore: `agente_artigos`, `agente_pendencias`, `agente_perguntas`, `agente_historico`.

## [v7.6] Texto da base vira FLUXOGRAMA sozinho (`fluxo_auto.py`)
- Todo artigo **manual** criado ou editado na ⚙️ vira, em segundo plano e sem clique, um processo no
  **Fluxo interno › Processos**: IT (TO BE) + fluxograma em raias (uma raia por "quem faz"), com início, fim e
  decisões em losango com saídas **Sim / Não**. O artigo sai de cena e o Agente passa a responder pela IT.
- Os artigos que **já estavam** na base são convertidos logo depois que o servidor liga (e de novo a cada 3 h, até dar certo).
- Nada se perde: o que não é passo (prazos, regras, "nunca fazer", perguntas frequentes) vai para as **regras gerais** da IT.
- Processo com o **mesmo nome** já no Fluxo interno: sem IT → recebe passos e fluxograma; com IT → só é ligado (nada sobrescrito).
- **Quem organiza o texto:**
  - `GEMINI_API_KEY` no Render (IA **gratuita** do Google — aistudio.google.com › Get API key). Opcional: `GEMINI_MODEL` (padrão `gemini-2.5-flash`).
  - Sem a chave (ou se a IA falhar): leitura por regras. Escreva assim para sair perfeito:
    - `Etapa 1 — Abrir o caso (CX)` → passo na raia CX (lista `1.` `2.` `3.` também serve)
    - linhas abaixo da etapa → detalhe/regra do passo
    - `Decisão: Conferência OK? Sim → Etapa 6 / Não → Etapa 4` → losango com as duas saídas
    - passo terminado em `?` → losango (Sim segue, Não vai ao fim)
- Desligar o automático: `FLUXO_AUTO=0`. Rotas (⚙️): `GET /api/agente/fluxo/status`, `POST /api/agente/fluxo/previa`,
  `POST /api/agente/fluxo/converter` ({artigo_id}), `POST /api/agente/fluxo/converter-todos`.
- Testes: `python testes_fluxo_auto.py`.
