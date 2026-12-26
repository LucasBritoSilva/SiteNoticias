"""Configuração do pipeline lida das variáveis de ambiente, com valores padrão seguros.

Todas as variáveis são opcionais. Um valor inválido é ignorado (com aviso no log) e o padrão vale.
A chave GEMINI_API_KEY NÃO passa por aqui: só o cliente do Gemini a lê, e ela nunca vai para o log.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, fields

log = logging.getLogger(__name__)

# Ordem padrão dos modelos (todos estáveis, com nível gratuito e saída estruturada, segundo a
# documentação oficial consultada em 03/12/2026). Leves primeiro; famílias diferentes para não
# depender de um único conjunto de capacidade:
# 1) gemini-3.5-flash-lite: leve, estável (jul/2026), raciocínio padrão "minimal";
# 2) gemini-3.6-flash: Flash da geração anterior, estável, aceita raciocínio "minimal";
# 3) gemini-3.1-flash-lite: Flash-Lite anterior, estável.
MODELOS_PADRAO = ("gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.1-flash-lite")


@dataclass(frozen=True)
class Config:
    modelos: tuple[str, ...] = MODELOS_PADRAO
    # --- tempo de cada requisição ao Gemini (segundos)
    timeout_conexao: float = 10.0
    timeout_leitura: float = 120.0
    # --- retentativas (por modelo) e limites da execução inteira
    tentativas_por_modelo: int = 3          # 1 tentativa + até 2 retentativas (≈5 s e ≈15 s)
    backoff_base: float = 5.0
    backoff_fator: float = 3.0
    espera_maxima: float = 60.0             # Retry-After maior que isso: passa ao próximo modelo
    falhas_para_abrir_circuito: int = 3     # falhas temporárias seguidas que desligam um modelo
    max_chamadas: int = 24                  # requisições ao Gemini por execução, somando tudo
    orcamento_segundos: float = 900.0       # tempo total gasto com o Gemini por execução
    max_tokens_execucao: int = 450_000      # soma de tokens informada pela API (entrada + saída)
    intervalo_minimo: float = 4.0           # entre duas requisições (respeita o limite por minuto)
    # --- geração
    max_tokens_saida: int = 12288
    nivel_raciocinio: str = "minimal"       # "" = não enviar thinkingConfig
    # --- lotes
    lote_max_noticias: int = 6
    max_caracteres_por_noticia: int = 1800
    max_caracteres_prompt: int = 20_000

    @classmethod
    def do_ambiente(cls, ambiente: dict[str, str] | None = None) -> "Config":
        env = os.environ if ambiente is None else ambiente
        valores: dict[str, object] = {"modelos": modelos_do_ambiente(env)}
        for campo in fields(cls):
            if campo.name == "modelos":
                continue
            nome = VARIAVEIS[campo.name]
            bruto = (env.get(nome) or "").strip()
            if not bruto:
                continue
            padrao = campo.default
            try:
                if isinstance(padrao, str):
                    valor: object = "" if bruto.lower() in ("off", "none", "nenhum") else bruto
                elif isinstance(padrao, int):
                    valor = int(bruto)
                else:
                    valor = float(bruto)
                if isinstance(valor, (int, float)) and valor < 0:
                    raise ValueError("negativo")
            except ValueError:
                log.warning("Variável %s=%r inválida; usando o padrão %r.", nome, bruto, padrao)
                continue
            valores[campo.name] = valor
        return cls(**valores)  # type: ignore[arg-type]

    def descrever(self) -> str:
        return (
            f"modelos={list(self.modelos)} timeout=(conexão {self.timeout_conexao:g}s, leitura "
            f"{self.timeout_leitura:g}s) tentativas/modelo={self.tentativas_por_modelo} "
            f"backoff={self.backoff_base:g}s×{self.backoff_fator:g} máx. chamadas={self.max_chamadas} "
            f"orçamento={self.orcamento_segundos:g}s máx. tokens={self.max_tokens_execucao} "
            f"raciocínio={self.nivel_raciocinio or 'padrão do modelo'} lote={self.lote_max_noticias}"
        )


VARIAVEIS = {
    "timeout_conexao": "GEMINI_TIMEOUT_CONEXAO",
    "timeout_leitura": "GEMINI_TIMEOUT_LEITURA",
    "tentativas_por_modelo": "GEMINI_TENTATIVAS_POR_MODELO",
    "backoff_base": "GEMINI_BACKOFF_BASE",
    "backoff_fator": "GEMINI_BACKOFF_FATOR",
    "espera_maxima": "GEMINI_ESPERA_MAXIMA",
    "falhas_para_abrir_circuito": "GEMINI_FALHAS_PARA_ABRIR_CIRCUITO",
    "max_chamadas": "GEMINI_MAX_CHAMADAS",
    "orcamento_segundos": "GEMINI_ORCAMENTO_SEGUNDOS",
    "max_tokens_execucao": "GEMINI_MAX_TOKENS_EXECUCAO",
    "intervalo_minimo": "GEMINI_INTERVALO_MINIMO",
    "max_tokens_saida": "GEMINI_MAX_TOKENS_SAIDA",
    "nivel_raciocinio": "GEMINI_NIVEL_RACIOCINIO",
    "lote_max_noticias": "LOTE_MAX_NOTICIAS",
    "max_caracteres_por_noticia": "MAX_CARACTERES_POR_NOTICIA",
    "max_caracteres_prompt": "MAX_CARACTERES_PROMPT",
}


def modelos_do_ambiente(env) -> tuple[str, ...]:
    """GEMINI_MODELS (lista separada por vírgulas) define a ordem completa.

    Compatibilidade: sem GEMINI_MODELS, um GEMINI_MODEL antigo vira o primeiro da lista padrão
    (o fallback continua existindo).
    """
    lista = [m.strip() for m in (env.get("GEMINI_MODELS") or "").split(",") if m.strip()]
    if not lista:
        unico = (env.get("GEMINI_MODEL") or "").strip()
        lista = ([unico] if unico else []) + list(MODELOS_PADRAO)
    return tuple(dict.fromkeys(lista))
