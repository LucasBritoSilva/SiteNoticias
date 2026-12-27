"""Ponto de entrada do pipeline: python scripts/main.py

Fluxo:
  nichos -> RSS (falha isolada por nicho) -> deduplicação -> cache de resumos (24 h)
  -> lotes por nicho -> leitura das matérias (URL original, texto, imagem)
  -> para cada lote: Gemini (retentativas + fallback entre modelos) OU modo local sem IA
  -> imagem de cada grupo candidato (sem imagem válida, o grupo não é publicado)
  -> nicho com menos de 6 notícias com imagem: uma reposição (só IA, candidatas ainda não avaliadas,
     no máximo um lote por nicho)
  -> escolha final (até 6 por nicho, sem duplicados) -> site em pasta temporária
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
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from itertools import zip_longest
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


def processar_lotes(lotes: list[resumos.Lote], resumidor, met: Metricas,
                    usar_local: bool = True) -> tuple[list[Grupo], list[Grupo]]:
    """Cada lote é independente: se a IA falhar em um, só ele vai para o modo local (na
    reposição, `usar_local=False`: sem a IA não se publica a mais)."""
    novos_ia: list[Grupo] = []
    locais: list[Grupo] = []
    for lote in lotes:
        validos = [a for a in lote.artigos if not coleta.fonte_nao_jornalistica("", a.url)]
        if len(validos) < len(lote.artigos):
            met.descartes["rede_social_ou_video"] += len(lote.artigos) - len(validos)
        if not validos:
            continue
        met.lotes_total += 1
        nicho = met.nicho(lote.nicho)
        grupos: list[Grupo] = []
        if resumidor is not None and resumidor.disponivel():
            nicho["avaliadas_ia"] += len(validos)
            try:
                grupos = resumidor.resumir_lote(validos, lote.nicho, lote.vagas, lote.criterios, lote.excluir)
            except (GeminiErro, RespostaInvalida) as exc:
                met.lotes_falhas.append(f"{lote.nicho}: {tipo_do_erro(exc)}")
                nicho["falha_ia"] = tipo_do_erro(exc)
                log.warning("Lote '%s' sem IA (%s: %s). Este lote usa o modo local.", lote.nicho, tipo_do_erro(exc), exc)
            else:
                if not grupos:
                    # A IA leu o lote e, pelos critérios do nicho, nada é relevante: o modo local
                    # publicaria justamente o que ela descartou.
                    met.lotes_sem_relevantes.append(lote.nicho)
                    continue
        if grupos:
            met.lotes_ia += 1
            nicho["grupos"] += len(grupos)
            novos_ia += grupos
            continue
        if not usar_local:
            continue
        met.lotes_locais += 1
        organizados = contingencia.organizar(validos, lote.nicho, lote.vagas)
        nicho["grupos"] += len(organizados)
        locais += organizados
    return novos_ia, locais


class Imagens:
    """A imagem de cada grupo candidato, baixada uma única vez (em paralelo, quando se prepara
    uma lista). Grupo sem imagem válida fica registrado com o motivo e não é publicado."""

    def __init__(self, pasta: Path, robots, sessao=None):
        self.pasta, self.robots, self.sessao = pasta, robots, sessao
        self._arquivo: dict[int, str | None] = {}
        self.falhas: dict[int, tuple[Grupo, str]] = {}

    @staticmethod
    def _nome(g: Grupo) -> str:
        return cache.id_do_grupo([a.link for a in g.artigos])

    def _baixar(self, g: Grupo) -> None:
        motivos: list[str] = []
        arquivo = paginas.imagem_do_grupo(g.artigos, self.pasta, self._nome(g), self.robots, self.sessao,
                                          motivos=motivos)
        self._arquivo[id(g)] = arquivo
        if not arquivo:
            motivos += [a.motivo_sem_imagem for a in g.artigos if a.motivo_sem_imagem]
            if not motivos and any("news.google.com" in (a.url or a.link) for a in g.artigos):
                motivos = ["link do Google Notícias não resolvido"]
            self.falhas[id(g)] = (g, motivos[0] if motivos else "nenhuma fonte informou imagem")

    def preparar(self, grupos: list[Grupo]) -> None:
        novos = [g for g in grupos if id(g) not in self._arquivo]
        with ThreadPoolExecutor(max_workers=paginas.TRABALHADORES) as pool:
            list(pool.map(self._baixar, novos))

    def __call__(self, g: Grupo) -> str | None:
        if id(g) not in self._arquivo:
            self._baixar(g)
        return self._arquivo[id(g)]

    def contabilizar(self, met: Metricas) -> None:
        for g, motivo in self.falhas.values():
            met.nicho(g.nicho)["sem_imagem"] += 1
            met.sem_imagem[motivo] += 1


def selecionar(candidatos: list[Grupo], nichos: list[str], imagens: Imagens,
               total: int = resumos.TOTAL_GRUPOS, por_nicho: int | None = None) -> list[Grupo]:
    """Até `total` grupos no site, só com imagem válida e no máximo `por_nicho` em cada nicho.

    Primeiro a melhor de cada nicho (na ordem de nichos.json); as vagas que sobram vão para as
    melhores restantes, de qualquer nicho. Vale `resumos.prioridade` (relevância e data). Um grupo sem
    imagem, ou que repete um fato já escolhido, é pulado. O resultado sai agrupado por nicho."""
    por_nicho = por_nicho or resumos.limite_por_nicho(len(nichos), total)
    ordenados = sorted(candidatos, key=resumos.prioridade)
    por = {resumos.chave_nicho(n): [g for g in ordenados if resumos.chave_nicho(g.nicho) == resumos.chave_nicho(n)]
           for n in nichos}
    imagens.preparar([g for fila in por.values() for g in fila[:por_nicho + 2]])
    escolhidos: list[Grupo] = []
    quantos: Counter = Counter()

    def tentar(g: Grupo) -> None:
        chave = resumos.chave_nicho(g.nicho)
        if len(escolhidos) >= total or quantos[chave] >= por_nicho or g in escolhidos:
            return
        if len(resumos.remover_duplicados(escolhidos + [g])) == len(escolhidos) or not imagens(g):
            return
        escolhidos.append(g)
        quantos[chave] += 1

    for n in nichos:  # 1ª passada: a melhor de cada nicho (a próxima da fila se faltar imagem)
        for g in por[resumos.chave_nicho(n)]:
            tentar(g)
            if quantos[resumos.chave_nicho(n)]:
                break
    for g in ordenados:  # 2ª passada: as vagas que sobraram, pelas melhores restantes
        tentar(g)
    ordem = {resumos.chave_nicho(n): i for i, n in enumerate(nichos)}
    return sorted(escolhidos, key=lambda g: (ordem.get(resumos.chave_nicho(g.nicho), len(ordem)),
                                             resumos.prioridade(g)))


def repor(novos: list, avaliados: set[str], escolhidos: list[Grupo], nichos: list[str], config_nichos: dict,
          resumidor, met: Metricas, enriquecer, tamanho_lote: int,
          por_nicho: int | None = None, total: int = resumos.TOTAL_GRUPOS) -> list[Grupo]:
    """Uma única passada, só se o site tem menos de `total` notícias: completa os nichos com menos de
    `por_nicho` (com imagem), usando candidatas que a IA ainda não viu.

    No máximo um lote por nicho, os mais desfalcados primeiro. Os limites de chamadas, tempo e
    tokens do Gemini continuam valendo. Sem modo local: não se publica a mais sem a IA."""
    if resumidor is None:
        return []
    extras: list[Grupo] = []
    if len(escolhidos) >= total:
        return extras
    por_nicho = por_nicho or resumos.limite_por_nicho(len(nichos), total)
    quantos = Counter(resumos.chave_nicho(g.nicho) for g in escolhidos)
    for nome in sorted(nichos, key=lambda n: quantos[resumos.chave_nicho(n)]):
        faltam = por_nicho - quantos[resumos.chave_nicho(nome)]
        if faltam <= 0:
            continue
        if not resumidor.disponivel():
            break
        candidatas = [a for a in novos if resumos.chave_nicho(a.nicho) == resumos.chave_nicho(nome)
                      and a.link not in avaliados and not resumos.ja_coberto(a, escolhidos + extras)]
        if not candidatas:
            continue
        pool = resumos.selecionar_pool(candidatas, max(2, tamanho_lote))
        n = config_nichos[resumos.chave_nicho(nome)]
        # com folga: um grupo pode ficar sem imagem ou repetir um fato já escolhido
        vagas = min(len(pool), faltam + math.ceil(faltam * resumos.FOLGA_VAGAS))
        lote = resumos.Lote(nome, vagas, pool, n.criterios, n.excluir)
        avaliados.update(a.link for a in pool)
        met.lotes_reposicao += 1
        log.info("Reposição (faltam %d): '%s' com %d candidatas ainda não avaliadas.", faltam, nome, len(pool))
        enriquecer(pool)
        ia, _ = processar_lotes([lote], resumidor, met, usar_local=False)
        extras += ia
    return extras


def _motivo_sem_publicacao(d: dict) -> str:
    """Por que um nicho ficou sem notícia: coleta, candidatas, IA ou etapas seguintes."""
    if d["consultas"] and d["consultas_falhas"] == d["consultas"]:
        return "falha de coleta: todas as consultas falharam"
    parcial = f" ({d['consultas_falhas']} consulta(s) com falha)" if d["consultas_falhas"] else ""
    if d["consultas"] and not d["no_feed"]:
        return "feed vazio na janela do nicho" + parcial
    if not d["candidatas"]:
        return "nenhuma candidata depois dos filtros (janela, idioma, exclusões, duplicadas)" + parcial
    if d["sem_imagem"] and d["sem_imagem"] >= d["grupos"]:
        return f"sem imagem válida em nenhum dos {d['sem_imagem']} grupos candidatos (só se publica notícia com imagem)"
    if d["grupos"]:
        return "descartado depois: repetia fato de outro grupo ou ficou fora do corte final"
    if d["falha_ia"]:
        return f"falha da IA: {d['falha_ia']}"
    if d["avaliadas_ia"]:
        return f"rejeição editorial: a IA não achou relevante nenhuma das {d['avaliadas_ia']} candidatas avaliadas"
    if not d["novas"]:
        return "nenhuma candidata nova: todas já foram resumidas nas últimas 24 h"
    return "candidatas não avaliadas (meta preenchida por outros nichos ou leitura indisponível)"


def diagnosticar_nichos(met: Metricas, publicados: list[Grupo]) -> None:
    quantos = Counter(resumos.chave_nicho(g.nicho) for g in publicados)
    for nome in met.nichos:
        d = met.nicho(nome)
        d["publicadas"] = quantos[resumos.chave_nicho(nome)]
        d["motivo"] = "" if d["publicadas"] else _motivo_sem_publicacao(d)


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
    met.meta = resumos.TOTAL_GRUPOS
    for nome in nichos:
        d = met.nicho(nome)
        linhas = [c for c in met.consultas if c["nicho"] == nome]
        d["consultas"] = len(linhas)
        d["consultas_falhas"] = sum(1 for c in linhas if c["erro"])
        d["no_feed"] = sum(c["itens"] for c in linhas)
        d["candidatas"] = sum(1 for a in artigos if resumos.chave_nicho(a.nicho) == resumos.chave_nicho(nome))

    # 1) Resumos da IA das últimas 24 h não vão de novo ao Gemini.
    entradas = cache.carregar(arquivo_cache, agora)
    reaproveitadas, novos_artigos = cache.planejar(entradas, artigos, resumos.limite_por_nicho(len(nichos)),
                                                   met.nichos_com_falha, nichos)
    met.reaproveitados_cache = len(reaproveitadas)
    for a in novos_artigos:
        met.nicho(a.nicho)["novas"] += 1
    if not artigos and not reaproveitadas:
        diagnosticar_nichos(met, [])
        met.encerrar(Estado.SEM_NOVIDADES, "nenhuma notícia nas últimas 24 h; o site anterior foi mantido")
        return met
    grupos_cache = [cache.grupo_de_entrada(e) for e in reaproveitadas]

    # 2) Lotes por nicho só com o que falta; cada lote vai ao Gemini ou ao modo local.
    robots = paginas.Robots(sessao)
    limitador = paginas.LimitadorPorDominio()
    urls = paginas.CacheUrls(arquivo_urls, agora)
    resolvedor = paginas.Resolvedor(sessao, urls, limitador)
    novos_ia: list[Grupo] = []
    locais: list[Grupo] = []
    avaliados: set[str] = set()
    por_nome = {resumos.chave_nicho(n.nome): n for n in config_nichos}

    def enriquecer(lista: list) -> None:
        paginas.enriquecer_artigos(lista, robots, sessao, resolvedor, limitador, met.paginas)

    tem = Counter(resumos.chave_nicho(g.nicho) for g in grupos_cache)
    vagas = resumos.vagas_por_nicho(novos_artigos, nichos, tem)
    if vagas:
        lotes = resumos.montar_lotes(novos_artigos, vagas, cfg.lote_max_noticias)
        # Cada lote pode devolver um pouco mais do que falta: grupos sem imagem válida ou repetidos
        # são trocados pelos extras na escolha final, sem novas chamadas ao Gemini.
        resumos.acrescentar_folga(lotes, {n: v + math.ceil(v * resumos.FOLGA_VAGAS) for n, v in vagas.items()})
        for lote in lotes:
            if (n := por_nome.get(resumos.chave_nicho(lote.nicho))) is not None:
                lote.criterios, lote.excluir = n.criterios, n.excluir
        log.info("Lotes: %s", "; ".join(f"'{l.nicho}': {len(l.artigos)} notícias, {l.vagas} vaga(s)" for l in lotes))
        # Alternando os lotes: se o Google responder 429 no meio da resolução dos links, todos os
        # nichos já terão as suas primeiras matérias (as de maior prioridade) resolvidas.
        enriquecer([a for rodada in zip_longest(*(l.artigos for l in lotes)) for a in rodada if a is not None])
        avaliados.update(a.link for l in lotes for a in l.artigos)
        novos_ia, locais = processar_lotes(lotes, resumidor, met)
    # Resumos em cache que ficaram sem imagem: tenta ler as páginas de novo (por último, para não
    # gastar o limite do Google antes das matérias novas).
    enriquecer([a for g in grupos_cache for a in g.artigos if not a.imagem_url])

    # 3) Só se publica notícia com imagem: 6 no total, as mais relevantes e recentes.
    imagens = Imagens(staging / "img", robots, sessao)
    candidatos = grupos_cache + novos_ia + locais
    grupos = selecionar(candidatos, nichos, imagens)
    extras = repor(novos_artigos, avaliados, grupos, nichos, por_nome, resumidor, met, enriquecer,
                   cfg.lote_max_noticias)
    if extras:  # menos de 6 no site: uma reposição com candidatas ainda não avaliadas
        novos_ia += extras
        candidatos += extras
        grupos = selecionar(candidatos, nichos, imagens)
    imagens.contabilizar(met)
    diagnosticar_nichos(met, grupos)
    if not grupos and candidatos:
        met.encerrar(Estado.SEM_NOVIDADES, "nenhuma notícia com imagem válida; o site anterior foi mantido")
        return met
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
            base=grupo.base,
            titulo_en=grupo.titulo_en,
            resumo_en=grupo.resumo_en,
        )
        slug = f"{posicao:02d}-{site_builder.slugify(resumo.titulo_en or resumo.titulo)}"
        if grupo.base:
            met.resumos_limitados += 1
        log.info("[%02d] %s%s (%d fontes, imagem: %s)", posicao, "[LOCAL] " if local else "", resumo.titulo,
                 len(grupo.artigos), imagens(grupo))
        itens.append(Item(slug=slug, nicho=grupo.nicho, resumo=resumo, imagem=imagens(grupo),
                          data=_data(grupo.gerado_em)))
    usadas = {it.imagem for it in itens}
    for arquivo in (staging / "img").glob("*"):  # imagens de grupos que não foram publicados
        if arquivo.name not in usadas:
            arquivo.unlink()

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
    do_cache = {id(g) for g in grupos_cache}
    met.publicados_cache = sum(1 for g in grupos if id(g) in do_cache)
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
