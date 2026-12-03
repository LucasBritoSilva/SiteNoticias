"""Cliente REST do Gemini e política de retentativas/fallback. Tudo SIMULADO: sem chave e sem rede.

Não há GEMINI_API_KEY neste ambiente; nenhuma chamada real à API é feita aqui.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import requests

import gemini
from configuracao import Config, MODELOS_PADRAO
from conftest import ClienteFalso, artigos_do_exemplo, config_teste, ids_do_prompt, resumidor_falso, texto_grupos
from gemini import (
    GeminiAutenticacao, GeminiClient, GeminiCotaErro, GeminiIndisponivel, GeminiModeloIndisponivel,
    GeminiRequisicaoInvalida, GeminiTimeoutConexao, GeminiTimeoutLeitura, OrcamentoEsgotado,
    OrquestradorModelos, RespostaInvalida, TodosModelosFalharam,
)


# ------------------------------------------------------------ apoio

class RespostaHTTP:
    def __init__(self, status, corpo, headers=None):
        self.status_code, self._c, self.headers = status, corpo, headers or {}
        self.text = json.dumps(corpo)

    def json(self):
        return self._c


class SessaoFalsa:
    def __init__(self, *respostas):
        self.respostas, self.chamadas = list(respostas), []

    def post(self, url, headers=None, json=None, timeout=None):
        self.chamadas.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        r = self.respostas.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r


def ok(texto, **extra):
    corpo = {"candidates": [{"content": {"parts": [{"text": texto}]}, "finishReason": "STOP"}],
             "usageMetadata": {"totalTokenCount": 1234}}
    corpo.update(extra)
    return RespostaHTTP(200, corpo)


def erro(status, mensagem="falha simulada", **extra):
    return RespostaHTTP(status, {"error": {"code": status, "message": mensagem, **extra}})


def cliente(sessao, **kw):
    return GeminiClient(chave="chave-de-teste", sessao=sessao, config=config_teste(**kw))


def corpo_429(quota_id=None, mensagem="You exceeded your current quota, please check your plan and billing details.",
              metrica="generativelanguage.googleapis.com/generate_content_free_tier_requests", valor=None, atraso="7s"):
    err = {"code": 429, "message": mensagem, "status": "RESOURCE_EXHAUSTED"}
    if quota_id:
        violacao = {"quotaMetric": metrica, "quotaId": quota_id}
        if valor:
            violacao["quotaValue"] = valor
        err["details"] = [{"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [violacao]},
                          {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": atraso}]
    return {"error": err}


RPM = "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"
RPD = "GenerateRequestsPerDayPerProjectPerModel-FreeTier"
JSON_OK = texto_grupos(["aaaaaaaa", "bbbbbbbb"])


def orquestrador(*respostas, **kw):
    """Orquestrador com o GeminiClient REAL sobre uma sessão HTTP falsa; esperas registradas."""
    s = SessaoFalsa(*respostas)
    c = cliente(s, **kw)
    esperas = []
    orq = OrquestradorModelos(c, c.config, dormir=esperas.append, aleatorio=lambda: 0.5)
    return orq, s, esperas


def validar_json(d):
    if not isinstance(d, dict) or "grupos" not in d:
        raise RespostaInvalida("sem grupos")
    return d


def modelos_chamados(s):
    return [c["url"].split("/models/")[1].split(":")[0] for c in s.chamadas]


# ------------------------------------------------------------ configuração

def test_modelos_padrao_nao_dependem_do_alias_latest_e_sao_configuraveis():
    assert "gemini-flash-latest" not in MODELOS_PADRAO and len(MODELOS_PADRAO) >= 2
    assert Config.do_ambiente({}).modelos == MODELOS_PADRAO
    assert Config.do_ambiente({"GEMINI_MODELS": "x, y ,x"}).modelos == ("x", "y")
    # compatibilidade: GEMINI_MODEL antigo vira o primeiro, e o fallback continua
    assert Config.do_ambiente({"GEMINI_MODEL": "antigo"}).modelos == ("antigo", *MODELOS_PADRAO)


def test_config_le_valores_e_ignora_invalidos():
    cfg = Config.do_ambiente({"GEMINI_TIMEOUT_LEITURA": "90", "GEMINI_MAX_CHAMADAS": "abc",
                              "GEMINI_NIVEL_RACIOCINIO": "off", "LOTE_MAX_NOTICIAS": "-3"})
    assert cfg.timeout_leitura == 90.0 and cfg.max_chamadas == Config().max_chamadas
    assert cfg.nivel_raciocinio == "" and cfg.lote_max_noticias == Config().lote_max_noticias
    assert (Config().timeout_conexao, Config().timeout_leitura) == (10.0, 120.0)


# ------------------------------------------------------------ cliente: uma requisição

def test_1_resposta_normal_envia_chave_no_cabecalho_timeout_separado_e_raciocinio():
    s = SessaoFalsa(ok('{"a":1}'))
    r = cliente(s).gerar("oi", "modelo-a")
    assert r.texto == '{"a":1}' and r.tokens == 1234 and r.modelo == "modelo-a"
    c = s.chamadas[0]
    assert "chave-de-teste" not in c["url"] and c["headers"]["x-goog-api-key"] == "chave-de-teste"
    assert c["url"].endswith("/models/modelo-a:generateContent")
    assert c["timeout"] == (10.0, 120.0)                       # conexão e leitura separados
    gc = c["json"]["generationConfig"]
    assert gc["responseMimeType"] == "application/json" and gc["thinkingConfig"] == {"thinkingLevel": "minimal"}


def test_sem_nivel_de_raciocinio_nao_envia_thinking_config():
    s = SessaoFalsa(ok("{}"))
    cliente(s, nivel_raciocinio="").gerar("x", "m")
    assert "thinkingConfig" not in s.chamadas[0]["json"]["generationConfig"]


@pytest.mark.parametrize("status,classe", [
    (400, GeminiRequisicaoInvalida), (401, GeminiAutenticacao), (403, GeminiAutenticacao),
    (404, GeminiModeloIndisponivel), (429, GeminiCotaErro), (500, GeminiIndisponivel),
    (502, GeminiIndisponivel), (503, GeminiIndisponivel), (504, GeminiIndisponivel),
])
def test_cada_codigo_http_vira_um_erro_especifico_com_uma_unica_requisicao(status, classe):
    s = SessaoFalsa(erro(status), ok("{}"))
    with pytest.raises(classe, match=f"HTTP {status}") as e:
        cliente(s).gerar("x", "m")
    assert type(e.value) is classe and e.value.status == status and len(s.chamadas) == 1


@pytest.mark.parametrize("excecao,classe,texto", [
    (requests.ConnectTimeout("sem conexão"), GeminiTimeoutConexao, "CONEXÃO (10s)"),
    (requests.ReadTimeout("Read timed out."), GeminiTimeoutLeitura, "LEITURA (120s)"),
    (requests.ConnectionError("rede caiu"), GeminiIndisponivel, "Falha de rede"),
])
def test_5_6_timeouts_de_conexao_e_de_leitura_sao_diferenciados(excecao, classe, texto):
    with pytest.raises(classe, match=texto.replace("(", r"\(").replace(")", r"\)")):
        cliente(SessaoFalsa(excecao)).gerar("x", "m")


@pytest.mark.parametrize("corpo,trecho,bloqueada", [
    ({"promptFeedback": {"blockReason": "SAFETY"}}, "bloqueado", True),
    ({"candidates": [{"finishReason": "SAFETY", "content": {"parts": []}}]}, "bloqueada", True),
    ({"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": '{"grupos": ['}]}}]},
     "incompleta", False),
    ({"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "  "}]}}]}, "vazia", False),
    ({"candidates": []}, "sem candidatos", False),
])
def test_12_respostas_vazias_incompletas_ou_bloqueadas(corpo, trecho, bloqueada):
    with pytest.raises(RespostaInvalida, match=trecho) as e:
        cliente(SessaoFalsa(RespostaHTTP(200, corpo))).gerar("x", "m")
    assert e.value.bloqueada is bloqueada


def test_pensamentos_nao_entram_no_texto():
    corpo = {"candidates": [{"finishReason": "STOP", "content": {"parts": [
        {"text": "raciocínio interno", "thought": True}, {"text": '{"ok": 1}'}]}}]}
    assert cliente(SessaoFalsa(RespostaHTTP(200, corpo))).gerar("x", "m").texto == '{"ok": 1}'


def test_corpo_200_que_nao_e_json_e_resposta_invalida():
    class R:
        status_code, text, headers = 200, "<html>", {}

        def json(self):
            raise ValueError("não é JSON")

    with pytest.raises(RespostaInvalida):
        cliente(SessaoFalsa(R())).gerar("x", "m")


def test_cliente_exige_chave(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(GeminiAutenticacao):
        GeminiClient()


def test_chave_nao_aparece_nas_mensagens_de_erro():
    s = SessaoFalsa(erro(400, "chave chave-de-teste inválida"))
    with pytest.raises(GeminiRequisicaoInvalida) as e:
        cliente(s).gerar("x", "m")
    assert "chave-de-teste" not in str(e.value) and "***" in str(e.value)
    assert GeminiClient(chave="  chave-com-quebra\n").chave == "chave-com-quebra"


@pytest.mark.parametrize("status", [429, 503])
def test_requests_de_verdade_nao_repete_sozinho(monkeypatch, status):
    """Sessão real do requests contra um servidor local: cada tentativa é UMA requisição HTTP."""
    pedidos = []

    class Servidor(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            pedidos.append(self.path)
            self.send_response(status)
            self.send_header("Retry-After", "0")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    servidor = HTTPServer(("127.0.0.1", 0), Servidor)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    try:
        monkeypatch.setattr(gemini, "API_URL", f"http://127.0.0.1:{servidor.server_port}/{{modelo}}")
        sessao = requests.Session()
        sessao.trust_env = False
        with pytest.raises(gemini.GeminiErro, match=f"HTTP {status}") as e:
            GeminiClient(chave="chave-de-teste", sessao=sessao, config=config_teste()).gerar("x", "m")
    finally:
        servidor.shutdown()
        servidor.server_close()
    assert pedidos == ["/m"] and e.value.espera == 0.0


# ------------------------------------------------------------ 429: temporário x cota esgotada

@pytest.mark.parametrize("corpo,esperado,esgotada", [
    (corpo_429(RPM), "RPM (requisições por minuto)", False),
    (corpo_429(RPD, valor="20"), "RPD (requisições por dia)", True),
    (corpo_429("GenerateContentInputTokensPerModelPerMinute-FreeTier"), "TPM (tokens por minuto)", False),
    (corpo_429(RPM, valor="0"), "RPM", True),                      # limite zero: sem cota para o modelo
    (corpo_429(mensagem="Too many requests per minute"), "RPM (requisições por minuto)", False),
    (corpo_429(mensagem="Daily limit reached"), "limite por dia", True),
    (corpo_429(mensagem="Quota exceeded for metric x, limit: 0"), "não informada", True),
    (corpo_429(), "não informada pela API", False),                # "quota" sozinho não é cota diária
    ({}, "não informada pela API", False),
])
def test_429_diferencia_limite_temporario_de_cota_esgotada(corpo, esperado, esgotada):
    metrica, e = gemini.classificar_429(RespostaHTTP(429, corpo))
    assert esperado in metrica and e is esgotada


def test_espera_pedida_vem_do_retry_after_ou_do_retry_info():
    assert gemini.espera_pedida(RespostaHTTP(503, {}, {"Retry-After": "12"})) == 12.0
    assert gemini.espera_pedida(RespostaHTTP(429, corpo_429(RPM, atraso="7s"))) == 7.0
    assert gemini.espera_pedida(RespostaHTTP(503, {})) is None


# ------------------------------------------------------------ orquestrador: retentativas e fallback

def test_2_http_503_seguido_de_sucesso_no_mesmo_modelo_com_backoff():
    orq, s, esperas = orquestrador(erro(503), ok(JSON_OK))
    resultado, modelo = orq.gerar_json("p", validar_json)
    assert modelo == "modelo-a" and len(s.chamadas) == 2 and modelos_chamados(s) == ["modelo-a", "modelo-a"]
    assert esperas == [5.0]                                       # ≈5 s (jitter neutro no teste)
    assert orq.metricas["modelo-a"].retentativas == 1 and orq.fallbacks == 0


def test_backoff_exponencial_com_jitter_e_retry_after():
    orq, _, _ = orquestrador()
    assert orq._espera(1, None) == 5.0 and orq._espera(2, None) == 15.0
    orq.aleatorio = lambda: 1.0
    assert orq._espera(1, None) == pytest.approx(6.0)             # +20%
    orq.aleatorio = lambda: 0.0
    assert orq._espera(2, None) == pytest.approx(12.0)            # −20%
    assert orq._espera(1, 30.0) == 30.0                           # Retry-After maior prevalece


def test_3_modelo_principal_indisponivel_e_alternativo_funciona():
    orq, s, esperas = orquestrador(erro(503), erro(503), erro(503), ok(JSON_OK))
    _, modelo = orq.gerar_json("p", validar_json)
    assert modelo == "modelo-b" and modelos_chamados(s) == ["modelo-a"] * 3 + ["modelo-b"]
    assert esperas == [5.0, 15.0] and orq.fallbacks == 1
    assert orq.metricas["modelo-a"].circuito_aberto                # 3 falhas seguidas: desligado
    # o lote seguinte nem tenta o modelo-a
    s.respostas.append(ok(JSON_OK))
    orq.gerar_json("p2", validar_json)
    assert modelos_chamados(s)[-1] == "modelo-b"


def test_4_todos_os_modelos_indisponiveis_esgota_sem_insistir():
    orq, s, _ = orquestrador(*[erro(503) for _ in range(20)])
    with pytest.raises(TodosModelosFalharam):
        orq.gerar_json("p", validar_json)
    assert len(s.chamadas) == 9                                    # 3 modelos × 3 tentativas
    assert not orq.disponivel()
    with pytest.raises(TodosModelosFalharam):                      # circuitos abertos: zero chamadas novas
        orq.gerar_json("p2", validar_json)
    assert len(s.chamadas) == 9


@pytest.mark.parametrize("excecao,codigo", [
    (requests.ConnectTimeout("x"), "timeout_conexao"), (requests.ReadTimeout("y"), "timeout_leitura")])
def test_5_6_timeouts_sao_repetidos_com_espera(excecao, codigo):
    orq, s, esperas = orquestrador(excecao, ok(JSON_OK))
    _, modelo = orq.gerar_json("p", validar_json)
    assert modelo == "modelo-a" and len(s.chamadas) == 2 and esperas == [5.0]
    assert orq.metricas["modelo-a"].codigos == {codigo: 1, "HTTP 200": 1}


def test_timeouts_seguidos_desligam_o_modelo_e_usam_o_alternativo():
    orq, s, _ = orquestrador(*[requests.ReadTimeout("lento")] * 3, ok(JSON_OK))
    _, modelo = orq.gerar_json("p", validar_json)
    assert modelo == "modelo-b" and orq.metricas["modelo-a"].circuito_aberto


def test_7_http_429_temporario_espera_o_retry_after_e_repete():
    orq, s, esperas = orquestrador(RespostaHTTP(429, corpo_429(RPM, atraso="7s")), ok(JSON_OK))
    _, modelo = orq.gerar_json("p", validar_json)
    assert modelo == "modelo-a" and len(s.chamadas) == 2 and esperas == [7.0]


def test_429_com_espera_longa_demais_passa_ao_proximo_modelo_sem_esperar():
    orq, s, esperas = orquestrador(RespostaHTTP(429, corpo_429(RPM, atraso="300s")), ok(JSON_OK))
    _, modelo = orq.gerar_json("p", validar_json)
    assert modelo == "modelo-b" and esperas == []


def test_8_cota_esgotada_nao_repete_o_modelo_e_usa_o_seguinte():
    orq, s, esperas = orquestrador(RespostaHTTP(429, corpo_429(RPD, valor="20")), ok(JSON_OK))
    _, modelo = orq.gerar_json("p", validar_json)
    assert modelos_chamados(s) == ["modelo-a", "modelo-b"] and esperas == []
    assert "cota esgotada" in orq.metricas["modelo-a"].circuito_aberto


@pytest.mark.parametrize("status", [401, 403])
def test_9_autenticacao_negada_para_tudo_sem_retentativas(status):
    orq, s, esperas = orquestrador(erro(status), ok(JSON_OK), ok(JSON_OK))
    with pytest.raises(GeminiAutenticacao):
        orq.gerar_json("p", validar_json)
    assert len(s.chamadas) == 1 and esperas == [] and not orq.disponivel()
    with pytest.raises(TodosModelosFalharam):
        orq.gerar_json("p2", validar_json)
    assert len(s.chamadas) == 1


def test_10_modelo_inexistente_passa_ao_proximo_e_nao_e_chamado_de_novo():
    orq, s, esperas = orquestrador(erro(404, "models/x is not found"), ok(JSON_OK), ok(JSON_OK))
    orq.gerar_json("p", validar_json)
    orq.gerar_json("p2", validar_json)
    assert modelos_chamados(s) == ["modelo-a", "modelo-b", "modelo-b"] and esperas == []


def test_400_nao_e_repetido_igual_mas_tenta_o_proximo_modelo():
    orq, s, esperas = orquestrador(erro(400, "Invalid argument"), ok(JSON_OK))
    _, modelo = orq.gerar_json("p", validar_json)
    assert modelos_chamados(s) == ["modelo-a", "modelo-b"] and esperas == []


def test_400_por_causa_do_raciocinio_repete_uma_vez_sem_thinking_config():
    orq, s, _ = orquestrador(erro(400, "thinking_level minimal is not supported"), ok(JSON_OK))
    _, modelo = orq.gerar_json("p", validar_json)
    assert modelo == "modelo-a" and len(s.chamadas) == 2
    assert "thinkingConfig" in s.chamadas[0]["json"]["generationConfig"]
    assert "thinkingConfig" not in s.chamadas[1]["json"]["generationConfig"]


def test_11_json_invalido_tenta_o_proximo_modelo_sem_repetir_o_mesmo():
    orq, s, _ = orquestrador(ok("isto não é json"), ok(JSON_OK))
    _, modelo = orq.gerar_json("p", validar_json)
    assert modelos_chamados(s) == ["modelo-a", "modelo-b"]


def test_resposta_bloqueada_nao_insiste_em_outros_modelos():
    orq, s, _ = orquestrador(RespostaHTTP(200, {"promptFeedback": {"blockReason": "SAFETY"}}), ok(JSON_OK))
    with pytest.raises(RespostaInvalida) as e:
        orq.gerar_json("p", validar_json)
    assert e.value.bloqueada and len(s.chamadas) == 1


def test_25_limite_total_de_chamadas_por_execucao():
    orq, s, _ = orquestrador(*[erro(500) for _ in range(20)], max_chamadas=4)
    with pytest.raises(OrcamentoEsgotado):
        orq.gerar_json("p", validar_json)
    assert len(s.chamadas) == 4


def test_25_limite_atingido_desliga_o_gemini_para_os_lotes_seguintes():
    orq, s, _ = orquestrador(*[erro(500) for _ in range(20)], max_chamadas=2)
    with pytest.raises(OrcamentoEsgotado):
        orq.gerar_json("p", validar_json)
    assert not orq.disponivel() and len(s.chamadas) == 2
    with pytest.raises(TodosModelosFalharam):
        orq.gerar_json("p2", validar_json)
    assert len(s.chamadas) == 2


def test_429_temporario_repetido_desliga_o_modelo():
    orq, s, _ = orquestrador(*[RespostaHTTP(429, corpo_429(RPM, atraso="1s")) for _ in range(3)], ok(JSON_OK))
    _, modelo = orq.gerar_json("p", validar_json)
    assert modelo == "modelo-b" and "429" in orq.metricas["modelo-a"].circuito_aberto


def test_25_limite_de_tempo_da_execucao():
    orq, s, _ = orquestrador(ok(JSON_OK), orcamento_segundos=10)   # menos de 15 s restantes
    with pytest.raises(OrcamentoEsgotado, match="tempo"):
        orq.gerar_json("p", validar_json)
    assert s.chamadas == []


def test_orcamento_de_tempo_conta_a_partir_da_primeira_chamada():
    relogio = [0.0]
    c = cliente(SessaoFalsa(ok(JSON_OK)), orcamento_segundos=100)
    orq = OrquestradorModelos(c, c.config, dormir=lambda s: None, relogio=lambda: relogio[0])
    relogio[0] = 500.0                                              # coleta e leitura demoraram
    orq.gerar_json("p", validar_json)                               # ainda há orçamento
    relogio[0] = 590.0
    with pytest.raises(OrcamentoEsgotado, match="tempo"):
        orq.gerar_json("p2", validar_json)


def test_25_limite_de_tokens_da_execucao():
    orq, s, _ = orquestrador(ok(JSON_OK), ok(JSON_OK), max_tokens_execucao=1000)
    orq.gerar_json("p", validar_json)                              # gasta 1234 tokens
    with pytest.raises(OrcamentoEsgotado, match="tokens"):
        orq.gerar_json("p2", validar_json)
    assert len(s.chamadas) == 1


def test_espera_maior_que_o_orcamento_restante_nao_e_feita():
    orq, s, esperas = orquestrador(erro(503), ok(JSON_OK), orcamento_segundos=30, backoff_base=20)
    _, modelo = orq.gerar_json("p", validar_json)
    assert esperas == [] and modelo == "modelo-b"


def test_relatorio_tem_chamadas_codigos_e_fallback():
    orq, _, _ = orquestrador(erro(503), erro(503), erro(503), ok(JSON_OK))
    orq.gerar_json("p", validar_json)
    r = orq.relatorio()
    assert r["chamadas"] == 4 and r["fallbacks"] == 1 and r["tokens"] == 1234
    assert r["modelos"]["modelo-a"]["codigos"] == {"HTTP 503": 3}
    assert r["modelos"]["modelo-b"]["codigos"] == {"HTTP 200": 1}


# ------------------------------------------------------------ resumidor de um lote

def test_resumidor_usa_ids_estaveis_e_converte_em_grupos():
    arts = artigos_do_exemplo()[:4]
    for a in arts:
        a.trecho = "texto"
    r, cliente_falso, orq, _ = resumidor_falso()
    grupos = r.resumir_lote(arts, "ia", 3)
    ids = ids_do_prompt(cliente_falso.prompts[0])
    assert len(ids) == 4 and len(set(ids)) == 4
    assert [len(g.artigos) for g in grupos] == [2, 2]
    assert all(g.origem == "ia" and g.modelo == "modelo-a" and g.nicho == "ia" for g in grupos)


def test_cliente_falso_registra_as_chamadas():
    c = ClienteFalso(lambda m, n: "{}")
    assert c.gerar("p", "m").texto == "{}" and c.prompts == ["p"]
