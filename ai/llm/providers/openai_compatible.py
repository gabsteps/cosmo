"""
Provider genérico compatível com a API de chat completions da
OpenAI. Cobre Groq, Gemini (endpoint OpenAI), OpenRouter e o
endpoint /v1 do Ollama.

Descoberta opcional de modelos grátis (OpenRouter):
GET {base_url}/models, filtra os ":free" (ou preço zero),
cacheia por algumas horas. Modelo configurado que não aparece
mais na lista é pulado sem gastar chamada.
"""

import asyncio
import contextlib
import json
import time
from datetime import datetime, timezone

from cosmo.core.logger.logger_manager import logger

from cosmo.ai.llm.providers.base import (
    BaseProvider,
    clean_text,
)

from cosmo.ai.llm.types import (
    ERR_BAD_RESPONSE,
    ProviderError,
    ProviderResponse,
    mask_secrets,
)


class OpenAICompatibleProvider(BaseProvider):

    type_name = "openai_compatible"

    def __init__(
        self,
        cfg: dict,
        defaults: dict | None = None
    ):

        super().__init__(cfg, defaults)

        discovery = cfg.get("discovery") or {}

        self.discovery_enabled = bool(discovery.get("enabled", False))
        # Ex.: ${base}/models?max_price=0 (OpenRouter).
        self.discovery_url = discovery.get("url")
        self.discovery_ttl = float(discovery.get("ttl_hours", 6)) * 3600
        self.discovery_retry = float(discovery.get("retry_minutes", 10)) * 60
        self.discovery_timeout = float(discovery.get("timeout", 5))
        self.discovery_max_models = int(discovery.get("max_models", 8))
        self.discovery_free_only = bool(discovery.get("free_only", True))
        self.discovery_prefer = [
            str(item).lower()
            for item in (discovery.get("prefer") or [])
        ]
        self.discovery_exclude = [
            str(item).lower()
            for item in (discovery.get("exclude") or [])
        ]
        self.discovery_min_context = int(discovery.get("min_context", 0))
        # Ignora modelo grátis que expira em menos de N dias.
        self.discovery_min_expiration_days = float(
            discovery.get("min_expiration_days", 7)
        )
        # Modelo configurado ausente da lista de grátis: pular?
        self.discovery_skip_missing = bool(
            discovery.get("skip_configured_missing", True)
        )

        self._discovered: list[str] | None = None
        # Todos os ids grátis da lista (antes de filtros e do corte
        # max_models): é contra ele que os configurados são checados.
        self._discovered_set: set[str] = set()
        self._discovery_task: asyncio.Task | None = None
        self._discovered_at = 0.0
        self._discovery_stale = False
        self._discovery_failed_at = 0.0
        self._discovery_error: str | None = None
        self._missing_logged: set[str] = set()

        # Cota informada pelo próprio provider (ex.: OpenRouter
        # GET /api/v1/key -> free_model_daily_requests).
        self.quota_url = cfg.get("quota_url")
        self.quota_timeout = float(cfg.get("quota_timeout", 5))
        self.last_quota: dict | None = None

    # ---------------------------------------------------------
    # Candidatos
    # ---------------------------------------------------------

    async def candidate_models(self) -> list[str]:

        configured = list(self.model_names)

        if not self.discovery_enabled:
            return configured

        await self._refresh_discovery()

        if self._discovered is None:
            # Descoberta falhou: usa a lista configurada.
            return configured

        result = []

        for model in configured:

            if model in self._discovered_set or not self.discovery_skip_missing:

                result.append(model)

            elif model not in self._missing_logged:

                self._missing_logged.add(model)

                logger.info(
                    f"LLM {self.name}: modelo configurado {model} "
                    f"não está na lista de grátis; pulando"
                )

        for model in self._discovered:

            if model not in result:
                result.append(model)

        return result

    async def warmup(self) -> None:

        if self.discovery_enabled:
            await self._refresh_discovery()

    async def aclose(self) -> None:

        task = self._discovery_task

        if task is not None and not task.done():

            task.cancel()

            try:
                await task

            except BaseException:
                pass

        await super().aclose()

    def on_model_gone(
        self,
        model: str
    ) -> None:

        # 404/410 de um modelo: a lista em cache está velha.
        if self.discovery_enabled and self._discovered is not None:

            self._discovery_stale = True
            self._discovery_failed_at = 0.0

    async def fetch_quota(self) -> dict | None:

        """
        Lê a cota diária informada pelo provider, se quota_url
        estiver configurada. Formato esperado (OpenRouter):
        data.free_model_daily_requests {used, limit, remaining}.
        """

        if not self.quota_url or not self.has_credentials():
            return None

        response = await self._request(
            "GET",
            self.quota_url.replace("${base}", self.base_url),
            timeout=self.quota_timeout,
            headers={"Authorization": f"Bearer {self.api_key()}"}
        )

        if response.status_code != 200:
            raise self.classify_http_error(response)

        data = response.json().get("data") or {}
        quota = data.get("free_model_daily_requests")

        if not isinstance(quota, dict):
            return None

        self.last_quota = {
            "used": quota.get("used"),
            "limit": quota.get("limit"),
            "remaining": quota.get("remaining"),
            "at": time.time(),
        }

        return self.last_quota

    def _discovery_needed(self) -> bool:

        now = time.monotonic()

        if (
            self._discovered is not None
            and not self._discovery_stale
            and now - self._discovered_at < self.discovery_ttl
        ):
            return False

        if (
            self._discovery_failed_at
            and now - self._discovery_failed_at < self.discovery_retry
        ):
            return False

        return True

    async def _refresh_discovery(self) -> None:

        """
        Descoberta como task única de fundo: quem chama só aguarda
        (shield). Se o pedido desistir de esperar, a task segue e
        o resultado fica para o próximo pedido.
        """

        task = self._discovery_task
        loop = asyncio.get_running_loop()

        if task is None or task.done() or task.get_loop() is not loop:

            if not self._discovery_needed():
                return

            task = loop.create_task(
                self._run_discovery(),
                name=f"LLMDiscovery:{self.name}"
            )

            self._discovery_task = task

        await asyncio.shield(task)

    def _discovery_failed(
        self,
        reason: str
    ) -> None:

        self._discovery_failed_at = time.monotonic()
        self._discovery_error = mask_secrets(reason)[:200]

        logger.warning(
            f"LLM {self.name}: descoberta de modelos falhou "
            f"({self._discovery_error}); usando a lista configurada"
        )

    async def _run_discovery(self) -> None:

        try:

            all_free, models = await self._fetch_free_models()

        except asyncio.CancelledError:

            self._discovery_failed("cancelada")

            raise

        except Exception as error:

            self._discovery_failed(str(error))

            return

        if not all_free or not models:

            # Lista vazia/truncada não é cache válido.
            self._discovery_failed(
                f"lista sem modelos grátis utilizáveis "
                f"({len(all_free)} grátis, {len(models)} após filtros)"
            )

            return

        self._discovered = models
        self._discovered_set = all_free
        self._discovered_at = time.monotonic()
        self._discovery_stale = False
        self._discovery_failed_at = 0.0
        self._discovery_error = None

        logger.info(
            f"LLM {self.name}: {len(models)} modelo(s) grátis "
            f"selecionados ({len(all_free)} na lista): {models}"
        )

    async def _fetch_free_models(self) -> tuple[set[str], list[str]]:

        headers = {}
        key = self.api_key()

        if key:
            headers["Authorization"] = f"Bearer {key}"

        url = self.discovery_url or "${base}/models"

        response = await self._request(
            "GET",
            url.replace("${base}", self.base_url),
            timeout=self.discovery_timeout,
            headers=headers
        )

        if response.status_code != 200:
            raise self.classify_http_error(response)

        data = response.json().get("data") or []

        all_free: set[str] = set()
        candidates = []

        for position, item in enumerate(data):

            model_id = str(item.get("id") or "")

            if not model_id:
                continue

            lowered = model_id.lower()

            if self.discovery_free_only and not self._is_free(item):
                continue

            all_free.add(model_id)

            if any(pattern in lowered for pattern in self.discovery_exclude):
                continue

            if not self._is_text_model(item):
                continue

            if not self._expires_late_enough(item):
                continue

            context = int(item.get("context_length") or 0)

            if context and context < self.discovery_min_context:
                continue

            rank = len(self.discovery_prefer)

            for index, pattern in enumerate(self.discovery_prefer):

                if pattern in lowered:
                    rank = index
                    break

            candidates.append((rank, position, model_id))

        candidates.sort()

        return all_free, [
            model_id
            for _, _, model_id in candidates[:self.discovery_max_models]
        ]

    def _expires_late_enough(
        self,
        item: dict
    ) -> bool:

        value = item.get("expiration_date")

        if not value:
            return True

        try:

            when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))

            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)

        except ValueError:
            return True

        remaining = (when - datetime.now(timezone.utc)).total_seconds()

        return remaining > self.discovery_min_expiration_days * 86400

    @staticmethod
    def _is_free(item: dict) -> bool:

        if str(item.get("id", "")).endswith(":free"):
            return True

        pricing = item.get("pricing") or {}

        try:

            return (
                float(pricing.get("prompt", 1)) == 0
                and float(pricing.get("completion", 1)) == 0
                and float(pricing.get("request", 0) or 0) == 0
            )

        except (TypeError, ValueError):
            return False

    @staticmethod
    def _is_text_model(item: dict) -> bool:

        architecture = item.get("architecture") or {}

        inputs = architecture.get("input_modalities")
        outputs = architecture.get("output_modalities")

        if inputs is not None and "text" not in inputs:
            return False

        if outputs is not None and "text" not in outputs:
            return False

        return True

    def status(self) -> dict:

        status = super().status()

        if self.discovery_enabled:

            status["discovery"] = {
                "models": self._discovered,
                "age_seconds": (
                    int(time.monotonic() - self._discovered_at)
                    if self._discovered is not None
                    else None
                ),
                "last_error": self._discovery_error,
            }

        if self.last_quota is not None:
            status["provider_quota"] = self.last_quota

        return status

    # ---------------------------------------------------------
    # Chat completions
    # ---------------------------------------------------------

    def _chat_request(
        self,
        model: str,
        messages: list[dict],
        max_tokens: int | None,
        purpose: str,
        stream: bool
    ) -> tuple[dict, bytes]:

        payload = {
            "model": model,
            "messages": self.prepare_messages(messages, purpose=purpose),
            "temperature": self.temperature,
            "stream": stream,
        }

        max_tokens = self.effective_max_tokens(max_tokens)

        if max_tokens:
            payload["max_tokens"] = int(max_tokens)

        payload.update(self.model_extra_body(model))

        headers = {
            "Content-Type": "application/json",
            **self.extra_headers,
        }

        key = self.api_key()

        if key:
            headers["Authorization"] = f"Bearer {key}"

        return headers, json.dumps(payload).encode("utf-8")

    async def stream(
        self,
        model: str,
        messages: list[dict],
        max_tokens: int | None,
        timeout: float,
        meta: dict,
        daily_reset_in: float | None = None,
        purpose: str = "chat"
    ):

        """
        Chat completions com stream: true (SSE). Só delta.content vira
        texto; raciocínio (delta.reasoning*) é contado e descartado.
        """

        headers, content = self._chat_request(
            model, messages, max_tokens, purpose, stream=True
        )

        meta.setdefault("reasoning_chunks", 0)

        # Servidor que ignora stream: true e manda o JSON inteiro.
        plain: list[str] = []
        sse = False

        async with contextlib.aclosing(
            self._stream_lines(
                "POST",
                f"{self.base_url}/chat/completions",
                timeout=timeout,
                daily_reset_in=daily_reset_in,
                headers=headers,
                content=content
            )
        ) as lines:

            async for line in lines:

                if not line.strip().startswith("data:"):

                    if not sse and len(plain) < 2000:
                        plain.append(line)

                    continue

                sse = True
                line = line.strip()
                data = line[5:].strip()

                if data == "[DONE]":
                    break

                try:
                    chunk = json.loads(data)

                except ValueError as error:

                    raise ProviderError(
                        ERR_BAD_RESPONSE,
                        "JSON inválido no stream",
                        status=200
                    ) from error

                if not isinstance(chunk, dict):
                    continue

                if chunk.get("error") and not chunk.get("choices"):

                    raise ProviderError(
                        ERR_BAD_RESPONSE,
                        f"erro no stream: {str(chunk['error'])[:200]}",
                        status=200
                    )

                if chunk.get("model"):
                    meta["model"] = str(chunk["model"])

                usage = chunk.get("usage") or (
                    chunk.get("x_groq") or {}
                ).get("usage")

                if isinstance(usage, dict):
                    meta["prompt_tokens"] = usage.get("prompt_tokens")
                    meta["completion_tokens"] = usage.get("completion_tokens")
                    meta["total_tokens"] = usage.get("total_tokens")

                for choice in chunk.get("choices") or []:

                    delta = choice.get("delta") or {}

                    if delta.get("reasoning") or delta.get("reasoning_content"):
                        meta["reasoning_chunks"] += 1

                    if choice.get("finish_reason"):
                        meta["finish_reason"] = choice["finish_reason"]

                    text = delta.get("content")

                    if isinstance(text, str) and text:
                        yield text

        if not sse and "".join(plain).strip():

            try:
                data = json.loads("\n".join(plain))

            except ValueError as error:

                raise ProviderError(
                    ERR_BAD_RESPONSE,
                    "resposta sem stream e sem JSON válido",
                    status=200
                ) from error

            response = self._parse_completion(data, model)

            meta.update(
                model=response.model,
                prompt_tokens=response.prompt_tokens,
                completion_tokens=response.completion_tokens,
                total_tokens=response.total_tokens,
            )

            yield response.text

    async def complete(
        self,
        model: str,
        messages: list[dict],
        max_tokens: int | None,
        timeout: float,
        daily_reset_in: float | None = None,
        purpose: str = "chat"
    ) -> ProviderResponse:

        headers, content = self._chat_request(
            model, messages, max_tokens, purpose, stream=False
        )

        response = await self._request(
            "POST",
            f"{self.base_url}/chat/completions",
            timeout=timeout,
            headers=headers,
            content=content
        )

        if response.status_code != 200:
            raise self.classify_http_error(
                response,
                daily_reset_in=daily_reset_in
            )

        try:

            data = response.json()

        except ValueError as error:

            raise ProviderError(
                ERR_BAD_RESPONSE,
                "JSON inválido na resposta",
                status=200
            ) from error

        return self._parse_completion(data, model)

    def _parse_completion(
        self,
        data,
        model: str
    ) -> ProviderResponse:

        # Alguns gateways devolvem 200 com {"error": {...}}.
        if isinstance(data, dict) and data.get("error") and not data.get("choices"):

            error = data["error"]
            code = error.get("code") if isinstance(error, dict) else None

            raise ProviderError(
                ERR_BAD_RESPONSE,
                f"erro no corpo: {str(error)[:200]}",
                status=code if isinstance(code, int) else 200
            )

        try:

            choice = data["choices"][0]
            message = choice["message"]

        except (KeyError, IndexError, TypeError) as error:

            raise ProviderError(
                ERR_BAD_RESPONSE,
                f"resposta sem choices: {str(data)[:200]}",
                status=200
            ) from error

        text = clean_text(message.get("content"))

        if not text:

            reasoning = bool(
                message.get("reasoning")
                or message.get("reasoning_content")
            )

            raise ProviderError(
                ERR_BAD_RESPONSE,
                f"resposta vazia (sem content; finish_reason="
                f"{choice.get('finish_reason')}, raciocínio={reasoning})",
                status=200
            )

        usage = data.get("usage") or {}

        return ProviderResponse(
            text=text,
            model=str(data.get("model") or model),
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            total_tokens=usage.get("total_tokens"),
        )
