"""Nichos com várias consultas, critérios editoriais, termos excluídos e janela própria."""
import json
from datetime import timedelta

import pytest

import cache
import coleta
import gemini
from conftest import AGORA, artigos_do_exemplo, resumidor_falso, rodar, RAIZ
from test_coleta import feed_xml

NICHO = {"nome": "Esportes", "consultas": ["Corinthians", 'Corinthians ("sub-17" OR "sub-20" OR base)'],
         "criterios": "Priorizar o Corinthians.", "excluir": ["palpites de apostas"]}


def escrever(tmp_path, nichos):
    p = tmp_path / "nichos.json"
    p.write_text(json.dumps({"nichos": nichos}, ensure_ascii=False), encoding="utf-8")
    return p


# ------------------------------------------------------------ nichos.json

def test_nichos_json_do_projeto_e_valido():
    nichos = coleta.carregar_nichos(RAIZ / "nichos.json")
    bruto = json.loads((RAIZ / "nichos.json").read_text(encoding="utf-8"))["nichos"]
    assert len(nichos) == len(bruto) == 6                       # nenhum nicho ignorado
    assert all(not n.legado and n.consultas and n.criterios for n in nichos)
    assert sum(len(n.consultas) for n in nichos) <= coleta.MAX_CONSULTAS_TOTAL
    concursos = next(n for n in nichos if n.nome == "IT public exams")
    assert concursos.janela_dias == 3 and concursos.horas == 72
    assert all(n.horas == 24 for n in nichos if n is not concursos)


def test_formato_novo_e_antigo_misturados(tmp_path):
    nichos = coleta.carregar_nichos(escrever(tmp_path, [NICHO, "Economia", {**NICHO, "nome": " esportes "}]))
    assert [n.nome for n in nichos] == ["Esportes", "Economia"]   # repetido (sem diferenciar maiúsculas) sai
    esportes, economia = nichos
    assert esportes.consultas == tuple(NICHO["consultas"]) and esportes.excluir == ("palpites de apostas",)
    assert esportes.criterios == "Priorizar o Corinthians." and not esportes.legado
    assert economia.legado and economia.consultas == ("Economia",) and economia.criterios == ""


@pytest.mark.parametrize("ruim", [
    {"consultas": ["x"]},                                            # sem nome
    {"nome": "X", "consultas": []},                                  # sem consulta
    {"nome": "X", "consultas": ["a"] * 1 + [f"c{i}" for i in range(6)]},   # consultas demais
    {"nome": "X", "consultas": ['"aberta']},                         # aspas sem par
    {"nome": "X", "consultas": ["(a OR b"]},                         # parêntese sem par
    {"nome": "X", "consultas": ["a when:7d"]},                       # a janela vem de janela_dias
    {"nome": "X", "consultas": ["a"], "janela_dias": 0},
    {"nome": "X", "consultas": ["a"], "janela_dias": 8},
    {"nome": "X", "consultas": ["a"], "janela_dias": True},
    {"nome": "X", "consultas": ["a"], "excluir": "texto"},
    {"nome": "X", "consultas": ["a"], "criterios": ["lista"]},
    42,
])
def test_entrada_invalida_e_ignorada_sem_derrubar_as_outras(tmp_path, ruim):
    nichos = coleta.carregar_nichos(escrever(tmp_path, [ruim, "Economia"]))
    assert [n.nome for n in nichos] == ["Economia"]


def test_sem_nenhum_nicho_valido_e_erro(tmp_path):
    with pytest.raises(ValueError):
        coleta.carregar_nichos(escrever(tmp_path, [{"nome": "X", "consultas": []}]))


def test_limite_total_de_consultas(tmp_path):
    muitos = [{"nome": f"N{i}", "consultas": [f"c{i}-{j}" for j in range(5)]} for i in range(7)]
    nichos = coleta.carregar_nichos(escrever(tmp_path, muitos))
    assert sum(len(n.consultas) for n in nichos) == coleta.MAX_CONSULTAS_TOTAL == 30 and len(nichos) == 6


def test_consulta_vai_como_escrita_com_filtro_de_data():
    texto = 'Corinthians ("sub-17" OR "sub-20" OR base)'
    assert coleta.consulta_explicita(texto) == texto + " when:1d"
    assert coleta.consulta_explicita(texto, 72) == texto + " when:3d"
    assert "q=Corinthians+%28%22sub-17%22+OR" in coleta.url_da_consulta(texto)


# ------------------------------------------------------------ coleta com várias consultas

def nicho(**kw):
    return coleta.Nicho(**{"nome": "Esportes", "consultas": ("a", "b", "c"), **kw})


def itens(prefixo, n, horas=1):
    return [(f"{prefixo} notícia número {i} - V{prefixo}{i}", f"https://x/{prefixo}{i}",
             AGORA - timedelta(hours=horas, minutes=i), f"V{prefixo}{i}") for i in range(n)]


def test_consulta_movimentada_nao_ocupa_todas_as_vagas():
    feeds = {"a": feed_xml(itens("a", 15)), "b": feed_xml(itens("b", 2, horas=5)), "c": feed_xml(itens("c", 1, horas=9))}
    r = coleta.coletar_detalhado([nicho()], AGORA, lambda q: feeds[q])
    por_consulta = {q: sum(a.consulta == q for a in r.artigos) for q in "abc"}
    assert len(r.artigos) == nicho().limite == 10
    assert por_consulta == {"a": 7, "b": 2, "c": 1}               # rodízio: as pequenas entram inteiras


def test_falha_parcial_de_consulta_nao_derruba_o_nicho():
    def buscar(q):
        if q == "b":
            raise coleta.FeedErro("HTTP 503")
        return feed_xml(itens(q, 1))

    r = coleta.coletar_detalhado([nicho()], AGORA, buscar)
    assert r.nichos_com_falha == [] and len(r.artigos) == 2
    assert [c["consulta"] for c in r.consultas_com_falha] == ["b"]
    with pytest.raises(RuntimeError):
        coleta.coletar_detalhado([nicho()], AGORA, lambda q: (_ for _ in ()).throw(coleta.FeedErro("x")))


def test_busca_em_rodadas_entre_os_nichos():
    chamadas = []

    def buscar(q):
        chamadas.append(q)
        return feed_xml(itens(q, 1))

    outro = coleta.Nicho("Outro", ("d", "e"))
    r = coleta.coletar_detalhado([nicho(), outro], AGORA, buscar)
    assert chamadas == ["a", "d", "b", "e", "c"]                  # 1ª de cada nicho, depois a 2ª...
    assert [c["consulta"] for c in r.consultas] == ["a", "b", "c", "d", "e"]   # relatório na ordem do arquivo


def test_429_seguidos_pausam_e_depois_param():
    chamadas, esperas = [], []

    def buscar(q):
        chamadas.append(q)
        raise coleta.FeedErro("HTTP 429", limitado=True)

    outro = coleta.Nicho("Outro", ("d", "e"))
    with pytest.raises(RuntimeError):
        coleta.coletar_detalhado([nicho(), outro], AGORA, buscar, dormir=esperas.append, relogio=lambda: 0.0)
    assert esperas == [coleta.PAUSA_APOS_429] * coleta.MAX_PAUSAS_429
    assert chamadas == ["a", "d", "b"] * (coleta.MAX_PAUSAS_429 + 1)  # "c" e "e" nem foram pedidas


def test_429_seguidos_pausam_e_a_coleta_retoma():
    chamadas, esperas = [], []
    limitado = [True]

    def buscar(q):
        chamadas.append(q)
        if limitado[0]:
            raise coleta.FeedErro("HTTP 429", limitado=True)
        return feed_xml(itens(q, 1))

    def dormir(s):
        esperas.append(s)
        limitado[0] = False                                       # o Google libera depois da pausa

    outro = coleta.Nicho("Outro", ("d", "e"))
    r = coleta.coletar_detalhado([nicho(), outro], AGORA, buscar, dormir=dormir, relogio=lambda: 0.0)
    assert esperas == [coleta.PAUSA_APOS_429]
    assert chamadas == ["a", "d", "b", "a", "d", "b", "e", "c"]
    assert r.consultas_com_falha == [] and r.nichos_com_falha == [] and len(r.artigos) == 5


def test_espaca_as_buscas_e_respeita_o_prazo(monkeypatch):
    monkeypatch.setattr(coleta, "PRAZO_COLETA", 240.0)
    agora = [0.0]
    esperas = []

    def dormir(s):
        esperas.append(round(s, 1))
        agora[0] += s

    def buscar(q):
        agora[0] += 100                                           # cada busca "demora" 100 s
        return feed_xml(itens(q, 1))

    r = coleta.coletar_detalhado([nicho(consultas=("a", "b", "c", "d"))], AGORA, buscar, dormir=dormir,
                                 relogio=lambda: agora[0], intervalo=150)
    assert esperas == [50.0]                                      # só o que falta para 150 s entre buscas
    assert [bool(c["erro"]) for c in r.consultas] == [False, False, True, True]   # passou de 240 s
    assert "prazo" in r.consultas[-1]["erro"]


def test_janela_por_nicho():
    feed = feed_xml(itens("a", 1, horas=2) + itens("v", 1, horas=50))
    curto = coleta.coletar_detalhado([nicho(consultas=("a",))], AGORA, lambda q: feed)
    longo = coleta.coletar_detalhado([nicho(consultas=("a",), janela_dias=3)], AGORA, lambda q: feed)
    assert len(curto.artigos) == 1 and len(longo.artigos) == 2


def test_excluir_e_idioma():
    feed = feed_xml([
        ("Corinthians vence e lidera - G1", "https://x/1", AGORA - timedelta(hours=1), "G1"),
        ("Palpites de apostas para Corinthians x Santos - Bet", "https://x/2", AGORA - timedelta(hours=1), "Bet"),
        ("How to use the new Codex app - OpenAI", "https://x/3", AGORA - timedelta(hours=1), "OpenAI"),
        ("The Last of Us ganha data de estreia - Omelete", "https://x/4", AGORA - timedelta(hours=1), "Omelete"),
    ])
    r = coleta.coletar_detalhado([nicho(consultas=("a",), excluir=("palpites de apostas",))], AGORA, lambda q: feed)
    assert sorted(a.fonte for a in r.artigos) == ["G1", "Omelete"]
    assert r.descartes == {"excluido": 1, "idioma": 1}


def test_formato_antigo_continua_com_aspas_e_busca_simples(monkeypatch):
    pedidas = []

    def baixar(url, sessao=None, dormir=None, tentativas=3):
        pedidas.append(url)
        return feed_xml([])

    monkeypatch.setattr(coleta, "baixar_feed", baixar)
    coleta.coletar_detalhado(["Economia", coleta.Nicho("Novo", ("a OR b",))], AGORA, intervalo=0)
    assert "%22Economia%22+when%3A1d" in pedidas[0] and pedidas[1].endswith("q=Economia&hl=pt-BR&gl=BR&ceid=BR:pt-419")
    assert len(pedidas) == 3 and "q=a+OR+b+when%3A1d" in pedidas[2]   # explícita: sem busca simples


# ------------------------------------------------------------ Gemini e pipeline

def test_criterios_e_excluir_vao_ao_prompt():
    arts = artigos_do_exemplo()[:2]
    p = gemini.prompt_lote(arts, "Esportes", 2, criterios="Corinthians em cerca de metade.",
                           excluir=("palpites de apostas",))
    assert "Corinthians em cerca de metade." in p and '"palpites de apostas"' in p
    assert "metas flexíveis" in p and "português" in p and '{"grupos": []}' in p
    assert "Critérios editoriais" not in gemini.prompt_lote(arts, "Esportes", 2)


def test_lista_vazia_da_ia_e_valida_e_nao_vai_ao_modo_local(amb):
    r, cliente, _, _ = resumidor_falso(lambda m, n: '{"grupos": []}')
    met = rodar(amb, r)
    assert met.estado.value == "SEM_NOVIDADES" and amb.index() == "VERSAO ANTERIOR"
    assert met.lotes_locais == 0 and met.lotes_sem_relevantes and len(cliente.chamadas) == len(met.lotes_sem_relevantes)


def test_grupos_invalidos_continuam_sendo_erro():
    with pytest.raises(gemini.RespostaInvalida):
        gemini.validar_resposta({"grupos": [{"ids": ["zzz"]}]}, ["aaaaaaaa"])
    assert gemini.validar_resposta({"grupos": []}, ["aaaaaaaa"]) == []


def test_pipeline_passa_os_nichos_completos_e_os_criterios(amb):
    nome = amb.artigos[0].nicho
    amb.nichos = [{"nome": nome, "consultas": ["a", "b"], "criterios": "CRITERIO-DE-TESTE", "excluir": ["xyz"]}]
    r, cliente, _, _ = resumidor_falso()
    met = rodar(amb, r)
    assert met.estado.value == "SUCESSO_COMPLETO"
    assert amb.nichos_recebidos[0].consultas == ("a", "b")
    assert all("CRITERIO-DE-TESTE" in p and '"xyz"' in p for p in cliente.prompts)


def test_cache_de_nicho_removido_nao_e_reaproveitado():
    arts = artigos_do_exemplo()[:2]
    e = cache.Entrada(id="x", nicho="Nicho antigo", relevancia=9, titulo="T", resumo="R", titulo_en="T", resumo_en="R",
                      fontes=[{"nome": a.fonte, "url": a.link, "link": a.link} for a in arts],
                      gerado_em=AGORA.isoformat())
    for a in arts:
        a.nicho = "Nicho novo"
    reaproveitadas, novos = cache.planejar([e], arts, 9, nichos=["Nicho novo"])
    assert reaproveitadas == [] and len(novos) == 2
