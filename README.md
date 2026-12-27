# SiteNoticias

Portal de notícias atualizado todos os dias, sem intervenção manual. O pipeline coleta notícias em
feeds RSS do Google Notícias, agrupa as que tratam do mesmo fato, gera resumos com o Google Gemini e
publica um site estático no GitHub Pages.

**Demonstração:** https://lucasbritosilva.github.io/SiteNoticias/

O site é em inglês; a versão em português de cada notícia fica num bloco recolhido dentro da página.

## Funcionalidades

- Coleta por nicho (temas configuráveis em `nichos.json`, editáveis também pela página `editar.html`).
- Agrupamento de notícias do mesmo acontecimento e remoção de duplicadas.
- Título e resumo em inglês e em português, gerados na mesma chamada à IA.
- Seleção das 6 notícias mais relevantes e recentes, no máximo 2 por nicho e só com imagem válida.
- Atualização diária pelo GitHub Actions, com resumo da execução (Job Summary).
- Site estático gerado por Python, sem JavaScript obrigatório para ler as notícias.

## Tecnologias

- **Python 3.12:** `requests`, `feedparser` e `beautifulsoup4`.
- **Google Gemini (API REST):** agrupamento e resumos, com saída estruturada em JSON.
- **Google Notícias (RSS):** fonte das notícias.
- **GitHub Actions e GitHub Pages:** automação e hospedagem.
- **Pytest:** testes automatizados.

## Arquitetura

```mermaid
flowchart TD
    A[GitHub Actions<br/>agendamento diário] --> B[Coleta RSS por nicho<br/>filtros e deduplicação]
    B --> C{Resumo já<br/>em cache?}
    C -- sim --> H
    C -- não --> D[Leitura das matérias<br/>texto, imagem, robots.txt]
    D --> E[Gemini em lotes<br/>fallback entre modelos]
    E -- falha em todos os modelos --> F[Modo de contingência<br/>sem IA]
    E --> H[Seleção final<br/>6 notícias com imagem]
    F --> H
    H --> I[Site gerado em pasta temporária<br/>e validado]
    I --> J[Publicação em docs/<br/>GitHub Pages]
```

Módulos principais em `scripts/`: `main.py` (orquestração), `coleta.py` (RSS e filtros),
`paginas.py` (leitura das matérias), `gemini.py` (cliente de IA), `resumos.py` (agrupamento e
seleção), `contingencia.py` (modo sem IA), `cache.py`, `site_builder.py` (HTML e publicação) e
`relatorio.py` (métricas e Job Summary).

## Diferenciais técnicos

- **Automação com GitHub Actions:** execução agendada e manual, fila sem concorrência, limite de tempo
  e commit dos resultados pelo próprio workflow.
- **Integração com IA e feeds:** cliente REST do Gemini com saída estruturada e validação do que a
  IA devolve; coleta de feeds RSS com falha isolada por consulta.
- **Retentativas e fallback entre modelos:** erros temporários são repetidos com espera crescente; se
  o modelo continua falhando, passa-se ao próximo da lista.
- **Circuit breaker:** um modelo com falhas seguidas é desligado até o fim da execução, para não
  gastar tempo e cota.
- **Modo de contingência:** sem IA ou sem chave, o site é atualizado mesmo assim, com as manchetes,
  os veículos e os links originais, sem inventar resumos.
- **Cache e economia de requisições:** resumos já gerados e URLs já resolvidas são reaproveitados, e
  limites por execução controlam chamadas, tempo e tokens.
- **Deduplicação:** notícias repetidas entre consultas, nichos e lotes são unificadas.
- **Publicação segura:** o site é gerado e validado numa pasta temporária; se algo falhar, o site
  anterior continua no ar.
- **Respeito às fontes:** leitura de matérias com `robots.txt` e limite por domínio.
- **Código modular e testado:** módulos com responsabilidades separadas e testes que simulam o
  Gemini e a rede.

## Execução local

```bash
pip install -r requirements-dev.txt
GEMINI_API_KEY=... python scripts/main.py   # sem a chave, roda em modo de contingência
```

A execução altera `docs/` e `dados/` da sua cópia; descarte com `git checkout -- docs dados`.

## Testes

```bash
python -m pytest
```

Cobrem coleta, cliente do Gemini (retentativas, fallback e circuit breaker), cache, seleção,
modo de contingência, geração do site e o workflow. O Gemini e a rede são sempre simulados.

## Documentação técnica

Horários, configuração dos nichos, limites, tratamento de erros HTTP, variáveis de ambiente,
estados de execução e regras internas estão em [DOCUMENTACAO.md](DOCUMENTACAO.md).
