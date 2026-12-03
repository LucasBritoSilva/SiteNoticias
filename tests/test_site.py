"""Geração das páginas e publicação segura em docs/."""
from datetime import datetime, timezone

import pytest

import site_builder
from conftest import AGORA
from resumos import Resumo
from site_builder import Item


def item(i, imagem=None, titulo=None):
    return Item(
        slug=f"{i:02d}-titulo-{i}", nicho="economia",
        resumo=Resumo(titulo or f"Título <b>{i}</b> & cia", "Primeiro parágrafo.\n\nSegundo <script>x</script>.",
                      [{"nome": "G1 & Cia", "url": "https://g1.globo.com/a?x=1&y=2"},
                       {"nome": "Ruim", "url": "javascript:alert(1)"}]),
        imagem=imagem,
    )


@pytest.fixture
def docs(tmp_path):
    d = tmp_path / "docs"
    (d / "img").mkdir(parents=True)
    (d / "img" / "generica.svg").write_text("<svg/>")
    (d / "style.css").write_text("body{}")
    (d / "editar.html").write_text("<html></html>")
    return d


def test_slugify():
    assert site_builder.slugify("Inflação sobe 0,5%: o que MUDA?") == "inflacao-sobe-0-5-o-que-muda"
    assert site_builder.slugify("???") == "noticia"


def test_index_tem_cartoes_com_imagem_titulo_e_botao():
    html = site_builder.pagina_index([item(1, "a.jpg"), item(2)], ["economia"], AGORA)
    assert html.count('class="cartao"') == 2
    assert 'src="img/a.jpg"' in html and 'src="img/generica.svg"' in html     # fallback genérico
    assert 'href="resumos/01-titulo-1.html"' in html and "Ler resumo" in html
    assert "<b>1</b>" not in html and "&lt;b&gt;1&lt;/b&gt;" in html          # escapado
    assert 'name="viewport"' in html
    assert "11/11/2026 às 04:00 (horário de Brasília)" in html  # 07:00 UTC
    assert "editar.html" not in html                                          # sem link para editar nichos
    assert "atualizado todos os dias às 19:17 (horário de Brasília)" in html
    assert "Sem resumo por IA" not in html                                    # nenhum item local


def test_pagina_de_resumo_lista_fontes_e_escapa():
    html = site_builder.pagina_resumo(item(1), AGORA)
    assert html.count("<p>") >= 2 and "<script>" not in html
    assert 'href="https://g1.globo.com/a?x=1&amp;y=2"' in html
    assert 'rel="noopener noreferrer"' in html
    assert 'href="#"' in html and "javascript:" not in html                    # esquema perigoso barrado
    assert 'src="../img/generica.svg"' in html and 'href="../style.css"' in html


def test_publicar_troca_apenas_o_conteudo_gerado(docs, tmp_path):
    # versão anterior no ar
    (docs / "index.html").write_text("ANTIGO")
    (docs / "resumos").mkdir()
    (docs / "resumos" / "velho.html").write_text("velho")
    (docs / "img" / "velha.jpg").write_bytes(b"x")
    staging = tmp_path / ".staging"
    (staging / "img").mkdir(parents=True)
    (staging / "img" / "01-titulo-1.jpg").write_bytes(b"nova")
    site_builder.gerar_site([item(1, "01-titulo-1.jpg")], ["economia"], staging, AGORA)
    site_builder.publicar(staging, docs)
    assert "ANTIGO" not in (docs / "index.html").read_text(encoding="utf-8")
    assert not (docs / "resumos" / "velho.html").exists() and not (docs / "img" / "velha.jpg").exists()
    assert (docs / "resumos" / "01-titulo-1.html").exists() and (docs / "img" / "01-titulo-1.jpg").exists()
    # arquivos fixos preservados
    for f in ("style.css", "editar.html", "img/generica.svg"):
        assert (docs / f).exists()


def test_publicar_recusa_site_com_link_quebrado_e_nao_toca_em_docs(docs, tmp_path):
    (docs / "index.html").write_text("ANTIGO")
    staging = tmp_path / ".staging"
    site_builder.gerar_site([item(1, "nao-existe.jpg")], ["economia"], staging, AGORA)
    with pytest.raises(RuntimeError, match="Link quebrado"):
        site_builder.publicar(staging, docs)
    assert (docs / "index.html").read_text() == "ANTIGO"


# ------------------------------------------------------------ datas reais e modo local

def item_local(i):
    return Item(
        slug=f"{i:02d}-local-{i}", nicho="Futebol Brasileiro",
        resumo=Resumo("Manchete original do veículo", "", [
            {"nome": "G1", "url": "https://g1.globo.com/x", "titulo": "Manchete original do veículo",
             "publicado": "2026-11-11T05:30:00+00:00", "trecho": "Trecho publicado pelo <b>veículo</b>."},
            {"nome": "UOL", "url": "https://uol.com.br/y", "titulo": "Outra manchete", "publicado": "", "trecho": ""},
        ], origem="local"),
        imagem=None,
    )


def test_pagina_local_mostra_trechos_atribuidos_e_aviso_sem_ia():
    html = site_builder.pagina_resumo(item_local(1), AGORA)
    assert "sem resumo por inteligência artificial" in html
    assert "“Trecho publicado pelo &lt;b&gt;veículo&lt;/b&gt;.”" in html       # entre aspas e escapado
    assert "publicada em 11/11/2026 às 02:30" in html                          # data real (UTC-3)
    assert "Ler a matéria completa em UOL" in html and html.count("<blockquote>") == 1
    assert "Resumo gerado" not in html and "Organizado automaticamente em" in html


def test_index_marca_discretamente_os_itens_locais():
    html = site_builder.pagina_index([item(1), item_local(2)], ["economia"], AGORA)
    assert html.count('class="selo"') == 1 and "Ver fontes" in html and "Ler resumo" in html
    assert "organizadas automaticamente" in html


def test_resumo_preservado_mostra_a_data_em_que_foi_gerado():
    it = item(1)
    it.data = datetime(2026, 11, 10, 20, 0, tzinfo=timezone.utc)
    html = site_builder.pagina_resumo(it, AGORA)
    assert "Resumo gerado em 10/11/2026 às 17:00" in html                      # não finge ser de agora


def test_24_publicar_recusa_pagina_corrompida_ou_vazia(docs, tmp_path):
    (docs / "index.html").write_text("ANTIGO")
    staging = tmp_path / ".staging"
    site_builder.gerar_site([item(1), item(2)], ["economia"], staging, AGORA)
    pagina = staging / "resumos" / "02-titulo-2.html"
    pagina.write_text(pagina.read_text(encoding="utf-8")[:300], encoding="utf-8")   # truncada
    with pytest.raises(RuntimeError, match="incompleta ou corrompida"):
        site_builder.publicar(staging, docs)
    pagina.unlink()                                                            # cartão sem página
    with pytest.raises(RuntimeError, match="cartões"):
        site_builder.publicar(staging, docs)
    assert (docs / "index.html").read_text() == "ANTIGO"


def test_publicar_recusa_site_sem_noticias(docs, tmp_path):
    (docs / "index.html").write_text("ANTIGO")
    staging = tmp_path / ".staging"
    site_builder.gerar_site([], ["economia"], staging, AGORA)
    with pytest.raises(RuntimeError):
        site_builder.publicar(staging, docs)
    assert (docs / "index.html").read_text() == "ANTIGO"
