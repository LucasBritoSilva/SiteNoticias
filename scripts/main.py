"""Ponto de entrada do pipeline: python scripts/main.py

Fluxo:
  nichos -> RSS (falha isolada por nicho) -> deduplicação -> cache de resumos (24 h)
  -> lotes por nicho -> leitura das matérias (URL original, texto, imagem)
  -> para cada lote: Gemini (retentativas + fallback entre modelos) OU modo local sem IA
  -> escolha final (sem duplicados, todos os nichos) -> site em pasta temporária
  -> validação -> troca de docs/ -> cache.

Saída: 0 quando há uma publicação válida (com IA, parcial ou em modo de contingência) ou quando
não há notícias novas (site anterior mantido); 1 em FALHA_CRITICA (nada publicado). Toda
política de nova tentativa fica no Python (gemini.OrquestradorModelos); o workflow não repete.
"""
from __future__ import annotations

import logging
import math
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

import cache
import coleta
import contingencia
import paginas
import resumos
import site_builder
from configuracao import Config
from gemini import (
    GeminiAutenticacao, GeminiClient, GeminiCotaErro, GeminiErro, GeminiIndisponivel, GeminiResumidor,
    OrcamentoEsgotado, OrquestradorModelos, RespostaInvalida, TodosModelosFalharam,
)
from relatorio import Estado, Metricas
from resumos import Grupo, Resumo
from site_builder import Item

RAIZ = Path(__file__).resolve().parent.parent

log = logging.getLogger("pipeline")


def _data(iso: str) -> datetime | None:
    try:
        return datetime.fromisoformat(iso) if iso else None
    except ValueError:
        return None


def _ordenar(grupos: list[Grupo]) -> list[Grupo]:
    """Resumos da IA primeiro; dentro deles, 2+ fontes e mais relevantes primeiro."""
    return sorted(grupos, key=lambda g: (g.origem == "local", len(g.artigos) < 2, -g.relevancia))


def processar_lotes(lotes: list[resumos.Lote], resumidor, met: Metricas) -> tuple[list[Grupo], list[Grupo]]:
    """Cada lote é independente: se a IA falhar em um, só ele vai para o modo local."""
    novos_ia: list[Grupo] = []
    locais: list[Grupo] = []
    for lote in lotes:
        validos = [a for a in lote.artigos if not coleta.fonte_nao_jornalistica("", a.url)]
        if len(validos) < len(lote.artigos):
            met.descartes["rede_social_ou_video"] += len(lote.artigos) - len(validos)
        if not validos:
            continue
        met.lotes_total += 1
        grupos: list[Grupo] = []
        if resumidor is not None and resumidor.disponivel():
            try:
                grupos = resumidor.resumir_lote(validos, lote.nicho, lote.vagas, lote.criterios, lote.excluir)
            except (GeminiErro, RespostaInvalida) as exc:
                met.lotes_falhas.append(f"{lote.nicho}: {tipo_do_erro(exc)}")
                log.warning("Lote '%s' sem IA (%s: %s). Este lote usa o modo local.", lote.nicho, tipo_do_erro(exc), exc)
            else:
                if not grupos:
                    # A IA leu o lote e, pelos critérios do nicho, nada é relevante: o modo local
                    # publicaria justamente o que ela descartou.
                    met.lotes_sem_relevantes.append(lote.nicho)
                    continue
        if grupos:
            met.lotes_ia += 1
            novos_ia += grupos
            continue
        met.lotes_locais += 1
        locais += contingencia.organizar(validos, lote.nicho, lote.vagas)
    return novos_ia, locais


def executar(raiz: Path, resumidor, sessao=None, agora: datetime | None = None,
             config: Config | None = None, metricas: Metricas | None = None) -> Metricas:
    """Roda o pipeline uma vez e devolve as métricas com o estado final.

    Levanta exceção só em falhas que impedem uma publicação segura (o chamador registra
    FALHA_CRITICA); nesse caso docs/ e dados/ não são alterados.
    """
    agora = agora or datetime.now(timezone.utc)
    cfg = config or Config()
    met = metricas or Metricas()
    docs = raiz / "docs"
    staging = raiz / ".staging"
    arquivo_cache = raiz / "dados" / "resumos_gerados.json"
    arquivo_urls = raiz / "dados" / "urls_resolvidas.json"
    if staging.exists():
        shutil.rmtree(staging)
    try:
        return _executar(raiz, resumidor, sessao, agora, cfg, met, docs, staging, arquivo_cache, arquivo_urls)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(staging.parent / (staging.name + "-anterior"), ignore_errors=True)


def _executar(raiz, resumidor, sessao, agora, cfg, met, docs, staging, arquivo_cache, arquivo_urls) -> Metricas:
    config_nichos = coleta.carregar_nichos(raiz / "nichos.json")
    nichos = [n.nome for n in config_nichos]
    met.nichos = nichos
    resultado = coleta.coletar_detalhado(config_nichos, agora)  # levanta erro só se TODOS os feeds falharem
    artigos = resultado.artigos
    met.nichos_com_falha = list(resultado.nichos_com_falha)
    met.consultas = list(resultado.consultas)
    met.coletadas, met.duplicadas, met.mantidas = resultado.coletadas, resultado.duplicadas, len(artigos)
    met.descartes.update(resultado.descartes)

    # 1) Resumos da IA das últimas 24 h não vão de novo ao Gemini.
    entradas = cache.carregar(arquivo_cache, agora)
    reaproveitadas, novos_artigos = cache.planejar(entradas, artigos, resumos.TOTAL_GRUPOS, met.nichos_com_falha,
                                                   nichos)
    met.reaproveitados_cache = len(reaproveitadas)
    if not artigos and not reaproveitadas:
        met.encerrar(Estado.SEM_NOVIDADES, "nenhuma notícia nas últimas 24 h; o site anterior foi mantido")
        return met
    grupos_cache = [cache.grupo_de_entrada(e) for e in reaproveitadas]
    faltam = resumos.TOTAL_GRUPOS - len(reaproveitadas)

    # 2) Lotes por nicho só com o que falta; cada lote vai ao Gemini ou ao modo local.
    robots = paginas.Robots(sessao)
    limitador = paginas.LimitadorPorDominio()
    urls = paginas.CacheUrls(arquivo_urls, agora)
    resolvedor = paginas.Resolvedor(sessao, urls, limitador)
    novos_ia: list[Grupo] = []
    locais: list[Grupo] = []
    if faltam > 0 and novos_artigos:
        cobertos = {resumos.chave_nicho(g.nicho) for g in grupos_cache}
        vagas = resumos.distribuir_vagas(novos_artigos, nichos, faltam, cobertos)
        lotes = resumos.montar_lotes(novos_artigos, vagas, cfg.lote_max_noticias)
        # Cada lote pode devolver um pouco mais do que falta (sem novas chamadas ao Gemini): nichos
        # que voltarem vazios ou com menos grupos são compensados pelos outros; a escolha final
        # (passo 3) corta em TOTAL_GRUPOS.
        pedidos = faltam + math.ceil(faltam * resumos.FOLGA_VAGAS)
        resumos.acrescentar_folga(lotes, resumos.distribuir_vagas(novos_artigos, nichos, pedidos, cobertos))
        por_nome = {resumos.chave_nicho(n.nome): n for n in config_nichos}
        for lote in lotes:
            if (n := por_nome.get(resumos.chave_nicho(lote.nicho))) is not None:
                lote.criterios, lote.excluir = n.criterios, n.excluir
        log.info("Lotes: %s", "; ".join(f"'{l.nicho}': {len(l.artigos)} notícias, {l.vagas} vaga(s)" for l in lotes))
        paginas.enriquecer_artigos([a for l in lotes for a in l.artigos], robots, sessao, resolvedor,
                                   limitador, met.paginas)
        novos_ia, locais = processar_lotes(lotes, resumidor, met)

    # 3) Escolha final: sem fatos repetidos entre lotes e com pelo menos um grupo de cada nicho.
    unicos = resumos.remover_duplicados(_ordenar(grupos_cache) + _ordenar(novos_ia) + _ordenar(locais))
    grupos = _ordenar(resumos.escolher_com_cobertura(unicos, resumos.TOTAL_GRUPOS, lambda g: g.nicho, nichos))
    if not grupos and met.lotes_sem_relevantes and not met.lotes_falhas:
        met.encerrar(Estado.SEM_NOVIDADES, "a IA não achou notícias relevantes pelos critérios dos nichos; "
                                           "o site anterior foi mantido")
        return met
    if not grupos:
        raise RuntimeError("Nenhuma notícia utilizável para publicar.")

    itens: list[Item] = []
    for posicao, grupo in enumerate(grupos, 1):
        local = grupo.origem == "local"
        resumo = Resumo(
            titulo=grupo.titulo,
            resumo=grupo.resumo,
            fontes=[{"nome": a.fonte, "url": a.url or a.link, "titulo": a.titulo, "publicado": a.publicado,
                     "trecho": contingencia.trecho_permitido(a) if local else ""} for a in grupo.artigos],
            origem=grupo.origem,
        )
        slug = f"{posicao:02d}-{site_builder.slugify(resumo.titulo)}"
        imagem = paginas.imagem_do_grupo(grupo.artigos, staging / "img", slug, robots, sessao)
        log.info("[%02d] %s%s (%d fontes, imagem: %s)", posicao, "[LOCAL] " if local else "", resumo.titulo,
                 len(grupo.artigos), imagem or "genérica")
        itens.append(Item(slug=slug, nicho=grupo.nicho, resumo=resumo, imagem=imagem, data=_data(grupo.gerado_em)))

    # 4) Tudo é preparado e validado em .staging; só então docs/ e dados/ são trocados.
    site_builder.gerar_site(itens, nichos, staging, agora)
    novo_cache = staging / "dados" / "resumos_gerados.json"
    # Só os grupos publicados vão ao cache: os extras da folga voltam a concorrer na próxima execução.
    publicados = {id(g) for g in grupos}
    cache.salvar(novo_cache, entradas + [cache.entrada_de_grupo(g, agora) for g in novos_ia if id(g) in publicados],
                 agora)
    urls.caminho = staging / "dados" / "urls_resolvidas.json"
    urls.salvar()
    site_builder.publicar(staging, docs)
    arquivo_cache.parent.mkdir(parents=True, exist_ok=True)
    os.replace(novo_cache, arquivo_cache)
    os.replace(urls.caminho, arquivo_urls)

    met.publicados_ia = sum(1 for g in grupos if g.origem != "local")
    met.publicados_local = len(grupos) - met.publicados_ia
    log.info("Site publicado em %s com %d notícias (IA: %d, modo local: %d).", docs, len(itens),
             met.publicados_ia, met.publicados_local)
    if met.publicados_ia == 0:
        met.encerrar(Estado.MODO_CONTINGENCIA, "publicado sem resumos da IA (organização local)")
    elif met.publicados_local or met.lotes_falhas or met.nichos_com_falha:
        met.encerrar(Estado.SUCESSO_PARCIAL, "parte dos lotes ou nichos sem IA ou sem feed")
    else:
        met.encerrar(Estado.SUCESSO_COMPLETO)
    return met


def tipo_do_erro(exc: BaseException) -> str:
    """Rótulo usado no log para deixar claro o que aconteceu."""
    if isinstance(exc, GeminiCotaErro):
        return "LIMITE DE USO EXCEDIDO (HTTP 429)"
    if isinstance(exc, GeminiIndisponivel):
        return "GEMINI INDISPONÍVEL (HTTP 5xx, rede ou timeout)"
    if isinstance(exc, GeminiAutenticacao):
        return "ACESSO NEGADO (HTTP 401/403 ou chave ausente)"
    if isinstance(exc, OrcamentoEsgotado):
        return "LIMITE DA EXECUÇÃO ATINGIDO"
    if isinstance(exc, TodosModelosFalharam):
        return "TODOS OS MODELOS FALHARAM"
    if isinstance(exc, RespostaInvalida):
        return "RESPOSTA BLOQUEADA" if exc.bloqueada else "RESPOSTA INVÁLIDA"
    if isinstance(exc, GeminiErro):
        return "ERRO DO GEMINI (configuração ou requisição recusada)"
    if isinstance(exc, requests.RequestException):
        return "REDE"
    return "OUTRO"


def configurar_log() -> None:
    """Todos os horários do log em UTC, com o fuso escrito em cada linha."""
    formato = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S UTC")
    formato.converter = time.gmtime
    saida = logging.StreamHandler()
    saida.setFormatter(formato)
    logging.basicConfig(level=logging.INFO, handlers=[saida])


def criar_resumidor(cfg: Config, met: Metricas, sessao=None):
    """Devolve (resumidor, orquestrador) ou (None, None) se não houver chave: aí tudo é local."""
    try:
        cliente = GeminiClient(config=cfg, sessao=sessao)
    except GeminiAutenticacao as exc:
        met.gemini_motivo_sem_ia = str(exc)
        log.warning("%s O site será atualizado em MODO DE CONTINGÊNCIA (sem IA).", exc)
        return None, None
    orquestrador = OrquestradorModelos(cliente, cfg)
    return GeminiResumidor(orquestrador, cfg), orquestrador


def registrar_resumo(met: Metricas) -> None:
    log.info("=" * 20 + " RESUMO DA EXECUÇÃO " + "=" * 20)
    for linha in met.linhas():
        log.info("%s", linha)
    met.escrever_job_summary()
    if os.environ.get("GITHUB_ACTIONS") == "true" and met.estado:
        if met.estado is Estado.FALHA_CRITICA:
            print(f"::error::FALHA_CRITICA: {met.motivo}. Nada foi publicado; o site anterior continua no ar.")
        elif met.estado in (Estado.MODO_CONTINGENCIA, Estado.SUCESSO_PARCIAL):
            print(f"::warning::{met.estado.value}: {met.motivo}. "
                  f"Publicadas {met.publicados} notícias ({met.publicados_local} sem IA).")
        elif met.estado is Estado.SEM_NOVIDADES:
            print(f"::notice::SEM_NOVIDADES: {met.motivo}.")


def main() -> int:
    """Faz uma atualização. Devolve 0 se publicou (ou não havia novidades) e 1 em falha crítica."""
    configurar_log()
    met = Metricas()
    cfg = Config.do_ambiente()
    log.info("Início da geração. Configuração: %s", cfg.descrever())
    orquestrador = None
    try:
        resumidor, orquestrador = criar_resumidor(cfg, met)
        executar(RAIZ, resumidor, config=cfg, metricas=met)
    except Exception as exc:  # noqa: BLE001 - qualquer falha aqui impede a publicação segura
        log.exception("Falha crítica durante a geração.")
        met.encerrar(Estado.FALHA_CRITICA, f"{tipo_do_erro(exc)}: {exc}")
    finally:
        if orquestrador is not None:
            met.gemini = orquestrador.relatorio()
    if met.estado is None:
        met.encerrar(Estado.FALHA_CRITICA, "execução terminou sem estado")
    registrar_resumo(met)
    return met.estado.codigo_saida


if __name__ == "__main__":
    sys.exit(main())
