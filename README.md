# SiteNoticias — Portal de Notícias com Inteligência Artificial

O **SiteNoticias** é um projeto pessoal desenvolvido com o objetivo de criar um portal de notícias que utiliza **inteligência artificial para organizar, resumir e atualizar conteúdos automaticamente**.

A proposta é reunir notícias recentes em um único ambiente, facilitando o acesso às informações de maneira prática e organizada.

> **O site é em inglês.** Toda a interface (título, cartões, botões, datas, avisos e rodapé) e o texto
> principal de cada notícia estão em inglês. As fontes são brasileiras, em português: a versão em
> português de cada notícia continua disponível, mas só **dentro da página da notícia**, num bloco
> recolhido ("Ler em português"). Veja [Idioma do site](#idioma-do-site).

## Como funciona?

O projeto possui um processo automatizado de atualização das notícias:

1. **Coleta de notícias:** o sistema faz as buscas de cada tema no Google Notícias e fica com as notícias das últimas 24 horas (ou da janela definida para o tema).
2. **Processamento com IA:** a inteligência artificial **Google Gemini** analisa as notícias de cada tema em lotes pequenos.
3. **Organização do conteúdo:** notícias relacionadas ao mesmo acontecimento são agrupadas, evitando conteúdos repetidos.
4. **Geração de resumos:** a IA produz, na mesma chamada, o título e o resumo em **inglês** (principais) e em **português**, com base nas fontes encontradas.
5. **Atualização automática:** o GitHub Actions executa o processo uma vez ao dia, mantendo o portal atualizado sem intervenção manual.

Se o Gemini estiver indisponível, o site é atualizado mesmo assim, em **modo de contingência**: as
notícias são organizadas sem IA, com as manchetes, os veículos, as datas e os links originais.

## Tecnologias utilizadas

- **Google Gemini:** análise, organização e geração de resumos com inteligência artificial.
- **Google Notícias:** fonte de coleta das notícias.
- **GitHub Actions:** automação das atualizações.
- **GitHub Pages:** hospedagem e publicação do site.

## Objetivo do projeto

O SiteNoticias foi criado como um projeto pessoal para explorar a integração entre **inteligência artificial, automação e desenvolvimento web**.

Além de disponibilizar notícias de forma organizada, o projeto demonstra como a IA pode ser utilizada em aplicações práticas para processar informações e automatizar tarefas que normalmente exigiriam intervenção humana.

## Acesse o projeto

- **Site:** https://lucasbritosilva.github.io/SiteNoticias/

## Horário de execução

O site é atualizado automaticamente uma vez por dia. O GitHub Actions usa UTC.

| UTC | Mato Grosso do Sul (UTC-4) | Brasília (UTC-3) | cron |
|---|---|---|---|
| 22:17 | 18:17 | 19:17 | `17 22 * * *` |

Se o Gemini estiver indisponível nesse horário, o site é atualizado em modo de contingência (sem IA).
O GitHub pode atrasar (ou, sob muita carga, descartar) execuções agendadas.
Também dá para rodar na hora pelo gatilho manual (`workflow_dispatch`); se já houver uma
atualização em andamento, a manual espera na fila.

## Idioma do site

O site é publicado em **inglês** (`<html lang="en">`). As matérias de origem são em português.

| Onde | Idioma |
|---|---|
| Página inicial: título do site, cartões (título de cada notícia), botões, selos, data, rodapé | Inglês |
| Página da notícia: título, resumo, datas, avisos, lista de fontes ("Sources") | Inglês |
| Página da notícia: bloco "Ler em português" (título e resumo em português), recolhido por padrão | Português |
| Manchetes originais na lista de fontes (marcadas com `lang="pt-BR"`) | Português, como publicadas |
| Nomes dos nichos (`nome` em `nichos.json`) | O que estiver escrito no arquivo; hoje, em inglês |
| Página `editar.html` (edição de nichos, ferramenta administrativa, `noindex`) | Português |

Como funciona:

- **Uma única chamada por lote.** O Gemini devolve, para cada grupo, `titulo` e `resumo` em português
  e `titulo_en` e `resumo_en` em inglês. Não há chamada extra de tradução. O prompt exige tradução
  fiel: mesmo conteúdo e mesmo número de parágrafos, sem acrescentar, omitir ou alterar fatos,
  números, nomes ou datas, e com nomes próprios mantidos.
- **Validação.** Um grupo só é aceito se tiver as quatro peças. O inglês precisa ter pelo menos 80%
  do tamanho mínimo do português (ou 60 caracteres, quando há só manchete). Grupo incompleto é
  descartado; se nenhum servir, vale a regra normal de fallback entre modelos.
- **Página da notícia.** O bloco em inglês vem primeiro; o português fica num `<details lang="pt-BR">`,
  que funciona sem JavaScript. O aviso de "Limited information" aparece nos dois idiomas.
- **Cartão da página inicial.** Mostra só o título em inglês. O link e o nome do arquivo da notícia
  (`resumos/NN-titulo-em-ingles.html`) também usam o título em inglês.
- **Modo de contingência (sem IA).** Não há tradução sem IA. Esses cartões mostram a manchete original
  em português (`lang="pt-BR"`), o selo "No AI summary (Portuguese only)" e, na página, as explicações
  em inglês com os trechos dos veículos em português.
- **Cache.** `dados/resumos_gerados.json` guarda também `titulo_en` e `resumo_en`. Uma entrada sem a
  versão em inglês (por exemplo, de antes desta mudança) **não é reaproveitada**: o resumo é refeito
  na próxima execução com o Gemini disponível. Na primeira atualização depois da mudança, o cache
  anterior é, portanto, descartado.
- **Custo.** A saída por lote fica quase duas vezes maior. Por isso o padrão de `GEMINI_MAX_TOKENS_SAIDA`
  passou de 8192 para 12288. O número de chamadas não muda, e os limites de chamadas, tempo e tokens
  da execução continuam valendo.
- **Nomes dos nichos.** Aparecem como estão em `nichos.json`; por isso os nichos padrão foram
  renomeados para `Politics`, `Technology`, `Entertainment`, `Sports` e
  `Regional news`. As consultas e os critérios continuam em português, pois orientam a busca e o
  Gemini sobre fontes em português. Renomear um nicho descarta o cache dos resumos dele.

## Arquitetura da atualização

```text
nichos.json -> Google Notícias (RSS, consultas em rodadas entre os nichos, espaçadas; falha isolada por consulta)
            -> filtros: janela do nicho, termos excluídos, só português, sem vídeos/redes sociais
            -> remoção de duplicadas; até 5 notícias por consulta (rodízio entre as consultas)
            -> cache de resumos (24 h): o que já foi resumido não volta ao Gemini
            -> lotes por nicho (só o que falta para o limite do nicho; cada lote pode devolver uns 50% a mais de grupos)
            -> leitura das matérias (URL original, trecho, imagem; respeita robots.txt)
            -> para cada lote (com os critérios editoriais do nicho):
                 Gemini, modelo principal ── falha temporária ──> nova tentativa (≈5 s, ≈15 s)
                   └── continua falhando ──> próximo modelo da lista
                         └── todos falharam ──> modo local (sem IA) só para aquele lote
            -> só entra notícia com imagem válida (og:image, JSON-LD, <img> da matéria; logotipos são recusados)
            -> site com menos de 6: uma reposição (só IA, candidatas não avaliadas)
            -> escolha final (6 no site, no máximo 2 por nicho com 5 nichos, por relevância e data, sem fatos repetidos)
            -> site em pasta temporária -> validação -> troca de docs/ e dados/
```

| Arquivo | Papel |
|---|---|
| `scripts/main.py` | Orquestra o fluxo, decide o estado final e o código de saída |
| `scripts/coleta.py` | Feeds RSS, consulta por nicho, retentativas do feed, filtros e deduplicação |
| `scripts/paginas.py` | URL original, robots.txt, leitura das matérias, limite por domínio, cache de URLs |
| `scripts/gemini.py` | Cliente REST, classificação de erros, retentativas, fallback, circuit breaker, prompt e validação |
| `scripts/resumos.py` | Regras dos grupos, divisão em lotes, escolha final e deduplicação entre lotes |
| `scripts/contingencia.py` | Modo local, sem IA |
| `scripts/cache.py` | Cache dos resumos da IA (`dados/resumos_gerados.json`) |
| `scripts/site_builder.py` | Páginas HTML, validação e publicação segura em `docs/` |
| `scripts/relatorio.py` | Estados da execução, métricas, resumo no log e no Job Summary |
| `scripts/configuracao.py` | Configuração por variáveis de ambiente |

### Nichos (`nichos.json`)

Cada nicho separa o que aparece no site (`nome`) das buscas feitas no Google Notícias (`consultas`).
Dá para editar pelo arquivo ou pela página `editar.html` do site.

```json
{
  "nichos": [
    {
      "nome": "Sports",
      "consultas": ["Corinthians", "Corinthians (\"sub-17\" OR \"sub-20\" OR base)"],
      "criterios": "Priorizar o Corinthians, buscando aproximadamente 50% da cobertura...",
      "excluir": ["palpites de apostas"],
      "janela_dias": 1
    }
  ]
}
```

| Campo | Obrigatório | O que faz |
|---|---|---|
| `nome` | sim | Nome do nicho no site, exibido como está (o site é em inglês; até 100 caracteres, sem repetir). |
| `consultas` | sim | Buscas enviadas ao Google Notícias como estão escritas: aspas para frase exata, `OR` para alternativas e parênteses para agrupar (`A ("x" OR "y")` não é o mesmo que `A "x" OR "y"`). O filtro de data (`when:`) é colocado automaticamente; não o escreva. |
| `criterios` | não | Orientações editoriais para o Gemini selecionar, filtrar e priorizar. **Não** são termos de busca. Proporções citadas são metas flexíveis, não cotas. |
| `excluir` | não | Assuntos descartados antes do Gemini: a notícia sai se o título ou a descrição contiver o termo (sem diferenciar maiúsculas e acentos). |
| `janela_dias` | não | Quantos dias para trás buscar (1 a 7). Sem o campo: últimas 24 horas. |

Limites: 10 nichos, 5 consultas por nicho e 30 consultas no total (as buscas são espaçadas de
3 s; o Google Notícias passa a recusar com HTTP 429 depois de umas 30 buscas seguidas). Uma entrada
inválida é ignorada com aviso no log; as outras continuam valendo.

- Cada nicho guarda até 5 notícias por consulta (entre 10 e 20 no total), em rodízio entre as
  consultas, para uma busca muito movimentada não ocupar todas as vagas.
- Manchetes em inglês são descartadas (o feed já é pedido em português do Brasil).
- Se o Gemini concluir, pelos critérios, que nada de um lote é relevante, o lote fica sem notícia
  (não vai para o modo local, que publicaria justamente o que a IA descartou).
- Uma consulta com erro não derruba o nicho; o nicho só conta como falho se todas as consultas
  falharem. As consultas são feitas em rodadas (a 1ª de cada nicho, depois a 2ª...), para que uma
  interrupção não deixe nichos inteiros sem notícia. Depois de 3 respostas 429 seguidas, a coleta
  pausa 60 s e repete as consultas recusadas (até 2 vezes); depois disso, ou passados 7 minutos, para.
- O site mostra **6 notícias no total**, priorizando as mais relevantes e recentes, sem garantia. Para
  nenhum nicho ocupar tudo, cada um tem um limite (o total dividido pelos nichos, no mínimo 2: com 5
  nichos, 2 cada). Primeiro entra a melhor de cada nicho; as vagas que sobram vão para as melhores
  restantes. Isso também reduz as chamadas ao Gemini.
  **Toda notícia publicada tem imagem**: a imagem vem da matéria (og:image, twitter:image, JSON-LD,
  `image_src` ou a primeira `<img>` do artigo); logotipos, ícones e imagens padrão são recusados. Se
  um grupo não tem imagem válida, a vaga passa para o seguinte do mesmo nicho. Se faltar notícia em um
  nicho depois dos lotes, há **uma** reposição: no máximo um lote por nicho, com candidatas que a IA
  ainda não viu, dentro dos mesmos limites de chamadas, tempo e tokens. A reposição não usa o modo
  local. Se nenhuma notícia tiver imagem, o site anterior é mantido.
- O tamanho do resumo acompanha o texto lido. Com só manchetes ou trechos curtos (menos de 1000
  caracteres no grupo), o resumo pode ser de 1 ou 2 frases e a página avisa "Limited information" (e "Informação limitada" no bloco em português).
- Só os resumos publicados vão para o cache: os extras que sobraram voltam a concorrer na próxima
  execução.
- O formato antigo (lista de textos, ex.: `"nichos": ["Economia"]`) continua aceito: o texto é o
  nome e a busca é a frase exata. Ao salvar pela página, ele é gravado no formato novo.

### Modelos do Gemini e fallback

O projeto não depende mais do alias `gemini-flash-latest`. A ordem padrão é:

1. `gemini-3.5-flash-lite` (leve, estável)
2. `gemini-3.6-flash` (estável)
3. `gemini-3.1-flash-lite` (estável)

Os três aparecem como estáveis, com nível gratuito e saída estruturada na documentação oficial
consultada em 03/12/2026. A disponibilidade para a chave do projeto não foi confirmada pela API,
porque a chave não estava disponível durante a correção. Para trocar a ordem, crie a variável do
repositório `GEMINI_MODELS` (ex.: `gemini-3.6-flash,gemini-3.5-flash-lite`).

Regras de nova tentativa, todas em `scripts/gemini.py` (o workflow não repete nada):

| Situação | O que acontece |
|---|---|
| HTTP 500, 502, 503, 504, falha de rede, timeout | Repete no mesmo modelo após ≈5 s e ≈15 s (com jitter ±20% e respeitando `Retry-After`); depois passa ao próximo modelo |
| HTTP 429 por minuto | Espera o tempo pedido pela API (até 60 s) e repete; se pedir mais, passa ao próximo modelo |
| HTTP 429 de cota diária ou limite zero | Não repete aquele modelo; passa ao próximo |
| HTTP 404 (modelo inexistente) | Desliga o modelo na execução e passa ao próximo |
| HTTP 400 | Não repete igual; se a recusa for sobre o nível de raciocínio, repete uma vez sem ele; senão, próximo modelo |
| HTTP 401 / 403 | Para de chamar o Gemini na execução inteira (chave ou permissão); tudo vai para o modo local |
| JSON inválido, resposta vazia ou cortada | Próximo modelo |
| Resposta bloqueada pelo filtro de segurança | Aquele lote vai para o modo local |

Um modelo com 3 falhas temporárias seguidas é desligado até o fim da execução (circuit breaker).
Há limites por execução: 24 chamadas, 900 s gastos com o Gemini e 450 mil tokens. Ao atingir
qualquer um, o restante vai para o modo local.

### Modo de contingência (sem IA)

Usado para um lote quando nenhum modelo o atende, ou para tudo quando não há chave ou o Gemini
está fora do ar. Ele:

- agrupa só manchetes muito parecidas, de veículos diferentes;
- mantém as manchetes, os veículos, os links e as datas de publicação originais;
- mostra, no máximo, um trecho curto publicado pelo próprio veículo, entre aspas e atribuído, e
  só quando o `robots.txt` permite ler a página;
- marca o cartão com "No AI summary (Portuguese only)" e explica isso na página da notícia, em inglês.

Nada é inventado nem apresentado como resumo de IA. O que o modo local publica não entra no cache
de resumos: na próxima execução com o Gemini disponível, essas notícias podem ganhar resumo.

### Estados da execução

| Estado | Significado | Código de saída |
|---|---|---|
| `SUCESSO_COMPLETO` | Tudo publicado com resumos da IA | 0 |
| `SUCESSO_PARCIAL` | Parte dos lotes em modo local, ou feed de algum nicho com falha | 0 (com aviso) |
| `MODO_CONTINGENCIA` | Publicado sem nenhum resumo da IA | 0 (com aviso) |
| `SEM_NOVIDADES` | Nenhuma notícia nova (ou a IA não achou nada relevante pelos critérios); o site anterior foi mantido | 0 |
| `FALHA_CRITICA` | Sem dados confiáveis (ex.: todos os feeds falharam); nada publicado | 1 |

O resumo de cada execução aparece no fim do log e no **Job Summary** da execução no GitHub Actions:
duração, meta e total publicado, contagens por nicho (e o motivo de um nicho ficar sem notícia: coleta,
feed vazio, falta de candidatas, rejeição editorial, falha da IA ou corte posterior), resumos novos,
do cache e do modo local, notícias descartadas por falta de imagem válida, por causa, notícias coletadas, duplicadas e descartadas, lotes, chamadas e códigos HTTP por modelo,
retentativas, fallbacks, tokens e notícias publicadas. Chaves e tokens nunca são registrados.

### Proteção do site publicado

- Tudo é gerado e validado numa pasta temporária (`.staging`): nenhuma página vazia, truncada, sem
  cartão correspondente ou com link interno quebrado chega a `docs/`.
- A troca de `docs/` desfaz a operação se algo falhar no meio.
- Em falha crítica ou tempo esgotado, o workflow devolve `docs/` e `dados/` ao último commit e não
  envia nada; o site anterior continua no ar.
- Se todas as consultas de um nicho falharem, os resumos da IA desse nicho com menos de 24 horas são mantidos,
  com a data em que foram gerados.

### Configuração (opcional)

Variáveis de ambiente lidas pelo script; no GitHub, `GEMINI_MODELS` já é repassada a partir das
variáveis do repositório. Valores inválidos são ignorados e o padrão vale.

| Variável | Padrão | Descrição |
|---|---|---|
| `GEMINI_API_KEY` | (secret) | Chave do Gemini; sem ela, o site é atualizado em modo de contingência |
| `GEMINI_MODELS` | `gemini-3.5-flash-lite,gemini-3.6-flash,gemini-3.1-flash-lite` | Ordem dos modelos |
| `GEMINI_MODEL` | — | Compatibilidade: sem `GEMINI_MODELS`, vira o primeiro da lista padrão |
| `GEMINI_TIMEOUT_CONEXAO` / `GEMINI_TIMEOUT_LEITURA` | 10 / 120 | Segundos por requisição |
| `GEMINI_TENTATIVAS_POR_MODELO` | 3 | Inclui a primeira |
| `GEMINI_BACKOFF_BASE` / `GEMINI_BACKOFF_FATOR` | 5 / 3 | Esperas ≈5 s, ≈15 s |
| `GEMINI_ESPERA_MAXIMA` | 60 | Espera maior que isso: próximo modelo |
| `GEMINI_FALHAS_PARA_ABRIR_CIRCUITO` | 3 | Falhas seguidas que desligam um modelo |
| `GEMINI_MAX_CHAMADAS` | 24 | Por execução |
| `GEMINI_ORCAMENTO_SEGUNDOS` | 900 | Tempo total com o Gemini por execução |
| `GEMINI_MAX_TOKENS_EXECUCAO` | 450000 | Tokens por execução (conforme informado pela API) |
| `GEMINI_INTERVALO_MINIMO` | 4 | Segundos entre duas chamadas |
| `GEMINI_MAX_TOKENS_SAIDA` | 12288 | Por resposta (inclui as duas versões do texto) |
| `GEMINI_NIVEL_RACIOCINIO` | `minimal` | `off` para não enviar `thinkingConfig` |
| `LOTE_MAX_NOTICIAS` | 6 | Notícias por lote |
| `MAX_CARACTERES_POR_NOTICIA` / `MAX_CARACTERES_PROMPT` | 1800 / 20000 | Tamanho do texto enviado |

### Caches

- `dados/resumos_gerados.json`: resumos da IA das últimas 24 horas (com modelo e datas reais das
  matérias). É gravado só depois de uma publicação válida; uma nova execução manda ao Gemini apenas
  o que ainda falta. Notícias antigas não viram recentes: o cache vence em 24 horas e só é usado
  enquanto a notícia continua no feed das últimas 24 horas.
- `dados/urls_resolvidas.json`: link do Google Notícias → endereço original da matéria (72 horas).
  Guarda só endereços, nenhum texto das matérias. Evita repetir a resolução e os HTTP 429 do Google.

## Executar manualmente

No GitHub: **Actions → Atualizar notícias → Run workflow** (branch `main`). Se houver uma
atualização em andamento, a manual espera na fila. O estado final aparece no Job Summary.

No computador:

```bash
pip install -r requirements-dev.txt
GEMINI_API_KEY=... python scripts/main.py   # sem a chave, roda em modo de contingência
python -m pytest                            # testes (Gemini e rede sempre simulados)
```

Rodar `scripts/main.py` localmente altera `docs/` e `dados/` da sua cópia; descarte com
`git checkout -- docs dados` se não quiser publicar.

## Quando a atualização falha

- Falhas do Gemini não impedem a atualização: o lote afetado (ou o site todo) é publicado em modo
  de contingência e a execução termina com sucesso, com aviso no log.
- Só uma falha crítica (por exemplo, nenhum feed pôde ser lido) termina com erro. Nesse caso nada é
  publicado e o site anterior continua no ar até o próximo agendamento.
- Não há mais espera fixa de 1 hora nem segunda execução do script: as retentativas acontecem em
  segundos, dentro da mesma execução. Uma execução com o Gemini totalmente fora do ar leva poucos
  minutos.
