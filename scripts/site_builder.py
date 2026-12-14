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
TITULO_SITE = "Notícias por nicho"
IMAGEM_GENERICA = "generica.svg"
AVISOS_DE_BASE = {
    "manchete": "Informação limitada: só as manchetes estavam disponíveis, porque o texto das matérias não "
                "pôde ser lido. Confira as fontes originais.",
    "trecho_curto": "Informação limitada: só trechos curtos das matérias estavam disponíveis. Confira as fontes "
                    "originais.",
}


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


def data_legivel(quando: datetime) -> str:
    return quando.astimezone(BRASILIA).strftime("%d/%m/%Y às %H:%M") + " (horário de Brasília)"


def data_da_fonte(publicado: str) -> str:
    """Data real de publicação da matéria, se conhecida; vazio caso contrário."""
    try:
        quando = datetime.fromisoformat(publicado)
    except (TypeError, ValueError):
        return ""
    if quando.tzinfo is None:
        quando = quando.replace(tzinfo=timezone.utc)
    return "publicada em " + quando.astimezone(BRASILIA).strftime("%d/%m/%Y às %H:%M")


def _pagina(titulo: str, corpo: str, prefixo: str, descricao: str) -> str:
    return f"""<!doctype html>
<html lang="pt-BR">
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
        rotulo = "Sem resumo por IA" if it.local else "Informação limitada" if it.resumo.base else ""
        selo = f'\n    <p class="selo">{rotulo}</p>' if rotulo else ""
        botao = "Ver fontes" if it.local else "Ler resumo"
        cartoes.append(
            f"""<article class="cartao">
  <img src="{_caminho_imagem(it, '')}" alt="" loading="lazy" width="640" height="360">
  <div class="cartao-corpo">
    <p class="nicho">{esc(it.nicho)}</p>
    <h2>{esc(it.resumo.titulo)}</h2>{selo}
    <a class="botao" href="resumos/{esc(it.slug)}.html">{botao}</a>
  </div>
</article>"""
        )
    lista_nichos = ", ".join(esc(n) for n in nichos)
    vazio = "" if itens else '<p class="aviso">Nenhuma notícia disponível no momento.</p>'
    aviso_local = (
        "\n  <p>As notícias marcadas com “Sem resumo por IA” foram organizadas automaticamente, sem "
        "resumo por inteligência artificial: mostram as manchetes e os trechos publicados pelos próprios veículos.</p>"
        if any(it.local for it in itens) else ""
    )
    corpo = f"""<header class="topo">
  <h1>{esc(TITULO_SITE)}</h1>
  <p>Atualizado em {esc(data_legivel(atualizado))}</p>
  <p class="nichos">Nichos: {lista_nichos}</p>
</header>
<main class="grade">
{vazio}{chr(10).join(cartoes)}
</main>
<footer class="rodape">
  <p>Resumos gerados automaticamente a partir de notícias do Google Notícias. Confira sempre as fontes originais.</p>
  <p>O site é atualizado todos os dias às {_lista_horarios(HORARIOS_ATUALIZACAO)} (horário de Brasília).</p>{aviso_local}
</footer>"""
    return _pagina(TITULO_SITE, corpo, "", f"Notícias dos nichos: {', '.join(nichos)}")


def _fonte_li(f: dict) -> str:
    detalhes = [x for x in (esc(f.get("titulo") or ""), esc(data_da_fonte(f.get("publicado") or ""))) if x]
    extra = f' <span class="meta">— {" · ".join(detalhes)}</span>' if detalhes else ""
    return (f'<li><a href="{url_segura(f["url"])}" target="_blank" rel="noopener noreferrer">'
            f'{esc(f["nome"])}</a>{extra}</li>')


def _texto_local(item: Item) -> str:
    """Modo local: trechos dos próprios veículos, entre aspas e atribuídos; nada gerado por IA."""
    blocos = ['<p class="aviso-local">Notícia organizada automaticamente, sem resumo por inteligência '
              "artificial. Abaixo, as manchetes e os trechos publicados pelos próprios veículos.</p>"]
    for f in item.resumo.fontes:
        trecho = f.get("trecho") or ""
        citacao = f"\n  <blockquote>“{esc(trecho)}”</blockquote>" if trecho else ""
        data = esc(data_da_fonte(f.get("publicado") or ""))
        blocos.append(
            f'<div class="trecho">\n  <h2>{esc(f.get("titulo") or item.resumo.titulo)}</h2>\n'
            f'  <p class="meta">{esc(f["nome"])}{" · " + data if data else ""}</p>{citacao}\n'
            f'  <p><a href="{url_segura(f["url"])}" target="_blank" rel="noopener noreferrer">'
            f'Ler a matéria completa em {esc(f["nome"])}</a></p>\n</div>'
        )
    return "\n".join(blocos)


def pagina_resumo(item: Item, atualizado: datetime) -> str:
    if item.local:
        texto = _texto_local(item)
        data = f"Organizado automaticamente em {data_legivel(atualizado)}"
        rodape = "Manchetes e trechos reproduzidos das fontes acima, sem resumo por IA. Confira sempre as matérias originais."
        descricao = item.resumo.titulo
    else:
        texto = "\n".join(
            f"<p>{esc(p.strip())}</p>" for p in re.split(r"\n\s*\n|\n", item.resumo.resumo) if p.strip()
        )
        aviso = AVISOS_DE_BASE.get(item.resumo.base)
        if aviso:
            texto = f'<p class="aviso-local">{esc(aviso)}</p>\n{texto}'
        data = f"Resumo gerado em {data_legivel(item.data or atualizado)}"
        rodape = "Resumo gerado automaticamente a partir das fontes acima. Confira sempre as matérias originais."
        descricao = item.resumo.resumo[:150]
    fontes = "\n".join(_fonte_li(f) for f in item.resumo.fontes)
    corpo = f"""<header class="topo topo-interno">
  <a class="voltar" href="../index.html">&larr; Voltar às notícias</a>
</header>
<main class="resumo">
  <p class="nicho">{esc(item.nicho)}</p>
  <h1>{esc(item.resumo.titulo)}</h1>
  <p class="data">{esc(data)}</p>
  <img src="{_caminho_imagem(item, '../')}" alt="" width="640" height="360">
  <div class="texto">
{texto}
  </div>
  <section class="fontes">
    <h2>Fontes</h2>
    <ul>
{fontes}
    </ul>
  </section>
</main>
<footer class="rodape">
  <p>{rodape}</p>
</footer>"""
    return _pagina(item.resumo.titulo, corpo, "../", descricao)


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
        if len(texto) < 200 or not texto.rstrip().endswith("</html>") or "<h1>" not in texto:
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
