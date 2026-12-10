"""O passo "Gerar o site" executado de verdade, a partir do texto do workflow.

O passo é extraído do YAML e roda no bash, como no GitHub Actions (bash -e), em um repositório git
temporário. `sleep` e `timeout` são substituídos e `python` chama tests/simular_tentativa.py, que
usa o pipeline real (retentativas, fallback e modo local de verdade) com o Gemini SIMULADO e sem
dormir. Quando o passo termina com sucesso, o passo de envio roda contra um remoto local.
O que depende do próprio GitHub (cron, fila de concorrência, pular passos) não é coberto aqui.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parent.parent
WORKFLOW = (RAIZ / ".github" / "workflows" / "atualizar-site.yml").read_text(encoding="utf-8")


def achar_bash() -> str | None:
    if os.name != "nt":
        return shutil.which("bash")
    git = shutil.which("git")  # no Windows, usa o bash do Git (o do System32 é o do WSL)
    for pai in Path(git).resolve().parents if git else []:
        if (pai / "bin" / "bash.exe").exists():
            return str(pai / "bin" / "bash.exe")
    return None


BASH = achar_bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="bash não encontrado")


def script_do_passo(nome: str) -> str:
    """Devolve o bloco `run: |` do passo cujo nome começa com `nome`."""
    trecho = WORKFLOW[WORKFLOW.index(f"- name: {nome}"):]
    corpo = trecho[trecho.index("run: |\n") + len("run: |\n"):]
    linhas = []
    for linha in corpo.split("\n"):
        if linha.strip() and not linha.startswith(" " * 10):
            break
        linhas.append(linha[10:])
    return "\n".join(linhas)


SUBSTITUTOS = """
python()  { "$PY_REAL" "$SIMULADOR" "$@"; }
sleep()   { echo "$1" >> "$REGISTRO/esperas_shell"; }
timeout() { echo "$1 $2" >> "$REGISTRO/limites"; shift 2; "$@"; }
"""


def faixas(esperas: list[str]) -> list[str]:
    """Espera com jitter de ±20%: '≈5' para 4–6 s, '≈15' para 12–18 s."""
    def uma(s):
        v = float(s)
        return "≈5" if 4 <= v <= 6 else "≈15" if 12 <= v <= 18 else s
    return [uma(s) for s in esperas]


class Ambiente:
    def __init__(self, base: Path):
        self.repo, self.registro, self.remoto = base / "repo", base / "registro", base / "remoto.git"
        self.base = base
        self.registro.mkdir()
        (self.repo / "docs" / "img").mkdir(parents=True)
        for nome, texto in [("img/generica.svg", "<svg/>"), ("style.css", "x"), ("index.html", "VERSAO ANTERIOR\n")]:
            (self.repo / "docs" / nome).write_text(texto, encoding="utf-8")
        (self.repo / "dados").mkdir()
        (self.repo / "dados" / "resumos_gerados.json").write_text('{"versao": 1, "grupos": []}\n', encoding="utf-8")
        (self.repo / "nichos.json").write_text(
            json.dumps({"nichos": ["inteligência artificial"]}), encoding="utf-8")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remoto)], check=True)
        self.git("init", "-q", "-b", "main")
        for chave, valor in [("user.name", "teste"), ("user.email", "teste@exemplo.com"),
                             ("core.autocrlf", "false"), ("commit.gpgsign", "false")]:
            self.git("config", chave, valor)
        self.git("add", "-A")
        self.git("commit", "-qm", "versao anterior")
        self.git("remote", "add", "origin", self.remoto.as_posix())
        self.git("push", "-q", "origin", "main")

    def git(self, *args: str) -> str:
        r = subprocess.run(["git", *args], cwd=self.repo, capture_output=True, text=True,
                           encoding="utf-8", check=True)
        return r.stdout.strip()

    def rodar(self, passo: str, substitutos: str = SUBSTITUTOS, cenario: str = "200"):
        arquivo = self.base / "passo.sh"
        arquivo.write_text(substitutos + script_do_passo(passo), encoding="utf-8", newline="\n")
        (self.registro / "requisicoes").touch()
        ambiente = dict(
            os.environ, PY_REAL=Path(sys.executable).as_posix(), CENARIO=cenario,
            SIMULADOR=(RAIZ / "tests" / "simular_tentativa.py").as_posix(),
            REGISTRO=self.registro.as_posix(), GEMINI_API_KEY="chave-falsa-de-teste",
            GEMINI_MODEL="", GEMINI_MODELS="", PYTHONUTF8="1", GITHUB_ACTIONS="true", GEMINI_INTERVALO_MINIMO="0",
            GITHUB_STEP_SUMMARY=(self.registro / "summary.md").as_posix(),
        )
        r = subprocess.run([BASH, "--noprofile", "--norc", "-e", arquivo.as_posix()], cwd=self.repo,
                           env=ambiente, capture_output=True, text=True, encoding="utf-8", timeout=120)
        r.saida = r.stdout + r.stderr
        return r

    def ciclo(self, cenario: str):
        """Como no GitHub: o envio só roda se a geração terminar com sucesso."""
        geracao = self.rodar("Gerar o site", cenario=cenario)
        if geracao.returncode == 0:
            envio = self.rodar("Enviar alterações", substitutos="")
            assert envio.returncode == 0, envio.stdout + envio.stderr
        return geracao

    def ler(self, nome: str) -> list[str]:
        caminho = self.registro / nome
        return caminho.read_text(encoding="utf-8").splitlines() if caminho.exists() else []

    def execucoes(self) -> list[dict]:
        return [json.loads(l) for l in self.ler("execucoes")]

    def commits_no_remoto(self) -> int:
        return int(self.git("--git-dir", self.remoto.as_posix(), "rev-list", "--count", "main"))

    def conferir_preservado(self):
        assert (self.repo / "docs" / "index.html").read_text(encoding="utf-8") == "VERSAO ANTERIOR\n"
        assert self.git("status", "--porcelain") == ""
        assert self.commits_no_remoto() == 1


@pytest.fixture
def amb(tmp_path):
    return Ambiente(tmp_path)


# ------------------------------------------------------------ sucesso com IA

def test_sucesso_com_ia_publica_sem_nenhuma_espera_no_shell(amb):
    r = amb.ciclo("200")
    assert r.returncode == 0, r.saida
    assert len(amb.execucoes()) == 1 and amb.execucoes()[0]["argumentos"] == ["-u", "scripts/main.py"]
    assert amb.ler("esperas_shell") == [] and amb.ler("esperas") == []
    assert amb.ler("limites") == ["--kill-after=30s 25m"]
    assert set(amb.ler("requisicoes")) == {"200"}
    assert amb.commits_no_remoto() == 2
    index = (amb.repo / "docs" / "index.html").read_text(encoding="utf-8")
    assert "Resumo simulado do grupo" in index and "Sem resumo por IA" not in index
    assert "Estado final: SUCESSO_COMPLETO" in r.saida
    assert (amb.repo / "dados" / "urls_resolvidas.json").exists()


def test_503_seguido_de_sucesso_e_resolvido_dentro_do_python(amb):
    r = amb.ciclo("503,200")
    assert r.returncode == 0, r.saida
    assert len(amb.execucoes()) == 1                                   # o script roda uma vez só
    assert amb.ler("requisicoes")[:2] == ["503", "200"] and faixas(amb.ler("esperas")) == ["≈5"]
    assert "Estado final: SUCESSO_COMPLETO" in r.saida and amb.commits_no_remoto() == 2


# ------------------------------------------------------------ critério principal: Gemini fora do ar

@pytest.mark.parametrize("falha", ["503", "timeout", "429", "500", "rede", "invalida"])
def test_gemini_indisponivel_publica_em_modo_de_contingencia(amb, falha):
    r = amb.ciclo(falha)
    assert r.returncode == 0, r.saida
    assert len(amb.execucoes()) == 1 and amb.ler("esperas_shell") == []
    assert len(amb.ler("requisicoes")) <= 16                           # limite total da execução
    assert amb.commits_no_remoto() == 2
    index = (amb.repo / "docs" / "index.html").read_text(encoding="utf-8")
    assert "VERSAO ANTERIOR" not in index and "Sem resumo por IA" in index
    assert "Estado final: MODO_CONTINGENCIA" in r.saida and "::warning::MODO_CONTINGENCIA" in r.saida
    assert "MODO_CONTINGENCIA" in (amb.registro / "summary.md").read_text(encoding="utf-8")


def test_503_em_tudo_tenta_cada_modelo_e_depois_desliga(amb):
    r = amb.ciclo("503")
    modelos = amb.ler("modelos")
    assert modelos == ["gemini-3.5-flash-lite"] * 3 + ["gemini-3.6-flash"] * 3 + ["gemini-3.1-flash-lite"] * 3
    assert faixas(amb.ler("esperas")) == ["≈5", "≈15"] * 3
    for esperado in ("FALLBACK", "Circuito ABERTO", "HTTP 503"):
        assert esperado in r.saida


# ------------------------------------------------------------ falha crítica: nada publicado

def test_falha_critica_sai_com_erro_e_preserva_o_site(amb):
    r = amb.ciclo("feeds_falham")
    assert r.returncode == 1, r.saida
    amb.conferir_preservado()
    assert amb.ler("requisicoes") == []
    assert "FALHA_CRITICA" in r.saida and "::error::" in r.saida
    assert "Dados anteriores preservados" in r.saida


def test_falha_depois_de_trocar_docs_restaura_docs_e_dados(amb):
    r = amb.ciclo("200,falha_apos_publicar")
    assert r.returncode == 1, r.saida
    amb.conferir_preservado()
    assert not (amb.repo / ".staging").exists()


def test_tempo_esgotado_e_falha_e_restaura(amb):
    estouro = SUBSTITUTOS + 'timeout() { echo "$1 $2" >> "$REGISTRO/limites"; return 124; }\n'
    r = amb.rodar("Gerar o site", substitutos=estouro, cenario="200")
    assert r.returncode == 1 and "tempo esgotado" in r.saida, r.saida
    amb.conferir_preservado()


def test_sem_conseguir_restaurar_avisa_e_falha(amb):
    quebra_git = SUBSTITUTOS + 'git() { if [ "$1" = clean ]; then return 1; fi; command git "$@"; }\n'
    r = amb.rodar("Gerar o site", substitutos=quebra_git, cenario="feeds_falham")
    assert r.returncode == 1 and "Não foi possível restaurar" in r.saida, r.saida


def test_logs_em_utc_sem_a_chave(amb):
    r = amb.ciclo("429,503,200")
    do_python = [l for l in r.saida.splitlines() if re.search(r" (INFO|ERROR|WARNING) ", l)]
    assert do_python and all(re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC ", l) for l in do_python)
    assert "chave-falsa-de-teste" not in r.saida
    assert "chave-falsa-de-teste" not in (amb.registro / "summary.md").read_text(encoding="utf-8")
    for esperado in ("RPM (requisições por minuto)", "Gemini indisponível", "Estado final", "Duração"):
        assert esperado in r.saida, esperado


def test_segunda_execucao_no_mesmo_dia_reaproveita_o_cache(amb):
    assert amb.ciclo("200").returncode == 0
    antes = len(amb.ler("requisicoes"))
    r = amb.ciclo("200")
    assert r.returncode == 0, r.saida
    # A 1ª execução publica 8 (um fato repetido sai) e só os publicados vão ao cache: a 2ª
    # reaproveita os 8 e faz uma única chamada, só para a vaga que ficou livre.
    assert "Cache: 8 resumo(s) reaproveitado(s)" in r.saida, r.saida
    assert len(amb.ler("requisicoes")) == antes + 1, r.saida
    assert "com 9 notícias" in r.saida
    # Uma 3ª execução com o site completo não chama o Gemini.
    antes = len(amb.ler("requisicoes"))
    r = amb.ciclo("200")
    assert r.returncode == 0 and len(amb.ler("requisicoes")) == antes, r.saida
