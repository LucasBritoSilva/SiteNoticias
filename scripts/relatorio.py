"""Estado final da execução, métricas e resumo legível (log e Job Summary do GitHub Actions).

Nada aqui contém chaves ou tokens: só contagens, nomes de modelos, códigos HTTP e tempos.
"""
from __future__ import annotations

import os
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum


class Estado(str, Enum):
    SUCESSO_COMPLETO = "SUCESSO_COMPLETO"    # tudo publicado com resumos da IA
    SUCESSO_PARCIAL = "SUCESSO_PARCIAL"      # parte dos lotes/nichos sem IA (modo local) ou feed com falha
    MODO_CONTINGENCIA = "MODO_CONTINGENCIA"  # publicado sem nenhum resumo da IA
    SEM_NOVIDADES = "SEM_NOVIDADES"          # nenhuma notícia nas últimas 24 h: site anterior mantido
    FALHA_CRITICA = "FALHA_CRITICA"          # sem dados confiáveis: nada publicado, site anterior mantido

    @property
    def codigo_saida(self) -> int:
        """0 = sucesso operacional (inclusive contingência, que fica destacada no log); 1 = falha real."""
        return 1 if self is Estado.FALHA_CRITICA else 0


@dataclass
class Metricas:
    inicio: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    fim: datetime | None = None
    estado: Estado | None = None
    motivo: str = ""
    nichos: list[str] = field(default_factory=list)
    nichos_com_falha: list[str] = field(default_factory=list)
    coletadas: int = 0
    duplicadas: int = 0
    mantidas: int = 0
    descartes: Counter = field(default_factory=Counter)
    paginas: Counter = field(default_factory=Counter)  # resolução/extração das matérias
    reaproveitados_cache: int = 0
    lotes_total: int = 0
    lotes_ia: int = 0
    lotes_locais: int = 0
    lotes_falhas: list[str] = field(default_factory=list)
    lotes_sem_relevantes: list[str] = field(default_factory=list)  # a IA não achou nada relevante
    consultas: list[dict] = field(default_factory=list)  # coleta.ResultadoColeta.consultas
    publicados_ia: int = 0
    publicados_local: int = 0
    gemini: dict = field(default_factory=dict)  # OrquestradorModelos.relatorio()
    gemini_motivo_sem_ia: str = ""

    @property
    def publicados(self) -> int:
        return self.publicados_ia + self.publicados_local

    def encerrar(self, estado: Estado, motivo: str = "") -> None:
        self.estado, self.motivo = estado, motivo
        self.fim = datetime.now(timezone.utc)

    # ------------------------------------------------------------ texto
    def linhas(self) -> list[str]:
        fim = self.fim or datetime.now(timezone.utc)
        g = self.gemini or {}
        linhas = [
            f"Estado final: {self.estado.value if self.estado else '?'}" + (f" — {self.motivo}" if self.motivo else ""),
            f"Início: {self.inicio:%Y-%m-%d %H:%M:%S} UTC | Fim: {fim:%Y-%m-%d %H:%M:%S} UTC | "
            f"Duração: {(fim - self.inicio).total_seconds():.0f}s",
            f"Nichos: {len(self.nichos)} ({', '.join(self.nichos)})"
            + (f" | feeds com falha: {', '.join(self.nichos_com_falha)}" if self.nichos_com_falha else ""),
            f"Consultas: {len(self.consultas)}"
            + (f" | com falha: {sum(1 for c in self.consultas if c['erro'])}" if any(c["erro"] for c in self.consultas) else ""),
            f"Notícias: {self.coletadas} coletadas, {self.duplicadas} duplicadas, {self.mantidas} mantidas"
            + (f" | descartes: {dict(self.descartes)}" if self.descartes else ""),
            f"Matérias (URL/texto): {dict(self.paginas) or 'nenhuma lida'}",
            f"Cache: {self.reaproveitados_cache} resumo(s) reaproveitado(s)",
            f"Lotes: {self.lotes_total} | com IA: {self.lotes_ia} | modo local: {self.lotes_locais}"
            + (f" | falhas: {'; '.join(self.lotes_falhas)}" if self.lotes_falhas else "")
            + (f" | sem notícia relevante: {', '.join(self.lotes_sem_relevantes)}" if self.lotes_sem_relevantes else ""),
            f"Gemini: {g.get('chamadas', 0)} chamada(s), {g.get('tokens', 0)} tokens, "
            f"{g.get('fallbacks', 0)} fallback(s), esperas {g.get('esperas', [])}"
            + (f" | sem IA: {self.gemini_motivo_sem_ia}" if self.gemini_motivo_sem_ia else ""),
        ]
        for nome, m in (g.get("modelos") or {}).items():
            linhas.append(
                f"  - {nome}: {m['chamadas']} chamada(s), {m['sucessos']} sucesso(s), "
                f"{m['retentativas']} retentativa(s), {m['segundos']:.1f}s, {m['tokens']} tokens, "
                f"códigos {m['codigos'] or {}}" + (f", circuito aberto: {m['circuito_aberto']}" if m['circuito_aberto'] else "")
            )
        posicao = 4  # logo abaixo da linha "Consultas"
        for c in self.consultas:
            linhas.insert(posicao, f"  - [{c['nicho']}] {c['consulta']}: " + (
                f"FALHA ({c['erro']})" if c["erro"] else f"{c['itens']} no feed, {c['aproveitadas']} aproveitadas"))
            posicao += 1
        linhas.append(f"Publicadas: {self.publicados} (IA: {self.publicados_ia}, modo local: {self.publicados_local})")
        return linhas

    def markdown(self) -> str:
        estado = self.estado.value if self.estado else "?"
        icone = {"SUCESSO_COMPLETO": "✅", "SUCESSO_PARCIAL": "🟡", "MODO_CONTINGENCIA": "🟠",
                 "SEM_NOVIDADES": "⚪", "FALHA_CRITICA": "❌"}.get(estado, "")
        corpo = "\n".join(f"- {l}" if not l.startswith("  - ") else f"  {l}" for l in self.linhas()[1:])
        return f"## Atualização do SiteNoticias\n\n**{icone} {estado}**" + \
            (f": {self.motivo}" if self.motivo else "") + f"\n\n{corpo}\n"

    def escrever_job_summary(self, caminho: str | None = None) -> None:
        """Acrescenta o resumo ao Job Summary do GitHub Actions (se a variável existir)."""
        caminho = caminho or os.environ.get("GITHUB_STEP_SUMMARY")
        if not caminho:
            return
        try:
            with open(caminho, "a", encoding="utf-8") as f:
                f.write(self.markdown())
        except OSError:
            pass
