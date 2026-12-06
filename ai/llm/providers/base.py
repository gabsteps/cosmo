"""
Base dos providers de LLM: configuração, cliente HTTP e
classificação de erros HTTP para o circuit breaker.

Nada aqui fixa modelo: tudo vem de llm.providers[] no settings.yaml.
"""

import asyncio
import email.utils
import math
import os
import re
import time

import httpx

from cosmo.ai.llm.prompt_sources import (
    resolve_system_prompt_source,
)

from cosmo.ai.llm.types import (
    ERR_AUTH,
    ERR_BAD_REQUEST,
    ERR_MODEL_GONE,
    ERR_MODERATION,
    ERR_NETWORK,
    ERR_PAYMENT,
    ERR_POLICY,
    ERR_RATE_LIMIT,
    ERR_SERVER,
    ERR_TIMEOUT,
    ProviderError,
    ProviderResponse,
)


_THINK_BLOCK = re.compile(
    r"<think>.*?</think>",
    re.DOTALL | re.IGNORECASE
)

_RETRY_DELAY = re.compile(
    r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"'
)

# Ex.: "2m59.56s", "7.66s", "1h2m3s", "250ms" (Groq x-ratelimit-reset-*).
_DURATION_PART = re.compile(
    r"(\d+(?:\.\d+)?)(ms|h|m|s)"
)

_ENV_REF = re.compile(
    r"\$\{(\w+)\}"
)

# 404 do OpenRouter quando a privacidade da conta bloqueia os grátis.
_POLICY_MARKERS = (
    "data policy",
    "privacy",
)

_MODEL_GONE_MARKERS = (
    "model_not_found",
    "model not found",
    "not a valid model",
    "does not exist",
    "decommissioned",
    "no endpoints found",
    "is not found",
    "not supported for generatecontent",
)

# 400 do Gemini para chave inválida.
_AUTH_MARKERS = (
    "api key not valid",
    "api_key_invalid",
    "invalid api key",
)

# 403 de moderação: erro do pedido, não da chave.
_MODERATION_MARKERS = (
    "flagged",
    "moderation",
)


def _model_entry(item) -> dict:

    if isinstance(item, str):
        return {"name": item}

    if isinstance(item, dict) and item.get("name"):
        return dict(item)

    raise ValueError(
        f"Modelo inválido na config do LLM: {item!r}"
    )


class BaseProvider:

    type_name = "base"

    # Providers locais não exigem chave.
    default_requires_key = True

    def __init__(
        self,
        cfg: dict,
        defaults: dict | None = None
    ):

        defaults = defaults or {}

        self.cfg = cfg
        self.name = cfg["name"]
        # base_url aceita ${VAR} (ex.: conta do Cloudflare).
        self.base_url_template = str(cfg.get("base_url", "")).rstrip("/")
        self.base_url_env = _ENV_REF.findall(self.base_url_template)
        self.api_key_env = cfg.get("api_key_env")
        self.requires_key = cfg.get(
            "requires_key",
            self.default_requires_key and bool(self.api_key_env)
        )

        self.local = bool(cfg.get("local", False))
        self.enabled = bool(cfg.get("enabled", True))

        self.timeout = float(cfg.get("timeout", 10))
        self.connect_timeout = float(cfg.get("connect_timeout", 4))
        self.temperature = cfg.get(
            "temperature",
            defaults.get("temperature", 0.4)
        )
        self.max_tokens = cfg.get("max_tokens")

        self.model_entries = [
            _model_entry(item)
            for item in (cfg.get("models") or [])
        ]

        self.max_models_per_request = int(
            cfg.get("max_models_per_request", 3)
        )

        self.rate_limit_scope = cfg.get(
            "rate_limit_scope",
            "model"
        )

        # Trechos do corpo de um 429 que indicam cota da conta
        # inteira (ex.: OpenRouter "free-models-per-day").
        self.provider_scope_markers = [
            str(marker).lower()
            for marker in (cfg.get("provider_scope_markers") or [])
        ]

        # Trechos de um 429 que indicam cota DIÁRIA esgotada: a
        # espera vai até o reset diário do provider (ex.: Gemini
        # "PerDay"), mesmo que o Retry-After seja curto.
        self.daily_quota_markers = [
            str(marker).lower()
            for marker in (cfg.get("daily_quota_markers") or [])
        ]

        self.extra_headers = dict(cfg.get("headers") or {})
        # extra_body do provider; models[].extra_body sobrepõe.
        self.extra_body = dict(cfg.get("extra_body") or {})

        # Privacidade: mensagens de system com estes prefixos não
        # são enviadas a este provider (ex.: "MEMÓRIAS RELEVANTES").
        self.drop_system_prefixes = [
            str(prefix)
            for prefix in (cfg.get("drop_system_prefixes") or [])
        ]

        # Prompt compacto (camada degradada / modelo pequeno).
        self.compact_prompt = bool(cfg.get("compact_prompt", False))
        # system_prompt_source: prompt gerado em runtime (ex.:
        # "persona_compact", da mesma persona da conversa); o
        # system_prompt fixo fica só como reserva.
        self.system_prompt_source = cfg.get("system_prompt_source")
        # Fontes por finalidade (ex.: uma futura "proactive" com prompt
        # curto próprio). Sem entrada para a finalidade:
        # usa system_prompt_source; para finalidades diferentes de chat
        # sem fonte própria, mantém o system original da mensagem.
        self.system_prompt_sources = {
            str(key): str(value)
            for key, value in (cfg.get("system_prompt_sources") or {}).items()
        }
        self.system_prompt = cfg.get("system_prompt")
        self.history_messages = int(cfg.get("history_messages", 2))

        # Privacidade: envia só os system + a última fala do usuário.
        self.drop_history = bool(cfg.get("drop_history", False))

        # Junta os system do início numa mensagem só (persona primeiro,
        # memórias depois). O endpoint OpenAI-compatível do Gemini usa
        # só o ÚLTIMO system: com as memórias num segundo system, a
        # persona sumia (teste real de 05/12: 83 tokens de prompt e
        # "sou um assistente virtual").
        self.merge_system_messages = bool(
            cfg.get("merge_system_messages", True)
        )

        self._http = None
        self._http_loop = None

    # ---------------------------------------------------------
    # Configuração
    # ---------------------------------------------------------

    @property
    def model_names(self) -> list[str]:

        return [
            entry["name"]
            for entry in self.model_entries
        ]

    def model_limits(
        self,
        model: str
    ) -> dict:

        for entry in self.model_entries:

            if entry["name"] == model:
                return entry

        return {}

    @property
    def base_url(self) -> str:

        return _ENV_REF.sub(
            lambda match: os.environ.get(match.group(1), "").strip(),
            self.base_url_template
        )

    def model_extra_body(
        self,
        model: str
    ) -> dict:

        body = dict(self.extra_body)
        body.update(self.model_limits(model).get("extra_body") or {})

        return body

    def missing_env(self) -> list[str]:

        names = list(self.base_url_env)

        if self.requires_key and self.api_key_env:
            names.append(self.api_key_env)

        return [
            name
            for name in names
            if not os.environ.get(name, "").strip()
        ]

    def api_key(self) -> str | None:

        if not self.api_key_env:
            return None

        value = os.environ.get(self.api_key_env, "").strip()

        return value or None

    def has_credentials(self) -> bool:

        return not self.missing_env()

    def on_model_gone(
        self,
        model: str
    ) -> None:

        return None

    async def candidate_models(self) -> list[str]:

        return list(self.model_names)

    async def warmup(self) -> None:

        return None

    def status(self) -> dict:

        return {
            "type": self.type_name,
            "local": self.local,
            "enabled": self.enabled,
            "base_url": self.base_url_template,
            "models": self.model_names,
            "has_credentials": self.has_credentials(),
        }

    # ---------------------------------------------------------
    # Prompt
    # ---------------------------------------------------------

    def prepare_messages(
        self,
        messages: list[dict],
        purpose: str = "chat"
    ) -> list[dict]:

        if self.drop_system_prefixes:

            messages = [
                message
                for message in messages
                if not (
                    message.get("role") == "system"
                    and str(message.get("content") or "").startswith(
                        tuple(self.drop_system_prefixes)
                    )
                )
            ]

        if self.drop_history:

            last_user = None

            for index in range(len(messages) - 1, -1, -1):

                if messages[index].get("role") == "user":
                    last_user = index
                    break

            messages = [
                message
                for index, message in enumerate(messages)
                if message.get("role") == "system" or index == last_user
            ]

        if not self.compact_prompt:
            return self._merge_leading_system(messages)

        dialog = [
            message
            for message in messages
            if message.get("role") in ("user", "assistant")
        ]

        if self.history_messages >= 0:
            dialog = dialog[-(self.history_messages + 1):]

        compact = []

        system_prompt = self._compact_system_prompt(purpose)

        if system_prompt:
            compact.append(
                {
                    "role": "system",
                    "content": str(system_prompt).strip()
                }
            )

        else:
            # Sem prompt próprio: mantém só o primeiro system.
            for message in messages:
                if message.get("role") == "system":
                    compact.append(message)
                    break

        compact.extend(dialog)

        return compact

    def _compact_system_prompt(
        self,
        purpose: str
    ) -> str | None:

        """
        System do prompt compacto para esta finalidade. None = manter
        o primeiro system da conversa (que já traz a tarefa certa).
        """

        source = self.system_prompt_sources.get(purpose)

        if source:
            return resolve_system_prompt_source(source)

        if purpose not in (None, "", "chat"):
            # Finalidade especial sem fonte própria: o compacto da
            # conversa faria a mensagem perder a tarefa.
            return None

        return (
            resolve_system_prompt_source(self.system_prompt_source)
            or self.system_prompt
        )

    def _merge_leading_system(
        self,
        messages: list[dict]
    ) -> list[dict]:

        if not self.merge_system_messages:
            return messages

        leading = 0

        while (
            leading < len(messages)
            and messages[leading].get("role") == "system"
        ):
            leading += 1

        if leading < 2:
            return messages

        content = "\n\n".join(
            str(message.get("content") or "").strip()
            for message in messages[:leading]
            if str(message.get("content") or "").strip()
        )

        return [{"role": "system", "content": content}] + list(
            messages[leading:]
        )

    def effective_max_tokens(
        self,
        requested: int | None
    ) -> int | None:

        if self.max_tokens is None:
            return requested

        if requested is None:
            return int(self.max_tokens)

        return min(int(requested), int(self.max_tokens))

    # ---------------------------------------------------------
    # HTTP
    # ---------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:

        loop = asyncio.get_running_loop()

        if (
            self._http is None
            or self._http_loop is not loop
            or self._http.is_closed
        ):

            self._http = httpx.AsyncClient(
                follow_redirects=False
            )
            self._http_loop = loop

        return self._http

    def _timeout(
        self,
        seconds: float
    ) -> httpx.Timeout:

        return httpx.Timeout(
            seconds,
            connect=min(seconds, self.connect_timeout)
        )

    async def _request(
        self,
        method: str,
        url: str,
        timeout: float,
        **kwargs
    ) -> httpx.Response:

        try:

            return await asyncio.wait_for(
                self._client().request(
                    method,
                    url,
                    timeout=self._timeout(timeout),
                    **kwargs
                ),
                timeout=timeout + 0.5
            )

        except (
            httpx.TimeoutException,
            httpx.TransportError,
            asyncio.TimeoutError,
            TimeoutError
        ) as error:

            raise transport_error(error, timeout) from error

    async def _stream_lines(
        self,
        method: str,
        url: str,
        timeout: float,
        daily_reset_in: float | None = None,
        **kwargs
    ):

        """
        Linhas de uma resposta em streaming (SSE ou NDJSON). O timeout
        de leitura vale entre pedaços; o tempo total fica com o roteador.
        """

        try:

            async with self._client().stream(
                method,
                url,
                timeout=self._timeout(timeout),
                **kwargs
            ) as response:

                if response.status_code != 200:

                    await response.aread()

                    raise self.classify_http_error(
                        response,
                        daily_reset_in=daily_reset_in
                    )

                async for line in response.aiter_lines():
                    yield line

        except (
            httpx.TimeoutException,
            httpx.TransportError,
            asyncio.TimeoutError,
            TimeoutError
        ) as error:

            raise transport_error(error, timeout) from error

    async def aclose(self) -> None:

        if self._http is not None and not self._http.is_closed:

            try:
                await self._http.aclose()

            except Exception:
                pass

        self._http = None

    # ---------------------------------------------------------
    # Erros
    # ---------------------------------------------------------

    def classify_http_error(
        self,
        response: httpx.Response,
        daily_reset_in: float | None = None
    ) -> ProviderError:

        status = response.status_code

        try:
            body = response.text or ""

        except Exception:
            body = ""

        body_lower = body.lower()
        snippet = body[:300].replace("\n", " ")

        if status == 429:

            retry_after = parse_retry_after(
                response.headers,
                body
            )

            scope = self.rate_limit_scope

            if any(
                marker in body_lower
                for marker in self.provider_scope_markers
            ):
                scope = "provider"

            if (
                daily_reset_in is not None
                and any(
                    marker in body_lower
                    for marker in self.daily_quota_markers
                )
            ):
                retry_after = max(retry_after or 0.0, daily_reset_in)

            return ProviderError(
                ERR_RATE_LIMIT,
                f"rate limit: {snippet}",
                status=status,
                retry_after=retry_after,
                rate_limit_scope=scope
            )

        if status == 403 and any(
            marker in body_lower
            for marker in _MODERATION_MARKERS
        ):

            # Sem o texto: pode conter a fala recusada.
            return ProviderError(
                ERR_MODERATION,
                "pedido recusado pela moderação",
                status=status
            )

        if status in (401, 403) or (
            status == 400
            and any(marker in body_lower for marker in _AUTH_MARKERS)
        ):

            return ProviderError(
                ERR_AUTH,
                f"acesso negado: {snippet}",
                status=status
            )

        if status == 402:

            return ProviderError(
                ERR_PAYMENT,
                f"sem crédito: {snippet}",
                status=status
            )

        if status == 404 and any(
            marker in body_lower
            for marker in _POLICY_MARKERS
        ):

            return ProviderError(
                ERR_POLICY,
                f"bloqueado pela política da conta: {snippet}",
                status=status
            )

        if status in (404, 410):

            return ProviderError(
                ERR_MODEL_GONE,
                f"modelo não encontrado: {snippet}",
                status=status
            )

        if status in (400, 422) and any(
            marker in body_lower
            for marker in _MODEL_GONE_MARKERS
        ):

            return ProviderError(
                ERR_MODEL_GONE,
                f"modelo indisponível: {snippet}",
                status=status
            )

        if status >= 500:

            return ProviderError(
                ERR_SERVER,
                f"erro do servidor: {snippet}",
                status=status
            )

        return ProviderError(
            ERR_BAD_REQUEST,
            f"requisição recusada: {snippet}",
            status=status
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

        raise NotImplementedError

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
        Texto em pedaços (F1.5). Padrão: resposta inteira de uma vez,
        para providers sem streaming. meta recebe model e tokens.
        """

        response = await self.complete(
            model,
            messages,
            max_tokens,
            timeout,
            daily_reset_in=daily_reset_in,
            purpose=purpose
        )

        meta.update(
            model=response.model,
            prompt_tokens=response.prompt_tokens,
            completion_tokens=response.completion_tokens,
            total_tokens=response.total_tokens,
        )

        yield response.text


def transport_error(
    error: Exception,
    timeout: float
) -> ProviderError:

    """Erro de rede/timeout do httpx -> ProviderError."""

    if isinstance(
        error,
        (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError)
    ):

        # Timeout ao conectar não chegou ao servidor; depois de
        # conectado, o pedido pode ter sido processado (conta).
        return ProviderError(
            ERR_TIMEOUT,
            f"timeout após {timeout:.1f}s ({type(error).__name__})",
            reached_server=not isinstance(
                error,
                (httpx.ConnectTimeout, httpx.PoolTimeout)
            )
        )

    return ProviderError(
        ERR_NETWORK,
        f"{type(error).__name__}: {error}",
        reached_server=isinstance(
            error,
            (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError)
        )
    )


class ThinkFilter:

    """
    Versão em streaming do clean_text: some com <think>...</think>
    (mesmo partido entre pedaços) e com </think> órfão.
    """

    OPEN = "<think>"
    CLOSE = "</think>"

    def __init__(self):

        self.buffer = ""
        self.inside = False
        self.dropped = 0

    def feed(
        self,
        chunk: str
    ) -> str:

        self.buffer += chunk or ""

        visible = []

        while self.buffer:

            lowered = self.buffer.lower()

            if self.inside:

                end = lowered.find(self.CLOSE)

                if end == -1:
                    # Guarda só o que pode ser o começo de "</think>".
                    keep = len(self.CLOSE) - 1
                    self.dropped += max(0, len(self.buffer) - keep)
                    self.buffer = self.buffer[-keep:]
                    break

                self.dropped += end
                self.buffer = self.buffer[end + len(self.CLOSE):]
                self.inside = False
                continue

            start = lowered.find(self.OPEN)
            orphan = lowered.find(self.CLOSE)

            if orphan != -1 and (start == -1 or orphan < start):
                visible.append(self.buffer[:orphan])
                self.buffer = self.buffer[orphan + len(self.CLOSE):]
                continue

            if start != -1:
                visible.append(self.buffer[:start])
                self.buffer = self.buffer[start + len(self.OPEN):]
                self.inside = True
                continue

            # Pode ser o começo de uma tag: segura o "<..." do fim.
            cut = self.buffer.rfind("<")

            if cut != -1 and len(self.buffer) - cut < len(self.CLOSE):
                visible.append(self.buffer[:cut])
                self.buffer = self.buffer[cut:]

            else:
                visible.append(self.buffer)
                self.buffer = ""

            break

        return "".join(visible)

    def flush(self) -> str:

        rest = "" if self.inside else self.buffer
        self.buffer = ""

        return rest


def clean_text(text) -> str:

    """
    Remove raciocínio que vaza no content: blocos <think>...</think>,
    tudo depois de um <think> sem fechamento e tudo antes de um
    </think> órfão. Pode sobrar vazio (o chamador trata como falha).
    """

    if not isinstance(text, str):
        return ""

    text = _THINK_BLOCK.sub("", text)

    lowered = text.lower()

    closing = lowered.rfind("</think>")

    if closing != -1:
        text = text[closing + len("</think>"):]
        lowered = text.lower()

    opening = lowered.find("<think>")

    if opening != -1:
        text = text[:opening]

    return text.strip()


def parse_retry_after(
    headers,
    body: str = ""
) -> float | None:

    """
    Retry-After (segundos ou data HTTP), retryDelay do Gemini
    no corpo, ou X-RateLimit-Reset (epoch em ms/s, OpenRouter).
    """

    value = headers.get("retry-after") if headers else None

    if value:

        value = value.strip()

        try:

            seconds = float(value)

            if math.isfinite(seconds):
                return max(0.0, seconds)

            return None

        except ValueError:
            pass

        try:

            when = email.utils.parsedate_to_datetime(value)

            return max(0.0, when.timestamp() - time.time())

        except (TypeError, ValueError, OverflowError):
            pass

    match = _RETRY_DELAY.search(body or "")

    if match:
        return float(match.group(1))

    for name in ("x-ratelimit-reset-requests", "x-ratelimit-reset-tokens"):

        duration = parse_duration(headers.get(name) if headers else None)

        if duration is not None:
            return duration

    reset = headers.get("x-ratelimit-reset") if headers else None

    if reset:

        try:

            reset_value = float(reset)

            if not math.isfinite(reset_value):
                return None

            if reset_value > 1e12:
                reset_value /= 1000.0

            if reset_value > 1e9:
                return max(0.0, reset_value - time.time())

        except ValueError:
            pass

    return None


def parse_duration(
    value
) -> float | None:

    if not value:
        return None

    value = str(value).strip()

    try:

        seconds = float(value)

        return max(0.0, seconds) if math.isfinite(seconds) else None

    except ValueError:
        pass

    parts = _DURATION_PART.findall(value)

    if not parts:
        return None

    factors = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}

    return sum(
        float(number) * factors[unit]
        for number, unit in parts
    )
