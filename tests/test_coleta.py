import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import feedparser
import pytest

import coleta

AGORA = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)
FIXTURES = Path(__file__).parent / "fixtures"


def rfc822(dt):
    return dt.strftime("%a, %d %b %Y %H:%M:%S GMT")


def feed_xml(itens):
    corpo = "".join(
        f"<item><title>{t}</title><link>{l}</link><pubDate>{rfc822(d)}</pubDate>"
        f'<source url="https://{f.lower()}.com">{f}</source></item>'
        for t, l, d, f in itens
    )
    return feedparser.parse(f"<?xml version='1.0'?><rss version='2.0'><channel>{corpo}</channel></rss>")


def test_url_do_feed_codifica_termo():
    assert coleta.url_do_feed("inteligência artificial") == (
        "https://news.google.com/rss/search?q=intelig%C3%AAncia+artificial"
        "&hl=pt-BR&gl=BR&ceid=BR:pt-419"
    )


def test_carregar_nichos(tmp_path):
    p = tmp_path / "n.json"
    p.write_text(json.dumps({"nichos": [" ia ", "ia", "", "economia"]}), encoding="utf-8")
    nichos = coleta.carregar_nichos(p)
    assert [n.nome for n in nichos] == ["ia", "economia"]
    assert all(n.legado and n.consultas == (n.nome,) for n in nichos)  # formato antigo continua valendo
    p.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        coleta.carregar_nichos(p)


def test_normalizar_titulo():
    assert coleta.normalizar_titulo("  Inflação: o que MUDA?! ") == "inflacao o que muda"


def test_normalizar_link_remove_rastreio():
    a = coleta.normalizar_link("https://Site.com/a/b/?utm_source=x&id=1#topo")
    b = coleta.normalizar_link("https://site.com/a/b?id=1")
    assert a == b


def test_limpar_titulo_remove_sufixo_da_fonte():
    assert coleta.limpar_titulo("Notícia boa - G1", "G1") == "Notícia boa"
    assert coleta.limpar_titulo("Notícia - outra coisa", "G1") == "Notícia - outra coisa"


def test_filtra_ultimas_24_horas():
    feed = feed_xml([
        ("Recente - A", "https://x/1", AGORA - timedelta(hours=2), "A"),
        ("Limite - A", "https://x/2", AGORA - timedelta(hours=23, minutes=59), "A"),
        ("Antiga - A", "https://x/3", AGORA - timedelta(hours=25), "A"),
    ])
    arts = coleta.converter_feed(feed, "ia", AGORA)
    assert [a.titulo for a in arts] == ["Recente", "Limite"]
    assert arts[0].fonte == "A" and arts[0].nicho == "ia"


def test_deduplica_por_link_e_por_titulo():
    feed = feed_xml([
        ("Mesmo fato - A", "https://x/1", AGORA - timedelta(hours=1), "A"),
        ("Mesmo fato - A", "https://x/1?utm_source=z", AGORA - timedelta(hours=2), "A"),
        ("MESMO  fato!", "https://y/9", AGORA - timedelta(hours=3), "B"),
        ("Outro fato - C", "https://z/2", AGORA - timedelta(hours=4), "C"),
    ])
    unicos = coleta.deduplicar(coleta.converter_feed(feed, "ia", AGORA))
    assert [a.titulo for a in unicos] == ["Mesmo fato", "Outro fato"]


def test_coletar_ignora_feed_com_erro_mas_falha_se_todos_falharem():
    feed = feed_xml([("T - A", "https://x/1", AGORA - timedelta(hours=1), "A")])

    def buscar(termo):
        if termo == "ruim":
            raise ConnectionError("fora do ar")
        return feed

    assert len(coleta.coletar(["ruim", "bom"], AGORA, buscar)) == 1
    with pytest.raises(RuntimeError):
        coleta.coletar(["ruim"], AGORA, buscar)


def test_limita_a_10_mais_recentes_por_nicho_e_sem_data_fica_por_ultimo():
    def art(nicho, horas, titulo):
        publicado = (AGORA - timedelta(hours=horas)).isoformat() if horas is not None else ""
        return coleta.Artigo(titulo=titulo, link=f"https://x/{titulo}", fonte="F", fonte_url="",
                             publicado=publicado, nicho=nicho)

    arts = [art("ia", h, f"ia{h}") for h in range(12)] + [art("ia", None, "ia-sem-data")]
    arts += [art("eco", 1, "eco1"), art("eco", None, "eco-sem-data")]
    mantidos = coleta.limitar_por_nicho(arts)
    ia = [a.titulo for a in mantidos if a.nicho == "ia"]
    assert ia == [f"ia{h}" for h in range(10)]                     # as 10 mais recentes, sem a sem data
    assert [a.titulo for a in mantidos if a.nicho == "eco"] == ["eco1", "eco-sem-data"]


def test_exemplo_real_salvo_e_consistente():
    dados = json.loads((FIXTURES / "exemplo_coleta.json").read_text(encoding="utf-8"))
    arts = [coleta.Artigo(**a) for a in dados["artigos"]]
    assert len(arts) >= 10
    assert all(a.link.startswith("https://news.google.com/") for a in arts)
    assert len(coleta.deduplicar(arts)) == len(arts)


# ------------------------------------------------------------ consulta, robustez e filtros

class RespFeed:
    def __init__(self, status=200, conteudo=b"", headers=None):
        self.status_code, self.content, self.headers = status, conteudo, headers or {}


class SessaoFeed:
    def __init__(self, *respostas):
        self.respostas, self.urls = list(respostas), []

    def get(self, url, headers=None, timeout=None):
        self.urls.append(url)
        r = self.respostas.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


RSS_OK = (b"<?xml version='1.0'?><rss version='2.0'><channel><item><title>T - A</title>"
          b"<link>https://x/1</link><pubDate>Wed, 11 Nov 2026 10:00:00 GMT</pubDate></item></channel></rss>")
RSS_VAZIO = b"<?xml version='1.0'?><rss version='2.0'><channel></channel></rss>"


def test_consulta_usa_frase_exata_e_filtro_de_um_dia():
    assert coleta.consulta("Movimento Brasil Livre") == '"Movimento Brasil Livre" when:1d'
    assert coleta.consulta('Universo "Geek"') == '"Universo  Geek" when:1d'
    assert "q=%22Universo+Geek%22+when%3A1d" in coleta.url_do_feed("Universo Geek", recente=True)


def test_15_feed_vazio_tenta_a_busca_simples_uma_vez():
    s = SessaoFeed(RespFeed(200, RSS_VAZIO), RespFeed(200, RSS_OK))
    feed = coleta.buscar_feed("Universo Geek", s, dormir=lambda x: None)
    assert len(feed.entries) == 1 and len(s.urls) == 2
    assert "when%3A1d" in s.urls[0] and "when" not in s.urls[1]


def test_15_feed_vazio_nas_duas_buscas_da_zero_noticias_sem_erro():
    s = SessaoFeed(RespFeed(200, RSS_VAZIO), RespFeed(200, RSS_VAZIO))
    assert coleta.buscar_feed("x", s, dormir=lambda x: None).entries == []


def test_16_feed_malformado_e_falha_do_nicho():
    s = SessaoFeed(RespFeed(200, b"<html><body>erro</body></html>"))
    with pytest.raises(coleta.FeedErro, match="malformado"):
        coleta.baixar_feed("https://news.google.com/rss", s, dormir=lambda x: None)


def test_feed_com_429_repete_com_espera_e_respeita_retry_after():
    esperas = []
    s = SessaoFeed(RespFeed(429, headers={"Retry-After": "4"}), RespFeed(503), RespFeed(200, RSS_OK))
    feed = coleta.baixar_feed("u", s, dormir=esperas.append)
    assert len(feed.entries) == 1 and esperas == [4.0, 6.0]


def test_feed_com_erro_permanente_nao_repete():
    s = SessaoFeed(RespFeed(404), RespFeed(200, RSS_OK))
    with pytest.raises(coleta.FeedErro, match="HTTP 404"):
        coleta.baixar_feed("u", s, dormir=lambda x: None)
    assert len(s.urls) == 1


def test_feed_com_rede_caindo_desiste_apos_o_limite():
    import requests
    s = SessaoFeed(*[requests.ConnectionError("x")] * 5)
    with pytest.raises(coleta.FeedErro, match="3 tentativa"):
        coleta.baixar_feed("u", s, dormir=lambda x: None)
    assert len(s.urls) == 3


def test_redes_sociais_e_videos_ficam_de_fora_da_coleta():
    feed = feed_xml([
        ("Vídeo - YouTube", "https://x/1", AGORA - timedelta(hours=1), "YouTube"),
        ("Post - Instagram", "https://x/2", AGORA - timedelta(hours=1), "Instagram"),
        ("Matéria - G1", "https://x/3", AGORA - timedelta(hours=1), "G1"),
    ])
    est = {}
    arts = coleta.converter_feed(feed, "ia", AGORA, estatisticas=est)
    assert [a.fonte for a in arts] == ["G1"] and est == {"rede_social_ou_video": 2}
    assert coleta.fonte_nao_jornalistica("", "https://www.youtube.com/watch?v=1")
    assert coleta.fonte_nao_jornalistica("", "https://m.facebook.com/x")
    assert not coleta.fonte_nao_jornalistica("Globo Esporte", "https://ge.globo.com/x")


def test_coletar_detalhado_isola_falhas_e_conta_duplicadas():
    feed = feed_xml([
        ("Fato - A", "https://x/1", AGORA - timedelta(hours=1), "A"),
        ("Fato - B", "https://x/1?utm_source=z", AGORA - timedelta(hours=2), "B"),
    ])

    def buscar(termo):
        if termo == "ruim":
            raise coleta.FeedErro("HTTP 503")
        return feed

    r = coleta.coletar_detalhado(["ruim", "bom"], AGORA, buscar)
    assert r.nichos_com_falha == ["ruim"] and r.coletadas == 2 and r.duplicadas == 1 and len(r.artigos) == 1
    assert r.por_nicho == {"ruim": 0, "bom": 1}


def test_id_artigo_e_estavel_e_ignora_rastreio():
    a = coleta.Artigo("t", "https://news.google.com/rss/articles/X?oc=5", "A", "", "", "n")
    b = coleta.Artigo("t", "https://news.google.com/rss/articles/X", "A", "", "", "n")
    assert coleta.id_artigo(a) == coleta.id_artigo(b) and len(coleta.id_artigo(a)) == 8
