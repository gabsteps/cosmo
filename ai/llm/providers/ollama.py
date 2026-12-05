"""
Provider do Ollama local (API nativa /api/chat).

Pensado para a camada degradada: prompt compacto, poucos tokens
e timeout curto (configurados em llm.providers[]).
"""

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

    async def complete(
        self,
        model: str,
        messages: list[dict],
        max_tokens: int | None,
        timeout: float,
        daily_reset_in: float | None = None,
        purpose: str = "chat"
    ) -> ProviderResponse:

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
            "stream": False,
            "options": options,
        }

        if self.keep_alive is not None:
            payload["keep_alive"] = self.keep_alive

        payload.update(self.model_extra_body(model))

        response = await self._request(
            "POST",
            f"{self.base_url}/api/chat",
            timeout=timeout,
            headers={"Content-Type": "application/json"},
            content=json.dumps(payload).encode("utf-8")
        )

        if response.status_code != 200:

            error = self.classify_http_error(response)

            # O Ollama devolve 404 "model ... not found" (precisa de pull).
            if response.status_code == 404:
                error.kind = ERR_MODEL_GONE

            raise error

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
