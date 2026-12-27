"""Pipeline completo com coleta, páginas e Gemini SIMULADOS (nenhuma rede, nenhuma cota)."""
import copy
import json
import re
from collections import Counter
from datetime import timedelta

import pytest

import cache
import main
import site_builder
from coleta import Artigo, id_artigo, normalizar_link
from conftest import AGORA, NICHO_EXEMPLO, artigos_do_exemplo, config_teste, ids_do_prompt, resumidor_falso, rodar
from gemini import GeminiAutenticacao, GeminiIndisponivel, RespostaInvalida
from relatorio import Estado

NICHOS4 = ["Movimento Brasil Livre", "Universo Geek", "Futebol Brasileiro", "Mercado de Transferências"]


def sempre_503(modelo, n):
    return GeminiIndisponivel("Gemini indisponível (HTTP 503: high demand)", 503)


def artigos_quatro_nichos():
    """O exemplo real redistribuído entre os quatro nichos do projeto (6 ou 7 notícias por nicho)."""
    arts = artigos_do_exemplo()
    for i, a in enumerate(arts):
        a.nicho = NICHOS4[i % 4]
    return arts


def cache_id(a):
    from coleta import id_artigo
    return id_artigo(a)


def cartoes(amb):
    return amb.index().count('class="cartao"')


def nichos_dos_cartoes(amb):
    return re.findall(r'<p class="nicho">(.*?)</p>', amb.index())


# ------------------------------------------------------------ fluxo normal

def test_1_fluxo_normal_publica_com_ia_em_lotes_por_nicho(amb):
    amb.nichos, amb.artigos = NICHOS4, artigos_quatro_nichos()
    r, cliente, _, _ = resumidor_falso()
    met = rodar(amb, r)
    assert met.estado is Estado.SUCESSO_COMPLETO and met.estado.codigo_saida == 0
    assert len(cliente.chamadas) == met.lotes_ia >= 4                # pelo menos um lote por nicho
    assert all(len(ids_do_prompt(p)) <= 6 for p in cliente.prompts)  # lotes pequenos
    por_nicho = Counter(nichos_dos_cartoes(amb))
    # no máximo 6 por nicho; o mesmo fato (regras do MEC) caiu em dois nichos e aparece uma vez só
    assert max(por_nicho.values()) <= 6 and met.publicados_ia == cartoes(amb) == sum(por_nicho.values())
    assert met.publicados_local == 0 and set(por_nicho) == set(NICHOS4)  # todos os nichos representados
    index = amb.index()
    assert "No AI summary" not in index and not (amb.raiz / ".staging").exists()
    site_builder.verificar_site(amb.docs, amb.docs)


# ------------------------------------------------------------ contingência (critério principal)

def test_integracao_todos_os_modelos_com_503_publica_em_modo_de_contingencia(amb):
    amb.nichos, amb.artigos = NICHOS4, artigos_quatro_nichos()
    r, cliente, orq, esperas = resumidor_falso(sempre_503)
    met = rodar(amb, r)
    assert met.estado is Estado.MODO_CONTINGENCIA and met.estado.codigo_saida == 0
    assert len(cliente.chamadas) == 9                                # 3 modelos × 3 tentativas, depois circuitos abertos
    assert esperas == [5.0, 15.0] * 3 and not orq.disponivel()
    assert met.lotes_locais == met.lotes_total >= 4 and met.publicados_local == cartoes(amb) and met.publicados_ia == 0
    index = amb.index()
    assert "VERSAO ANTERIOR" not in index and index.count('class="selo"') == cartoes(amb) > 0
    titulos_originais = {a.titulo for a in artigos_quatro_nichos()}
    for h2 in re.findall(r"<h2>(.*?)</h2>", index):
        assert h2.replace("&quot;", '"').replace("&#x27;", "'").replace("&amp;", "&") in titulos_originais  # nada inventado
    pagina = next((amb.docs / "resumos").glob("*.html")).read_text(encoding="utf-8")
    assert "without an artificial intelligence summary" in pagina and "published on" in pagina
    assert "Resumo simulado" not in index
    assert not amb.cache.exists() or json.loads(amb.cache.read_text(encoding="utf-8"))["grupos"] == []
    site_builder.verificar_site(amb.docs, amb.docs)


def test_21_sem_chave_do_gemini_o_site_e_atualizado_em_modo_local(amb):
    met = rodar(amb, None)
    assert met.estado is Estado.MODO_CONTINGENCIA and cartoes(amb) == met.publicados_local > 0


# ------------------------------------------------------------ falhas parciais

def test_13_falha_em_um_lote_so_ele_vai_para_o_modo_local(amb):
    amb.nichos, amb.artigos = NICHOS4, artigos_quatro_nichos()

    def lote_geek_bloqueado(modelo, n):
        return RespostaInvalida("bloqueado", bloqueada=True) if "Universo Geek" in prompt_atual[0] else "ok"

    prompt_atual = [""]
    r, cliente, _, _ = resumidor_falso(lote_geek_bloqueado)
    gerar = cliente.gerar

    def gerar_com_prompt(prompt, modelo, **kw):
        prompt_atual[0] = prompt
        return gerar(prompt, modelo, **kw)
    cliente.gerar = gerar_com_prompt
    met = rodar(amb, r)
    assert met.estado is Estado.SUCESSO_PARCIAL and met.lotes_ia >= 3 and met.lotes_locais >= 1
    assert any("Universo Geek" in f for f in met.lotes_falhas)
    index = amb.index()
    blocos = index.split("</main>")[0].split('<article class="cartao">')[1:]   # sem o rodapé
    assert all(("No AI summary" in b) == ("Universo Geek" in b) for b in blocos)


def test_14_falha_no_feed_de_um_nicho_preserva_os_resumos_validos_dele(amb):
    amb.nichos, amb.artigos = NICHOS4, artigos_quatro_nichos()
    r, _, _, _ = resumidor_falso()
    rodar(amb, r)
    geek_antes = [e for e in cache.carregar(amb.cache, AGORA) if e.nicho == "Universo Geek"]
    assert geek_antes
    amb.falhas = ["Universo Geek"]                                    # feed do nicho caiu 6 h depois
    r2, cliente2, _, _ = resumidor_falso(prefixo="novo")
    met = rodar(amb, r2, agora=AGORA + timedelta(hours=6))
    assert met.estado is Estado.SUCESSO_PARCIAL and met.nichos_com_falha == ["Universo Geek"]
    assert "Universo Geek" in nichos_dos_cartoes(amb)                  # dados anteriores preservados
    assert all("Universo Geek" not in p for p in cliente2.prompts)
    pagina = next(p for p in (amb.docs / "resumos").glob("*.html") if "Universo Geek" in p.read_text(encoding="utf-8"))
    assert "Summary generated on Nov 11, 2026 at 04:00" in pagina.read_text(encoding="utf-8")   # data original, não a atual
    # depois de 24 h o resumo antigo expira e não é mais mostrado
    rodar(amb, resumidor_falso()[0], agora=AGORA + timedelta(hours=25))
    assert "Universo Geek" not in nichos_dos_cartoes(amb)


def test_23_publicacao_parcial_valida_quando_o_gemini_cai_no_meio(amb):
    amb.nichos, amb.artigos = NICHOS4, artigos_quatro_nichos()
    r, cliente, _, _ = resumidor_falso(lambda m, n: "ok" if n <= 2 else GeminiIndisponivel("HTTP 503", 503))
    met = rodar(amb, r)
    assert met.estado is Estado.SUCESSO_PARCIAL
    assert met.lotes_ia == 2 and met.lotes_locais == met.lotes_total - 2 > 0
    assert met.publicados_ia > 0 and met.publicados_local > 0 and cartoes(amb) == met.publicados
    # só os lotes da IA foram para o cache; os locais serão resumidos numa próxima execução
    guardados = cache.carregar(amb.cache, AGORA)
    assert guardados and all(e.modelo == "modelo-a" for e in guardados)
    links_guardados = set().union(*(e.links() for e in guardados))
    r2, cliente2, _, _ = resumidor_falso(prefixo="segunda")
    met2 = rodar(amb, r2, agora=AGORA + timedelta(hours=1))
    assert met2.estado is Estado.SUCESSO_COMPLETO and met2.reaproveitados_cache > 0
    assert "No AI summary" not in amb.index()
    for prompt in cliente2.prompts:                                    # o que já foi resumido não volta ao Gemini
        assert not any(normalizar_link(a.link) in links_guardados and cache_id(a) in prompt
                       for a in artigos_quatro_nichos())


def test_autenticacao_recusada_no_meio_nao_repete_e_publica_localmente(amb):
    r, cliente, _, esperas = resumidor_falso(lambda m, n: GeminiAutenticacao("HTTP 403", 403))
    met = rodar(amb, r)
    assert len(cliente.chamadas) == 1 and esperas == []
    assert met.estado is Estado.MODO_CONTINGENCIA


# ------------------------------------------------------------ preservação e segurança

def test_22_falha_critica_preserva_docs_e_dados(amb):
    amb.falhas = [NICHO_EXEMPLO]                                       # todos os feeds falharam
    with pytest.raises(RuntimeError, match="Nenhum feed"):
        rodar(amb, resumidor_falso()[0])
    assert amb.index() == "VERSAO ANTERIOR" and not amb.cache.exists()


def test_24_cache_suspeito_impede_a_publicacao_sem_tocar_em_docs(amb, monkeypatch):
    r, _, _, _ = resumidor_falso(lambda m, n: "isto não é json")   # lotes vão ao modo local
    def salvar_falha(*a, **k):
        raise ValueError("O cache contém algo que parece uma chave/token; não será gravado.")
    monkeypatch.setattr(main.cache, "salvar", salvar_falha)
    with pytest.raises(ValueError):
        rodar(amb, r)
    assert amb.index() == "VERSAO ANTERIOR" and not (amb.raiz / ".staging").exists()


def test_24_site_invalido_nao_e_publicado(amb, monkeypatch):
    monkeypatch.setattr(main.site_builder, "gerar_site", lambda itens, nichos, destino, agora: None)
    with pytest.raises(RuntimeError, match="index.html"):
        rodar(amb, resumidor_falso()[0])
    assert amb.index() == "VERSAO ANTERIOR" and not amb.cache.exists()


def test_sem_noticias_nas_ultimas_24h_mantem_o_site_anterior(amb):
    amb.artigos = []
    r, cliente, _, _ = resumidor_falso()
    met = rodar(amb, r)
    assert met.estado is Estado.SEM_NOVIDADES and met.estado.codigo_saida == 0
    assert amb.index() == "VERSAO ANTERIOR" and cliente.chamadas == []


# ------------------------------------------------------------ repetição sem duplicar

def test_26_execucao_repetida_nao_duplica_noticias_nem_chama_o_gemini(amb):
    amb.nichos, amb.artigos = NICHOS4, artigos_quatro_nichos()
    rodar(amb, resumidor_falso()[0])
    primeira = amb.index()
    r, cliente, _, _ = resumidor_falso()
    met = rodar(amb, r, agora=AGORA + timedelta(hours=2))
    segunda = amb.index()
    assert met.estado is Estado.SUCESSO_COMPLETO
    # nichos com menos de 6 podem pedir à IA só as matérias que ainda não foram resumidas
    cached = {id_artigo(a) for a in artigos_quatro_nichos() if normalizar_link(a.link) in
              set().union(*(e.links() for e in cache.carregar(amb.cache, AGORA)))}
    assert not any(i in cached for p in cliente.prompts for i in ids_do_prompt(p))
    h2 = re.findall(r"<h2>(.*?)</h2>", segunda)
    assert len(h2) == len(set(h2)) == cartoes(amb)                    # nenhuma notícia repetida
    assert len(h2) == 6 == len(re.findall(r"<h2>(.*?)</h2>", primeira))  # 6 no site; as mais relevantes/recentes podem trocar
    ids = [e.id for e in cache.carregar(amb.cache, AGORA + timedelta(hours=2))]
    assert len(ids) == len(set(ids))


def test_19_noticias_duplicadas_entre_nichos_nao_aparecem_duas_vezes(amb):
    base = artigos_quatro_nichos()
    copia = copy.deepcopy(base[0])
    copia.nicho, copia.link = NICHOS4[1], base[0].link + "&utm_source=x"   # mesmo link com rastreio
    amb.nichos, amb.artigos = NICHOS4, base + [copia]
    rodar(amb, None)                                                    # modo local, para checar só as regras
    h2 = re.findall(r"<h2>(.*?)</h2>", amb.index())
    assert len(h2) == len(set(h2))


# ------------------------------------------------------------ main(): códigos de saída e log

def preparar_main(amb, monkeypatch, comportamento=None, chave="chave-de-teste"):
    amb.escrever_nichos()
    monkeypatch.setattr(main, "RAIZ", amb.raiz)
    monkeypatch.setattr(main, "configurar_log", lambda: None)
    executar_real = main.executar
    monkeypatch.setattr(main, "executar", lambda raiz, res, **kw: executar_real(raiz, res, agora=AGORA, **kw))
    if chave:
        monkeypatch.setenv("GEMINI_API_KEY", chave)
    else:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_MODELS", "modelo-a,modelo-b")
    monkeypatch.setenv("GEMINI_INTERVALO_MINIMO", "0")

    class Sessao:
        chamadas = 0

        def post(self, url, headers=None, json=None, timeout=None):
            Sessao.chamadas += 1
            corpo = {"error": {"code": 503, "message": "This model is currently experiencing high demand."}}

            class R:
                status_code, text, headers = 503, str(corpo), {}

                def json(self_inner):
                    return corpo
            return R()

    criar = main.criar_resumidor
    monkeypatch.setattr(main, "criar_resumidor", lambda cfg, met: criar(cfg, met, sessao=Sessao()))
    monkeypatch.setattr("gemini.time.sleep", lambda s: None)
    return Sessao


def test_main_com_503_em_tudo_sai_com_0_em_contingencia_e_registra_o_motivo(amb, monkeypatch, caplog, tmp_path):
    sessao = preparar_main(amb, monkeypatch)
    resumo = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(resumo))
    with caplog.at_level("INFO"):
        assert main.main() == 0
    assert sessao.chamadas == 6                                        # 2 modelos × 3 tentativas
    texto = caplog.text
    for esperado in ("Estado final: MODO_CONTINGENCIA", "FALLBACK", "Circuito ABERTO", "HTTP 503",
                     "modelo-a: 3 chamada(s)", "Publicadas:"):
        assert esperado in texto, esperado
    assert "chave-de-teste" not in texto
    md = resumo.read_text(encoding="utf-8")
    assert "MODO_CONTINGENCIA" in md and "modelo-b" in md and "chave-de-teste" not in md


def test_main_sem_chave_publica_em_contingencia(amb, monkeypatch, caplog):
    sessao = preparar_main(amb, monkeypatch, chave="")
    with caplog.at_level("INFO"):
        assert main.main() == 0
    assert sessao.chamadas == 0 and "GEMINI_API_KEY" in caplog.text and "MODO_CONTINGENCIA" in caplog.text


def test_main_em_falha_critica_sai_com_1_e_nao_publica(amb, monkeypatch, caplog):
    preparar_main(amb, monkeypatch)
    amb.falhas = [NICHO_EXEMPLO]
    with caplog.at_level("INFO"):
        assert main.main() == 1
    assert "Estado final: FALHA_CRITICA" in caplog.text and amb.index() == "VERSAO ANTERIOR"
