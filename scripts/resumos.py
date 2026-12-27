"""Estruturas e regras dos grupos de notícias, dos lotes e da escolha final.

Nada aqui depende de um provedor de texto específico: o pipeline conversa com qualquer
objeto que cumpra o protocolo `Resumidor` (hoje, `gemini.GeminiResumidor`).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Protocol

from coleta import Artigo, normalizar_titulo

MAX_FONTES_POR_GRUPO = 3
MIN_FONTES_POR_GRUPO = 2
TOTAL_GRUPOS = 6  # notícias exibidas no site inteiro
# Vagas extras pedidas à IA (fração do que falta): grupos que ficarem sem imagem válida ou que
# repetirem um fato são trocados pelos extras; a escolha final continua limitada a TOTAL_GRUPOS.
FOLGA_VAGAS = 0.5
TAMANHO_POOL = 6  # padrão de matérias por lote (o pipeline usa Config.lote_max_noticias)
LIMIAR_SIMILARIDADE = 0.3
MAX_POR_ASSUNTO_NO_POOL = 3


@dataclass
class Grupo:
    nicho: str
    relevancia: float
    artigos: list[Artigo] = field(default_factory=list)
    titulo: str = ""
    resumo: str = ""
    origem: str = "ia"  # "ia" (resumo do Gemini) ou "local" (modo de contingência, sem IA)
    modelo: str = ""    # modelo que gerou o resumo (só para o log e o cache)
    gerado_em: str = ""  # ISO 8601 UTC de quando o resumo foi gerado (vazio = nesta execução)
    base: str = ""  # evidência limitada do resumo: "manchete" ou "trecho_curto" (vazio = texto suficiente)
    titulo_en: str = ""  # versão em inglês (a principal no site); vazia no modo local
    resumo_en: str = ""


@dataclass
class Resumo:
    titulo: str
    resumo: str
    # [{"nome", "url"} + opcionais "titulo", "publicado" (ISO) e "trecho" (modo local)]
    fontes: list[dict]
    origem: str = "ia"
    base: str = ""  # ver Grupo.base
    titulo_en: str = ""
    resumo_en: str = ""


class Resumidor(Protocol):
    """Contrato entre o pipeline e o provedor de texto.

    `resumir_lote` recebe as notícias de UM lote (um nicho) e devolve até `quantidade` grupos já
    resumidos, seguindo as regras de `montar_grupos`, orientados pelos `criterios` e `excluir` do
    nicho. Lista vazia: nada do lote é relevante para o nicho. Em falha, levanta exceção: o
    pipeline trata o lote sozinho (modo local) sem afetar os outros.
    """

    def disponivel(self) -> bool: ...

    def resumir_lote(self, artigos: list[Artigo], nicho: str, quantidade: int, criterios: str = "",
                     excluir=()) -> list[Grupo]: ...


def chave_nicho(nicho: str) -> str:
    """Compara nichos sem diferenciar maiúsculas, acentos ou pontuação."""
    return normalizar_titulo(nicho or "")


def escolher_com_cobertura(itens: list, total: int, nicho_de: Callable[[object], str], nichos: list[str]) -> list:
    """Escolhe até `total` itens (já em ordem de preferência) com pelo menos um de cada nicho.

    Primeiro reserva o melhor item de cada nicho de `nichos` (na ordem dada) que tiver algum
    item; depois completa com os demais na ordem original. Devolve na ordem original.
    """
    escolhidos: set[int] = set()
    for nicho in dict.fromkeys(chave_nicho(n) for n in nichos):
        if len(escolhidos) >= total:
            break
        for i, it in enumerate(itens):
            if i not in escolhidos and chave_nicho(nicho_de(it)) == nicho:
                escolhidos.add(i)
                break
    for i in range(len(itens)):
        if len(escolhidos) >= total:
            break
        escolhidos.add(i)
    return [it for i, it in enumerate(itens) if i in escolhidos]


def _palavras(titulo: str) -> set[str]:
    return {p for p in normalizar_titulo(titulo).split() if len(p) >= 4}


def _parecidos(a: set[str], b: set[str]) -> bool:
    return bool(a | b) and len(a & b) / len(a | b) >= LIMIAR_SIMILARIDADE


def selecionar_pool(artigos: list[Artigo], tamanho: int = TAMANHO_POOL) -> list[Artigo]:
    """Escolhe quais matérias terão o texto lido e enviado ao Gemini.

    Ler o texto de todas seria lento, então priorizamos as que têm títulos parecidos com os de
    outros veículos (provável mesmo fato, ou seja, bons grupos), alternando entre os nichos e as consultas e
    limitando a poucas matérias por assunto. Não decide nada sobre os grupos: o Gemini continua
    sendo quem agrupa.
    """
    palavras = [_palavras(a.titulo) for a in artigos]
    pontos = [
        sum(1 for j, b in enumerate(artigos)
            if j != i and b.fonte != a.fonte and _parecidos(palavras[i], palavras[j]))
        for i, a in enumerate(artigos)
    ]
    por_fila: dict[tuple[str, str], list[int]] = {}  # uma fila por nicho e consulta, em rodízio
    for i in sorted(range(len(artigos)), key=lambda i: artigos[i].publicado, reverse=True):
        por_fila.setdefault((artigos[i].nicho, artigos[i].consulta), []).append(i)
    filas = [sorted(f, key=lambda i: -pontos[i]) for f in por_fila.values()]  # estável: recentes primeiro

    escolhidos: list[int] = []
    while filas and len(escolhidos) < tamanho:
        for fila in list(filas):
            while fila:
                i = fila.pop(0)
                repetidas = sum(1 for k in escolhidos if _parecidos(palavras[i], palavras[k]))
                if repetidas < MAX_POR_ASSUNTO_NO_POOL:
                    escolhidos.append(i)
                    break
            if not fila:
                filas.remove(fila)
            if len(escolhidos) >= tamanho:
                break
    return [artigos[i] for i in escolhidos]


def montar_grupos(
    brutos: list[dict], candidatos: list[Artigo], total: int = TOTAL_GRUPOS, garantir: list[str] | None = None
) -> list[Grupo]:
    """Aplica as regras sobre os grupos propostos pelo provedor e devolve até `total`.

    Cada item de `brutos`: {"ids": [...], "nicho", "relevancia", "titulo", "resumo"}.
    - cada notícia entra em um só grupo; veículos repetidos no mesmo grupo são ignorados;
    - grupos de 2 a 3 fontes vêm primeiro, por relevância;
    - se faltarem, completa com notícias avulsas (grupo de uma fonte só, a que o provedor
      devolveu com um único id), de veículos diferentes entre si. Nada é inventado: tudo
      vem de ids que existem em `candidatos`;
    - cada nicho de `garantir` (padrão: todos os nichos dos candidatos) fica com pelo menos um
      grupo, se o provedor devolveu algum dele — mesmo que seja uma notícia avulsa.
    """
    conhecidos = {chave_nicho(n): n for n in [*(garantir or []), *(a.nicho for a in candidatos)]}
    por_relevancia = sorted(brutos, key=lambda g: -g["relevancia"])
    usados: set[int] = set()
    grupos: list[Grupo] = []

    def novo(g: dict, indices: list[int]) -> Grupo:
        usados.update(indices)
        artigos = [candidatos[i] for i in indices]
        # o nicho devolvido pelo provedor é normalizado para a grafia de nichos.json
        nicho = conhecidos.get(chave_nicho(g["nicho"])) or artigos[0].nicho
        return Grupo(nicho, g["relevancia"], artigos, g["titulo"], g["resumo"],
                     titulo_en=g.get("titulo_en", ""), resumo_en=g.get("resumo_en", ""))

    for g in por_relevancia:  # 1) grupos com 2 a 3 fontes
        if len(g["ids"]) < MIN_FONTES_POR_GRUPO:
            continue
        indices: list[int] = []
        veiculos: set[str] = set()
        for i in g["ids"]:
            fonte = candidatos[i].fonte.lower()
            if i in usados or i in indices or fonte in veiculos:
                continue
            indices.append(i)
            veiculos.add(fonte)
            if len(indices) == MAX_FONTES_POR_GRUPO:
                break
        if len(indices) >= MIN_FONTES_POR_GRUPO:  # se sobrou 1, o texto não vale mais: descarta
            grupos.append(novo(g, indices))

    veiculos_avulsos: set[str] = set()
    for g in por_relevancia:  # 2) avulsas, para completar ou cobrir um nicho sem grupo
        if len(g["ids"]) != 1:
            continue
        i = g["ids"][0]
        fonte = candidatos[i].fonte.lower()
        if i in usados or fonte in veiculos_avulsos:
            continue
        veiculos_avulsos.add(fonte)
        grupos.append(novo(g, [i]))

    obrigatorios = list(conhecidos.values()) if garantir is None else garantir
    return escolher_com_cobertura(grupos, total, lambda g: g.nicho, obrigatorios)


# ---------------------------------------------------------------- lotes


@dataclass
class Lote:
    nicho: str
    vagas: int
    artigos: list[Artigo] = field(default_factory=list)
    criterios: str = ""  # de nichos.json; só orientam o Gemini
    excluir: tuple[str, ...] = ()


def limite_por_nicho(quantos_nichos: int, total: int = TOTAL_GRUPOS) -> int:
    """Máximo de notícias de um mesmo nicho: a parte de cada um no total (pelo menos 2), para que
    nenhum nicho ocupe o site todo. Com 5 nichos e 6 notícias, 2 por nicho."""
    return max(2, -(-total // max(1, quantos_nichos)))


def vagas_por_nicho(artigos: list[Artigo], nichos: list[str], ja_tem: dict[str, int],
                    por_nicho: int | None = None) -> dict[str, int]:
    """Quantos grupos ainda faltam em cada nicho (`ja_tem`: grupos já garantidos, por `chave_nicho`),
    sem passar do número de notícias novas do nicho. Nichos sem falta ou sem notícia nova não entram."""
    por_nicho = por_nicho or limite_por_nicho(len(nichos))
    vagas: dict[str, int] = {}
    for n in nichos:
        disponiveis = sum(1 for a in artigos if chave_nicho(a.nicho) == chave_nicho(n))
        falta = min(disponiveis, por_nicho - ja_tem.get(chave_nicho(n), 0))
        if falta > 0:
            vagas[n] = falta
    return vagas


def prioridade(g: Grupo) -> tuple:
    """Ordem de preferência dentro de um nicho: resumos da IA, 2+ fontes, mais relevantes e, no
    empate, a notícia mais recente."""
    return (g.origem == "local", len(g.artigos) < 2, -g.relevancia, -max((ordem_cronologica(a) for a in g.artigos), default=0.0))


def ordem_cronologica(a: Artigo) -> float:
    from datetime import datetime
    try:
        return datetime.fromisoformat(a.publicado).timestamp()
    except ValueError:
        return 0.0


MAX_LOTES_POR_NICHO = 3


def montar_lotes(artigos: list[Artigo], vagas: dict[str, int], tamanho_max: int) -> list[Lote]:
    """Lotes por nicho com até `tamanho_max` notícias cada.

    Cada nicho lê cerca de 2 notícias por vaga (para formar grupos de 2+ fontes), escolhidas por
    `selecionar_pool` (assuntos com vários veículos primeiro, mais recentes, poucas por assunto).
    Se precisar de mais de um lote, as manchetes parecidas ficam juntas no mesmo lote, para o
    agrupamento não se perder; as vagas são repartidas entre os lotes do nicho.
    """
    tamanho_max = max(2, tamanho_max)
    lotes: list[Lote] = []
    for nicho, n in vagas.items():
        do_nicho = [a for a in artigos if chave_nicho(a.nicho) == chave_nicho(nicho)]
        alvo = min(len(do_nicho), max(tamanho_max, 2 * n), tamanho_max * MAX_LOTES_POR_NICHO)
        pool = selecionar_pool(do_nicho, alvo)
        partes = _dividir_sem_separar_assuntos(pool, tamanho_max)
        base, sobra = divmod(n, len(partes))
        for i, parte in enumerate(partes):
            lotes.append(Lote(nicho, min(len(parte), max(1, base + (1 if i < sobra else 0))), parte))
    return lotes


def acrescentar_folga(lotes: list[Lote], pedidos: dict[str, int]) -> None:
    """Sobe as vagas dos lotes já montados até `pedidos[nicho]`, em rodízio entre os lotes do
    nicho, sem passar do número de matérias de cada lote. Não cria lotes (nem chamadas à IA)."""
    for nicho, alvo in pedidos.items():
        do_nicho = [l for l in lotes if chave_nicho(l.nicho) == chave_nicho(nicho)]
        extra = alvo - sum(l.vagas for l in do_nicho)
        while extra > 0:
            abertos = [l for l in do_nicho if l.vagas < len(l.artigos)]
            if not abertos:
                break
            for l in abertos:
                if extra <= 0:
                    break
                l.vagas += 1
                extra -= 1


def _dividir_sem_separar_assuntos(pool: list[Artigo], tamanho_max: int) -> list[list[Artigo]]:
    if len(pool) <= tamanho_max:
        return [pool]
    palavras = [_palavras(a.titulo) for a in pool]
    assuntos: list[list[int]] = []
    for i in range(len(pool)):
        for assunto in assuntos:
            if len(assunto) < tamanho_max and _parecidos(palavras[i], palavras[assunto[0]]):
                assunto.append(i)
                break
        else:
            assuntos.append([i])
    partes: list[list[Artigo]] = []
    atual: list[Artigo] = []
    for assunto in sorted(assuntos, key=len, reverse=True):
        if atual and len(atual) + len(assunto) > tamanho_max:
            partes.append(atual)
            atual = []
        atual += [pool[i] for i in assunto]
    if atual:
        partes.append(atual)
    return partes


def remover_duplicados(grupos: list[Grupo]) -> list[Grupo]:
    """Entre lotes diferentes, mantém só o primeiro grupo de cada fato.

    Dois grupos são o mesmo fato se compartilham uma fonte (link) ou se as manchetes ORIGINAIS de
    suas matérias são muito parecidas (critério conservador; os títulos escritos pela IA não são
    comparados). A ordem de `grupos` define a preferência.
    """
    from coleta import normalizar_link

    mantidos: list[Grupo] = []
    links_vistos: set[str] = set()
    palavras_vistas: list[set[str]] = []
    for g in grupos:
        links = {normalizar_link(a.link) for a in g.artigos if a.link}
        palavras = [_palavras(a.titulo) for a in g.artigos if a.titulo]
        if links & links_vistos:
            continue
        if any(_muito_parecidos(p, q) for p in palavras for q in palavras_vistas):
            continue
        mantidos.append(g)
        links_vistos |= links
        palavras_vistas.extend(palavras)
    return mantidos


LIMIAR_DUPLICADO = 0.6


def ja_coberto(artigo: Artigo, grupos: list[Grupo]) -> bool:
    """A matéria repete um fato que já está em `grupos` (mesmo critério de `remover_duplicados`)?"""
    from coleta import normalizar_link

    link = normalizar_link(artigo.link)
    palavras = _palavras(artigo.titulo)
    return any(link == normalizar_link(a.link) or _muito_parecidos(palavras, _palavras(a.titulo))
               for g in grupos for a in g.artigos)


def _muito_parecidos(a: set[str], b: set[str]) -> bool:
    return len(a & b) >= 3 and len(a & b) / len(a | b) >= LIMIAR_DUPLICADO
