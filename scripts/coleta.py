"""Coleta de notícias via RSS do Google Notícias e remoção de duplicadas."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import unicodedata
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
    # Preenchidos depois, só para os artigos escolhidos (ver paginas.py):
    url: str = ""  # URL original da matéria (o link do RSS é um redirecionador do Google)
    trecho: str = ""  # descrição/primeiros parágrafos da matéria, usados no resumo
    imagem_url: str = ""  # og:image da matéria
    descricao: str = ""  # descrição curta publicada pelo próprio veículo (feed ou og:description)

    def to_dict(self) -> dict:
        return asdict(self)


def id_artigo(a: Artigo) -> str:
    """Identificador estável de uma notícia (não muda entre execuções): hash do link normalizado."""
    return hashlib.sha1(normalizar_link(a.link).encode("utf-8")).hexdigest()[:8]


# ---------------------------------------------------------------- nichos

def carregar_nichos(caminho: Path) -> list[str]:
    """Lê nichos.json. Aceita {"nichos": [...]} ou uma lista simples."""
    dados = json.loads(Path(caminho).read_text(encoding="utf-8"))
    termos = dados.get("nichos") if isinstance(dados, dict) else dados
    if not isinstance(termos, list):
        raise ValueError("nichos.json deve conter uma lista de termos em 'nichos'.")
    limpos: list[str] = []
    for t in termos:
        if isinstance(t, str) and t.strip() and t.strip() not in limpos:
            limpos.append(t.strip())
    if not limpos:
        raise ValueError("nichos.json não tem nenhum termo válido.")
    return limpos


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


def url_do_feed(termo: str, recente: bool = False) -> str:
    return RSS_URL.format(q=quote_plus(consulta(termo) if recente else termo))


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


# ---------------------------------------------------------------- coleta

def _data_da_entrada(entrada) -> datetime | None:
    pp = entrada.get("published_parsed") or entrada.get("updated_parsed")
    if not pp:
        return None
    return datetime(*pp[:6], tzinfo=timezone.utc)


def converter_feed(feed, nicho: str, agora: datetime, horas: int = JANELA_HORAS,
                   estatisticas: dict | None = None) -> list[Artigo]:
    """Converte um feed já lido em artigos das últimas `horas` horas."""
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
        artigos.append(
            Artigo(
                titulo=titulo_limpo,
                link=link,
                fonte=fonte,
                fonte_url=origem.get("href", ""),
                publicado=data.isoformat(),
                nicho=nicho,
                descricao=descricao_do_feed(e, titulo_limpo, fonte),
            )
        )
    return artigos


class FeedErro(RuntimeError):
    """O feed não pôde ser lido (rede, HTTP de erro ou XML malformado sem itens)."""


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
    raise FeedErro(f"falhou após {tentativas} tentativa(s): {ultimo}")


def buscar_feed(termo: str, sessao=None, dormir=time.sleep):
    """Busca as notícias recentes do termo. Se a busca filtrada vier vazia, tenta a busca simples
    (o comportamento antigo), cujo resultado ainda passa pelo filtro de 24 h."""
    feed = baixar_feed(url_do_feed(termo, recente=True), sessao, dormir)
    if feed.entries:
        return feed
    log.info("Busca filtrada de '%s' veio vazia; tentando a busca simples.", termo)
    return baixar_feed(url_do_feed(termo), sessao, dormir)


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


def limitar_por_nicho(artigos: list[Artigo], limite: int = LIMITE_POR_NICHO) -> list[Artigo]:
    """Mantém as `limite` mais recentes de cada nicho; sem data conta como a mais antiga."""
    ordenados = sorted(artigos, key=lambda a: (bool(a.publicado), a.publicado), reverse=True)
    contagem: dict[str, int] = {}
    mantidos: list[Artigo] = []
    for a in ordenados:
        if contagem.get(a.nicho, 0) < limite:
            contagem[a.nicho] = contagem.get(a.nicho, 0) + 1
            mantidos.append(a)
    return mantidos


@dataclass
class ResultadoColeta:
    artigos: list[Artigo]
    nichos_com_falha: list[str] = field(default_factory=list)
    coletadas: int = 0
    duplicadas: int = 0
    por_nicho: dict[str, int] = field(default_factory=dict)
    descartes: dict[str, int] = field(default_factory=dict)


def coletar_detalhado(nichos: list[str], agora: datetime | None = None, buscar=None) -> ResultadoColeta:
    """Busca todos os feeds, filtra as últimas 24 h e remove duplicadas.

    Um feed com erro é registrado e ignorado (falha isolada por nicho); se TODOS falharem,
    levanta RuntimeError. `buscar(termo)` devolve o feed já interpretado.
    """
    agora = agora or datetime.now(timezone.utc)
    if buscar is None:
        sessao = requests.Session()
        buscar = lambda termo: buscar_feed(termo, sessao)  # noqa: E731 - reaproveita a conexão
    todos: list[Artigo] = []
    falhas: list[str] = []
    descartes: dict[str, int] = {}
    for termo in nichos:
        try:
            feed = buscar(termo)
        except Exception as exc:  # noqa: BLE001 - qualquer erro de rede/parse conta como falha do nicho
            falhas.append(termo)
            log.warning("Falha ao buscar o feed '%s': %s", termo, exc)
            continue
        est: dict[str, int] = {}
        novos = converter_feed(feed, termo, agora, estatisticas=est)
        for motivo, n in est.items():
            descartes[motivo] = descartes.get(motivo, 0) + n
        log.info("Feed '%s': %d itens no feed, %d nas últimas %dh, descartes: %s",
                 termo, len(feed.entries), len(novos), JANELA_HORAS, est or "nenhum")
        todos.extend(novos)
    if falhas and len(falhas) == len(nichos):
        raise RuntimeError("Nenhum feed RSS pôde ser lido.")
    unicos = deduplicar(todos)
    log.info("Total: %d coletadas, %d após remover duplicadas", len(todos), len(unicos))
    mantidos = limitar_por_nicho(unicos)
    por_nicho = {termo: sum(1 for a in mantidos if a.nicho == termo) for termo in nichos}
    for termo, n in por_nicho.items():
        log.info("Nicho '%s': %d notícias mantidas (limite %d)%s", termo, n, LIMITE_POR_NICHO,
                 " — FEED COM FALHA" if termo in falhas else "")
    return ResultadoColeta(mantidos, falhas, len(todos), len(todos) - len(unicos), por_nicho, descartes)


def coletar(nichos: list[str], agora: datetime | None = None, buscar=None) -> list[Artigo]:
    """Atalho que devolve só a lista de artigos (ver `coletar_detalhado`)."""
    return coletar_detalhado(nichos, agora, buscar).artigos
