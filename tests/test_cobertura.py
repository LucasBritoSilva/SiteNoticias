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
CONCURSOS = "Rejected niche"
# com 18 matérias por nicho, a 1ª rodada lê 12 (dois lotes): sobram 6 por nicho para a reposição
TRES = ["Tecnologia", "Esportes", "Política"]


def artigos(nicho: str, quantos: int, inicio: int = 0) -> list[Artigo]:
    return [Artigo(titulo=f"{ASSUNTOS[i % len(ASSUNTOS)]} alfa{i}{nicho} beta{i}{nicho} gama{i}{nicho}", link=f"https://news.google.com/rss/articles/{nicho}-{i}",
                   fonte=f"Veículo {nicho} {i}", fonte_url="", publicado=f"2026-11-11T0{6 - i // 12}:{59 - i % 60:02d}:00+00:00",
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
    amb.artigos = [a for n in nichos for a in artigos(n, 18)]


def test_reposicao_avalia_candidatas_restantes_uma_unica_vez(amb):
    tres_nichos(amb)
    r = Roteiro(lambda nicho, vez, ids: texto_grupos(ids[:2]))      # sempre um grupo só
    met = rodar(amb, r.resumidor)
    for nicho in TRES:
        *_, ultimo = (ids for n, ids in r.enviados if n == nicho)
        antes = [i for n, ids in r.enviados[:-1] if n == nicho for i in ids]
        assert len([1 for n, _ in r.enviados if n == nicho]) == 2   # 1 lote + 1 reposição, nunca uma 3ª vez
    por_nicho = {n: [ids for m, ids in r.enviados if m == n] for n in TRES}
    for lotes in por_nicho.values():
        vistos = [i for ids in lotes for i in ids]
        assert len(vistos) == len(set(vistos))                      # a reposição só lê o que a IA ainda não viu
    assert met.lotes_reposicao == 3 and len(r.enviados) == 6
    assert cartoes(amb) == 6 and met.estado.value == "SUCESSO_COMPLETO"
    assert "meta atingida" in met.cobertura


def test_site_completo_nao_pede_reposicao_e_fica_em_seis_com_no_maximo_dois_por_nicho(amb):
    tres_nichos(amb)
    r = Roteiro(lambda nicho, vez, ids: um_grupo_por_materia(ids))
    met = rodar(amb, r.resumidor)
    assert cartoes(amb) == 6 and met.lotes_reposicao == 0 and len(r.enviados) == 3
    assert Counter(nichos_dos_cartoes(amb)) == {n: 2 for n in TRES}   # 6 no site, 2 por nicho
    assert "meta atingida" in met.cobertura


def nichos_dos_cartoes(amb) -> list[str]:
    import re
    return re.findall(r'<p class="nicho">(.*?)</p>', amb.index())


def test_rejeicao_editorial_de_um_nicho_nao_e_preenchida_nem_vira_falha(amb, tmp_path):
    tres_nichos(amb, ["Technology", "Sports", CONCURSOS])
    r = Roteiro(lambda nicho, vez, ids: VAZIO if nicho == CONCURSOS else um_grupo_por_materia(ids))
    met = rodar(amb, r.resumidor)
    assert f'<p class="nicho">{CONCURSOS}</p>' not in amb.index()
    motivo = met.por_nicho[CONCURSOS]["motivo"]
    assert motivo.startswith("rejeição editorial") and "candidatas avaliadas" in motivo
    assert met.estado.value == "SUCESSO_COMPLETO" and r.vistos[CONCURSOS] == 2     # 1 lote + 1 reposição
    resumo = tmp_path / "summary.md"
    met.escrever_job_summary(str(resumo))
    texto = resumo.read_text(encoding="utf-8")
    for esperado in ("Cobertura editorial", "rejeição editorial", "do cache", "Descartadas por falta de imagem",
                     "lotes de reposição"):
        assert esperado in texto, esperado


def test_429_na_reposicao_nao_publica_no_modo_local(amb):
    tres_nichos(amb)
    limite = GeminiCotaErro("cota", status=429, esgotada=True)
    r = Roteiro(lambda nicho, vez, ids: texto_grupos(ids[:1]) if vez <= 1 else limite)
    met = rodar(amb, r.resumidor)
    assert cartoes(amb) == 3 and met.publicados_local == 0          # 1 por nicho, da 1ª rodada
    assert "No AI summary" not in amb.index().split("</main>")[0] and met.estado.value == "SUCESSO_PARCIAL"
    assert len(r.enviados) >= 4                                     # a reposição tentou e foi recusada


# ------------------------------------------------------------ imagem obrigatória

def test_grupo_sem_imagem_cede_a_vaga_ao_seguinte(amb):
    tres_nichos(amb, ["Technology"])
    sem = {a.titulo for a in amb.artigos[:4]}
    amb.sem_imagem = lambda arts: any(a.titulo in sem for a in arts)
    r = Roteiro(lambda nicho, vez, ids: um_grupo_por_materia(ids))
    met = rodar(amb, r.resumidor)
    index = amb.index()
    assert cartoes(amb) == 6                                        # as vagas dos sem imagem foram para outros
    assert "generica" not in index and index.count("<img ") == 6
    assert sum(met.sem_imagem.values()) >= 1 and met.por_nicho["Technology"]["sem_imagem"] >= 1
    assert "sem imagem (simulado)" in met.sem_imagem


def test_nenhuma_noticia_com_imagem_mantem_o_site_anterior_sem_falha_critica(amb):
    tres_nichos(amb)
    amb.sem_imagem = lambda arts: True
    met = rodar(amb, Roteiro(lambda nicho, vez, ids: um_grupo_por_materia(ids)).resumidor)
    assert met.estado.value == "SEM_NOVIDADES" and met.estado.codigo_saida == 0
    assert "imagem" in met.motivo and amb.index() == "VERSAO ANTERIOR" and not amb.cache.exists()
    assert met.por_nicho[TRES[0]]["motivo"].startswith("sem imagem válida")


def test_cartoes_seguem_a_ordem_dos_nichos_e_dentro_do_nicho_relevancia_e_data():
    from datetime import datetime
    from resumos import Grupo
    velha, nova = artigos("x", 2)
    velha.publicado, nova.publicado = "2026-11-10T01:00:00+00:00", "2026-11-11T01:00:00+00:00"
    pouco = Grupo("x", 5, [velha], "t", "r")
    muito = Grupo("x", 9, [velha], "t", "r")
    recente = Grupo("x", 5, [nova], "t", "r")
    local = Grupo("x", 10, [nova], "t", "r", origem="local")
    ordem = sorted([pouco, local, recente, muito], key=resumos.prioridade)
    assert ordem == [muito, recente, pouco, local]                  # relevância, depois a mais recente; local por último
def test_motivos_distinguem_feed_vazio_coleta_e_candidatas(amb):
    base = {"consultas": 4, "consultas_falhas": 0, "no_feed": 40, "candidatas": 12, "novas": 12,
            "avaliadas_ia": 0, "grupos": 0, "sem_imagem": 0, "falha_ia": ""}
    motivo = lambda **kw: main._motivo_sem_publicacao({**base, **kw})
    assert motivo(consultas_falhas=4).startswith("falha de coleta")
    assert motivo(no_feed=0).startswith("feed vazio")
    assert motivo(candidatas=0).startswith("nenhuma candidata depois dos filtros")
    assert motivo(grupos=2).startswith("descartado depois")
    assert motivo(grupos=2, sem_imagem=2).startswith("sem imagem válida")
    assert motivo(falha_ia="RESPOSTA INVÁLIDA").startswith("falha da IA")
    assert motivo(novas=0).startswith("nenhuma candidata nova")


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
    it = Item("01-x", "Politics", Resumo("Título só em português", "Texto em português.", [{"nome": "G1", "url": "https://g1.com/x"}]), "f.jpg")
    quando = datetime(2026, 11, 11, tzinfo=timezone.utc)
    assert 'lang="pt-BR"' in pagina_index([it], ["Politics"], quando) and "Portuguese only" in pagina_index([it], ["Politics"], quando)
    assert "(Portuguese only)" in pagina_resumo(it, quando) and "Ler em português" not in pagina_resumo(it, quando)
