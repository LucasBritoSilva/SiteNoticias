"""Modo de contingência: organiza as notícias SEM inteligência artificial.

Usado para um lote (nicho) quando o Gemini não consegue atendê-lo, ou para tudo quando nenhum
modelo está disponível. Só Python, nada inventado:
- títulos, veículos, links e datas são os originais do feed;
- agrupa apenas manchetes muito parecidas, de veículos diferentes (critério conservador);
- o "texto" é, no máximo, a descrição curta publicada pelo próprio veículo (og:description ou
  feed), entre aspas e com o nome da fonte — nunca apresentado como resumo de IA;
- sem descrição disponível, a página mostra só os metadados (manchete, veículo, data, link).
"""
from __future__ import annotations

import logging
from datetime import datetime

from coleta import Artigo, normalizar_titulo
from resumos import Grupo, chave_nicho

log = logging.getLogger(__name__)

LIMIAR_LOCAL = 0.5          # Jaccard das palavras dos títulos (o Gemini usa critério próprio)
MIN_PALAVRAS_EM_COMUM = 3
MAX_FONTES = 3
MAX_TRECHO_LOCAL = 300      # caracteres de cada descrição reproduzida


def _palavras(titulo: str) -> set[str]:
    return {p for p in normalizar_titulo(titulo).split() if len(p) >= 4}


def parecidos(a: str, b: str) -> bool:
    pa, pb = _palavras(a), _palavras(b)
    comum = pa & pb
    return len(comum) >= MIN_PALAVRAS_EM_COMUM and len(comum) / len(pa | pb) >= LIMIAR_LOCAL


def agrupar_semelhantes(artigos: list[Artigo]) -> list[list[Artigo]]:
    """Agrupa manchetes muito parecidas de veículos diferentes; a mais recente lidera o grupo."""
    grupos: list[list[Artigo]] = []
    for a in sorted(artigos, key=lambda x: x.publicado, reverse=True):
        for g in grupos:
            if (len(g) < MAX_FONTES and parecidos(a.titulo, g[0].titulo)
                    and a.fonte.lower() not in {x.fonte.lower() for x in g}):
                g.append(a)
                break
        else:
            grupos.append([a])
    return grupos


def trecho_permitido(a: Artigo) -> str:
    """Descrição curta do próprio veículo, cortada em fim de palavra. Vazio se não houver."""
    texto = " ".join((a.descricao or "").split())
    if len(texto) < 40 or normalizar_titulo(texto) == normalizar_titulo(a.titulo):
        return ""
    if len(texto) > MAX_TRECHO_LOCAL:
        texto = texto[:MAX_TRECHO_LOCAL].rsplit(" ", 1)[0].rstrip(",;:") + "…"
    return texto


def organizar(artigos: list[Artigo], nicho: str, quantidade: int) -> list[Grupo]:
    """Até `quantidade` grupos do nicho: mais fontes primeiro, depois os mais recentes."""
    do_nicho = [a for a in artigos if chave_nicho(a.nicho) == chave_nicho(nicho)] or artigos
    grupos = agrupar_semelhantes(do_nicho)
    grupos.sort(key=lambda g: (-len(g), -_ordem(g[0])))
    escolhidos = []
    for g in grupos[:max(0, quantidade)]:
        lider = g[0]
        escolhidos.append(Grupo(
            nicho=nicho,
            # Relevância só para ordenar: abaixo dos grupos resumidos pela IA (que vão de 1 a 10).
            relevancia=min(4.0, 1.0 + len(g)),
            artigos=list(g),
            titulo=lider.titulo,
            resumo="",
            origem="local",
        ))
    log.info("Modo local '%s': %d notícias -> %d grupos (%d com 2+ fontes)", nicho, len(do_nicho),
             len(escolhidos), sum(1 for g in escolhidos if len(g.artigos) > 1))
    return escolhidos


def _ordem(a: Artigo) -> float:
    try:
        return datetime.fromisoformat(a.publicado).timestamp()
    except ValueError:
        return 0.0
