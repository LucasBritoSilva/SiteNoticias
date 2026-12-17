"""Geração do site estático e publicação segura em docs/.

Arquivos fixos (versionados à mão): docs/style.css, docs/editar.html, docs/img/generica.svg.
Arquivos gerados a cada execução: docs/index.html, docs/resumos/*.html e docs/img/<grupo>.<ext>.
"""
from __future__ import annotations

import html
import re
import shutil
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from resumos import Resumo

BRASILIA = timezone(timedelta(hours=-3), "Brasília")  # UTC-3 o ano todo, sem horário de verão
# Horário de Brasília da execução agendada (cron do workflow em UTC: 22:17).
# tests/test_workflow.py confere que estes valores batem com o cron.
HORARIOS_ATUALIZACAO = ("19:17",)
TITULO_SITE = "News by niche"
IMAGEM_GENERICA = "generica.svg"
AVISOS_DE_BASE = {  # inglês: idioma principal do site
    "manchete": "Limited information: only the headlines were available because the text of the stories "
                "could not be read. Check the original sources.",
    "trecho_curto": "Limited information: only short excerpts of the stories were available. Check the "
                    "original sources.",
}
AVISOS_DE_BASE_PT = {
    "manchete": "Informação limitada: só as manchetes estavam disponíveis, porque o texto das matérias não "
                "pôde ser lido. Confira as fontes originais.",
    "trecho_curto": "Informação limitada: só trechos curtos das matérias estavam disponíveis. Confira as fontes "
                    "originais.",
}
MESES = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _lista_horarios(horarios: tuple[str, ...]) -> str:
    """("04:05",) -> "04:05"; ("06:05", "18:05", "21:40") -> "06:05, 18:05 e 21:40"."""
    if len(horarios) == 1:
        return horarios[0]
    return f"{', '.join(horarios[:-1])} e {horarios[-1]}"
GERADOS = ("index.html", "resumos")  # além de img/* (exceto a genérica)


@dataclass
class Item:
    slug: str
    nicho: str
    resumo: Resumo
    imagem: str | None  # nome do arquivo em img/, ou None para usar a genérica
    data: datetime | None = None  # quando o resumo foi gerado (None = nesta atualização)

    @property
    def local(self) -> bool:
        return self.resumo.origem == "local"

    @property
    def em_ingles(self) -> bool:
        """Tem a versão em inglês (a principal)? Só o modo local e resumos antigos não têm."""
        return bool(self.resumo.titulo_en and self.resumo.resumo_en)

    @property
    def titulo(self) -> str:
        return self.resumo.titulo_en if self.em_ingles else self.resumo.titulo

    @property
    def lang_titulo(self) -> str:
        return "" if self.em_ingles else ' lang="pt-BR"'  # a página já é "en"


# ---------------------------------------------------------------- utilitários

def slugify(texto: str, limite: int = 50) -> str:
    t = unicodedata.normalize("NFKD", texto.lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = re.sub(r"[^a-z0-9]+", "-", t).strip("-")
    return t[:limite].strip("-") or "noticia"


def esc(texto: str) -> str:
    return html.escape(str(texto), quote=True)


def url_segura(url: str) -> str:
    """Só deixa passar http(s); qualquer outra coisa vira '#'."""
    return esc(url) if urlsplit(url).scheme in ("http", "https") else "#"


def _data_en(quando: datetime) -> str:
    return f"{MESES[quando.month - 1]} {quando.day}, {quando.year} at {quando:%H:%M}"


def data_legivel(quando: datetime) -> str:
    return _data_en(quando.astimezone(BRASILIA)) + " (Brasília time)"


def data_da_fonte(publicado: str) -> str:
    """Data real de publicação da matéria, se conhecida; vazio caso contrário."""
    try:
        quando = datetime.fromisoformat(publicado)
    except (TypeError, ValueError):
        return ""
    if quando.tzinfo is None:
        quando = quando.replace(tzinfo=timezone.utc)
    return "published on " + _data_en(quando.astimezone(BRASILIA))


def _pagina(titulo: str, corpo: str, prefixo: str, descricao: str) -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(titulo)}</title>
<meta name="description" content="{esc(descricao)}">
<link rel="stylesheet" href="{prefixo}style.css">
</head>
<body>
{corpo}
</body>
</html>
"""


def _caminho_imagem(item: Item, prefixo: str) -> str:
    return f"{prefixo}img/{esc(item.imagem or IMAGEM_GENERICA)}"


# ---------------------------------------------------------------- páginas

def pagina_index(itens: list[Item], nichos: list[str], atualizado: datetime) -> str:
    cartoes = []
    for it in itens:
        rotulo = ("No AI summary (Portuguese only)" if it.local
                  else "" if it.em_ingles else "Portuguese only") or ("Limited information" if it.resumo.base else "")
        selo = f'\n    <p class="selo">{rotulo}</p>' if rotulo else ""
        botao = "View sources" if it.local else "Read summary"
        cartoes.append(
            f"""<article class="cartao">
  <img src="{_caminho_imagem(it, '')}" alt="" loading="lazy" width="640" height="360">
  <div class="cartao-corpo">
    <p class="nicho">{esc(it.nicho)}</p>
    <h2{it.lang_titulo}>{esc(it.titulo)}</h2>{selo}
    <a class="botao" href="resumos/{esc(it.slug)}.html">{botao}</a>
  </div>
</article>"""
        )
    lista_nichos = ", ".join(esc(n) for n in nichos)
    vazio = "" if itens else '<p class="aviso">No news available right now.</p>'
    aviso_local = (
        "\n  <p>Stories marked “No AI summary (Portuguese only)” were organized automatically, without an "
        "artificial intelligence summary: they show the headlines and excerpts published by the outlets "
        "themselves, in Portuguese.</p>"
        if any(it.local for it in itens) else ""
    )
    corpo = f"""<header class="topo">
  <h1>{esc(TITULO_SITE)}</h1>
  <p>Updated on {esc(data_legivel(atualizado))}</p>
  <p class="nichos">Niches: {lista_nichos}</p>
</header>
<main class="grade">
{vazio}{chr(10).join(cartoes)}
</main>
<footer class="rodape">
  <p>Summaries are generated automatically from Google News stories, in English with the Portuguese version inside each story. Always check the original sources.</p>
  <p>The site is updated every day at {_lista_horarios(HORARIOS_ATUALIZACAO)} (Brasília time).</p>{aviso_local}
</footer>"""
    return _pagina(TITULO_SITE, corpo, "", f"News by niche: {', '.join(nichos)}")


def _fonte_li(f: dict) -> str:
    # a manchete original está em português; a data fica no idioma do site
    titulo = f'<span lang="pt-BR">{esc(f["titulo"])}</span>' if f.get("titulo") else ""
    detalhes = [x for x in (titulo, esc(data_da_fonte(f.get("publicado") or ""))) if x]
    extra = f' <span class="meta">— {" · ".join(detalhes)}</span>' if detalhes else ""
    return (f'<li><a href="{url_segura(f["url"])}" target="_blank" rel="noopener noreferrer">'
            f'{esc(f["nome"])}</a>{extra}</li>')


def _paragrafos(texto: str) -> str:
    return "\n".join(f"<p>{esc(p.strip())}</p>" for p in re.split(r"\n\s*\n|\n", texto) if p.strip())


def _texto_local(item: Item) -> str:
    """Modo local: trechos dos próprios veículos (em português), entre aspas e atribuídos; nada gerado por IA."""
    blocos = ['<p class="aviso-local">Organized automatically, without an artificial intelligence summary. '
              "Below are the headlines and excerpts published by the outlets themselves, in Portuguese.</p>"]
    for f in item.resumo.fontes:
        trecho = f.get("trecho") or ""
        citacao = f'\n  <blockquote lang="pt-BR">“{esc(trecho)}”</blockquote>' if trecho else ""
        data = esc(data_da_fonte(f.get("publicado") or ""))
        blocos.append(
            f'<div class="trecho">\n  <h2 lang="pt-BR">{esc(f.get("titulo") or item.resumo.titulo)}</h2>\n'
            f'  <p class="meta">{esc(f["nome"])}{" · " + data if data else ""}</p>{citacao}\n'
            f'  <p><a href="{url_segura(f["url"])}" target="_blank" rel="noopener noreferrer">'
            f'Read the full story at {esc(f["nome"])}</a></p>\n</div>'
        )
    return "\n".join(blocos)


def pagina_resumo(item: Item, atualizado: datetime) -> str:
    base = item.resumo.base
    bloco_pt = ""  # a versão em português, recolhida dentro da notícia
    if item.local:
        texto = _texto_local(item)
        data = f"Organized automatically on {data_legivel(atualizado)}"
        rodape = "Headlines and excerpts reproduced from the sources above, without an AI summary. Always check the original stories."
        descricao = item.titulo
    elif item.em_ingles:
        aviso = AVISOS_DE_BASE.get(base)
        texto = (f'<p class="aviso-local">{esc(aviso)}</p>\n' if aviso else "") + _paragrafos(item.resumo.resumo_en)
        aviso_pt = AVISOS_DE_BASE_PT.get(base)
        bloco_pt = (
            '\n  <details class="versao-pt" lang="pt-BR">\n    <summary>Ler em português</summary>\n'
            f"    <h2>{esc(item.resumo.titulo)}</h2>\n"
            + (f'    <p class="aviso-local">{esc(aviso_pt)}</p>\n' if aviso_pt else "")
            + _paragrafos(item.resumo.resumo)
            + "\n  </details>"
        )
        data = f"Summary generated on {data_legivel(item.data or atualizado)}"
        rodape = "Summary generated automatically from the sources above. Always check the original stories."
        descricao = item.resumo.resumo_en[:150]
    else:  # resumo antigo ou sem tradução: só em português
        aviso = AVISOS_DE_BASE_PT.get(base)
        texto = (f'<p class="aviso-local">{esc(aviso)}</p>\n' if aviso else "") + _paragrafos(item.resumo.resumo)
        data = f"Summary generated on {data_legivel(item.data or atualizado)} (Portuguese only)"
        rodape = "Summary generated automatically from the sources above. Always check the original stories."
        descricao = item.resumo.resumo[:150]
    fontes = "\n".join(_fonte_li(f) for f in item.resumo.fontes)
    corpo = f"""<header class="topo topo-interno">
  <a class="voltar" href="../index.html">&larr; Back to the news</a>
</header>
<main class="resumo">
  <p class="nicho">{esc(item.nicho)}</p>
  <h1{item.lang_titulo}>{esc(item.titulo)}</h1>
  <p class="data">{esc(data)}</p>
  <img src="{_caminho_imagem(item, '../')}" alt="" width="640" height="360">
  <div class="texto"{item.lang_titulo}>
{texto}
  </div>{bloco_pt}
  <section class="fontes">
    <h2>Sources</h2>
    <ul>
{fontes}
    </ul>
  </section>
</main>
<footer class="rodape">
  <p>{rodape}</p>
</footer>"""
    return _pagina(item.titulo, corpo, "../", descricao)


def gerar_site(itens: list[Item], nichos: list[str], destino: Path, atualizado: datetime) -> None:
    """Escreve index.html e resumos/*.html em `destino` (pasta de trabalho, não em docs/)."""
    (destino / "resumos").mkdir(parents=True, exist_ok=True)
    (destino / "index.html").write_text(pagina_index(itens, nichos, atualizado), encoding="utf-8")
    for it in itens:
        (destino / "resumos" / f"{it.slug}.html").write_text(pagina_resumo(it, atualizado), encoding="utf-8")


# ---------------------------------------------------------------- publicação

def verificar_site(staging: Path, docs: Path) -> None:
    """Confere o site gerado antes de publicar: nada vazio, truncado ou com link quebrado.

    Qualquer problema levanta RuntimeError e docs/ não é tocado.
    """
    index = staging / "index.html"
    if not index.exists():
        raise RuntimeError("index.html não foi gerado")
    paginas = [index, *sorted((staging / "resumos").glob("*.html"))]
    if len(paginas) < 2:
        raise RuntimeError("Nenhuma página de resumo foi gerada")
    cartoes = index.read_text(encoding="utf-8").count('class="cartao"')
    if cartoes != len(paginas) - 1:
        raise RuntimeError(f"index.html tem {cartoes} cartões, mas há {len(paginas) - 1} páginas de resumo")
    for pagina in paginas:
        texto = pagina.read_text(encoding="utf-8")
        if len(texto) < 200 or not texto.rstrip().endswith("</html>") or "<h1" not in texto:
            raise RuntimeError(f"Página incompleta ou corrompida: {pagina.name}")
        for alvo in re.findall(r'(?:href|src)="([^"#:]+)"', texto):
            if alvo.startswith(("http", "//")):
                continue
            rel = (pagina.parent / alvo).resolve()
            existe = rel.exists() or (docs / rel.relative_to(staging.resolve())).exists()
            if not existe:
                raise RuntimeError(f"Link quebrado em {pagina.name}: {alvo}")


def publicar(staging: Path, docs: Path) -> None:
    """Troca o conteúdo gerado de docs/ pelo de `staging`, restaurando o anterior se algo falhar."""
    docs.mkdir(parents=True, exist_ok=True)
    verificar_site(staging, docs)
    backup = staging.parent / (staging.name + "-anterior")
    if backup.exists():
        shutil.rmtree(backup)
    backup.mkdir(parents=True)

    antigos = [docs / n for n in GERADOS if (docs / n).exists()]
    img_docs = docs / "img"
    if img_docs.exists():
        antigos += [p for p in img_docs.iterdir() if p.name != IMAGEM_GENERICA]
    movidos: list[tuple[Path, Path]] = []
    try:
        for p in antigos:
            destino = backup / p.relative_to(docs)
            destino.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(destino))
            movidos.append((p, destino))
        img_docs.mkdir(exist_ok=True)
        for nome in GERADOS:
            origem = staging / nome
            if origem.exists():
                shutil.move(str(origem), str(docs / nome))
        if (staging / "img").exists():
            for p in (staging / "img").iterdir():
                shutil.move(str(p), str(img_docs / p.name))
    except Exception:
        for nome in GERADOS:  # desfaz o que foi colocado e devolve o que estava no ar
            alvo = docs / nome
            if alvo.is_dir():
                shutil.rmtree(alvo, ignore_errors=True)
            elif alvo.exists():
                alvo.unlink()
        for p in img_docs.iterdir() if img_docs.exists() else []:
            if p.name != IMAGEM_GENERICA:
                p.unlink()
        for original, guardado in movidos:
            original.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(guardado), str(original))
        raise
    finally:
        shutil.rmtree(backup, ignore_errors=True)
