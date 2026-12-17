"""Regressões: reposição de vagas, reserva do cache, evidência limitada, robots.txt e relatório.

Gemini e rede sempre simulados."""
import json
from collections import Counter

import coleta
import main
import paginas
import resumos
from coleta import Artigo
from conftest import AGORA, RESUMO_LONGO, ids_do_prompt, resumidor_falso, rodar, texto_grupos
from gemini import GeminiCotaErro, base_do_resumo, validar_resposta

ASSUNTOS = ["Bolsa fecha estável hoje", "Chuvas atingem litoral", "Eleição municipal começa", "Dólar recua forte",
            "Petróleo dispara no Oriente", "Safra recorde de soja", "Inflação desacelera bastante",
            "Greve dos metroviários termina", "Vacina contra dengue aprovada", "Ponte reaberta na cidade",
            "Museu inaugura exposição", "Festival divulga atrações"]
VAZIO = json.dumps({"grupos": []})
CONCURSOS = "Concursos públicos"
# com 3 nichos e 9 vagas, a 1ª rodada lê 6 matérias de cada um: sobram 6 por nicho para a reposição
TRES = ["Tecnologia", "Esportes", "Política"]


def artigos(nicho: str, quantos: int, inicio: int = 0) -> list[Artigo]:
    return [Artigo(titulo=f"{ASSUNTOS[i]} alfa{i}{nicho} beta{i}{nicho} gama{i}{nicho}", link=f"https://news.google.com/rss/articles/{nicho}-{i}",
                   fonte=f"Veículo {nicho} {i}", fonte_url="", publicado=f"2026-11-11T0{6 - i // 6}:{59 - i:02d}:00+00:00",
                   nicho=nicho)
            for i in range(inicio, inicio + quantos)]


def cartoes(amb) -> int:
    return amb.index().count('class="cartao"')


def um_grupo_por_materia(ids):
    return texto_grupos(ids, por_grupo=1)


class Roteiro:
    """Resumidor cujo comportamento depende do nicho e da vez em que ele é chamado."""

    def __init__(self, acao):
        self.resumidor, self.cliente, self.orquestrador, _ = resumidor_falso()
        self.vistos: Counter = Counter()
        self.enviados: list[tuple[str, list[str]]] = []
        original = self.cliente.gerar

        def gerar(prompt, modelo, **kw):
            nicho = json.loads(prompt.split("Nicho deste lote: ")[1].split(".\n")[0])
            self.vistos[nicho] += 1
            ids = ids_do_prompt(prompt)
            self.enviados.append((nicho, ids))
            resposta = acao(nicho, self.vistos[nicho], ids)
            self.cliente.comportamento = lambda m, n: resposta
            return original(prompt, modelo, **kw)

        self.cliente.gerar = gerar


# ------------------------------------------------------------ reposição

def tres_nichos(amb, nichos=TRES):
    amb.nichos = list(nichos)
    amb.artigos = [a for n in nichos for a in artigos(n, 12)]


def test_reposicao_avalia_candidatas_restantes_uma_unica_vez(amb):
    tres_nichos(amb)
    r = Roteiro(lambda nicho, vez, ids: texto_grupos(ids[:2]))      # sempre um grupo só
    met = rodar(amb, r.resumidor)
    for nicho in TRES:
        primeira, segunda = (ids for n, ids in r.enviados if n == nicho)
        assert not set(primeira) & set(segunda)                     # só o que a IA ainda não tinha visto
    assert met.lotes_reposicao == 3 and len(r.enviados) == 6        # sem terceira rodada
    assert cartoes(amb) == 6 and met.estado.value == "SUCESSO_COMPLETO"
    assert "abaixo da meta" in met.cobertura


def test_reposicao_para_ao_atingir_a_meta(amb):
    tres_nichos(amb)
    r = Roteiro(lambda nicho, vez, ids: texto_grupos(ids[:2]) if vez == 1 else um_grupo_por_materia(ids))
    met = rodar(amb, r.resumidor)
    assert cartoes(amb) == 9 and met.lotes_reposicao == 2 and len(r.enviados) == 5


def test_reposicao_nao_acontece_com_a_meta_atingida(amb):
    tres_nichos(amb)
    r = Roteiro(lambda nicho, vez, ids: um_grupo_por_materia(ids))
    met = rodar(amb, r.resumidor)
    assert cartoes(amb) == 9 and met.lotes_reposicao == 0 and len(r.enviados) == 3


def test_rejeicao_editorial_de_concursos_nao_e_preenchida_nem_vira_falha(amb, tmp_path):
    tres_nichos(amb, ["Tecnologia", "Esportes", CONCURSOS])
    r = Roteiro(lambda nicho, vez, ids: VAZIO if nicho == CONCURSOS
                else texto_grupos(ids[:2]) if vez == 1 else um_grupo_por_materia(ids))
    met = rodar(amb, r.resumidor)
    assert f'<p class="nicho">{CONCURSOS}</p>' not in amb.index()
    motivo = met.por_nicho[CONCURSOS]["motivo"]
    assert motivo.startswith("rejeição editorial") and "12 candidatas" in motivo
    assert met.estado.value == "SUCESSO_COMPLETO" and r.vistos[CONCURSOS] == 2
    resumo = tmp_path / "summary.md"
    met.escrever_job_summary(str(resumo))
    texto = resumo.read_text(encoding="utf-8")
    for esperado in ("Cobertura editorial", "de 9", "rejeição editorial", "do cache", "Imagens genéricas",
                     "lotes de reposição"):
        assert esperado in texto, esperado


def test_429_na_reposicao_nao_publica_no_modo_local(amb):
    tres_nichos(amb)
    limite = GeminiCotaErro("cota", status=429, esgotada=True)
    r = Roteiro(lambda nicho, vez, ids: texto_grupos(ids[:2]) if vez == 1 else limite)
    met = rodar(amb, r.resumidor)
    assert cartoes(amb) == 3 and met.publicados_local == 0
    assert "No AI summary" not in amb.index() and met.estado.value == "SUCESSO_PARCIAL"
    assert len(r.enviados) == 6                                     # 3 lotes + os 3 modelos, sem repetir


def test_motivos_distinguem_feed_vazio_coleta_e_candidatas(amb):
    base = {"consultas": 4, "consultas_falhas": 0, "no_feed": 40, "candidatas": 12, "novas": 12,
            "avaliadas_ia": 0, "grupos": 0, "falha_ia": ""}
    motivo = lambda **kw: main._motivo_sem_publicacao({**base, **kw})
    assert motivo(consultas_falhas=4).startswith("falha de coleta")
    assert motivo(no_feed=0).startswith("feed vazio")
    assert motivo(candidatas=0).startswith("nenhuma candidata depois dos filtros")
    assert motivo(grupos=2).startswith("descartado depois")
    assert motivo(falha_ia="RESPOSTA INVÁLIDA").startswith("falha da IA")
    assert motivo(novas=0).startswith("nenhuma candidata nova")


def test_resumo_em_cache_retido_completa_a_vaga_que_sobrou(amb):
    amb.nichos = ["Tecnologia", CONCURSOS]
    amb.artigos = artigos("Tecnologia", 12)
    rodar(amb, Roteiro(lambda nicho, vez, ids: um_grupo_por_materia(ids)).resumidor)
    assert cartoes(amb) == 9
    resumidos = {f["link"] for g in json.loads(amb.cache.read_text(encoding="utf-8"))["grupos"] for f in g["fontes"]}
    amb.artigos = [x for x in amb.artigos if x.link in resumidos] + artigos(CONCURSOS, 3)                          # nicho novo: guarda uma vaga para ele
    r = Roteiro(lambda nicho, vez, ids: VAZIO if nicho == CONCURSOS else um_grupo_por_materia(ids))
    met = rodar(amb, r.resumidor)
    assert met.reaproveitados_cache == 8                          # um ficou retido pela vaga de Concursos
    assert cartoes(amb) == 9 and met.publicados_cache == 9


# ------------------------------------------------------------ evidência limitada

def test_minimo_do_resumo_segue_o_texto_de_cada_grupo():
    grupo = lambda i: {"ids": [i], "titulo": "Título longo o bastante", "resumo": "x" * 80,
                       "titulo_en": "Long enough title", "resumo_en": "x" * 80}
    validos = validar_resposta({"grupos": [grupo("a"), grupo("b")]}, ["a", "b"],
                               lambda indices: 500 if indices == [0] else 60)
    assert [g["ids"] for g in validos] == [[1]]                  # no mesmo lote, só o sem texto pode ser curto


def test_base_do_resumo():
    a, b = artigos("x", 2)
    assert base_do_resumo([a, b]) == "manchete"
    a.trecho = "descrição curta"
    assert base_do_resumo([a, b]) == "trecho_curto"
    b.trecho = "t" * 1000
    assert base_do_resumo([a, b]) == ""


def test_resumo_so_com_manchete_e_identificado_no_site_e_no_cache(amb, monkeypatch):
    monkeypatch.setattr(main.paginas, "enriquecer_artigos", lambda *a, **k: None)
    amb.nichos = ["Tecnologia"]
    amb.artigos = artigos("Tecnologia", 2)
    curto = "Segundo a manchete, a bolsa fechou estável nesta quarta-feira, sem outros detalhes."
    r = Roteiro(lambda nicho, vez, ids: json.dumps(
        {"grupos": [{"ids": ids, "relevancia": 5, "titulo": "Bolsa fecha estável", "resumo": curto,
                      "titulo_en": "Stocks close steady", "resumo_en": "According to the headline, stocks closed steady on Wednesday, with no other details."}]}))
    for _ in range(2):                                           # a 2ª execução usa o cache
        met = rodar(amb, r.resumidor)
        pagina = next((amb.docs / "resumos").glob("*.html")).read_text(encoding="utf-8")
        assert "Limited information: only the headlines" in pagina and "Limited information" in amb.index()
        assert met.resumos_limitados == 1
    assert len(r.enviados) == 1
    prompt = r.cliente.prompts[0]
    assert "cerca de 150" not in prompt and "não há tamanho a cumprir" in prompt


# ------------------------------------------------------------ páginas e imagens

class Resposta:
    def __init__(self, texto="", status=200, headers=None, dados=b""):
        self.text, self.status_code, self.headers, self._dados = texto, status, headers or {}, dados

    def iter_content(self, chunk_size=0):
        yield self._dados


class Sessao:
    def __init__(self, **respostas):
        self.respostas = respostas

    def get(self, url, **kw):
        return self.respostas["robots" if url.endswith("/robots.txt") else "outra"]


def test_robots_vale_a_regra_mais_especifica():
    regras = "User-Agent: *\nDisallow: /\nAllow: /wp-content/uploads/sites/\n"
    robots = paginas.Robots(Sessao(robots=Resposta(regras)))
    assert robots.permitido("https://cdn.exemplo.com/wp-content/uploads/sites/12/foto.jpg")
    assert not robots.permitido("https://cdn.exemplo.com/wp-admin/foto.jpg")
    robots = paginas.Robots(Sessao(robots=Resposta("User-agent: *\nAllow: /\nDisallow: /privado/\n")))
    assert not robots.permitido("https://b.exemplo.com/privado/x")


def test_falha_da_imagem_tem_motivo(tmp_path):
    livre = Resposta("", 404)
    for resposta, motivo in ((Resposta(status=403), "HTTP 403"),
                             (Resposta(headers={"Content-Type": "image/avif"}), "image/avif"),
                             (Resposta(headers={"Content-Type": "image/png"}, dados=b"x"), "pequena")):
        motivos: list[str] = []
        sessao = Sessao(robots=livre, outra=resposta)
        assert paginas.baixar_imagem("https://e.com/i", tmp_path, "n", paginas.Robots(sessao), sessao, motivos) is None
        assert motivo in motivos[0]


def test_resolucao_alterna_os_nichos(amb, monkeypatch):
    ordem: list[str] = []
    monkeypatch.setattr(main.paginas, "enriquecer_artigos", lambda arts, *a, **k: ordem.extend(x.nicho for x in arts))
    amb.nichos = ["Tecnologia", "Esportes", "Política"]
    amb.artigos = artigos("Tecnologia", 6) + artigos("Esportes", 6) + artigos("Política", 6)
    rodar(amb, Roteiro(lambda nicho, vez, ids: um_grupo_por_materia(ids)).resumidor)
    assert set(ordem[:3]) == {"Tecnologia", "Esportes", "Política"}


# ------------------------------------------------------------ inglês como idioma principal

def test_prompt_pede_a_versao_em_ingles_fiel_e_o_esquema_traz_os_campos():
    from gemini import prompt_lote
    p = prompt_lote(artigos("x", 2), "x", 2)
    assert "titulo_en" in p and "resumo_en" in p and "tradução fiel" in p
    assert "Não acrescente, omita nem altere fatos" in p


def test_site_gerado_tem_o_ingles_na_pagina_inicial_e_o_portugues_so_dentro_da_noticia(amb):
    amb.nichos = ["Technology"]
    amb.artigos = artigos("Technology", 4)
    rodar(amb, Roteiro(lambda nicho, vez, ids: um_grupo_por_materia(ids)).resumidor)
    index = amb.index()
    assert "Simulated summary" in index and "Resumo simulado" not in index
    pagina = next((amb.docs / "resumos").glob("*.html")).read_text(encoding="utf-8")
    assert pagina.index("Simulated summary") < pagina.index("Ler em português") < pagina.index("Resumo simulado")
    assert next((amb.docs / "resumos").glob("*.html")).name.startswith("01-simulated-summary")


def test_resumo_sem_versao_em_ingles_aparece_em_portugues_com_aviso():
    from datetime import datetime, timezone
    from resumos import Resumo
    from site_builder import Item, pagina_index, pagina_resumo
    it = Item("01-x", "Politics", Resumo("Título só em português", "Texto em português.", [{"nome": "G1", "url": "https://g1.com/x"}]), None)
    quando = datetime(2026, 11, 11, tzinfo=timezone.utc)
    assert 'lang="pt-BR"' in pagina_index([it], ["Politics"], quando) and "Portuguese only" in pagina_index([it], ["Politics"], quando)
    assert "(Portuguese only)" in pagina_resumo(it, quando) and "Ler em português" not in pagina_resumo(it, quando)
