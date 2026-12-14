"""Coleta de notícias via RSS do Google Notícias e remoção de duplicadas."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import unicodedata
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from urllib.parse import quote_plus, urlsplit, urlunsplit

import feedparser
import requests

log = logging.getLogger(__name__)

RSS_URL = "https://news.google.com/rss/search?q={q}&hl=pt-BR&gl=BR&ceid=BR:pt-419"
USER_AGENT = "Mozilla/5.0 (compatible; SiteNoticias/1.0)"
JANELA_HORAS = 24
LIMITE_POR_NICHO = 10  # só as mais recentes de cada nicho seguem para a leitura e o Gemini
LIMITE_MAXIMO_POR_NICHO = 20  # nichos com várias consultas guardam até 3 por consulta, sem passar disto
# Limites de nichos.json (os mesmos de docs/editar.js).
MAX_NICHOS = 10
MAX_CONSULTAS_POR_NICHO = 5
MAX_CONSULTAS_TOTAL = 30
MAX_CARACTERES_NOME = 100
MAX_CARACTERES_CONSULTA = 300
MAX_CARACTERES_CRITERIOS = 2000
MAX_TERMOS_EXCLUIR = 20
MAX_JANELA_DIAS = 7
# O Google Notícias responde 429 depois de umas 30 buscas seguidas com 1 s de intervalo
# (teste de 03/12/2026): as consultas são espaçadas, alternadas entre os nichos (uma interrupção
# não apaga nichos inteiros) e, se o limite persistir, a coleta pausa e retoma antes de desistir.
INTERVALO_FEEDS = 3.0
MAX_429_SEGUIDOS = 3
PAUSA_APOS_429 = 60.0  # segundos de pausa depois de MAX_429_SEGUIDOS respostas 429 seguidas
MAX_PAUSAS_429 = 2     # pausas por execução; depois disso a coleta para
PRAZO_COLETA = 420.0  # segundos para todas as consultas; o que faltar é registrado como falha
TIMEOUT_FEED = (5, 20)  # (conexão, leitura) em segundos
TENTATIVAS_FEED = 3
ESPERAS_FEED = (2.0, 6.0)  # antes da 2ª e da 3ª tentativa
ESPERA_MAXIMA_FEED = 30.0
# Veículos que não são jornalismo extraível (vídeo e redes sociais): ficam de fora da coleta.
FONTES_NAO_JORNALISTICAS = {
    "youtube", "instagram", "facebook", "tiktok", "x", "twitter", "kwai", "threads", "linkedin",
    "spotify", "pinterest", "reddit", "twitch",
}


@dataclass
class Artigo:
    titulo: str
    link: str
    fonte: str
    fonte_url: str
    publicado: str  # ISO 8601 em UTC
    nicho: str
    consulta: str = ""  # consulta de nichos.json que trouxe a matéria
    # Preenchidos depois, só para os artigos escolhidos (ver paginas.py):
    url: str = ""  # URL original da matéria (o link do RSS é um redirecionador do Google)
    trecho: str = ""  # descrição/primeiros parágrafos da matéria, usados no resumo
    imagem_url: str = ""  # og:image da matéria
    descricao: str = ""  # descrição curta publicada pelo próprio veículo (feed ou og:description)
    motivo_sem_imagem: str = ""  # só para o relatório da execução

    def to_dict(self) -> dict:
        return asdict(self)


def id_artigo(a: Artigo) -> str:
    """Identificador estável de uma notícia (não muda entre execuções): hash do link normalizado."""
    return hashlib.sha1(normalizar_link(a.link).encode("utf-8")).hexdigest()[:8]


# ---------------------------------------------------------------- nichos

@dataclass(frozen=True)
class Nicho:
    """Um nicho de nichos.json.

    - `nome`: o que aparece no site;
    - `consultas`: buscas enviadas ao Google Notícias como estão escritas (aceitam OR, aspas e
      parênteses); o filtro de data é acrescentado aqui;
    - `criterios`: orientações editoriais para o Gemini selecionar e priorizar (não são termos
      de busca);
    - `excluir`: assuntos descartados antes do Gemini (título ou descrição que os contenha);
    - `janela_dias`: quantos dias para trás buscar (padrão: 24 h);
    - `legado`: veio como texto simples (formato antigo): o nome é a própria busca, entre aspas.
    """
    nome: str
    consultas: tuple[str, ...]
    criterios: str = ""
    excluir: tuple[str, ...] = ()
    janela_dias: int | None = None
    legado: bool = False

    @property
    def horas(self) -> int:
        return self.janela_dias * 24 if self.janela_dias else JANELA_HORAS

    @property
    def limite(self) -> int:
        """Quantas notícias do nicho seguem para a leitura: 3 por consulta, entre 10 e 20."""
        return min(LIMITE_MAXIMO_POR_NICHO, max(LIMITE_POR_NICHO, 3 * len(self.consultas)))


def _texto(valor) -> str:
    return " ".join(valor.split()) if isinstance(valor, str) else ""


def interpretar_nicho(item) -> Nicho:
    """Converte uma entrada de nichos.json em Nicho; levanta ValueError dizendo o que está errado."""
    if isinstance(item, str):
        nome = _texto(item)
        if not nome:
            raise ValueError("nicho vazio")
        if len(nome) > MAX_CARACTERES_NOME:
            raise ValueError(f"nome com mais de {MAX_CARACTERES_NOME} caracteres")
        return Nicho(nome, (nome,), legado=True)
    if not isinstance(item, dict):
        raise ValueError("cada nicho deve ser um texto ou um objeto com 'nome' e 'consultas'")
    nome = _texto(item.get("nome"))
    if not nome or len(nome) > MAX_CARACTERES_NOME:
        raise ValueError(f"'nome' obrigatório, com até {MAX_CARACTERES_NOME} caracteres")
    brutas = item.get("consultas")
    if not isinstance(brutas, list) or not brutas:
        raise ValueError(f"'{nome}': 'consultas' deve ser uma lista com pelo menos uma busca")
    consultas: list[str] = []
    for c in brutas:
        texto = _texto(c)
        if not texto or len(texto) > MAX_CARACTERES_CONSULTA:
            raise ValueError(f"'{nome}': cada consulta deve ter de 1 a {MAX_CARACTERES_CONSULTA} caracteres")
        if re.search(r"(^|\s)when:\S+", texto, re.I):
            raise ValueError(f"'{nome}': não use 'when:' na consulta; use 'janela_dias'")
        if texto.count('"') % 2 or texto.count("(") != texto.count(")"):
            raise ValueError(f"'{nome}': aspas ou parênteses sem par em: {texto}")
        if texto not in consultas:
            consultas.append(texto)
    if len(consultas) > MAX_CONSULTAS_POR_NICHO:
        raise ValueError(f"'{nome}': no máximo {MAX_CONSULTAS_POR_NICHO} consultas por nicho")
    criterios = item.get("criterios", "")
    if not isinstance(criterios, str) or len(criterios.strip()) > MAX_CARACTERES_CRITERIOS:
        raise ValueError(f"'{nome}': 'criterios' deve ser um texto de até {MAX_CARACTERES_CRITERIOS} caracteres")
    excluir = item.get("excluir", [])
    if not isinstance(excluir, list) or len(excluir) > MAX_TERMOS_EXCLUIR or not all(
            isinstance(t, str) and 0 < len(t.strip()) <= MAX_CARACTERES_NOME for t in excluir):
        raise ValueError(f"'{nome}': 'excluir' deve ser uma lista de até {MAX_TERMOS_EXCLUIR} textos curtos")
    janela = item.get("janela_dias")
    if janela is not None and (isinstance(janela, bool) or not isinstance(janela, int)
                               or not 1 <= janela <= MAX_JANELA_DIAS):
        raise ValueError(f"'{nome}': 'janela_dias' deve ser um número inteiro de 1 a {MAX_JANELA_DIAS}")
    return Nicho(nome, tuple(consultas), criterios.strip(), tuple(dict.fromkeys(_texto(t) for t in excluir)),
                 janela)


def carregar_nichos(caminho: Path) -> list[Nicho]:
    """Lê nichos.json: {"nichos": [...]} ou uma lista simples.

    Cada entrada é um objeto {"nome", "consultas", "criterios"?, "excluir"?, "janela_dias"?} ou um
    texto simples (formato antigo). Entradas inválidas são ignoradas com aviso; só é erro se não
    sobrar nenhuma.
    """
    dados = json.loads(Path(caminho).read_text(encoding="utf-8"))
    itens = dados.get("nichos") if isinstance(dados, dict) else dados
    if not isinstance(itens, list):
        raise ValueError("nichos.json deve conter uma lista de nichos em 'nichos'.")
    nichos: list[Nicho] = []
    total_consultas = 0
    for posicao, item in enumerate(itens, 1):
        try:
            nicho = interpretar_nicho(item)
        except ValueError as exc:
            log.warning("nichos.json: nicho %d ignorado (%s).", posicao, exc)
            continue
        if any(normalizar_titulo(n.nome) == normalizar_titulo(nicho.nome) for n in nichos):
            log.warning("nichos.json: nicho '%s' repetido; ficou só o primeiro.", nicho.nome)
            continue
        if len(nichos) >= MAX_NICHOS or total_consultas + len(nicho.consultas) > MAX_CONSULTAS_TOTAL:
            log.warning("nichos.json: nicho '%s' ignorado (limite de %d nichos e %d consultas no total).",
                        nicho.nome, MAX_NICHOS, MAX_CONSULTAS_TOTAL)
            continue
        nichos.append(nicho)
        total_consultas += len(nicho.consultas)
    if not nichos:
        raise ValueError("nichos.json não tem nenhum nicho válido.")
    return nichos


def como_nicho(n) -> Nicho:
    """Aceita Nicho ou o texto simples do formato antigo."""
    return n if isinstance(n, Nicho) else interpretar_nicho(n)


def consulta(termo: str, horas: int = JANELA_HORAS) -> str:
    """Frase exata + filtro de data do próprio Google Notícias.

    Sem o filtro, a busca devolve até 100 itens ordenados por relevância, quase todos com mais de
    24 h (diagnóstico de 03/12/2026: "Movimento Brasil Livre" tinha 0 de 100 itens nas últimas
    24 h; com a frase exata e `when:1d`, 5 itens, todos do nicho). As aspas evitam resultados que
    só contêm palavras soltas do termo (ex.: "Mercado Livre").
    """
    frase = termo.replace('"', " ").strip()
    dias = max(1, -(-horas // 24))
    return f'"{frase}" when:{dias}d'


def consulta_explicita(texto: str, horas: int = JANELA_HORAS) -> str:
    """Consulta de nichos.json como foi escrita (OR, aspas e parênteses valem no Google Notícias)
    mais o filtro de data. Parênteses importam: `A "x" OR "y"` não é o mesmo que `A ("x" OR "y")`."""
    dias = max(1, -(-horas // 24))
    return f"{texto} when:{dias}d"


def url_do_feed(termo: str, recente: bool = False) -> str:
    return RSS_URL.format(q=quote_plus(consulta(termo) if recente else termo))


def url_da_consulta(texto: str, horas: int = JANELA_HORAS) -> str:
    return RSS_URL.format(q=quote_plus(consulta_explicita(texto, horas)))


# ---------------------------------------------------------------- normalização

def normalizar_titulo(titulo: str) -> str:
    """Minúsculas, sem acentos, sem pontuação e com espaços colapsados."""
    t = unicodedata.normalize("NFKD", titulo.lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return t.strip()


def normalizar_link(link: str) -> str:
    """Remove fragmento, parâmetros de rastreio (utm_*) e barra final."""
    partes = urlsplit(link.strip())
    consulta_url = "&".join(
        p for p in partes.query.split("&") if p and not p.lower().startswith(("utm_", "oc="))
    )
    caminho = partes.path.rstrip("/")
    return urlunsplit((partes.scheme.lower(), partes.netloc.lower(), caminho, consulta_url, ""))


def limpar_titulo(titulo: str, fonte: str) -> str:
    """O Google Notícias anexa ' - Veículo' ao título; remove o sufixo."""
    titulo = " ".join(titulo.split())
    sufixo = f" - {fonte}"
    if fonte and titulo.endswith(sufixo):
        titulo = titulo[: -len(sufixo)].rstrip()
    return titulo


def fonte_nao_jornalistica(fonte: str, url: str = "") -> bool:
    """Vídeos e redes sociais não têm texto jornalístico extraível."""
    if normalizar_titulo(fonte) in FONTES_NAO_JORNALISTICAS:
        return True
    host = urlsplit(url).netloc.lower().removeprefix("www.").removeprefix("m.")
    return any(host == d or host.endswith("." + d) for d in DOMINIOS_NAO_JORNALISTICOS)


DOMINIOS_NAO_JORNALISTICOS = {
    "youtube.com", "youtu.be", "instagram.com", "facebook.com", "fb.watch", "tiktok.com", "x.com",
    "twitter.com", "kwai.com", "threads.net", "linkedin.com", "open.spotify.com", "spotify.com",
    "pinterest.com", "reddit.com", "twitch.tv",
}


def descricao_do_feed(entrada, titulo: str, fonte: str) -> str:
    """Texto do `description` do RSS, só se trouxer algo além da manchete e do veículo.

    No Google Notícias ele costuma repetir apenas o título e o nome do veículo; nesse caso é vazio.
    """
    bruto = unescape(re.sub(r"<[^>]+>", " ", str(entrada.get("summary") or "")))
    texto = " ".join(bruto.split())
    resto = normalizar_titulo(texto)
    for parte in (normalizar_titulo(titulo), normalizar_titulo(fonte)):
        resto = resto.replace(parte, " ") if parte else resto
    return texto[:400] if len(resto.strip()) >= 60 else ""


# Idioma: o feed já é pedido em pt-BR, mas às vezes traz páginas em inglês (ex.: blogs de
# empresas). Só é descartada a manchete com 2+ palavras típicas do inglês e nenhuma do português,
# para não perder títulos como "The Last of Us ganha data de estreia".
PALAVRAS_INGLES = {
    "the", "of", "and", "to", "in", "with", "is", "on", "by", "from", "how", "what", "your", "are",
    "at", "its", "this", "that", "will", "after", "new", "why", "we", "our", "you", "has", "have",
}
PALAVRAS_PORTUGUES = {
    "de", "da", "do", "das", "dos", "em", "no", "na", "nos", "nas", "para", "com", "que", "um", "uma",
    "ao", "aos", "por", "pelo", "pela", "mais", "como", "sobre", "apos", "e", "o", "os", "sao", "nao",
    "seu", "sua", "ate", "entre", "contra", "diz", "ser", "tem", "vai", "sem",
}


def provavelmente_ingles(titulo: str) -> bool:
    palavras = normalizar_titulo(titulo).split()
    ingles = sum(1 for p in palavras if p in PALAVRAS_INGLES)
    return ingles >= 2 and not any(p in PALAVRAS_PORTUGUES for p in palavras)


def termo_excluido(artigo: Artigo, excluir) -> str:
    """O primeiro termo de `excluir` presente no título ou na descrição (sem acentos/maiúsculas)."""
    texto = f" {normalizar_titulo(artigo.titulo)} {normalizar_titulo(artigo.descricao)} "
    for termo in excluir:
        chave = normalizar_titulo(termo)
        if chave and f" {chave} " in texto:
            return termo
    return ""


# ---------------------------------------------------------------- coleta

def _data_da_entrada(entrada) -> datetime | None:
    pp = entrada.get("published_parsed") or entrada.get("updated_parsed")
    if not pp:
        return None
    return datetime(*pp[:6], tzinfo=timezone.utc)


def converter_feed(feed, nicho: str, agora: datetime, horas: int = JANELA_HORAS,
                   estatisticas: dict | None = None, consulta: str = "", excluir=()) -> list[Artigo]:
    """Converte um feed já lido em artigos das últimas `horas` horas, em português e sem os
    assuntos de `excluir`."""
    est = estatisticas if estatisticas is not None else {}
    limite = agora - timedelta(hours=horas)
    artigos: list[Artigo] = []
    for e in feed.entries:
        data = _data_da_entrada(e)
        link = e.get("link")
        titulo = e.get("title")
        if not (data and link and titulo):
            est["sem_dados"] = est.get("sem_dados", 0) + 1
            continue
        if data < limite or data > agora + timedelta(minutes=5):
            est["fora_da_janela"] = est.get("fora_da_janela", 0) + 1
            continue
        origem = e.get("source") or {}
        fonte = (origem.get("title") or "").strip() or "Fonte desconhecida"
        if fonte_nao_jornalistica(fonte, origem.get("href", "")):
            est["rede_social_ou_video"] = est.get("rede_social_ou_video", 0) + 1
            continue
        titulo_limpo = limpar_titulo(titulo, fonte)
        if provavelmente_ingles(titulo_limpo):
            est["idioma"] = est.get("idioma", 0) + 1
            continue
        artigo = Artigo(
            titulo=titulo_limpo,
            link=link,
            fonte=fonte,
            fonte_url=origem.get("href", ""),
            publicado=data.isoformat(),
            nicho=nicho,
            consulta=consulta,
            descricao=descricao_do_feed(e, titulo_limpo, fonte),
        )
        if termo_excluido(artigo, excluir):
            est["excluido"] = est.get("excluido", 0) + 1
            continue
        artigos.append(artigo)
    return artigos


class FeedErro(RuntimeError):
    """O feed não pôde ser lido (rede, HTTP de erro ou XML malformado sem itens).

    `limitado`: o último erro foi HTTP 429 (o Google pediu para diminuir o ritmo)."""

    def __init__(self, mensagem: str, limitado: bool = False):
        super().__init__(mensagem)
        self.limitado = limitado


def _espera_retry_after(resp) -> float | None:
    try:
        return float(resp.headers.get("Retry-After", ""))
    except (TypeError, ValueError, AttributeError):
        return None


def baixar_feed(url: str, sessao=None, dormir=time.sleep, tentativas: int = TENTATIVAS_FEED):
    """Baixa e interpreta um feed RSS, repetindo só erros temporários (429, 5xx, rede)."""
    http = sessao or requests
    ultimo = ""
    for tentativa in range(1, tentativas + 1):
        espera = ESPERAS_FEED[min(tentativa - 1, len(ESPERAS_FEED) - 1)]
        try:
            resp = http.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT_FEED)
        except requests.RequestException as exc:
            ultimo = f"rede: {exc}"
        else:
            if resp.status_code == 200:
                feed = feedparser.parse(resp.content)
                if not feed.entries and (feed.bozo or not feed.get("version")):
                    motivo = getattr(feed, "bozo_exception", None) or "a resposta não é um feed RSS/Atom"
                    raise FeedErro(f"feed malformado ({motivo})")
                return feed
            ultimo = f"HTTP {resp.status_code}"
            if resp.status_code != 429 and resp.status_code < 500:
                raise FeedErro(ultimo)  # 4xx (exceto 429) não melhora repetindo
            if resp.status_code == 429:
                espera = max(espera, _espera_retry_after(resp) or 0)
        if tentativa < tentativas and espera <= ESPERA_MAXIMA_FEED:
            log.info("Feed falhou (%s); nova tentativa em %.0fs.", ultimo, espera)
            dormir(espera)
        elif tentativa < tentativas:
            break
    raise FeedErro(f"falhou após {tentativas} tentativa(s): {ultimo}", limitado=ultimo == "HTTP 429")


def buscar_feed(termo: str, sessao=None, dormir=time.sleep):
    """Busca as notícias recentes do termo. Se a busca filtrada vier vazia, tenta a busca simples
    (o comportamento antigo), cujo resultado ainda passa pelo filtro de 24 h."""
    feed = baixar_feed(url_do_feed(termo, recente=True), sessao, dormir)
    if feed.entries:
        return feed
    log.info("Busca filtrada de '%s' veio vazia; tentando a busca simples.", termo)
    return baixar_feed(url_do_feed(termo), sessao, dormir)


def buscar_consulta(texto: str, horas: int = JANELA_HORAS, sessao=None, dormir=time.sleep):
    """Busca uma consulta explícita de nichos.json. Sem a busca simples de reserva: sem o filtro de
    data, uma consulta com OR traria resultados antigos e pouco ligados ao nicho."""
    return baixar_feed(url_da_consulta(texto, horas), sessao, dormir)


def deduplicar(artigos: list[Artigo]) -> list[Artigo]:
    """Remove artigos repetidos por link ou por título normalizado (mantém o mais recente)."""
    vistos_link: set[str] = set()
    vistos_titulo: set[str] = set()
    unicos: list[Artigo] = []
    for a in sorted(artigos, key=lambda x: x.publicado, reverse=True):
        chave_link = normalizar_link(a.link)
        chave_titulo = normalizar_titulo(a.titulo)
        if chave_link in vistos_link or (chave_titulo and chave_titulo in vistos_titulo):
            continue
        vistos_link.add(chave_link)
        vistos_titulo.add(chave_titulo)
        unicos.append(a)
    return unicos


def limitar_por_nicho(artigos: list[Artigo], limite: int = LIMITE_POR_NICHO,
                      limites: dict[str, int] | None = None) -> list[Artigo]:
    """Mantém até `limite` (ou `limites[nicho]`) notícias por nicho.

    Dentro do nicho, as consultas se revezam (a mais recente de cada uma, depois a seguinte...),
    para uma consulta muito movimentada não ocupar todas as vagas. Sem data conta como a mais antiga.
    """
    ordenados = sorted(artigos, key=lambda a: (bool(a.publicado), a.publicado), reverse=True)
    filas: dict[str, dict[str, list[Artigo]]] = {}
    for a in ordenados:
        filas.setdefault(a.nicho, {}).setdefault(a.consulta, []).append(a)
    mantidos: list[Artigo] = []
    for nicho, por_consulta in filas.items():
        maximo = (limites or {}).get(nicho, limite)
        abertas = list(por_consulta.values())  # na ordem da notícia mais recente de cada consulta
        escolhidos = 0
        while abertas and escolhidos < maximo:
            for fila in list(abertas):
                mantidos.append(fila.pop(0))
                escolhidos += 1
                if not fila:
                    abertas.remove(fila)
                if escolhidos >= maximo:
                    break
    return sorted(mantidos, key=lambda a: (bool(a.publicado), a.publicado), reverse=True)


@dataclass
class ResultadoColeta:
    artigos: list[Artigo]
    nichos_com_falha: list[str] = field(default_factory=list)
    coletadas: int = 0
    duplicadas: int = 0
    por_nicho: dict[str, int] = field(default_factory=dict)
    descartes: dict[str, int] = field(default_factory=dict)
    # Uma linha por consulta: {"nicho", "consulta", "itens", "aproveitadas", "erro"}.
    consultas: list[dict] = field(default_factory=list)

    @property
    def consultas_com_falha(self) -> list[dict]:
        return [c for c in self.consultas if c["erro"]]


def coletar_detalhado(nichos, agora: datetime | None = None, buscar=None, dormir=time.sleep,
                      relogio=time.monotonic, intervalo: float | None = None) -> ResultadoColeta:
    """Busca todas as consultas de todos os nichos, filtra a janela de cada nicho e remove duplicadas.

    `nichos`: lista de Nicho (ou de textos, o formato antigo). Uma consulta com erro é registrada e
    ignorada; o nicho só conta como falho se TODAS as consultas dele falharem; se todos os nichos
    falharem, levanta RuntimeError. `buscar(consulta)` devolve o feed já interpretado (testes);
    sem ele, as buscas vão ao Google Notícias espaçadas de `INTERVALO_FEEDS` segundos.

    As consultas são feitas em rodadas (a 1ª de cada nicho, depois a 2ª de cada nicho...), para
    que uma interrupção no meio deixe todos os nichos com alguma notícia. Depois de
    `MAX_429_SEGUIDOS` respostas 429 seguidas, a coleta pausa `PAUSA_APOS_429` segundos e repete
    as consultas limitadas (até `MAX_PAUSAS_429` vezes); depois disso, ou passado o prazo
    `PRAZO_COLETA`, as consultas restantes ficam registradas como não buscadas.
    """
    agora = agora or datetime.now(timezone.utc)
    nichos = [como_nicho(n) for n in nichos]
    if buscar is None:
        sessao = requests.Session()  # reaproveita a conexão
        espaco = INTERVALO_FEEDS if intervalo is None else intervalo

        def buscar_rede(nicho: Nicho, texto: str):
            if nicho.legado:
                return buscar_feed(texto, sessao, dormir)
            return buscar_consulta(texto, nicho.horas, sessao, dormir)
    else:
        espaco = intervalo or 0.0
        buscar_rede = None
    inicio = relogio()
    ultima: float | None = None
    limitados_seguidos = 0
    pausas = 0
    interrompida = ""
    todos: list[Artigo] = []
    descartes: dict[str, int] = {}
    # As linhas do relatório ficam na ordem de nichos.json; a ordem das buscas é em rodadas.
    linhas: list[dict] = []
    por_rodada: list[tuple[int, int, Nicho, str, dict]] = []
    for i, nicho in enumerate(nichos):
        for j, texto in enumerate(nicho.consultas):
            linha = {"nicho": nicho.nome, "consulta": texto, "itens": 0, "aproveitadas": 0, "erro": ""}
            linhas.append(linha)
            por_rodada.append((j, i, nicho, texto, linha))
    fila = deque((n, t, l) for _, _, n, t, l in sorted(por_rodada, key=lambda x: x[:2]))
    limitadas: list[tuple[Nicho, str, dict]] = []  # consultas com 429 desde a última pausa
    while fila:
        nicho, texto, linha = fila.popleft()
        if not interrompida and relogio() - inicio > PRAZO_COLETA:
            interrompida = f"prazo de {PRAZO_COLETA:.0f}s da coleta esgotado"
        if interrompida:
            linha["erro"] = f"não buscada ({interrompida})"
            continue
        if ultima is not None and espaco > 0:
            falta = espaco - (relogio() - ultima)
            if falta > 0:
                dormir(falta)
        ultima = relogio()
        try:
            feed = buscar_rede(nicho, texto) if buscar_rede else buscar(texto)
        except Exception as exc:  # noqa: BLE001 - erro de rede/parse conta só para esta consulta
            linha["erro"] = str(exc) or type(exc).__name__
            log.warning("Falha na consulta '%s' (nicho '%s'): %s", texto, nicho.nome, exc)
            if not getattr(exc, "limitado", False):
                limitados_seguidos, limitadas = 0, []
                continue
            limitados_seguidos += 1
            limitadas.append((nicho, texto, linha))
            if limitados_seguidos < MAX_429_SEGUIDOS:
                continue
            motivo = f"{MAX_429_SEGUIDOS} respostas HTTP 429 seguidas do Google Notícias"
            if pausas < MAX_PAUSAS_429 and relogio() - inicio + PAUSA_APOS_429 < PRAZO_COLETA:
                pausas += 1
                log.warning("%s; pausa de %.0fs (%d/%d) e nova tentativa de %d consulta(s).", motivo,
                            PAUSA_APOS_429, pausas, MAX_PAUSAS_429, len(limitadas))
                dormir(PAUSA_APOS_429)
                ultima = relogio()
                for item in reversed(limitadas):
                    item[2]["erro"] = ""
                    fila.appendleft(item)
                limitadas = []
                limitados_seguidos = 0
                continue
            interrompida = motivo
            log.warning("Coleta interrompida: %s. As consultas restantes ficam para a próxima execução.",
                        interrompida)
            continue
        limitados_seguidos = 0
        limitadas = []
        est: dict[str, int] = {}
        novos = converter_feed(feed, nicho.nome, agora, nicho.horas, est, texto, nicho.excluir)
        for motivo, n in est.items():
            descartes[motivo] = descartes.get(motivo, 0) + n
        linha["itens"], linha["aproveitadas"] = len(feed.entries), len(novos)
        log.info("Consulta '%s' (nicho '%s'): %d itens no feed, %d aproveitados (janela %dh), descartes: %s",
                 texto, nicho.nome, len(feed.entries), len(novos), nicho.horas, est or "nenhum")
        todos.extend(novos)
    falhas = [n.nome for n in nichos if all(l["erro"] for l in linhas if l["nicho"] == n.nome)]
    if len(falhas) == len(nichos):
        raise RuntimeError("Nenhum feed RSS pôde ser lido.")
    unicos = deduplicar(todos)
    log.info("Total: %d coletadas, %d após remover duplicadas", len(todos), len(unicos))
    mantidos = limitar_por_nicho(unicos, limites={n.nome: n.limite for n in nichos})
    por_nicho = {n.nome: sum(1 for a in mantidos if a.nicho == n.nome) for n in nichos}
    for n in nichos:
        falhas_consulta = sum(1 for l in linhas if l["nicho"] == n.nome and l["erro"])
        log.info("Nicho '%s': %d notícias mantidas (limite %d)%s", n.nome, por_nicho[n.nome], n.limite,
                 " — TODAS AS CONSULTAS FALHARAM" if n.nome in falhas
                 else f" — {falhas_consulta} consulta(s) com falha" if falhas_consulta else "")
    return ResultadoColeta(mantidos, falhas, len(todos), len(todos) - len(unicos), por_nicho, descartes, linhas)


def coletar(nichos, agora: datetime | None = None, buscar=None) -> list[Artigo]:
    """Atalho que devolve só a lista de artigos (ver `coletar_detalhado`)."""
    return coletar_detalhado(nichos, agora, buscar).artigos
