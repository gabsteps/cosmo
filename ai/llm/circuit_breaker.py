"""
Circuit breaker por provider e por provider/modelo.

- 429           -> frio pelo Retry-After (ou default configurável),
                   no modelo ou no provider (cota da conta).
- rede/DNS      -> provider frio, tempo crescente.
- timeout/5xx   -> frio crescente (escopo configurável por provider).
- 401/403       -> provider desativado até reiniciar (WARNING 1x).
- 402           -> provider frio por bastante tempo.
- 404 "data policy" (privacidade da conta) -> provider frio + dica.
- 404 de modelo -> modelo desativado (o provider segue com os outros).
- 4xx/resposta vazia -> modelo frio, tempo crescente.
- 403 de moderação -> só falha o pedido (sem espera).
- rede: teto curto (network_max_seconds) e reset no primeiro
  sucesso remoto de qualquer provider.
"""

import time

from cosmo.core.logger.logger_manager import logger

from cosmo.ai.llm.types import (
    ERR_AUTH,
    ERR_BAD_REQUEST,
    ERR_BAD_RESPONSE,
    ERR_MODEL_GONE,
    ERR_MODERATION,
    ERR_NETWORK,
    ERR_PAYMENT,
    ERR_POLICY,
    ERR_RATE_LIMIT,
    ERR_SERVER,
    ERR_TIMEOUT,
    ProviderError,
)


STATE_OK = "ok"
STATE_COOLING = "cooling"
STATE_DISABLED = "disabled"


class _Entry:

    __slots__ = (
        "until",
        "disabled",
        "reason",
        "failures",
        "last_error",
        "last_change",
    )

    def __init__(self):

        self.until = 0.0
        self.disabled = False
        self.reason = None
        self.failures = 0
        self.last_error = None
        self.last_change = None


class CircuitBreakerRegistry:

    def __init__(
        self,
        cfg: dict | None = None,
        clock=time.monotonic
    ):

        cfg = cfg or {}

        self.clock = clock
        self.rate_limit_default = float(cfg.get("rate_limit_default_seconds", 60))
        self.rate_limit_max = float(cfg.get("rate_limit_max_seconds", 86400))
        self.failure_base = float(cfg.get("failure_base_seconds", 15))
        self.failure_max = float(cfg.get("failure_max_seconds", 600))
        # Rede cai e volta rápido: teto menor que o das outras falhas.
        self.network_max = float(cfg.get("network_max_seconds", 60))
        self.payment_seconds = float(cfg.get("payment_seconds", 3600))

        self._entries: dict[str, _Entry] = {}
        self._logged_once: set[str] = set()

    # ---------------------------------------------------------

    @staticmethod
    def key(
        provider: str,
        model: str | None = None
    ) -> str:

        return provider if model is None else f"{provider}/{model}"

    def _entry(
        self,
        key: str
    ) -> _Entry:

        entry = self._entries.get(key)

        if entry is None:
            entry = _Entry()
            self._entries[key] = entry

        return entry

    def log_once(
        self,
        key: str,
        level: str,
        message: str
    ) -> None:

        if key in self._logged_once:
            return

        self._logged_once.add(key)

        getattr(logger, level)(message)

    # ---------------------------------------------------------

    def check(
        self,
        provider: str,
        model: str | None = None
    ) -> str | None:

        """
        None se disponível; senão o motivo (para log/status).
        """

        keys = [self.key(provider)]

        if model is not None:
            keys.append(self.key(provider, model))

        now = self.clock()

        for key in keys:

            entry = self._entries.get(key)

            if entry is None:
                continue

            if entry.disabled:
                return f"{key} desativado ({entry.reason})"

            if entry.until > now:
                return (
                    f"{key} em espera por mais "
                    f"{entry.until - now:.0f}s ({entry.reason})"
                )

        return None

    def record_success(
        self,
        provider: str,
        model: str | None = None,
        remote: bool = False
    ) -> None:

        keys = {self.key(provider), self.key(provider, model)}

        # Um remoto respondeu: a internet voltou para todos.
        if remote:
            keys.update(
                key
                for key, entry in self._entries.items()
                if entry.reason == ERR_NETWORK
            )

        for key in keys:

            entry = self._entries.get(key)

            if entry is not None and not entry.disabled:

                entry.failures = 0
                entry.until = 0.0
                entry.reason = None

    def record_failure(
        self,
        provider: str,
        model: str | None,
        error: ProviderError,
        failure_scope: str = "provider"
    ) -> float | None:

        """
        Aplica a regra do tipo de erro. Devolve os segundos de
        espera aplicados (None = desativado ou sem espera).
        """

        kind = error.kind
        detail = error.short()

        if kind == ERR_MODERATION:
            # Erro do pedido (conteúdo), não do provider.
            return None

        if kind == ERR_AUTH:

            entry = self._entry(self.key(provider))
            entry.disabled = True
            entry.reason = f"chave recusada (HTTP {error.status})"
            entry.last_error = detail
            entry.last_change = time.time()

            self.log_once(
                f"auth:{provider}",
                "warning",
                f"LLM {provider}: chave inválida ou sem permissão "
                f"(HTTP {error.status}); provider desativado até reiniciar"
            )

            return None

        if kind == ERR_MODEL_GONE:

            key = self.key(provider, model)
            entry = self._entry(key)
            entry.disabled = True
            entry.reason = f"modelo indisponível (HTTP {error.status})"
            entry.last_error = detail
            entry.last_change = time.time()

            self.log_once(
                f"gone:{key}",
                "warning",
                f"LLM {provider}: modelo {model} indisponível "
                f"(HTTP {error.status}); desativado, seguindo com os outros"
            )

            return None

        if kind == ERR_RATE_LIMIT:

            seconds = error.retry_after

            if seconds is None:
                seconds = self.rate_limit_default

            seconds = min(max(seconds, 1.0), self.rate_limit_max)

            if error.rate_limit_scope == "provider" or model is None:
                key = self.key(provider)

            else:
                key = self.key(provider, model)

            return self._cool(
                key,
                seconds,
                "rate limit (429)",
                detail,
                count_failure=False
            )

        if kind == ERR_POLICY:

            self.log_once(
                f"policy:{provider}",
                "warning",
                f"LLM {provider}: modelos recusados pela política de "
                f"privacidade da conta (HTTP {error.status}). Dica: no "
                f"OpenRouter, libere os endpoints grátis em "
                f"Settings > Privacy. Provider em espera."
            )

            return self._cool(
                self.key(provider),
                self.payment_seconds,
                "bloqueado pela política da conta",
                detail,
                count_failure=False
            )

        if kind == ERR_PAYMENT:

            return self._cool(
                self.key(provider),
                self.payment_seconds,
                "sem crédito (402)",
                detail,
                count_failure=False
            )

        if kind in (ERR_NETWORK, ERR_TIMEOUT, ERR_SERVER):

            if kind == ERR_NETWORK or failure_scope == "provider" or model is None:
                key = self.key(provider)

            else:
                key = self.key(provider, model)

            return self._backoff(
                key,
                kind,
                detail,
                self.network_max if kind == ERR_NETWORK else self.failure_max
            )

        if kind in (ERR_BAD_REQUEST, ERR_BAD_RESPONSE):

            return self._backoff(
                self.key(provider, model),
                kind,
                detail,
                self.failure_max
            )

        return None

    def _backoff(
        self,
        key: str,
        reason: str,
        detail: str,
        maximum: float
    ) -> float:

        failures = self._entry(key).failures + 1

        seconds = min(
            self.failure_base * (2 ** (failures - 1)),
            maximum
        )

        return self._cool(
            key,
            seconds,
            reason,
            detail,
            count_failure=True
        )

    def _cool(
        self,
        key: str,
        seconds: float,
        reason: str,
        detail: str,
        count_failure: bool
    ) -> float:

        entry = self._entry(key)

        if count_failure:
            entry.failures += 1

        entry.until = max(entry.until, self.clock() + seconds)
        entry.reason = reason
        entry.last_error = detail
        entry.last_change = time.time()

        logger.info(
            f"LLM breaker: {key} em espera por {seconds:.0f}s ({reason})"
        )

        return seconds

    # ---------------------------------------------------------

    def snapshot(self) -> dict:

        now = self.clock()
        result = {}

        for key, entry in self._entries.items():

            if entry.disabled:
                state = STATE_DISABLED

            elif entry.until > now:
                state = STATE_COOLING

            else:
                state = STATE_OK

            result[key] = {
                "state": state,
                "remaining_seconds": (
                    round(entry.until - now, 1)
                    if state == STATE_COOLING
                    else 0
                ),
                "reason": entry.reason,
                "consecutive_failures": entry.failures,
                "last_error": entry.last_error,
                "last_change": entry.last_change,
            }

        return result
