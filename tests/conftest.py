"""Utilitários comuns dos testes. NENHUM teste chama a API real do Gemini ou a rede:
respostas do Gemini, feeds e páginas são SIMULADOS."""
import copy
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ / "scripts"))

import coleta  # noqa: E402
import main  # noqa: E402
from coleta import Artigo  # noqa: E402
from configuracao import Config  # noqa: E402
from gemini import GeminiResumidor, OrquestradorModelos, Resposta  # noqa: E402

AGORA = datetime(2026, 11, 11, 7, 0, tzinfo=timezone.utc)
FIXTURES = Path(__file__).parent / "fixtures"
RESUMO_LONGO = ("Frase simulada do resumo, unindo as informações das fontes do grupo com contexto e detalhes. " * 8).strip()
RESUMO_EN = ("Simulated summary sentence, joining the information from the group sources with context and details. " * 8).strip()
NICHO_EXEMPLO = "inteligência artificial"


def artigos_do_exemplo() -> list[Artigo]:
    dados = json.loads((FIXTURES / "exemplo_coleta.json").read_text(encoding="utf-8"))
    return [Artigo(**a) for a in dados["artigos"]]


def ids_do_prompt(prompt: str) -> list[str]:
    return re.findall(r"^\[([0-9a-f]{8})\]", prompt, re.M)


def texto_grupos(ids: list[str], prefixo: str = "do grupo", por_grupo: int = 2) -> str:
    """JSON de resposta com grupos de `por_grupo` ids, na ordem do prompt."""
    blocos = [ids[i:i + por_grupo] for i in range(0, len(ids), por_grupo)]
    return json.dumps({"grupos": [
        {"ids": b, "relevancia": max(1, 9 - n), "titulo": f"Resumo simulado {prefixo} {b[0]}", "resumo": RESUMO_LONGO,
         "titulo_en": f"Simulated summary {prefixo} {b[0]}", "resumo_en": RESUMO_EN}
        for n, b in enumerate(blocos)
    ]})


class ClienteFalso:
    """Faz o papel de gemini.GeminiClient. `comportamento(modelo, n)` decide cada chamada:
    "ok" (grupos com os ids do prompt), um texto qualquer, ou uma exceção para levantar."""

    def __init__(self, comportamento=None, prefixo="do grupo"):
        self.comportamento = comportamento or (lambda modelo, n: "ok")
        self.prefixo = prefixo
        self.chamadas: list[tuple[str, str]] = []

    def gerar(self, prompt, modelo, timeout_leitura=None, raciocinio=True):
        self.chamadas.append((modelo, prompt))
        acao = self.comportamento(modelo, len(self.chamadas))
        if isinstance(acao, BaseException):
            raise acao
        texto = texto_grupos(ids_do_prompt(prompt), self.prefixo) if acao == "ok" else acao
        return Resposta(texto, modelo, 0.01, 100)

    @property
    def prompts(self) -> list[str]:
        return [p for _, p in self.chamadas]


def config_teste(**kw) -> Config:
    base = dict(modelos=("modelo-a", "modelo-b", "modelo-c"), intervalo_minimo=0)
    base.update(kw)
    return Config(**base)


def resumidor_falso(comportamento=None, prefixo="do grupo", **kw):
    """(resumidor, cliente, orquestrador, esperas) com retentativas reais e esperas registradas."""
    cfg = config_teste(**kw)
    cliente = ClienteFalso(comportamento, prefixo)
    esperas: list[float] = []
    orq = OrquestradorModelos(cliente, cfg, dormir=esperas.append, aleatorio=lambda: 0.5)
    return GeminiResumidor(orq, cfg), cliente, orq, esperas


def enriquecer_simulado(artigos, robots=None, sessao=None, resolvedor=None, limitador=None, estatisticas=None):
    for a in artigos:
        a.url = f"https://exemplo.com/{coleta.id_artigo(a)}"
        a.trecho = "trecho lido da matéria"
        a.descricao = f"Descrição publicada pelo veículo sobre: {a.titulo}"
    return estatisticas


@pytest.fixture
def amb(tmp_path, monkeypatch):
    """Repositório temporário com um site anterior no ar; coleta e páginas simuladas.

    `amb.artigos` (lista de Artigo) e `amb.falhas` (nichos cujo feed falhou) podem ser trocados
    pelo teste antes de rodar o pipeline.
    """
    docs = tmp_path / "docs"
    (docs / "img").mkdir(parents=True)
    (docs / "style.css").write_text("x")
    (docs / "editar.html").write_text("x")
    (docs / "index.html").write_text("VERSAO ANTERIOR")
    estado = SimpleNamespace(raiz=tmp_path, artigos=artigos_do_exemplo(), falhas=[], nichos=[NICHO_EXEMPLO])

    def escrever_nichos():
        (tmp_path / "nichos.json").write_text(json.dumps({"nichos": estado.nichos}), encoding="utf-8")

    def coletar(nichos, agora=None, buscar=None):
        estado.nichos_recebidos = nichos
        nichos = [getattr(n, "nome", n) for n in nichos]
        if estado.falhas and set(estado.falhas) >= set(nichos):
            raise RuntimeError("Nenhum feed RSS pôde ser lido.")
        arts = [copy.deepcopy(a) for a in estado.artigos if a.nicho not in estado.falhas]
        return coleta.ResultadoColeta(arts, list(estado.falhas), len(arts), 0,
                                      {n: sum(a.nicho == n for a in arts) for n in nichos})

    monkeypatch.setattr(main.coleta, "coletar_detalhado", coletar)
    monkeypatch.setattr(main.paginas, "enriquecer_artigos", enriquecer_simulado)
    estado.sem_imagem = lambda artigos: False  # o teste pode marcar grupos sem imagem válida

    def imagem_simulada(artigos, pasta, nome, robots=None, sessao=None, motivos=None):
        if estado.sem_imagem(artigos):
            if motivos is not None:
                motivos.append("sem imagem (simulado)")
            return None
        pasta.mkdir(parents=True, exist_ok=True)
        (pasta / f"{nome}.jpg").write_bytes(b"jpg")
        return f"{nome}.jpg"

    monkeypatch.setattr(main.paginas, "imagem_do_grupo", imagem_simulada)
    estado.escrever_nichos = escrever_nichos
    estado.docs = docs
    estado.index = lambda: (docs / "index.html").read_text(encoding="utf-8")
    estado.cache = tmp_path / "dados" / "resumos_gerados.json"
    escrever_nichos()
    return estado


def rodar(amb, resumidor, agora=AGORA, **kw):
    amb.escrever_nichos()
    return main.executar(amb.raiz, resumidor, agora=agora, config=kw.pop("config", config_teste()), **kw)
