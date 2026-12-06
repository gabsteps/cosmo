"""
Tipos comuns da camada de LLM (roteador, providers, breakers).
"""

import re
from dataclasses import dataclass, field


# Segredos que nunca podem ir para log/status.
_SECRET_PATTERNS = re.compile(
    r"(Bearer\s+\S+|sk-\S+|gsk_\S+|AIza\S+)"
)


def mask_secrets(text) -> str:

    return _SECRET_PATTERNS.sub("***", str(text))


# Camadas que podem responder uma conversa (registradas no log).
LAYER_REMOTE = "remote"
LAYER_LOCAL = "local"
LAYER_TEMPLATE = "template"


@dataclass
class LLMResult:

    text: str
    provider: str
    model: str | None
    layer: str
    latency_ms: int
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    attempts: list[dict] = field(default_factory=list)
    # Stream que caiu depois do início da fala (F1.5).
    truncated: bool = False

    def __str__(self) -> str:
        return self.text


@dataclass
class ProviderResponse:

    text: str
    model: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


# Tipos de falha que o circuit breaker entende.
ERR_RATE_LIMIT = "rate_limit"        # 429
ERR_AUTH = "auth"                    # 401/403
ERR_MODEL_GONE = "model_gone"        # 404 / modelo retirado
ERR_PAYMENT = "payment"              # 402 (sem crédito)
ERR_POLICY = "policy"                # 404 por política de privacidade da conta
ERR_NETWORK = "network"              # DNS/conexão
ERR_TIMEOUT = "timeout"
ERR_SERVER = "server"                # 5xx
ERR_BAD_REQUEST = "bad_request"      # outros 4xx
ERR_BAD_RESPONSE = "bad_response"    # 200 sem texto / JSON inválido
ERR_MODERATION = "moderation"        # pedido recusado por moderação (403)


class ProviderError(Exception):

    def __init__(
        self,
        kind: str,
        message: str,
        status: int | None = None,
        retry_after: float | None = None,
        rate_limit_scope: str | None = None,
        reached_server: bool | None = None
    ):

        super().__init__(mask_secrets(message))

        self.kind = kind
        # O pedido chegou ao servidor (conta no orçamento)?
        self.reached_server = (
            status is not None
            if reached_server is None
            else reached_server
        )
        self.status = status
        self.retry_after = retry_after
        # "model" ou "provider" (ex.: cota diária da conta).
        self.rate_limit_scope = rate_limit_scope

    def short(self) -> str:

        status = f" {self.status}" if self.status else ""

        return f"{self.kind}{status}: {str(self)[:160]}"
