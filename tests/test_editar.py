"""Roda os testes JavaScript da página de edição (precisam do Node.js; sem ele, são ignorados)."""
import shutil
import subprocess
from pathlib import Path

import pytest

RAIZ = Path(__file__).parent.parent


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js não instalado")
def test_logica_da_pagina_de_edicao():
    r = subprocess.run(["node", str(RAIZ / "tests" / "editar.test.js")], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stdout + r.stderr


def test_pagina_de_edicao_orienta_sobre_o_token():
    html = (RAIZ / "docs" / "editar.html").read_text(encoding="utf-8")
    assert "Contents" in html and "leitura e escrita" in html
    assert "localStorage" in html and "Salvar" in html


def test_limites_da_pagina_sao_os_mesmos_do_coletor():
    import re

    import coleta

    js = (RAIZ / "docs" / "editar.js").read_text(encoding="utf-8")
    valores = {k: int(v) for k, v in re.findall(r"var (MAX_\w+) = (\d+);", js)}
    assert valores == {
        "MAX_NICHOS": coleta.MAX_NICHOS,
        "MAX_CONSULTAS_POR_NICHO": coleta.MAX_CONSULTAS_POR_NICHO,
        "MAX_CONSULTAS_TOTAL": coleta.MAX_CONSULTAS_TOTAL,
        "MAX_NOME": coleta.MAX_CARACTERES_NOME,
        "MAX_CONSULTA": coleta.MAX_CARACTERES_CONSULTA,
        "MAX_CRITERIOS": coleta.MAX_CARACTERES_CRITERIOS,
        "MAX_EXCLUIR": coleta.MAX_TERMOS_EXCLUIR,
        "MAX_JANELA_DIAS": coleta.MAX_JANELA_DIAS,
    }


def test_pagina_edita_os_campos_novos():
    html = (RAIZ / "docs" / "editar.html").read_text(encoding="utf-8")
    for campo in ("nome", "consultas", "criterios", "excluir", "janela_dias"):
        assert f'data-campo="{campo}"' in html
