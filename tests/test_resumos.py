"""Lotes do Gemini (prompt, validação, regras dos grupos) e regras de escolha. Gemini SIMULADO.

NÃO há GEMINI_API_KEY neste ambiente: todas as respostas do Gemini aqui são simuladas.
"""
import json

import pytest

import resumos
from coleta import Artigo, id_artigo
from conftest import FIXTURES, RESUMO_LONGO, config_teste, resumidor_falso
from gemini import RespostaInvalida, prompt_lote, validar_resposta
from resumos import Grupo


def art(i, fonte=None, nicho="ia", hora=10, titulo=None):
    return Artigo(
        titulo=titulo or f"Fato {i}", link=f"https://news.google.com/rss/articles/{i}", fonte=fonte or f"Veiculo{i}",
        fonte_url="", publicado=f"2026-11-11T{hora:02d}:00:00+00:00", nicho=nicho,
        url=f"https://site{i}.com/materia-{i}",
    )


def item(arts, idx, rel=5, titulo=None, resumo=None, resumo_en=None):
    return {"ids": [id_artigo(arts[i]) for i in idx], "relevancia": rel,
            "titulo": titulo or f"Título explicativo do grupo {idx[0]}", "resumo": resumo or RESUMO_LONGO,
            "titulo_en": f"Explanatory title of group {idx[0]}", "resumo_en": resumo_en or resumo or RESUMO_LONGO}


def responde(*respostas):
    """Resumidor cujo Gemini simulado devolve as respostas na ordem (dict vira JSON)."""
    fila = [r if isinstance(r, str) else json.dumps(r) for r in respostas]
    return resumidor_falso(lambda modelo, n: fila[n - 1])


# ------------------------------------------------------------ um lote

def test_lote_agrupa_escolhe_e_resume_em_uma_chamada():
    arts = [art(i) for i in range(6)]
    r, cliente, _, _ = responde({"grupos": [item(arts, [0, 1], 9), item(arts, [2, 3], 7), item(arts, [4, 5], 5)]})
    grupos = r.resumir_lote(arts, "ia", 3)
    assert len(cliente.prompts) == 1
    assert [g.titulo for g in grupos] == [f"Título explicativo do grupo {i}" for i in (0, 2, 4)]
    assert all(g.resumo and 2 <= len(g.artigos) <= 3 and g.nicho == "ia" for g in grupos)


def test_prompt_do_lote_tem_ids_estaveis_datas_regras_e_o_nicho():
    a, b = art(0), art(1)
    a.trecho = "Texto completo da primeira matéria com detalhes."
    p = prompt_lote([a, b], "ia", 3, config_teste())
    assert f"[{id_artigo(a)}] Veiculo0 | Fato 0 | publicada em 2026-11-11 10:00 UTC" in p
    assert "Texto: Texto completo da primeira matéria com detalhes." in p
    assert "indisponível" in p                                     # a segunda não teve o texto lido
    assert "no máximo 3 grupos" in p and '"ia"' in p
    assert "SOMENTE o que está nos textos" in p and "nunca invente ids" in p
    assert "3 a 5 parágrafos" in p and "divergência" in p and "escreva menos em vez de inventar" in p
    assert id_artigo(a) == id_artigo(art(0))                       # estável entre execuções


def test_prompt_limita_o_texto_de_cada_noticia_e_o_total():
    arts = [art(i) for i in range(6)]
    for a in arts:
        a.trecho = "palavra " * 2000
    p = prompt_lote(arts, "ia", 3, config_teste(max_caracteres_por_noticia=1000, max_caracteres_prompt=4000))
    assert len(p) < 4000 + 3000                                    # matérias cabem no limite; instruções à parte
    assert p.count("[…]") == 6


def test_regras_dos_grupos_no_lote():
    arts = [art(i) for i in range(6)] + [art(6, fonte="Veiculo0")]
    resposta = {"grupos": [
        item(arts, [0, 1, 2, 3], 9),      # 4 ids -> corta em 3
        item(arts, [2, 4], 7),            # 2 já usado -> sobra 1 -> descarta
        item(arts, [4, 5], 5),
        item(arts, [6, 0], 4),            # mesmo veículo e id usado -> descarta
    ]}
    r, _, _, _ = responde(resposta)
    grupos = r.resumir_lote(arts, "ia", 9)
    assert [len(g.artigos) for g in grupos] == [3, 2]
    assert [a.titulo for a in grupos[1].artigos] == ["Fato 4", "Fato 5"]


def test_avulsas_completam_quando_faltam_grupos_sem_repetir_veiculo():
    arts = [art(i) for i in range(6)] + [art(6, fonte="Veiculo5")]
    resposta = {"grupos": [item(arts, [0, 1], 3), item(arts, [2], 9), item(arts, [3], 8), item(arts, [5], 7),
                           item(arts, [6], 6)]}
    r, _, _, _ = responde(resposta)
    grupos = r.resumir_lote(arts, "ia", 4)
    assert [len(g.artigos) for g in grupos] == [2, 1, 1, 1]
    assert [g.artigos[0].titulo for g in grupos[1:]] == ["Fato 2", "Fato 3", "Fato 5"]


def test_id_inventado_invalida_so_aquele_grupo():
    arts = [art(i) for i in range(4)]
    bom = item(arts, [0, 1])
    inventado = dict(item(arts, [2, 3]), ids=[id_artigo(arts[2]), "ffffffff"])
    r, _, _, _ = responde({"grupos": [bom, inventado]})
    assert [len(g.artigos) for g in r.resumir_lote(arts, "ia", 3)] == [2]


@pytest.mark.parametrize("campo,valor", [
    ("titulo", ""), ("titulo", 5), ("resumo", "curto"), ("resumo", None),
    ("titulo_en", ""), ("titulo_en", None), ("resumo_en", "short"), ("resumo_en", None), ("ids", []), ("ids", "x"), ("ids", [True]),
    ("ids", [0, 1]),
])
def test_grupo_com_campo_invalido_e_descartado_sozinho(campo, valor):
    arts = [art(i) for i in range(4)]
    for a in arts:
        a.trecho = "texto"
    ruim = dict(item(arts, [0, 1]), **{campo: valor})
    r, _, _, _ = responde({"grupos": [ruim, item(arts, [2, 3])]})
    assert [g.artigos[0].titulo for g in r.resumir_lote(arts, "ia", 3)] == ["Fato 2"]


def test_estrutura_invalida_em_todos_os_modelos_levanta_erro():
    r, cliente, _, _ = responde({"grupos": "x"}, {"outra": 1}, "nada")
    with pytest.raises(Exception, match="Nenhum modelo"):
        r.resumir_lote([art(0), art(1)], "ia", 3)
    assert [m for m, _ in cliente.chamadas] == ["modelo-a", "modelo-b", "modelo-c"]   # um por modelo, sem repetir


def test_validar_resposta_converte_ids_em_indices():
    assert validar_resposta({"grupos": [{"ids": ["b", "a"], "titulo": "Título longo o bastante",
                                         "resumo": "x" * 80, "titulo_en": "Long enough title", "resumo_en": "x" * 80}]}, ["a", "b"], 60)[0]["ids"] == [1, 0]
    assert validar_resposta({"grupos": []}, ["a"], 60) == []     # a IA não achou nada relevante
    with pytest.raises(RespostaInvalida):
        validar_resposta({"grupos": [{"ids": ["z"], "titulo": "Título longo o bastante", "resumo": "x" * 80,
                                           "titulo_en": "Long enough title", "resumo_en": "x" * 80}]},
                         ["a"], 60)


def test_aceita_cerca_markdown_e_limpa_espacos():
    arts = [art(0), art(1)]
    texto = "```json\n" + json.dumps({"grupos": [item(arts, [0, 1], titulo="  Título   com   espaços  ok ")]}) + "\n```"
    r, _, _, _ = responde(texto)
    assert r.resumir_lote(arts, "ia", 3)[0].titulo == "Título com espaços ok"


def test_resumo_curto_e_recusado_quando_ha_texto_das_materias():
    a, b = art(0), art(1)
    a.trecho = b.trecho = "texto da matéria " * 40
    curto = item([a, b], [0, 1], resumo="Resumo curto demais para publicar, genérico. " * 2)
    r, _, _, _ = responde({"grupos": [curto, item([a, b], [0, 1])]})
    assert [g.resumo for g in r.resumir_lote([a, b], "ia", 3)] == [RESUMO_LONGO]


def test_so_com_manchetes_o_minimo_e_menor():
    arts = [art(0), art(1)]
    curto = item(arts, [0, 1], resumo="Resumo curto, mas aceitável porque nenhuma matéria teve o texto lido.")
    r, _, _, _ = responde({"grupos": [curto]})
    assert len(r.resumir_lote(arts, "ia", 3)) == 1


def test_resumidor_cumpre_o_contrato_do_pipeline():
    r, _, _, _ = resumidor_falso()
    assert callable(r.resumir_lote) and r.disponivel()


# ------------------------------------------------------------ lotes e vagas

def test_vagas_por_nicho_respeitam_o_maximo_e_o_disponivel():
    arts = [art(i, nicho="a") for i in range(8)] + [art(20, nicho="b")] + [art(30 + i, nicho="c") for i in range(3)]
    vagas = resumos.vagas_por_nicho(arts, ["a", "b", "c", "d"], {})
    assert vagas == {"a": 2, "b": 1, "c": 2}  # no máximo 2 por nicho; "d" sem notícia não recebe vaga
    assert resumos.vagas_por_nicho(arts, ["a", "b", "c"], {"a": 2, "b": 1, "c": 6}) == {"b": 1}   # só o que falta e há


def test_montar_lotes_respeita_o_tamanho_maximo_por_lote():
    temas = ["Bolsa fecha estável", "Chuvas atingem Sul", "Eleição municipal começa", "Dólar recua semana",
             "Petróleo dispara Oriente", "Safra recorde soja", "Inflação desacelera outubro", "Greve metroviários termina",
             "Vacina dengue aprovada", "Ponte reaberta cidade"]
    arts = [art(i, nicho="a", titulo=temas[i]) for i in range(10)]
    arts += [art(50 + i, nicho="b") for i in range(3)]
    lotes = resumos.montar_lotes(arts, {"a": 5, "b": 1}, 4)
    assert all(len(l.artigos) <= 4 for l in lotes)
    a = [l for l in lotes if l.nicho == "a"]
    assert len(a) == 3 and sum(l.vagas for l in a) == 5 and sum(len(l.artigos) for l in a) == 10
    b = [l for l in lotes if l.nicho == "b"]
    assert len(b) == 1 and b[0].vagas == 1 and len(b[0].artigos) == 3


def test_montar_lotes_mantem_manchetes_parecidas_no_mesmo_lote():
    mec = [art(i, nicho="a", fonte=f"V{i}", titulo="MEC aprova regras para uso de inteligência artificial nas escolas")
           for i in range(3)]
    temas = ["Bolsa fecha estável", "Chuvas atingem Sul", "Eleição municipal começa", "Dólar recua semana",
             "Petróleo dispara Oriente"]
    outras = [art(10 + i, nicho="a", titulo=temas[i]) for i in range(5)]
    lotes = resumos.montar_lotes(outras + mec, {"a": 4}, 4)
    com_mec = [l for l in lotes if any(x.titulo.startswith("MEC") for x in l.artigos)]
    assert len(com_mec) == 1 and sum(x.titulo.startswith("MEC") for x in com_mec[0].artigos) == 3


def test_remover_duplicados_entre_lotes_mantem_o_primeiro():
    a, b, c = art(0, titulo="Corinthians contrata atacante argentino para temporada 2027"), art(1), art(2)
    d = art(3, titulo="Corinthians contrata atacante argentino para a temporada de 2027")
    g1 = Grupo("x", 9, [a, b], "Corinthians acerta com atacante", "r")
    g2 = Grupo("y", 5, [d], "Título qualquer escrito pela IA", "r")    # manchete original quase igual à de a
    g3 = Grupo("x", 4, [b, c], "Outro fato", "r")                    # compartilha a fonte b com g1
    g4 = Grupo("x", 3, [c], "Fato independente", "r")
    g5 = Grupo("x", 2, [art(9)], "Corinthians acerta com atacante", "r")   # só o título da IA igual: mantém
    assert resumos.remover_duplicados([g1, g2, g3, g4, g5]) == [g1, g4, g5]


def art_t(i, titulo, fonte, nicho="ia", hora=10):
    return Artigo(titulo=titulo, link=f"https://news.google.com/rss/articles/{i}", fonte=fonte, fonte_url="",
                  publicado=f"2026-11-11T{hora:02d}:00:00+00:00", nicho=nicho)


def test_pool_prioriza_assuntos_com_varios_veiculos_e_limita_por_assunto():
    mec = [art_t(i, "MEC aprova regras para uso de inteligência artificial nas escolas", f"V{i}") for i in range(6)]
    assuntos = ["Petrobras anuncia dividendos extraordinários", "Santos contrata zagueiro uruguaio",
                "Cientistas descobrem novo exoplaneta habitável", "Prefeitura reabre ponte interditada",
                "Vacina contra dengue ganha aprovação federal"]
    soltas = [art_t(10 + i, t, f"W{i}", hora=11) for i, t in enumerate(assuntos)]
    pool = resumos.selecionar_pool(soltas + mec, tamanho=5)
    assert len(pool) == 5
    assert sum(1 for a in pool if a.titulo.startswith("MEC")) == resumos.MAX_POR_ASSUNTO_NO_POOL   # 3 de 6
    # tamanho maior que o disponível devolve tudo o que couber, sem repetir
    tudo = resumos.selecionar_pool(soltas + mec, tamanho=50)
    assert len(tudo) == len({a.link for a in tudo}) == 5 + resumos.MAX_POR_ASSUNTO_NO_POOL


def test_pool_alterna_entre_nichos():
    ta = ["Bolsa fecha estável", "Chuvas atingem Sul", "Eleição municipal começa", "Dólar recua semana",
          "Petróleo dispara Oriente", "Safra recorde soja", "Inflação desacelera outubro", "Greve metroviários termina"]
    tb = ["Corinthians vence clássico", "Final libertadores sorteada", "Tenista brasileiro avança", "Fórmula-1 estreia pista",
          "Seleção convoca goleiro", "Maratona reúne corredores", "Vôlei conquista ouro", "Natação bate recorde"]
    a = [art_t(i, t, f"A{i}", nicho="a") for i, t in enumerate(ta)]
    b = [art_t(20 + i, t, f"B{i}", nicho="b") for i, t in enumerate(tb)]
    pool = resumos.selecionar_pool(a + b, tamanho=6)
    assert sorted(x.nicho for x in pool) == ["a"] * 3 + ["b"] * 3


def test_pool_com_dados_reais_do_exemplo():
    dados = json.loads((FIXTURES / "exemplo_coleta.json").read_text(encoding="utf-8"))
    arts = [Artigo(**x) for x in dados["artigos"]]
    pool = resumos.selecionar_pool(arts, tamanho=12)
    assert len(pool) == 12
    assert sum("MEC" in x.titulo for x in pool) <= resumos.MAX_POR_ASSUNTO_NO_POOL + 1


# ------------------------------------------------------------ pelo menos uma notícia de cada nicho

def test_escolher_com_cobertura_mantem_a_ordem():
    itens = ["a1", "a2", "a3", "b1", "c1"]
    escolhidos = resumos.escolher_com_cobertura(itens, 3, lambda s: s[0], ["a", "b", "c"])
    assert escolhidos == ["a1", "b1", "c1"]
    assert resumos.escolher_com_cobertura(itens, 2, lambda s: s[0], ["c"]) == ["a1", "c1"]
    assert resumos.escolher_com_cobertura(itens, 9, lambda s: s[0], ["z"]) == itens


def test_folga_sobe_as_vagas_sem_criar_lotes():
    def art(i):
        return Artigo(titulo=f"t{i}", link=f"https://x/{i}", fonte="F", fonte_url="", publicado="", nicho="A")

    lotes = [resumos.Lote("A", 2, [art(i) for i in range(3)]), resumos.Lote("A", 1, [art(i) for i in range(3, 5)]),
             resumos.Lote("B", 1, [art(9)])]
    resumos.acrescentar_folga(lotes, {"A": 9, "B": 3, "C": 2})
    assert [l.vagas for l in lotes] == [3, 2, 1]                  # nunca mais vagas que matérias no lote
    assert len(lotes) == 3                                        # nichos sem lote não ganham lote novo


def test_limite_por_nicho_divide_o_total_entre_os_nichos():
    assert [resumos.limite_por_nicho(n) for n in (1, 2, 3, 5, 10)] == [6, 3, 2, 2, 2]
