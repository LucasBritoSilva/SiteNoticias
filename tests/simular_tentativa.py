"""Faz o papel de `python scripts/main.py` nos testes do workflow (tests/test_tentativas.py).

Roda o main.main() de verdade, com o GeminiClient e o OrquestradorModelos de verdade, na pasta
atual (um repositório temporário). Só são SIMULADOS a coleta de notícias, a leitura das páginas,
as esperas (registradas, sem dormir) e o POST ao Gemini: nada sai para a rede, nenhuma cota é usada.

Variáveis:
- CENARIO: o que o Gemini responde em cada requisição, separado por vírgula; a última se repete
  (200, um status HTTP de erro, "timeout", "rede", "invalida"). Especiais, sozinhos ou no fim:
  "feeds_falham" (nenhum feed lido) e "falha_apos_publicar" (erro ao gravar dados/ depois de docs/).
- REGISTRO: pasta onde ficam os registros (requisicoes, modelos, esperas, execucoes).
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

TESTES = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTES.parent / "scripts"))

import requests  # noqa: E402

import coleta  # noqa: E402
import gemini  # noqa: E402
import main  # noqa: E402
from coleta import Artigo  # noqa: E402

registro = Path(os.environ["REGISTRO"])
cenario = [c for c in os.environ["CENARIO"].split(",") if c]
especiais = {c for c in cenario if c in ("feeds_falham", "falha_apos_publicar")}
respostas = [c for c in cenario if c not in especiais] or ["200"]


def anotar(arquivo: str, linha: str) -> None:
    with open(registro / arquivo, "a", encoding="utf-8") as f:
        f.write(linha + "\n")


def linhas(arquivo: str) -> int:
    caminho = registro / arquivo
    return len(caminho.read_text(encoding="utf-8").splitlines()) if caminho.exists() else 0


sujeira = subprocess.run(
    ["git", "status", "--porcelain", "--", "docs", "dados"], capture_output=True, text=True
).stdout.strip()
anotar("execucoes", json.dumps({"argumentos": sys.argv[1:], "sujeira_no_inicio": sujeira}))


class Resposta:
    def __init__(self, status: int, corpo: dict):
        self.status_code, self._corpo, self.text, self.headers = status, corpo, json.dumps(corpo), {}

    def json(self):
        return self._corpo


def texto_dos_grupos(prompt: str) -> str:
    ids = re.findall(r"^\[([0-9a-f]{8})\]", prompt, re.M)
    resumo = "Frase simulada do resumo, unindo as informações das fontes do grupo. " * 10
    return json.dumps({"grupos": [
        {"ids": ids[i:i + 2], "relevancia": 9, "titulo": f"Resumo simulado do grupo {ids[i]}", "resumo": resumo,
         "titulo_en": f"Simulated summary of group {ids[i]}", "resumo_en": resumo}
        for i in range(0, len(ids) - 1, 2)
    ]})


def post_simulado(self, url, headers=None, json=None, timeout=None):
    n = linhas("requisicoes")
    comportamento = respostas[min(n, len(respostas) - 1)]
    anotar("requisicoes", comportamento)
    anotar("modelos", url.split("/models/")[1].split(":")[0])
    if comportamento == "timeout":
        raise requests.ReadTimeout("Read timed out. (read timeout=120)")
    if comportamento == "rede":
        raise requests.ConnectionError("conexão recusada")
    if comportamento == "invalida":
        return Resposta(200, {"candidates": [{"content": {"parts": [{"text": "isto não é json"}]}}]})
    if comportamento == "200":
        prompt = json["contents"][0]["parts"][0]["text"]
        return Resposta(200, {"candidates": [{"content": {"parts": [{"text": texto_dos_grupos(prompt)}]},
                                              "finishReason": "STOP"}],
                              "usageMetadata": {"totalTokenCount": 2000}})
    erro = {"code": int(comportamento), "message": "This model is currently experiencing high demand.",
            "status": "UNAVAILABLE"}
    if comportamento == "429":
        erro["details"] = [{"violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}]}]
    return Resposta(int(comportamento), {"error": erro})


ARTIGOS = json.loads((TESTES / "fixtures" / "exemplo_coleta.json").read_text(encoding="utf-8"))["artigos"]


def coletar(nichos, agora=None, buscar=None):
    if "feeds_falham" in especiais:
        raise RuntimeError("Nenhum feed RSS pôde ser lido.")
    arts = [Artigo(**a) for a in ARTIGOS]
    return coleta.ResultadoColeta(arts, [], len(arts), 0, {n.nome: len(arts) for n in nichos})


def enriquecer(artigos, *a, **k):
    for x in artigos:
        x.url, x.trecho = f"https://exemplo.com/{coleta.id_artigo(x)}", "trecho"
        x.descricao = "Descrição curta publicada pelo próprio veículo sobre esta matéria."


requests.Session.post = post_simulado
main.coleta.coletar_detalhado = coletar
main.paginas.enriquecer_artigos = enriquecer


def imagem_simulada(artigos, pasta, nome, robots=None, sessao=None, motivos=None):
    pasta.mkdir(parents=True, exist_ok=True)
    (pasta / f"{nome}.jpg").write_bytes(b"jpg")
    return f"{nome}.jpg"


main.paginas.imagem_do_grupo = imagem_simulada
gemini.time.sleep = lambda s: anotar("esperas", f"{s:g}")
if "falha_apos_publicar" in especiais:  # docs/ já foi trocado quando a gravação de dados/ falha
    substituir = os.replace

    def falhar(origem, destino):
        if Path(destino).parent.resolve() == (Path.cwd() / "dados").resolve():
            Path(destino).write_text("pela metade", encoding="utf-8")
            raise OSError("disco cheio (simulado)")
        substituir(origem, destino)
    main.os.replace = falhar
main.RAIZ = Path.cwd()
sys.exit(main.main())
