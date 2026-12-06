"""
Provider do Ollama local (API nativa /api/chat).

Pensado para a camada degradada: prompt compacto, poucos tokens
e timeout curto (configurados em llm.providers[]).
"""

import contextlib
import json

from cosmo.core.logger.logger_manager import logger

from cosmo.ai.llm.providers.base import (
    BaseProvider,
    clean_text,
)

from cosmo.ai.llm.types import (
    ERR_BAD_RESPONSE,
    ERR_MODEL_GONE,
    ProviderError,
    ProviderResponse,
)


class OllamaProvider(BaseProvider):

    type_name = "ollama"

    default_requires_key = False

    def __init__(
        self,
        cfg: dict,
        defaults: dict | None = None
    ):

        cfg = dict(cfg)
        cfg.setdefault("local", True)
        cfg.setdefault("base_url", "http://127.0.0.1:11434")

        super().__init__(cfg, defaults)

        self.keep_alive = cfg.get("keep_alive")
        self.num_ctx = cfg.get("num_ctx")
        self.preload = bool(cfg.get("preload", False))

    async def warmup(self) -> None:

        # Carrega o modelo na RAM (opcional: custa memória).
        if not self.preload or not self.model_names:
            return

        payload = {
            "model": self.model_names[0],
            "prompt": "",
            "stream": False,
        }

        if self.keep_alive is not None:
            payload["keep_alive"] = self.keep_alive

        try:

            await self._request(
                "POST",
                f"{self.base_url}/api/generate",
                timeout=max(self.timeout, 30.0),
                content=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"}
            )

            logger.info(
                f"LLM {self.name}: modelo {self.model_names[0]} pré-carregado"
            )

        except Exception as error:

            logger.info(
                f"LLM {self.name}: pré-carga do modelo falhou: {error}"
            )

    def _chat_payload(
        self,
        model: str,
        messages: list[dict],
        max_tokens: int | None,
        purpose: str,
        stream: bool
    ) -> bytes:

        options = {
            "temperature": self.temperature,
        }

        max_tokens = self.effective_max_tokens(max_tokens)

        if max_tokens:
            options["num_predict"] = int(max_tokens)

        if self.num_ctx:
            options["num_ctx"] = int(self.num_ctx)

        payload = {
            "model": model,
            "messages": self.prepare_messages(messages, purpose=purpose),
            "stream": stream,
            "options": options,
        }

        if self.keep_alive is not None:
            payload["keep_alive"] = self.keep_alive

        payload.update(self.model_extra_body(model))

        return json.dumps(payload).encode("utf-8")

    def classify_http_error(
        self,
        response,
        daily_reset_in: float | None = None
    ) -> ProviderError:

        error = super().classify_http_error(response, daily_reset_in)

        # O Ollama devolve 404 "model ... not found" (precisa de pull).
        if response.status_code == 404:
            error.kind = ERR_MODEL_GONE

        return error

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

        """/api/chat com stream: true (uma linha JSON por pedaço)."""

        async with contextlib.aclosing(
            self._stream_lines(
                "POST",
                f"{self.base_url}/api/chat",
                timeout=timeout,
                headers={"Content-Type": "application/json"},
                content=self._chat_payload(
                    model, messages, max_tokens, purpose, stream=True
                )
            )
        ) as lines:

            async for line in lines:

                line = line.strip()

                if not line:
                    continue

                try:
                    chunk = json.loads(line)

                except ValueError as error:

                    raise ProviderError(
                        ERR_BAD_RESPONSE,
                        "JSON inválido no stream do Ollama",
                        status=200
                    ) from error

                if chunk.get("error"):

                    raise ProviderError(
                        ERR_BAD_RESPONSE,
                        f"erro no stream do Ollama: {str(chunk['error'])[:200]}",
                        status=200
                    )

                if chunk.get("model"):
                    meta["model"] = str(chunk["model"])

                text = (chunk.get("message") or {}).get("content")

                if isinstance(text, str) and text:
                    yield text

                if chunk.get("done"):

                    prompt_tokens = chunk.get("prompt_eval_count")
                    completion_tokens = chunk.get("eval_count")

                    meta["prompt_tokens"] = prompt_tokens
                    meta["completion_tokens"] = completion_tokens

                    if prompt_tokens is not None or completion_tokens is not None:
                        meta["total_tokens"] = (
                            (prompt_tokens or 0) + (completion_tokens or 0)
                        )

                    break

    async def complete(
        self,
        model: str,
        messages: list[dict],
        max_tokens: int | None,
        timeout: float,
        daily_reset_in: float | None = None,
        purpose: str = "chat"
    ) -> ProviderResponse:

        response = await self._request(
            "POST",
            f"{self.base_url}/api/chat",
            timeout=timeout,
            headers={"Content-Type": "application/json"},
            content=self._chat_payload(
                model, messages, max_tokens, purpose, stream=False
            )
        )

        if response.status_code != 200:
            raise self.classify_http_error(response)

        try:

            data = response.json()

        except ValueError as error:

            raise ProviderError(
                ERR_BAD_RESPONSE,
                "JSON inválido na resposta do Ollama",
                status=200
            ) from error

        text = clean_text(
            (data.get("message") or {}).get("content")
        )

        if not text:

            raise ProviderError(
                ERR_BAD_RESPONSE,
                "resposta vazia do Ollama",
                status=200
            )

        prompt_tokens = data.get("prompt_eval_count")
        completion_tokens = data.get("eval_count")

        total = None

        if prompt_tokens is not None or completion_tokens is not None:
            total = (prompt_tokens or 0) + (completion_tokens or 0)

        return ProviderResponse(
            text=text,
            model=str(data.get("model") or model),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total,
        )
