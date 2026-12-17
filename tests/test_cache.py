"""Cache de resumos: reaproveitamento, validade de 24 h e conteúdo seguro. Gemini sempre SIMULADO."""
import json
from datetime import timedelta

import pytest

import cache
from coleta import Artigo, id_artigo, normalizar_link
from conftest import AGORA, artigos_do_exemplo, ids_do_prompt, resumidor_falso, rodar
from resumos import Grupo


def arquivo(amb):
    return amb.cache


# ------------------------------------------------------------ pipeline com cache

def test_20_primeira_execucao_grava_o_cache_com_datas_reais_e_modelo(amb):
    r, cliente, _, _ = resumidor_falso()
    met = rodar(amb, r)
    assert met.publicados_ia > 0 and len(cliente.chamadas) == met.lotes_ia
    dados = json.loads(arquivo(amb).read_text(encoding="utf-8"))
    g = dados["grupos"][0]
    assert {"id", "gerado_em", "titulo", "resumo", "titulo_en", "resumo_en", "fontes", "modelo"} <= set(g) and g["modelo"] == "modelo-a"
    assert all(set(f) >= {"nome", "url", "link", "titulo", "publicado"} for f in g["fontes"])


def test_20_segunda_execucao_com_tudo_em_cache_nao_chama_o_gemini(amb):
    rodar(amb, resumidor_falso()[0])
    antes = amb.index().count('class="cartao"')
    r, cliente, _, _ = resumidor_falso()
    # só as notícias já resumidas continuam no feed
    links = set().union(*(e.links() for e in cache.carregar(arquivo(amb), AGORA)))
    amb.artigos = [a for a in amb.artigos if normalizar_link(a.link) in links]
    assert amb.artigos
    met = rodar(amb, r, agora=AGORA + timedelta(hours=12))
    assert cliente.chamadas == [] and met.reaproveitados_cache >= antes
    assert amb.index().count('class="cartao"') == antes


def test_20_so_as_noticias_novas_vao_ao_gemini(amb):
    rodar(amb, resumidor_falso()[0])
    resumidas = set().union(*(e.links() for e in cache.carregar(arquivo(amb), AGORA)))
    r, cliente, _, _ = resumidor_falso(prefixo="novo")
    rodar(amb, r, agora=AGORA + timedelta(hours=1))
    ids_resumidos = {id_artigo(a) for a in amb.artigos if normalizar_link(a.link) in resumidas}
    assert ids_resumidos
    for prompt in cliente.prompts:
        assert not ids_resumidos & set(ids_do_prompt(prompt))


def test_entradas_com_mais_de_24h_nao_sao_reaproveitadas(amb):
    rodar(amb, resumidor_falso()[0])
    r, cliente, _, _ = resumidor_falso(prefixo="refeito")
    met = rodar(amb, r, agora=AGORA + timedelta(hours=25))
    assert met.reaproveitados_cache == 0 and cliente.chamadas
    assert "Simulated summary refeito" in amb.index()


def test_cache_corrompido_equivale_a_cache_vazio(amb):
    arquivo(amb).parent.mkdir(parents=True)
    arquivo(amb).write_text("{isto não é json", encoding="utf-8")
    r, cliente, _, _ = resumidor_falso()
    met = rodar(amb, r)
    assert met.publicados_ia > 0 and cliente.chamadas
    assert json.loads(arquivo(amb).read_text(encoding="utf-8"))["grupos"]


def test_falha_critica_nao_altera_o_cache(amb, monkeypatch):
    import main
    rodar(amb, resumidor_falso()[0])
    cheio = arquivo(amb).read_text(encoding="utf-8")
    monkeypatch.setattr(main.site_builder, "publicar", lambda *a: (_ for _ in ()).throw(RuntimeError("falhou")))
    with pytest.raises(RuntimeError):
        rodar(amb, resumidor_falso(prefixo="outro")[0], agora=AGORA + timedelta(hours=25))
    assert arquivo(amb).read_text(encoding="utf-8") == cheio


def test_modo_local_nao_entra_no_cache(amb):
    rodar(amb, None)
    assert json.loads(arquivo(amb).read_text(encoding="utf-8"))["grupos"] == []


def test_cache_de_urls_e_salvo_sem_conteudo_das_materias(amb):
    rodar(amb, resumidor_falso()[0])
    urls = amb.raiz / "dados" / "urls_resolvidas.json"
    assert urls.exists() and set(json.loads(urls.read_text(encoding="utf-8"))) == {"versao", "urls"}


# ------------------------------------------------------------ unidades

def grupo_exemplo(i, j, rel=5):
    arts = artigos_do_exemplo()
    return Grupo("ia", rel, [arts[i], arts[j]], f"Título {i}", "Resumo " * 12,
                 titulo_en=f"Title {i}", resumo_en="Summary " * 12)


def test_id_do_grupo_nao_depende_da_ordem():
    a, b = artigos_do_exemplo()[:2]
    assert cache.id_do_grupo([a.link, b.link]) == cache.id_do_grupo([b.link, a.link])
    assert cache.id_do_grupo([a.link]) != cache.id_do_grupo([a.link, b.link])


def test_ida_e_volta_do_grupo_preserva_urls_e_imagens():
    g = grupo_exemplo(0, 1)
    g.artigos[0].url, g.artigos[0].imagem_url = "https://orig.com/a", "https://orig.com/a.jpg"
    g.artigos[1].url = "https://orig2.com/b"
    volta = cache.grupo_de_entrada(cache.entrada_de_grupo(g, AGORA))
    assert [a.url for a in volta.artigos] == ["https://orig.com/a", "https://orig2.com/b"]
    assert [a.imagem_url for a in volta.artigos] == ["https://orig.com/a.jpg", ""]
    assert (volta.titulo, volta.resumo, volta.nicho) == (g.titulo, g.resumo, g.nicho)


def test_planejar_separa_reaproveitadas_e_novos():
    arts = artigos_do_exemplo()
    e1 = cache.entrada_de_grupo(grupo_exemplo(0, 1, rel=9), AGORA)
    e2 = cache.entrada_de_grupo(grupo_exemplo(2, 3, rel=4), AGORA)
    fora = Artigo("x", "https://news.google.com/rss/articles/FORA", "Z", "", "", "ia", url="u")
    e3 = cache.entrada_de_grupo(Grupo("ia", 10, [fora, fora], "T", "R"), AGORA)   # nenhuma fonte no feed
    reaproveitadas, novos = cache.planejar([e2, e3, e1], arts, total=9)
    assert [e.id for e in reaproveitadas] == [e1.id, e2.id]       # por relevância; e3 fora do feed
    assert {a.link for a in novos}.isdisjoint({a.link for a in arts[:4]})
    assert len(novos) == len(arts) - 4
    assert len(cache.planejar([e1, e2], arts, total=1)[0]) == 1


def test_validade_de_24h_na_leitura(tmp_path):
    caminho = tmp_path / "c.json"
    velho = cache.entrada_de_grupo(grupo_exemplo(0, 1), AGORA - timedelta(hours=25))
    novo = cache.entrada_de_grupo(grupo_exemplo(2, 3), AGORA - timedelta(hours=23))
    cache.salvar(caminho, [velho, novo], AGORA - timedelta(hours=23))
    assert [e.id for e in cache.carregar(caminho, AGORA)] == [novo.id]
    assert cache.carregar(tmp_path / "nao-existe.json", AGORA) == []


def test_cache_nao_guarda_segredos(tmp_path, amb):
    # 1) o que é gravado numa execução normal não contém nada parecido com chave
    rodar(amb, resumidor_falso()[0])
    texto = arquivo(amb).read_text(encoding="utf-8")
    for padrao in cache.PADROES_DE_SEGREDO:
        assert not padrao.search(texto)
    assert set(json.loads(texto)) == {"versao", "grupos"}
    # 2) e uma entrada suspeita é recusada
    suspeita = cache.entrada_de_grupo(grupo_exemplo(0, 1), AGORA)
    suspeita.resumo = "AIza" + "x" * 35
    with pytest.raises(ValueError):
        cache.salvar(tmp_path / "c.json", [suspeita], AGORA)
    assert not (tmp_path / "c.json").exists()


def test_planejar_reserva_vaga_para_nicho_sem_resumo_no_cache():
    arts = artigos_do_exemplo()
    nicho = arts[0].nicho
    entradas = [cache.entrada_de_grupo(Grupo(nicho, 9 - k, [arts[2 * k], arts[2 * k + 1]], f"T{k}", "R"), AGORA)
                for k in range(9)]
    outro = Artigo("Fóssil novo", "https://news.google.com/rss/articles/FOSSIL", "Y", "", arts[0].publicado,
                   "paleontologia")
    reaproveitadas, novos = cache.planejar(entradas, arts + [outro], total=9)
    assert len(reaproveitadas) == 8                       # uma vaga fica para paleontologia
    assert outro in novos
    # sem nicho descoberto, o cache pode ocupar as 9 vagas
    assert len(cache.planejar(entradas, arts, total=9)[0]) == 9


def test_14_planejar_preserva_entradas_do_nicho_cujo_feed_falhou():
    arts = artigos_do_exemplo()
    fora = Artigo("x", "https://news.google.com/rss/articles/FORA", "Z", "", "", "geek", url="u")
    e = cache.entrada_de_grupo(Grupo("geek", 7, [fora], "T", "R"), AGORA)
    assert cache.planejar([e], arts, 9)[0] == []                       # sem falha: fora do feed, não vale
    assert cache.planejar([e], arts, 9, nichos_sem_feed=["Geek"])[0] == [e]


def test_cache_sem_versao_em_ingles_nao_e_reaproveitado(tmp_path):
    caminho = tmp_path / "c.json"
    antigo = {"versao": 1, "grupos": [{"id": "a", "gerado_em": AGORA.isoformat(), "nicho": "n", "relevancia": 5,
                                       "titulo": "T", "resumo": "R",
                                       "fontes": [{"nome": "G1", "url": "https://g1/x", "link": "https://l/1"}]}]}
    caminho.write_text(json.dumps(antigo), encoding="utf-8")
    assert cache.carregar(caminho, AGORA) == []       # o inglês é o idioma principal: o resumo é refeito


def test_cache_antigo_sem_campos_novos_continua_valido(tmp_path):
    caminho = tmp_path / "c.json"
    antigo = {"versao": 1, "grupos": [{"id": "a", "gerado_em": AGORA.isoformat(), "nicho": "n", "relevancia": 5,
                                       "titulo": "T", "resumo": "R", "titulo_en": "T", "resumo_en": "R",
                                       "fontes": [{"nome": "G1", "url": "https://g1/x", "link": "https://l/1"}]}]}
    caminho.write_text(json.dumps(antigo), encoding="utf-8")
    [e] = cache.carregar(caminho, AGORA)
    g = cache.grupo_de_entrada(e)
    assert g.origem == "ia" and g.gerado_em == AGORA.isoformat() and g.artigos[0].publicado == ""
