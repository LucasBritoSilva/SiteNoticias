"""Modo de contingência (sem IA): só organiza o que veio das fontes, sem inventar nada."""
import contingencia
from coleta import Artigo


def art(i, titulo, fonte, hora=10, nicho="Futebol Brasileiro", descricao=""):
    return Artigo(titulo=titulo, link=f"https://news.google.com/rss/articles/{i}", fonte=fonte, fonte_url="",
                  publicado=f"2026-11-11T{hora:02d}:00:00+00:00", nicho=nicho, url=f"https://site{i}.com/m",
                  descricao=descricao)


def test_21_agrupa_manchetes_muito_parecidas_de_veiculos_diferentes():
    arts = [
        art(0, "Palmeiras vence o Grêmio e conquista o título brasileiro de 2026", "G1", 9),
        art(1, "Palmeiras vence Grêmio e conquista título do Brasileiro 2026", "UOL", 11),
        art(2, "Palmeiras vence o Grêmio e conquista o título brasileiro de 2026", "G1", 8),   # mesmo veículo
        art(3, "Santos anuncia novo técnico para a próxima temporada", "Lance", 10),
        art(4, "Grêmio demite diretor após derrota na final", "ESPN", 12),
    ]
    grupos = contingencia.organizar(arts, "Futebol Brasileiro", 5)
    assert [len(g.artigos) for g in grupos] == [2, 1, 1, 1]
    principal = grupos[0]
    assert {a.fonte for a in principal.artigos} == {"G1", "UOL"}
    assert principal.titulo == arts[1].titulo                            # manchete original, a mais recente
    assert all(g.origem == "local" and g.resumo == "" for g in grupos)    # nada escrito "por IA"
    assert [g.artigos[0].fonte for g in grupos[1:]] == ["ESPN", "Lance", "G1"]   # depois, por recência


def test_agrupamento_e_conservador():
    a = art(0, "Flamengo contrata zagueiro uruguaio", "G1")
    b = art(1, "Flamengo demite treinador após derrota", "UOL")
    assert not contingencia.parecidos(a.titulo, b.titulo)
    assert len(contingencia.organizar([a, b], "Futebol Brasileiro", 5)) == 2


def test_respeita_a_quantidade_e_o_nicho():
    arts = [art(i, f"Notícia distinta número {i} sobre {['bola', 'gol', 'time', 'jogo'][i]}", f"V{i}") for i in range(4)]
    arts.append(art(9, "Outro nicho", "X", nicho="Universo Geek"))
    grupos = contingencia.organizar(arts, "Futebol Brasileiro", 2)
    assert len(grupos) == 2 and all(g.nicho == "Futebol Brasileiro" for g in grupos)
    assert all(a.nicho == "Futebol Brasileiro" for g in grupos for a in g.artigos)


def test_trecho_so_com_descricao_do_veiculo_e_curto():
    sem = art(0, "Título", "G1")
    assert contingencia.trecho_permitido(sem) == ""                     # só metadados
    igual = art(1, "Uma manchete qualquer com várias palavras para teste", "G1",
                descricao="Uma manchete qualquer com várias palavras para teste")
    assert contingencia.trecho_permitido(igual) == ""                   # repetir a manchete não acrescenta nada
    longa = art(2, "T", "G1", descricao="palavra " * 100)
    t = contingencia.trecho_permitido(longa)
    assert len(t) <= contingencia.MAX_TRECHO_LOCAL + 1 and t.endswith("…")
    boa = art(3, "T", "G1", descricao="O clube confirmou a contratação nesta quinta-feira, segundo nota oficial.")
    assert contingencia.trecho_permitido(boa) == boa.descricao


def test_sem_noticias_devolve_nada():
    assert contingencia.organizar([], "Futebol Brasileiro", 3) == []
