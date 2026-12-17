"""Cache dos resumos já gerados (dados/resumos_gerados.json).

Serve para não pagar de novo por uma notícia que já foi resumida: as fontes de um grupo
resumido nas últimas 24 horas não são reenviadas ao Gemini, e o resumo guardado é reaproveitado
enquanto alguma das fontes ainda estiver no feed das últimas 24 horas (ou, se o feed do nicho
falhou nesta execução, enquanto o resumo tiver menos de 24 horas).

Cada lote resumido com sucesso entra aqui assim que o site é publicado, inclusive em
atualizações parciais: uma nova execução só manda ao Gemini o que ainda falta.
Só resumos da IA são guardados; o que o modo local organizou não entra (será resumido depois).
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from coleta import Artigo, normalizar_link
from resumos import Grupo, chave_nicho, escolher_com_cobertura

log = logging.getLogger(__name__)

VALIDADE_HORAS = 24
VERSAO = 1
# Só por segurança: o arquivo é commitado, então nada que pareça chave pode ir parar nele.
PADROES_DE_SEGREDO = [
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),
]


@dataclass
class Entrada:
    id: str
    gerado_em: str  # ISO 8601 em UTC
    nicho: str
    relevancia: float
    titulo: str
    resumo: str
    # [{"nome", "url" (original), "link" (do RSS, usado como chave), "imagem_url",
    #   "titulo" e "publicado" (data real da matéria)}]
    fontes: list[dict] = field(default_factory=list)
    modelo: str = ""
    base: str = ""  # ver resumos.Grupo.base (entradas antigas não têm o campo)
    titulo_en: str = ""
    resumo_en: str = ""

    def links(self) -> set[str]:
        return {normalizar_link(f["link"]) for f in self.fontes}


def id_do_grupo(links: list[str]) -> str:
    """Identificador estável: não depende da ordem das fontes."""
    base = "\n".join(sorted(normalizar_link(l) for l in links))
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:12]


def entrada_de_grupo(grupo: Grupo, agora: datetime) -> Entrada:
    return Entrada(
        id=id_do_grupo([a.link for a in grupo.artigos]),
        gerado_em=agora.isoformat(),
        nicho=grupo.nicho,
        relevancia=grupo.relevancia,
        titulo=grupo.titulo,
        resumo=grupo.resumo,
        fontes=[
            {"nome": a.fonte, "url": a.url or a.link, "link": a.link, "imagem_url": a.imagem_url,
             "titulo": a.titulo, "publicado": a.publicado}
            for a in grupo.artigos
        ],
        modelo=grupo.modelo,
        base=grupo.base,
        titulo_en=grupo.titulo_en,
        resumo_en=grupo.resumo_en,
    )


def grupo_de_entrada(e: Entrada) -> Grupo:
    """Recria o grupo a partir do cache (sem chamar o Gemini nem resolver links de novo)."""
    artigos = [
        Artigo(titulo=f.get("titulo", ""), link=f["link"], fonte=f["nome"], fonte_url="",
               publicado=f.get("publicado", ""), nicho=e.nicho, url=f["url"], imagem_url=f.get("imagem_url", ""))
        for f in e.fontes
    ]
    return Grupo(nicho=e.nicho, relevancia=e.relevancia, artigos=artigos, titulo=e.titulo, resumo=e.resumo,
                 origem="ia", modelo=e.modelo, gerado_em=e.gerado_em, base=e.base,
                 titulo_en=e.titulo_en, resumo_en=e.resumo_en)


def _valida(e: Entrada, agora: datetime) -> bool:
    try:
        idade = agora - datetime.fromisoformat(e.gerado_em)
    except ValueError:
        return False
    return -timedelta(minutes=5) <= idade <= timedelta(hours=VALIDADE_HORAS)  # tolera relógio adiantado


def carregar(caminho: Path, agora: datetime) -> list[Entrada]:
    """Lê o cache e descarta entradas vencidas ou malformadas. Arquivo ausente/ilegível = cache vazio."""
    try:
        dados = json.loads(Path(caminho).read_text(encoding="utf-8"))
        brutas = dados["grupos"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    entradas: list[Entrada] = []
    for b in brutas if isinstance(brutas, list) else []:
        try:
            e = Entrada(**b)
            # sem a versão em inglês (principal no site) o resumo é refeito, e não reaproveitado
            if e.titulo_en and e.resumo_en and e.fontes and all("link" in f and "nome" in f and "url" in f for f in e.fontes) and _valida(e, agora):
                entradas.append(e)
        except (TypeError, ValueError):
            continue
    return entradas


def salvar(caminho: Path, entradas: list[Entrada], agora: datetime) -> None:
    """Grava o cache (sem entradas vencidas ou repetidas) de forma atômica."""
    vistos: dict[str, Entrada] = {}
    for e in entradas:
        if _valida(e, agora) and e.id not in vistos:
            vistos[e.id] = e
    texto = json.dumps(
        {"versao": VERSAO, "grupos": [asdict(e) for e in vistos.values()]}, ensure_ascii=False, indent=2
    ) + "\n"
    for padrao in PADROES_DE_SEGREDO:
        if padrao.search(texto):
            raise ValueError("O cache contém algo que parece uma chave/token; não será gravado.")
    caminho = Path(caminho)
    caminho.parent.mkdir(parents=True, exist_ok=True)
    tmp = caminho.with_suffix(".tmp")
    tmp.write_text(texto, encoding="utf-8")
    tmp.replace(caminho)


def planejar(entradas: list[Entrada], artigos: list[Artigo], total: int,
             nichos_sem_feed: list[str] | None = None, nichos: list[str] | None = None
             ) -> tuple[list[Entrada], list[Artigo]]:
    """Decide o que reaproveitar e o que ainda precisa ir ao Gemini.

    Devolve (reaproveitadas, novos_artigos):
    - reaproveitadas: até `total` entradas do cache que ainda têm alguma fonte no feed atual
      (as mais relevantes primeiro, com pelo menos uma de cada nicho presente no cache);
      entradas de um nicho cujo feed FALHOU nesta execução também valem (ainda dentro das 24 h
      de validade): os dados anteriores do nicho são preservados, com a data original;
    - novos_artigos: artigos do feed cujas fontes NÃO aparecem em nenhum resumo recente.

    Cada nicho que tem notícia nova mas nenhuma entrada reaproveitável fica com uma vaga livre,
    para que a chamada ao Gemini possa cobri-lo (pelo menos uma notícia de cada nicho).

    Com `nichos` (os de nichos.json), entradas de nichos removidos ou renomeados são ignoradas e
    suas matérias podem ser resumidas de novo no nicho atual.
    """
    if nichos is not None:
        atuais = {chave_nicho(n) for n in nichos}
        entradas = [e for e in entradas if chave_nicho(e.nicho) in atuais]
    no_feed = {normalizar_link(a.link) for a in artigos}
    ja_resumidos = set().union(*(e.links() for e in entradas)) if entradas else set()
    sem_feed = {chave_nicho(n) for n in nichos_sem_feed or []}
    vivas = [e for e in entradas if e.links() & no_feed or chave_nicho(e.nicho) in sem_feed]
    vivas.sort(key=lambda e: (len(e.fontes) < 2, -e.relevancia))
    novos = [a for a in artigos if normalizar_link(a.link) not in ja_resumidos]

    nichos_cache = list(dict.fromkeys(e.nicho for e in vivas))
    sem_grupo = {chave_nicho(a.nicho) for a in novos} - {chave_nicho(n) for n in nichos_cache}
    limite = max(total - len(sem_grupo), min(total, len(nichos_cache)))
    return escolher_com_cobertura(vivas, limite, lambda e: e.nicho, nichos_cache), novos
