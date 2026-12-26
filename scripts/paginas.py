"""Acesso às páginas originais das matérias: URL real, trecho de texto e imagem (og:image).

Respeita o robots.txt: se o site proíbe a coleta (ou responde 401/403), não pegamos nada dele
e a notícia fica sem imagem (e, portanto, fora do site: só se publica notícia com imagem). Nenhum
bloqueio, paywall ou limite é contornado: uma página que não pode ser lida fica só com os
metadados do feed.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

from coleta import Artigo, fonte_nao_jornalistica, normalizar_link

log = logging.getLogger(__name__)

AGENTE = "SiteNoticiasBot"
USER_AGENT = f"{AGENTE}/1.0"
TIMEOUT = (5, 15)  # (conexão, leitura)
MAX_HTML = 2_000_000
MAX_IMAGEM = 5_000_000
MIN_IMAGEM = 3_000  # abaixo disso costuma ser pixel de rastreio, ícone ou logotipo
# Endereços que quase sempre são logotipo, ícone ou imagem padrão do site, e não a foto da matéria.
IMAGEM_GENERICA = re.compile(r"(?:^|[/_.\-])(?:logo|favicon|sprite|placeholder|default[-_]?(?:image|share|og)?|"
                             r"no[-_]?image|avatar)(?:[/_.\-]|$)", re.I)
MAX_TRECHO = 2500
TRABALHADORES = 6  # leituras de página em paralelo
TIPOS_IMAGEM = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
BATCHEXECUTE = "https://news.google.com/_/DotsSplashUi/data/batchexecute"
NAVEGADOR = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
INTERVALO_POR_DOMINIO = 0.5  # segundos entre requisições ao mesmo site
INTERVALO_GOOGLE = 1.0       # news.google.com é mais sensível (HTTP 429)
VALIDADE_URLS_HORAS = 72
MAX_URLS_NO_CACHE = 800


# ---------------------------------------------------------------- limite por domínio

class LimitadorPorDominio:
    """Garante um intervalo mínimo entre requisições ao mesmo domínio (seguro entre threads)."""

    def __init__(self, intervalo: float = INTERVALO_POR_DOMINIO, especiais: dict[str, float] | None = None,
                 dormir=time.sleep, relogio=time.monotonic):
        self.intervalo = intervalo
        self.especiais = {"news.google.com": INTERVALO_GOOGLE} if especiais is None else especiais
        self.dormir, self.relogio = dormir, relogio
        self._proximo: dict[str, float] = {}
        self._trava = threading.Lock()

    def aguardar(self, url: str) -> None:
        host = urlsplit(url).netloc.lower()
        if not host:
            return
        intervalo = self.especiais.get(host, self.intervalo)
        with self._trava:
            agora = self.relogio()
            inicio = max(agora, self._proximo.get(host, 0.0))
            self._proximo[host] = inicio + intervalo
        if inicio > agora:
            self.dormir(inicio - agora)


SEM_LIMITE = LimitadorPorDominio(0.0, {})


# ---------------------------------------------------------------- cache de URLs resolvidas

class CacheUrls:
    """Link do Google Notícias -> URL original. Guarda só URLs (nenhum texto das matérias).

    Persistido em dados/urls_resolvidas.json para evitar repetir a resolução (e os 429 do Google)
    entre execuções; entradas vencem em 72 h.
    """

    def __init__(self, caminho: Path | None = None, agora: datetime | None = None):
        self.caminho, self.agora = caminho, agora
        self._dados: dict[str, dict] = {}
        self._trava = threading.Lock()
        self.acertos = 0
        if caminho and agora:
            self._carregar()

    @staticmethod
    def chave(link: str) -> str:
        return hashlib.sha1(normalizar_link(link).encode("utf-8")).hexdigest()[:16]

    def _carregar(self) -> None:
        try:
            brutos = json.loads(Path(self.caminho).read_text(encoding="utf-8")).get("urls", {})
        except (OSError, ValueError, AttributeError):
            return
        for k, v in brutos.items() if isinstance(brutos, dict) else []:
            try:
                idade = self.agora - datetime.fromisoformat(v["em"])
                url = v["url"]
            except (KeyError, TypeError, ValueError):
                continue
            if isinstance(url, str) and url.startswith(("http://", "https://")) and \
                    timedelta(0) <= idade <= timedelta(hours=VALIDADE_URLS_HORAS):
                self._dados[k] = {"url": url, "em": v["em"]}

    def obter(self, link: str) -> str:
        with self._trava:
            item = self._dados.get(self.chave(link))
            if item:
                self.acertos += 1
            return item["url"] if item else ""

    def guardar(self, link: str, url: str) -> None:
        if self.agora and url:
            with self._trava:
                self._dados[self.chave(link)] = {"url": url, "em": self.agora.isoformat()}

    def salvar(self) -> None:
        if not self.caminho:
            return
        itens = sorted(self._dados.items(), key=lambda kv: kv[1]["em"], reverse=True)[:MAX_URLS_NO_CACHE]
        texto = json.dumps({"versao": 1, "urls": dict(itens)}, ensure_ascii=False, indent=1) + "\n"
        caminho = Path(self.caminho)
        caminho.parent.mkdir(parents=True, exist_ok=True)
        tmp = caminho.with_suffix(".tmp")
        tmp.write_text(texto, encoding="utf-8")
        tmp.replace(caminho)


# ---------------------------------------------------------------- URL original

class GoogleLimitou(RuntimeError):
    """O Google Notícias respondeu 429: paramos de resolver links nesta execução."""


class Resolvedor:
    """Resolve links do Google Notícias com cache, limite por domínio e parada no primeiro 429."""

    def __init__(self, sessao=None, cache: CacheUrls | None = None, limitador: LimitadorPorDominio | None = None):
        self.http = sessao or requests
        self.cache = cache or CacheUrls()
        self.limitador = limitador or SEM_LIMITE
        self.bloqueado = False
        self._trava = threading.Lock()

    def resolver(self, link: str, estatisticas: Counter | None = None) -> str:
        est = estatisticas if estatisticas is not None else Counter()
        if "news.google.com" not in urlsplit(link).netloc:
            return link
        guardado = self.cache.obter(link)
        if guardado:
            est["url_do_cache"] += 1
            return guardado
        if self.bloqueado:
            est["url_nao_resolvida_google_429"] += 1
            return ""
        try:
            url = resolver_url_google(link, self.http, self.limitador)
        except GoogleLimitou as exc:
            with self._trava:
                if not self.bloqueado:
                    log.warning("Google Notícias respondeu 429 (%s); os links restantes ficam sem "
                                "resolver nesta execução.", exc)
                self.bloqueado = True
            est["url_nao_resolvida_google_429"] += 1
            return ""
        if url:
            self.cache.guardar(link, url)
            est["url_resolvida"] += 1
        else:
            est["url_nao_resolvida"] += 1
        return url


def resolver_url_google(link: str, sessao=None, limitador: LimitadorPorDominio | None = None) -> str:
    """Descobre a URL original de um link news.google.com/rss/articles/....

    O Google não devolve um redirecionamento HTTP simples: é preciso ler a página do artigo
    e perguntar ao endpoint interno `batchexecute`. Em falha comum devolve "" (o chamador
    usa o próprio link do Google como alternativa). HTTP 429 levanta GoogleLimitou.
    """
    http = sessao or requests
    limitador = limitador or SEM_LIMITE
    try:
        limitador.aguardar(link)
        pagina = http.get(link, headers={"User-Agent": NAVEGADOR}, timeout=TIMEOUT)
        if pagina.status_code == 429:
            raise GoogleLimitou("página do artigo")
        pagina.raise_for_status()
        valores = {}
        for chave in ("data-n-a-id", "data-n-a-ts", "data-n-a-sg"):
            m = re.search(chave + r'="([^"]+)"', pagina.text)
            if not m:
                raise ValueError(f"campo {chave} não encontrado")
            valores[chave] = m.group(1)
        interno = json.dumps(
            [
                "garturlreq",
                [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None, None, None, 0, 1],
                 "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0],
                valores["data-n-a-id"],
                int(valores["data-n-a-ts"]),
                valores["data-n-a-sg"],
            ]
        )
        corpo = "f.req=" + quote(json.dumps([[["Fbv4je", interno, None, "generic"]]]))
        limitador.aguardar(BATCHEXECUTE)
        resp = http.post(
            BATCHEXECUTE,
            data=corpo,
            headers={"User-Agent": NAVEGADOR, "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
            timeout=TIMEOUT,
        )
        if resp.status_code == 429:
            raise GoogleLimitou("batchexecute")
        resp.raise_for_status()
        analisado = json.loads(resp.text.split("\n\n")[1])
        url = json.loads(analisado[0][2])[1]
        if not (isinstance(url, str) and url.startswith(("http://", "https://"))):
            raise ValueError("URL inesperada na resposta")
        if "news.google.com" in urlsplit(url).netloc:
            raise ValueError("a resposta aponta de volta para o Google")
        return url
    except GoogleLimitou:
        raise
    except Exception as exc:  # noqa: BLE001 - qualquer falha cai na alternativa
        log.warning("Não consegui resolver %s...: %s", link[:70], exc)
        return ""


# ---------------------------------------------------------------- robots.txt

class Robots:
    """Consulta (com cache por site) se o nosso agente pode acessar uma URL."""

    def __init__(self, sessao=None):
        self.http = sessao or requests
        self._cache: dict[str, RobotFileParser | bool] = {}
        self._trava = threading.Lock()

    def permitido(self, url: str) -> bool:
        partes = urlsplit(url)
        if partes.scheme not in ("http", "https") or not partes.netloc:
            return False
        origem = f"{partes.scheme}://{partes.netloc}"
        with self._trava:
            regra = self._cache.get(origem)
        if regra is None:
            regra = self._carregar(origem)
            with self._trava:
                self._cache[origem] = regra
        return regra if isinstance(regra, bool) else regra.can_fetch(AGENTE, url)

    def _carregar(self, origem: str) -> RobotFileParser | bool:
        try:
            resp = self.http.get(origem + "/robots.txt", headers={"User-Agent": USER_AGENT}, timeout=10)
        except requests.RequestException:
            return False  # sem conseguir ler as regras, não arrisca
        if resp.status_code in (401, 403, 429) or resp.status_code >= 500:
            return False
        if resp.status_code >= 400:
            return True  # 404 etc.: o site não publica regras
        rp = RobotFileParser()
        rp.parse(resp.text.splitlines())
        # RFC 9309: vale a regra mais específica (caminho mais longo; no empate, Allow). O
        # RobotFileParser aplica a primeira que casar, o que recusava, por exemplo, o que um site
        # libera com "Disallow: /" seguido de "Allow: /pasta/".
        for entrada in [*rp.entries, rp.default_entry]:
            if entrada:
                entrada.rulelines.sort(key=lambda r: (-len(r.path), not r.allowance))
        return rp


# ---------------------------------------------------------------- páginas

@dataclass
class Pagina:
    imagem_url: str = ""
    descricao: str = ""
    trecho: str = ""
    motivo: str = ""  # por que não há conteúdo (para o log), vazio quando deu certo


def _ler_limitado(resp, limite: int) -> bytes:
    partes, total = [], 0
    for bloco in resp.iter_content(chunk_size=65536):
        partes.append(bloco)
        total += len(bloco)
        if total >= limite:
            break
    return b"".join(partes)[:limite]


def _imagem_valida(url: str) -> bool:
    return url.startswith(("http://", "https://")) and not IMAGEM_GENERICA.search(urlsplit(url).path)


def _imagem_do_json_ld(sopa: BeautifulSoup) -> str:
    """Campo `image` do JSON-LD (NewsArticle etc.): a foto que o próprio veículo declara para a matéria."""
    for tag in sopa.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            dados = json.loads(tag.string or "")
        except ValueError:
            continue
        pilha = dados if isinstance(dados, list) else [dados]
        while pilha:
            item = pilha.pop(0)
            if isinstance(item, list):
                pilha += item
            elif isinstance(item, dict):
                pilha += [v for k, v in item.items() if k == "@graph" and isinstance(v, list)]
                imagem = item.get("image") or item.get("thumbnailUrl")
                while isinstance(imagem, (list, dict)):
                    imagem = (imagem[0] if imagem else "") if isinstance(imagem, list) else imagem.get("url", "")
                if isinstance(imagem, str) and imagem.strip():
                    return imagem.strip()
    return ""


def _imagem_da_materia(sopa: BeautifulSoup, meta, url_base: str) -> str:
    """A imagem da própria matéria, da mais confiável para a menos: og:image/twitter:image, JSON-LD,
    link rel=image_src e a primeira foto dentro de <article>. Logotipos e imagens padrão são recusados."""
    candidatas = [meta("og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src"),
                  _imagem_do_json_ld(sopa)]
    elo = sopa.find("link", attrs={"rel": "image_src"})
    candidatas.append((elo.get("href") or "").strip() if elo else "")
    corpo = sopa.find("article")
    foto = corpo.find("img", src=True) if corpo else None
    candidatas.append((foto.get("data-src") or foto["src"]).strip() if foto else "")
    for c in candidatas:
        url = urljoin(url_base, c) if c else ""
        if _imagem_valida(url):
            return url
    return ""


def extrair_pagina(html: bytes | str, url_base: str) -> Pagina:
    sopa = BeautifulSoup(html, "html.parser")

    def meta(*nomes: str) -> str:
        for nome in nomes:
            tag = sopa.find("meta", attrs={"property": nome}) or sopa.find("meta", attrs={"name": nome})
            if tag and tag.get("content", "").strip():
                return tag["content"].strip()
        return ""

    imagem = _imagem_da_materia(sopa, meta, url_base)
    descricao = " ".join(meta("og:description", "description", "twitter:description").split())
    paragrafos = []
    for p in sopa.find_all("p"):
        texto = " ".join(p.get_text(" ", strip=True).split())
        if len(texto) >= 60:
            paragrafos.append(texto)
        if sum(len(x) for x in paragrafos) >= MAX_TRECHO:
            break
    trecho = " ".join(paragrafos)[:MAX_TRECHO]
    return Pagina(imagem_url=imagem, descricao=descricao, trecho=trecho,
                  motivo="" if (trecho or descricao) else "sem conteúdo jornalístico")


MOTIVOS_HTTP = {
    202: "HTTP 202 (conteúdo não entregue)", 401: "acesso restrito (HTTP 401)", 402: "paywall (HTTP 402)",
    403: "acesso proibido (HTTP 403)", 429: "limite do site (HTTP 429)", 451: "indisponível por lei (HTTP 451)",
}


def obter_pagina(url: str, robots: Robots, sessao=None, limitador: LimitadorPorDominio | None = None) -> Pagina:
    """Baixa a matéria (se o robots.txt permitir) e extrai imagem e trecho. Nunca levanta erro.

    Não repete nem contorna respostas como 202, 401, 403, 429 ou paywall: a matéria fica só com
    os metadados do feed.
    """
    http = sessao or requests
    if fonte_nao_jornalistica("", url):
        return Pagina(motivo="rede social ou vídeo")
    if not robots.permitido(url):
        log.info("robots.txt não permite coletar %s", url)
        return Pagina(motivo="bloqueado pelo robots.txt")
    try:
        (limitador or SEM_LIMITE).aguardar(url)
        resp = http.get(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"}, timeout=TIMEOUT, stream=True)
        if resp.status_code != 200:
            motivo = MOTIVOS_HTTP.get(resp.status_code, f"HTTP {resp.status_code}")
            log.info("Página %s: %s", url, motivo)
            return Pagina(motivo=motivo)
        tipo = str(getattr(resp, "headers", {}).get("Content-Type", "text/html")).lower()
        if tipo and "html" not in tipo:
            return Pagina(motivo=f"não é HTML ({tipo.split(';')[0]})")
        pagina = extrair_pagina(_ler_limitado(resp, MAX_HTML), resp.url or url)
    except Exception as exc:  # noqa: BLE001
        log.info("Falha ao ler %s: %s", url, exc)
        return Pagina(motivo="erro de rede ou timeout")
    return pagina


def baixar_imagem(
    imagem_url: str, pasta: Path, nome: str, robots: Robots, sessao=None, motivos: list[str] | None = None
) -> str | None:
    """Salva a imagem em `pasta` e devolve o nome do arquivo, ou None (o porquê vai em `motivos`)."""

    def falhou(motivo: str) -> None:
        if motivos is not None:
            motivos.append(motivo)

    if not imagem_url:
        return None
    if not _imagem_valida(imagem_url):
        return falhou("imagem padrão ou logotipo do site")
    if not robots.permitido(imagem_url):
        return falhou("imagem bloqueada pelo robots.txt")
    http = sessao or requests
    try:
        resp = http.get(imagem_url, headers={"User-Agent": USER_AGENT, "Accept": "image/*"}, timeout=TIMEOUT, stream=True)
        if resp.status_code != 200:
            return falhou(f"download da imagem: HTTP {resp.status_code}")
        tipo = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if tipo not in TIPOS_IMAGEM:
            return falhou(f"formato de imagem não aceito ({tipo or 'sem Content-Type'})")
        dados = _ler_limitado(resp, MAX_IMAGEM + 1)
    except Exception as exc:  # noqa: BLE001
        log.info("Falha ao baixar imagem %s: %s", imagem_url, exc)
        return falhou("download da imagem: erro de rede ou timeout")
    if not MIN_IMAGEM <= len(dados) <= MAX_IMAGEM:
        return falhou("imagem pequena (provável logotipo ou ícone) ou grande demais")
    arquivo = f"{nome}.{TIPOS_IMAGEM[tipo]}"
    pasta.mkdir(parents=True, exist_ok=True)
    (pasta / arquivo).write_bytes(dados)
    return arquivo


# ---------------------------------------------------------------- por grupo

def enriquecer_artigos(artigos: list[Artigo], robots: Robots, sessao=None,
                       resolvedor: Resolvedor | None = None, limitador: LimitadorPorDominio | None = None,
                       estatisticas: Counter | None = None) -> Counter:
    """Preenche url, trecho, descricao e imagem_url de cada artigo (altera os objetos).

    Lê em paralelo; a falha de uma matéria não afeta as outras. Devolve contadores para o log.
    """
    est = estatisticas if estatisticas is not None else Counter()
    resolvedor = resolvedor or Resolvedor(sessao)
    limitador = limitador or SEM_LIMITE
    trava = threading.Lock()

    def um(a: Artigo) -> None:
        local: Counter = Counter()
        try:
            a.url = resolvedor.resolver(a.link, local) or a.link
            if "news.google.com" in urlsplit(a.url).netloc:
                local["sem_url_original"] += 1
                a.motivo_sem_imagem = "link do Google Notícias não resolvido"
                return  # não conseguimos chegar à matéria original: fica com os metadados do feed
            pagina = obter_pagina(a.url, robots, sessao, limitador)
            if pagina.motivo and not (pagina.trecho or pagina.descricao):
                local[f"sem_texto: {pagina.motivo}"] += 1
            texto = pagina.trecho
            if pagina.descricao and pagina.descricao not in texto:
                texto = f"{pagina.descricao} {texto}"
            a.trecho = texto.strip()[:MAX_TRECHO]
            if pagina.descricao:
                a.descricao = pagina.descricao
            a.imagem_url = pagina.imagem_url
            if not a.imagem_url:
                a.motivo_sem_imagem = f"página: {pagina.motivo}" if pagina.motivo else "página sem og:image"
            if a.trecho:
                local["texto_extraido"] += 1
        except Exception as exc:  # noqa: BLE001 - isolamento: uma matéria não derruba as outras
            log.warning("Erro inesperado ao enriquecer '%s': %s", a.titulo[:60], exc)
            local["erro_inesperado"] += 1
            a.url = a.url or a.link  # fica com os metadados do feed
        finally:
            with trava:
                est.update(local)

    with ThreadPoolExecutor(max_workers=TRABALHADORES) as pool:
        list(pool.map(um, artigos))
    return est


def imagem_do_grupo(
    artigos: list[Artigo], pasta: Path, nome: str, robots: Robots, sessao=None, motivos: list[str] | None = None
) -> str | None:
    """Tenta a imagem de cada fonte, na ordem; devolve o nome do arquivo salvo ou None."""
    for a in artigos:
        arquivo = baixar_imagem(a.imagem_url, pasta, nome, robots, sessao, motivos)
        if arquivo:
            return arquivo
    return None
