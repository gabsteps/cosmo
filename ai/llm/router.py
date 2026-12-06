"""
LLMRouter: ponto único de acesso a LLM.

    result = await get_llm_router().generate(messages, purpose="chat")

Cadeia (ordem de llm.providers no settings.yaml):
  1. providers remotos (Groq, Gemini, OpenRouter...), cada um com
     seus modelos candidatos, respeitando circuit breaker e
     orçamento diário;
  2. providers locais (local: true, ex.: Ollama) com prompt curto;
  3. respostas-template por intenção (nunca falha).

Tudo dentro de um orçamento total de tempo (total_timeout_seconds,
menor que o timeout de 30 s do ConversationPipeline), com timeout
por tentativa e uma reserva de tempo para a camada local.
"""

import asyncio
import time

from cosmo.core.config.settings_manager import config
from cosmo.core.logger.logger_manager import logger

from cosmo.ai.llm.budget import LLMBudget, PURPOSE_CHAT
from cosmo.ai.llm.circuit_breaker import CircuitBreakerRegistry

from cosmo.ai.llm.offline_responses import (
    OfflineResponder,
    last_user_text,
)

from cosmo.ai.llm.providers.ollama import OllamaProvider
from cosmo.ai.llm.providers.openai_compatible import OpenAICompatibleProvider

from cosmo.ai.llm.types import (
    ERR_BAD_RESPONSE,
    ERR_MODEL_GONE,
    ERR_MODERATION,
    ERR_TIMEOUT,
    LAYER_LOCAL,
    LAYER_REMOTE,
    LAYER_TEMPLATE,
    LLMResult,
    ProviderError,
    mask_secrets,
)


PROVIDER_TYPES = {
    "openai_compatible": OpenAICompatibleProvider,
    "openai": OpenAICompatibleProvider,
    "groq": OpenAICompatibleProvider,
    "gemini": OpenAICompatibleProvider,
    "openrouter": OpenAICompatibleProvider,
    "ollama": OllamaProvider,
}


def _tokens(value) -> str:

    """Contagem de tokens para o log ("?" quando o provider não diz)."""

    return "?" if value is None else str(value)


def build_provider(
    cfg: dict,
    defaults: dict | None = None
):

    provider_type = str(cfg.get("type", "openai_compatible")).lower()
    provider_class = PROVIDER_TYPES.get(provider_type)

    if provider_class is None:
        raise ValueError(
            f"Tipo de provider de LLM desconhecido: {provider_type}"
        )

    if not cfg.get("name"):
        raise ValueError(
            f"Provider de LLM sem nome: {cfg!r}"
        )

    return provider_class(cfg, defaults)


class LLMRouter:

    # Sinaliza ao ResponseGenerator que generate() aceita purpose.
    supports_purpose = True

    def __init__(
        self,
        cfg: dict | None = None,
        budget: LLMBudget | None = None,
        breakers: CircuitBreakerRegistry | None = None,
        offline: OfflineResponder | None = None,
        clock=time.monotonic
    ):

        if cfg is None:
            cfg = config.get("llm", default={}) or {}

        self.cfg = cfg
        self.clock = clock

        self.total_timeout = float(cfg.get("total_timeout_seconds", 24))
        self.min_attempt = float(cfg.get("min_attempt_seconds", 2.0))
        self.max_attempts = int(cfg.get("max_attempts_per_request", 8))
        self.local_reserve = float(cfg.get("local_reserve_seconds", 8))
        self.default_max_tokens = cfg.get("max_tokens")
        self.discovery_wait = float(cfg.get("discovery_wait_seconds", 5))

        defaults = {
            "temperature": cfg.get("temperature", 0.4),
        }

        self.providers = []

        for item in cfg.get("providers") or []:

            try:
                self.providers.append(build_provider(item, defaults))

            except Exception as error:

                logger.error(
                    f"LLM: provider ignorado por config inválida: {error}"
                )

        self.breakers = breakers or CircuitBreakerRegistry(
            cfg.get("breaker") or {},
            clock=clock
        )

        self.budget = budget or LLMBudget(cfg.get("budget") or {})

        for provider in self.providers:

            self.budget.register_provider(
                provider.name,
                reset_timezone=provider.cfg.get("reset_timezone", "UTC"),
                limits=provider.cfg.get("limits") or {},
                model_limits={
                    entry["name"]: {
                        key: entry[key]
                        for key in ("daily_requests", "daily_tokens")
                        if key in entry
                    }
                    for entry in provider.model_entries
                }
            )

        self.offline = offline or OfflineResponder()

        self.layer_counts = {
            LAYER_REMOTE: 0,
            LAYER_LOCAL: 0,
            LAYER_TEMPLATE: 0,
        }

        self.last_result: dict | None = None

        if not self.providers:
            logger.warning(
                "LLM: nenhum provider configurado em llm.providers; "
                "só respostas-template"
            )

    # ---------------------------------------------------------
    # API
    # ---------------------------------------------------------

    async def generate(
        self,
        messages,
        purpose: str = PURPOSE_CHAT,
        max_tokens: int | None = None,
        timeout: float | None = None
    ) -> LLMResult:

        if isinstance(messages, str):
            messages = [{"role": "user", "content": messages}]

        if not messages:
            raise ValueError("Lista de mensagens vazia")

        started = self.clock()
        deadline = started + float(timeout or self.total_timeout)

        if max_tokens is None:
            max_tokens = self.default_max_tokens

        attempts: list[dict] = []

        remote = [
            provider for provider in self.providers
            if provider.enabled and not provider.local
        ]

        local = [
            provider for provider in self.providers
            if provider.enabled and provider.local
        ]

        reserve = 0.0

        if any(self._local_usable(provider, purpose) for provider in local):
            reserve = min(
                self.local_reserve,
                max(0.0, deadline - started - self.min_attempt)
            )

        result = None

        if remote:

            result = await self._run_tier(
                remote,
                LAYER_REMOTE,
                messages,
                purpose,
                max_tokens,
                deadline - reserve,
                attempts,
                started
            )

        if result is None and local:

            if remote:
                logger.info(
                    "LLM: providers remotos indisponíveis; "
                    "tentando o modelo local"
                )

            result = await self._run_tier(
                local,
                LAYER_LOCAL,
                messages,
                purpose,
                max_tokens,
                deadline,
                attempts,
                started
            )

        if result is None:
            result = self._template(messages, purpose, attempts, started)

        self.layer_counts[result.layer] = self.layer_counts.get(result.layer, 0) + 1

        self.last_result = {
            "at": time.time(),
            "layer": result.layer,
            "provider": result.provider,
            "model": result.model,
            "latency_ms": result.latency_ms,
            "purpose": purpose,
            "attempts": len(attempts),
        }

        return result

    async def warmup(self) -> None:

        for provider in self.providers:

            if not provider.enabled or not provider.has_credentials():
                continue

            try:

                await asyncio.wait_for(
                    provider.warmup(),
                    timeout=max(provider.timeout, 30.0)
                )

            except asyncio.CancelledError:
                raise

            except Exception as error:

                logger.info(
                    f"LLM {provider.name}: warmup falhou: {mask_secrets(error)}"
                )

            await self.refresh_quota(provider)

    async def refresh_quota(
        self,
        provider
    ) -> None:

        fetch = getattr(provider, "fetch_quota", None)

        if fetch is None:
            return

        try:

            quota = await fetch()

        except asyncio.CancelledError:
            raise

        except Exception as error:

            logger.info(
                f"LLM {provider.name}: leitura da cota falhou: {mask_secrets(error)}"
            )

            return

        if quota:

            logger.info(
                f"LLM {provider.name}: cota do provider hoje: "
                f"usadas {quota.get('used')} de {quota.get('limit')}"
            )

            self.budget.sync_external(
                provider.name,
                quota.get("used")
            )

    async def aclose(self) -> None:

        for provider in self.providers:
            await provider.aclose()

    def status(self) -> dict:

        breakers = self.breakers.snapshot()

        providers = []

        for provider in self.providers:

            item = {
                "name": provider.name,
                **provider.status(),
                "api_key_env": provider.api_key_env,
                "breaker": breakers.get(provider.name, {"state": "ok"}),
                "model_breakers": {
                    key.split("/", 1)[1]: value
                    for key, value in breakers.items()
                    if key.startswith(f"{provider.name}/")
                },
            }

            providers.append(item)

        return {
            "total_timeout_seconds": self.total_timeout,
            "local_reserve_seconds": self.local_reserve,
            "providers": providers,
            "budget": self.budget.snapshot(),
            "layer_counts": dict(self.layer_counts),
            "last_result": self.last_result,
        }

    def compact_status(self) -> dict:

        summary = {}

        for provider in self.providers:

            if not provider.enabled:
                state = "disabled"

            elif not provider.has_credentials():
                state = "no_key"

            else:
                reason = self.breakers.check(provider.name)
                budget_reason = self.budget.check(provider.name, None)

                if reason:
                    state = "disabled" if "desativado" in reason else "cooling"

                elif budget_reason:
                    state = "no_quota"

                else:
                    state = "ok"

            summary[provider.name] = state

        return {
            "providers": summary,
            "last_layer": (self.last_result or {}).get("layer"),
            "last_provider": (self.last_result or {}).get("provider"),
            "layer_counts": dict(self.layer_counts),
        }

    # ---------------------------------------------------------
    # Internos
    # ---------------------------------------------------------

    def _provider_usable(
        self,
        provider,
        purpose: str
    ) -> bool:

        return (
            provider.enabled
            and provider.has_credentials()
            and self.breakers.check(provider.name) is None
            and self.budget.check(provider.name, None, purpose) is None
        )

    def _local_usable(
        self,
        provider,
        purpose: str
    ) -> bool:

        """Há ao menos um modelo local sem breaker e com orçamento?"""

        if not self._provider_usable(provider, purpose):
            return False

        return any(
            self.breakers.check(provider.name, model) is None
            and self.budget.check(provider.name, model, purpose) is None
            for model in provider.model_names
        )

    async def _models_for(
        self,
        provider,
        tier_deadline: float
    ) -> list[str]:

        wait = min(
            self.discovery_wait,
            max(0.0, tier_deadline - self.clock() - self.min_attempt)
        )

        if wait <= 0:
            return provider.model_names

        try:

            return await asyncio.wait_for(
                provider.candidate_models(),
                timeout=wait
            )

        except (asyncio.TimeoutError, TimeoutError):

            logger.info(
                f"LLM {provider.name}: lista de modelos demorou; "
                f"usando a configurada"
            )

            return provider.model_names

    async def _run_tier(
        self,
        providers,
        layer: str,
        messages,
        purpose: str,
        max_tokens,
        tier_deadline: float,
        attempts: list,
        started: float
    ) -> LLMResult | None:

        # Limite de tentativas por camada (a local não fica sem vez).
        limit = len(attempts) + self.max_attempts

        for provider in providers:

            if len(attempts) >= limit:
                break

            if not provider.has_credentials():

                self.breakers.log_once(
                    f"nokey:{provider.name}",
                    "info",
                    f"LLM {provider.name}: variável(is) "
                    f"{', '.join(provider.missing_env())} ausente(s) no "
                    f"ambiente; provider pulado"
                )

                continue

            reason = self.breakers.check(provider.name)

            if reason:
                logger.debug(f"LLM: pulando {reason}")
                continue

            reason = self.budget.check(provider.name, None, purpose)

            if reason:

                self.breakers.log_once(
                    f"budget:{provider.name}:{self.budget.day_key(provider.name)}",
                    "info",
                    f"LLM {provider.name}: {reason}; pulado até o reset"
                )

                continue

            models = await self._models_for(provider, tier_deadline)
            tried = 0

            for model in models:

                if tried >= provider.max_models_per_request:
                    break

                if len(attempts) >= limit:
                    break

                reason = self.breakers.check(provider.name, model)

                if reason:

                    # Provider inteiro em espera: não adianta seguir.
                    if self.breakers.check(provider.name):
                        break

                    continue

                if self.budget.check(provider.name, model, purpose):
                    continue

                remaining = tier_deadline - self.clock()

                if remaining < self.min_attempt:

                    logger.info(
                        f"LLM: sem tempo para mais tentativas na camada "
                        f"{layer} ({remaining:.1f}s restantes)"
                    )

                    return None

                attempt_timeout = min(provider.timeout, remaining)

                tried += 1

                result = await self._attempt(
                    provider,
                    model,
                    layer,
                    messages,
                    purpose,
                    max_tokens,
                    attempt_timeout,
                    attempts,
                    started
                )

                if result is not None:
                    return result

                # Moderação recusou o pedido: outro modelo do mesmo
                # provider recusaria também; segue para o próximo.
                if attempts and attempts[-1].get("error") == ERR_MODERATION:
                    break

                # Timeout: não tenta outro modelo do mesmo provider no
                # mesmo pedido (ex.: 0.5b depois do 1.5b local; não há
                # tempo). No pedido seguinte o modelo lento está em espera.
                if (
                    attempts
                    and attempts[-1].get("error") == ERR_TIMEOUT
                    and not provider.cfg.get("models_after_timeout", True)
                ):
                    break

        return None

    async def _attempt(
        self,
        provider,
        model: str,
        layer: str,
        messages,
        purpose: str,
        max_tokens,
        attempt_timeout: float,
        attempts: list,
        started: float
    ) -> LLMResult | None:

        attempt_started = self.clock()

        try:

            response = await provider.complete(
                model,
                messages,
                max_tokens,
                attempt_timeout,
                daily_reset_in=self.budget.seconds_until_reset(provider.name),
                purpose=purpose
            )

        except asyncio.CancelledError:
            raise

        except ProviderError as error:

            elapsed_ms = int((self.clock() - attempt_started) * 1000)

            # Toda requisição que chegou ao servidor conta na cota
            # (inclusive timeout depois de conectar).
            if error.reached_server:
                self.budget.record(provider.name, model, purpose)

            self.breakers.record_failure(
                provider.name,
                model,
                error,
                failure_scope=provider.cfg.get("failure_scope", "provider")
            )

            if error.kind == ERR_MODEL_GONE:
                provider.on_model_gone(model)

            attempts.append(
                {
                    "provider": provider.name,
                    "model": model,
                    "ok": False,
                    "error": error.kind,
                    "status": error.status,
                    "latency_ms": elapsed_ms,
                }
            )

            logger.info(
                f"LLM {provider.name}/{model} falhou em {elapsed_ms} ms: "
                f"{error.short()}"
            )

            return None

        except Exception as error:

            elapsed_ms = int((self.clock() - attempt_started) * 1000)

            wrapped = ProviderError(
                ERR_BAD_RESPONSE,
                f"{type(error).__name__}: {error}"
            )

            self.breakers.record_failure(provider.name, model, wrapped)

            attempts.append(
                {
                    "provider": provider.name,
                    "model": model,
                    "ok": False,
                    "error": "unexpected",
                    "latency_ms": elapsed_ms,
                }
            )

            logger.error(
                f"LLM {provider.name}/{model}: erro inesperado: "
                f"{type(error).__name__}: {mask_secrets(error)}"
            )

            return None

        elapsed_ms = int((self.clock() - attempt_started) * 1000)

        self.budget.record(
            provider.name,
            model,
            purpose,
            tokens=response.total_tokens
        )

        self.breakers.record_success(
            provider.name,
            model,
            remote=(layer == LAYER_REMOTE)
        )

        attempts.append(
            {
                "provider": provider.name,
                "model": model,
                "ok": True,
                "latency_ms": elapsed_ms,
            }
        )

        total_ms = int((self.clock() - started) * 1000)

        logger.info(
            f"LLM respondeu: camada={layer} provider={provider.name} "
            f"modelo={response.model} latência={elapsed_ms} ms "
            f"(total {total_ms} ms, {len(attempts)} tentativa(s)) "
            f"prompt={_tokens(response.prompt_tokens)} "
            f"saída={_tokens(response.completion_tokens)}"
        )

        return LLMResult(
            text=response.text,
            provider=provider.name,
            model=response.model,
            layer=layer,
            latency_ms=total_ms,
            prompt_tokens=response.prompt_tokens,
            completion_tokens=response.completion_tokens,
            total_tokens=response.total_tokens,
            attempts=list(attempts),
        )

    def _template(
        self,
        messages,
        purpose: str,
        attempts: list,
        started: float
    ) -> LLMResult:

        intent, text = self.offline.respond(
            last_user_text(messages),
            purpose
        )

        total_ms = int((self.clock() - started) * 1000)

        logger.warning(
            f"LLM respondeu: camada=template intenção={intent} "
            f"após {len(attempts)} tentativa(s) em {total_ms} ms"
        )

        return LLMResult(
            text=text,
            provider="template",
            model=intent,
            layer=LAYER_TEMPLATE,
            latency_ms=total_ms,
            attempts=list(attempts),
        )


_router: LLMRouter | None = None


def get_llm_router() -> LLMRouter:

    global _router

    if _router is None:
        _router = LLMRouter()

    return _router


def get_llm_router_if_ready() -> LLMRouter | None:

    """Para diagnóstico: não cria o roteador só para mostrar status."""

    return _router
