import json

import pytest
import requests

import paginas
from coleta import Artigo
from paginas import Robots

HTML = """<html><head>
<meta property="og:image" content="/fotos/capa.jpg">
<meta property="og:description" content="  Descrição   da matéria ">
</head><body><p>curto</p>
<p>Este é um parágrafo longo o bastante para entrar no trecho que será enviado ao resumo da notícia.</p>
</body></html>"""


class Resp:
    def __init__(self, status=200, corpo=b"", headers=None, url="", texto=None):
        self.status_code = status
        self.content = corpo if isinstance(corpo, bytes) else corpo.encode()
        self.text = texto if texto is not None else self.content.decode("utf-8", "ignore")
        self.headers = headers or {}
        self.url = url

    def iter_content(self, chunk_size=1):
        yield self.content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


class Sessao:
    """Sessão falsa: mapeia URL -> Resp (ou exceção)."""

    def __init__(self, mapa):
        self.mapa, self.pedidos = mapa, []

    def get(self, url, **kw):
        self.pedidos.append(url)
        r = self.mapa.get(url, Resp(404))
        if isinstance(r, Exception):
            raise r
        r.url = r.url or url
        return r

    post = get


def test_extrair_pagina():
    p = paginas.extrair_pagina(HTML, "https://exemplo.com/a/b")
    assert p.imagem_url == "https://exemplo.com/fotos/capa.jpg"
    assert p.descricao == "Descrição da matéria"
    assert p.trecho.startswith("Este é um parágrafo longo") and "curto" not in p.trecho


def test_robots_respeita_disallow_e_trata_erros():
    s = Sessao({
        "https://a.com/robots.txt": Resp(200, "User-agent: *\nDisallow: /privado/"),
        "https://b.com/robots.txt": Resp(403),
        "https://c.com/robots.txt": Resp(404),
        "https://d.com/robots.txt": requests.ConnectionError("x"),
        "https://e.com/robots.txt": Resp(200, f"User-agent: {paginas.AGENTE}\nDisallow: /"),
    })
    r = Robots(s)
    assert r.permitido("https://a.com/publico/x") is True
    assert r.permitido("https://a.com/privado/x") is False
    assert r.permitido("https://b.com/x") is False      # 403 no robots.txt
    assert r.permitido("https://c.com/x") is True       # sem robots.txt
    assert r.permitido("https://d.com/x") is False      # rede falhou: não arrisca
    assert r.permitido("https://e.com/x") is False      # bloqueia o nosso agente
    assert r.permitido("ftp://a.com/x") is False
    r.permitido("https://a.com/outro")
    assert s.pedidos.count("https://a.com/robots.txt") == 1  # cache


def test_obter_pagina_ok_bloqueada_e_com_erro():
    s = Sessao({
        "https://ok.com/robots.txt": Resp(404),
        "https://ok.com/m": Resp(200, HTML),
        "https://nao.com/robots.txt": Resp(200, "User-agent: *\nDisallow: /"),
        "https://nao.com/m": Resp(200, HTML),
        "https://proibido.com/robots.txt": Resp(404),
        "https://proibido.com/m": Resp(403),
        "https://cai.com/robots.txt": Resp(404),
        "https://cai.com/m": requests.Timeout("lento"),
    })
    robots = Robots(s)
    assert paginas.obter_pagina("https://ok.com/m", robots, s).imagem_url.endswith("capa.jpg")
    assert paginas.obter_pagina("https://nao.com/m", robots, s).imagem_url == ""
    assert "https://nao.com/m" not in s.pedidos          # nem tentou baixar
    for url in ("https://proibido.com/m", "https://cai.com/m"):
        p = paginas.obter_pagina(url, robots, s)
        assert (p.trecho, p.imagem_url, p.descricao) == ("", "", "") and p.motivo


def test_baixar_imagem(tmp_path):
    png = b"\x89PNG" + b"0" * 4000
    s = Sessao({
        "https://i.com/robots.txt": Resp(404),
        "https://i.com/boa.png": Resp(200, png, {"Content-Type": "image/png"}),
        "https://i.com/texto": Resp(200, b"x" * 2000, {"Content-Type": "text/html"}),
        "https://i.com/pixel.png": Resp(200, b"x" * 50, {"Content-Type": "image/png"}),
        "https://i.com/403.png": Resp(403),
    })
    r = Robots(s)
    assert paginas.baixar_imagem("https://i.com/boa.png", tmp_path, "g1", r, s) == "g1.png"
    assert (tmp_path / "g1.png").read_bytes() == png
    for ruim in ("https://i.com/texto", "https://i.com/pixel.png", "https://i.com/403.png", "", "https://i.com/nada"):
        assert paginas.baixar_imagem(ruim, tmp_path, "x", r, s) is None
    assert not (tmp_path / "x.png").exists()


def test_imagem_do_grupo_usa_a_primeira_fonte_que_funcionar(tmp_path):
    png = b"\x89PNG" + b"0" * 4000
    s = Sessao({
        "https://i.com/robots.txt": Resp(404),
        "https://i.com/403.png": Resp(403),
        "https://i.com/ok.png": Resp(200, png, {"Content-Type": "image/png"}),
    })
    a = [Artigo("t", "l", "A", "", "", "n", imagem_url="https://i.com/403.png"),
         Artigo("t", "l", "B", "", "", "n", imagem_url="https://i.com/ok.png")]
    assert paginas.imagem_do_grupo(a, tmp_path, "grupo1", Robots(s), s) == "grupo1.png"
    assert paginas.imagem_do_grupo(a[:1], tmp_path, "grupo2", Robots(s), s) is None


def test_resolver_url_google_com_resposta_simulada():
    pagina = 'x data-n-a-sg="SIG" data-n-a-ts="123" data-n-a-id="ID" y'
    interno = json.dumps(["garturlresp", "https://g1.globo.com/materia"])
    corpo = ")]}'\n\n" + json.dumps([["wrb.fr", "Fbv4je", interno, None]]) + "\n\n"
    s = Sessao({
        "https://news.google.com/rss/articles/ABC": Resp(200, pagina),
        paginas.BATCHEXECUTE: Resp(200, corpo),
    })
    assert paginas.resolver_url_google("https://news.google.com/rss/articles/ABC", s) == "https://g1.globo.com/materia"
    assert paginas.resolver_url_google("https://news.google.com/rss/articles/ZZZ", s) == ""


def test_enriquecer_usa_link_do_google_quando_nao_resolve():
    a = Artigo("t", "https://news.google.com/rss/articles/ZZZ", "A", "", "", "n")
    paginas.enriquecer_artigos([a], Robots(Sessao({})), Sessao({}))
    assert a.url == a.link and a.imagem_url == ""


def test_enriquecer_junta_descricao_e_texto_e_le_varias_em_paralelo(monkeypatch):
    monkeypatch.setattr(paginas, "resolver_url_google", lambda link, sessao=None, limitador=None: "https://ok.com/" + link[-1])
    mapa = {"https://ok.com/robots.txt": Resp(404)}
    for n in "abcdef":
        mapa[f"https://ok.com/{n}"] = Resp(200, HTML)
    s = Sessao(mapa)
    arts = [Artigo("t", f"https://news.google.com/rss/articles/{n}", "A", "", "", "n") for n in "abcdef"]
    paginas.enriquecer_artigos(arts, Robots(s), s)
    for a in arts:
        assert a.url.startswith("https://ok.com/")
        assert a.trecho.startswith("Descrição da matéria Este é um parágrafo longo")
        assert a.imagem_url == "https://ok.com/fotos/capa.jpg"


# ------------------------------------------------------------ limites, bloqueios e cache de URLs

def test_17_robots_bloqueia_e_a_materia_fica_so_com_os_metadados(monkeypatch):
    monkeypatch.setattr(paginas, "resolver_url_google", lambda link, sessao=None, limitador=None: "https://nao.com/m")
    s = Sessao({"https://nao.com/robots.txt": Resp(200, "User-agent: *\nDisallow: /"), "https://nao.com/m": Resp(200, HTML)})
    a = Artigo("t", "https://news.google.com/rss/articles/A", "A", "", "", "n", descricao="do feed")
    est = paginas.enriquecer_artigos([a], Robots(s), s)
    assert a.url == "https://nao.com/m" and a.trecho == "" and a.descricao == "do feed"
    assert "https://nao.com/m" not in s.pedidos and est["sem_texto: bloqueado pelo robots.txt"] == 1


@pytest.mark.parametrize("status,motivo", [(202, "HTTP 202"), (401, "restrito"), (402, "paywall"),
                                           (403, "proibido"), (429, "limite do site")])
def test_respostas_restritas_nao_sao_repetidas_nem_contornadas(status, motivo):
    s = Sessao({"https://espn.com/robots.txt": Resp(404), "https://espn.com/m": Resp(status, HTML)})
    p = paginas.obter_pagina("https://espn.com/m", Robots(s), s)
    assert p.trecho == "" and motivo in p.motivo and s.pedidos.count("https://espn.com/m") == 1


def test_links_de_redes_sociais_nao_sao_baixados():
    s = Sessao({})
    p = paginas.obter_pagina("https://www.instagram.com/p/abc", Robots(s), s)
    assert p.motivo == "rede social ou vídeo" and s.pedidos == []


def test_pagina_sem_conteudo_jornalistico_e_identificada():
    p = paginas.extrair_pagina("<html><body><p>curto</p></body></html>", "https://x.com")
    assert p.motivo == "sem conteúdo jornalístico"


def test_18_falha_na_resolucao_de_url_usa_o_link_do_feed():
    a = Artigo("t", "https://news.google.com/rss/articles/ZZZ", "A", "", "", "n")
    est = paginas.enriquecer_artigos([a], Robots(Sessao({})), Sessao({}))
    assert a.url == a.link and est["sem_url_original"] == 1 and est["url_nao_resolvida"] == 1


def test_429_do_google_interrompe_a_resolucao_dos_demais_links():
    s = Sessao({f"https://news.google.com/rss/articles/{n}": Resp(429) for n in "abc"})
    r = paginas.Resolvedor(s)
    est = __import__("collections").Counter()
    assert [r.resolver(f"https://news.google.com/rss/articles/{n}", est) for n in "abc"] == ["", "", ""]
    assert len(s.pedidos) == 1 and r.bloqueado and est["url_nao_resolvida_google_429"] == 3


def test_20_cache_de_urls_evita_nova_resolucao_e_expira(tmp_path):
    from datetime import datetime, timedelta, timezone
    agora = datetime(2026, 11, 11, 12, tzinfo=timezone.utc)
    caminho = tmp_path / "urls.json"
    c = paginas.CacheUrls(caminho, agora)
    c.guardar("https://news.google.com/rss/articles/A?oc=5", "https://g1.globo.com/a")
    c.salvar()
    texto = caminho.read_text(encoding="utf-8")
    assert "g1.globo.com" in texto and "news.google.com" not in texto          # chave é hash; só URLs
    s = Sessao({})
    r = paginas.Resolvedor(s, paginas.CacheUrls(caminho, agora + timedelta(hours=1)))
    assert r.resolver("https://news.google.com/rss/articles/A") == "https://g1.globo.com/a" and s.pedidos == []
    assert paginas.CacheUrls(caminho, agora + timedelta(hours=73)).obter("https://news.google.com/rss/articles/A") == ""


def test_limitador_espaca_requisicoes_ao_mesmo_dominio():
    esperas, relogio = [], [0.0]
    lim = paginas.LimitadorPorDominio(0.5, {"news.google.com": 1.0}, dormir=esperas.append, relogio=lambda: relogio[0])
    for _ in range(3):
        lim.aguardar("https://news.google.com/a")
    lim.aguardar("https://g1.globo.com/a")
    assert esperas == [1.0, 2.0]                                                # outro domínio não espera


def test_erro_inesperado_em_uma_materia_nao_derruba_as_outras(monkeypatch):
    def resolver(link, sessao=None, limitador=None):
        if link.endswith("ruim"):
            raise ZeroDivisionError("bug")
        return "https://ok.com/a"
    monkeypatch.setattr(paginas, "resolver_url_google", resolver)
    s = Sessao({"https://ok.com/robots.txt": Resp(404), "https://ok.com/a": Resp(200, HTML)})
    boa = Artigo("t", "https://news.google.com/rss/articles/boa", "A", "", "", "n")
    ruim = Artigo("t", "https://news.google.com/rss/articles/ruim", "B", "", "", "n")
    est = paginas.enriquecer_artigos([ruim, boa], Robots(s), s)
    assert est["erro_inesperado"] == 1 and ruim.url == ruim.link
    assert boa.trecho.startswith("Descrição da matéria")


# ------------------------------------------------------------ imagem relacionada à matéria

def test_imagem_da_materia_vem_do_og_image_do_json_ld_ou_do_corpo_da_matriz():
    html = '<html><head>{}</head><body>{}</body></html>'
    og = paginas.extrair_pagina(html.format('<meta property="og:image" content="/fotos/a.jpg">', ""), "https://v.com/n/1")
    assert og.imagem_url == "https://v.com/fotos/a.jpg"
    ld = '<script type="application/ld+json">{"@graph":[{"@type":"NewsArticle","image":[{"url":"https://v.com/b.jpg"}]}]}</script>'
    assert paginas.extrair_pagina(html.format(ld, ""), "https://v.com/n/1").imagem_url == "https://v.com/b.jpg"
    corpo = '<article><img src="/c.jpg"><p>texto</p></article>'
    assert paginas.extrair_pagina(html.format("", corpo), "https://v.com/n/1").imagem_url == "https://v.com/c.jpg"
    # a ordem de confiança: og:image antes do JSON-LD
    assert paginas.extrair_pagina(html.format('<meta property="og:image" content="/a.jpg">' + ld, ""),
                                  "https://v.com/n/1").imagem_url == "https://v.com/a.jpg"


def test_logotipo_e_imagem_padrao_nao_servem_de_imagem_da_noticia():
    html = '<html><head><meta property="og:image" content="https://v.com/static/logo-site.png">' \
           '<script type="application/ld+json">{"image":"https://v.com/2026/12/foto-do-fato.jpg"}</script></head></html>'
    assert paginas.extrair_pagina(html, "https://v.com/n").imagem_url == "https://v.com/2026/12/foto-do-fato.jpg"
    for ruim in ("https://v.com/img/default-image.jpg", "https://v.com/favicon.ico", "https://v.com/x/placeholder.png"):
        assert not paginas._imagem_valida(ruim)
    assert paginas._imagem_valida("https://v.com/catalogo/foto.jpg")


def test_icone_minusculo_nao_vira_imagem(tmp_path):
    s = Sessao({"https://i.com/robots.txt": Resp(404),
                "https://i.com/p.png": Resp(200, b"\x89PNG" + b"0" * 1000, {"Content-Type": "image/png"}),
                "https://i.com/logo.png": Resp(200, b"x", {"Content-Type": "image/png"})})
    motivos: list[str] = []
    assert paginas.baixar_imagem("https://i.com/p.png", tmp_path, "g", Robots(s), s, motivos) is None
    assert paginas.baixar_imagem("https://i.com/logo.png", tmp_path, "g", Robots(s), s, motivos) is None
    assert "logotipo" in motivos[0] and "logotipo" in motivos[1]
