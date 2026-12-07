"""
STT na nuvem (F4.2): Groq Whisper (whisper-large-v3-turbo, tier
grátis) como transcrição principal. O Vosk local é a reserva: quem
chama (stt_engine) cai nele em qualquer GroqSTTError (sem chave,
teto diário, 429, timeout curto, rede, erro HTTP).

- O áudio vai como WAV 16 kHz mono (o próprio arquivo da captura).
- Uso contado no orçamento diário do roteador de LLM (llm_budget),
  como provider "groq_stt": requests = chamadas, tokens = segundos
  de áudio cobrados (o Groq cobra no mínimo 10 s por chamada).
- Depois de 429/rede/timeout, fica um tempo sem tentar (cooldown):
  sem rede, cada fala não espera o timeout antes do Vosk.
- Segmentos que o Whisper marca como silêncio e as alucinações
  clássicas em PT ("Legendas pela comunidade Amara.org") viram
  texto vazio.
"""

import asyncio
import json
import math
import os
import re
import time
import unicodedata

import httpx

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)


BUDGET_PROVIDER = "groq_stt"

BUDGET_PURPOSE = "stt"

# O Groq cobra no mínimo 10 s de áudio por chamada.
MIN_BILLED_SECONDS = 10

DEFAULTS = {
    "base_url": "https://api.groq.com/openai/v1",
    "api_key_env": "GROQ_API_KEY",
    "model": "whisper-large-v3-turbo",
    "language": "pt",
    "timeout_seconds": 3.0,
    "timeout_per_audio_second": 0.05,
    "daily_requests": 1800,
    "daily_audio_seconds": 25000,
    "reset_timezone": "UTC",
    "rate_limit_cooldown_seconds": 60,
    "max_cooldown_seconds": 3600,
    "failure_cooldown_seconds": 30,
    "failure_max_cooldown_seconds": 300,
    "no_speech_prob": 0.6,
    "min_avg_logprob": -1.0,
    # Trechos que, em qualquer lugar do texto, denunciam a alucinação.
    "hallucinations": [
        "amara org",
        "legendado por",
        "inscreva se no canal",
    ],
    # Alucinações clássicas do Whisper no ruído, descartadas só quando
    # são a fala inteira ("Aplausos."): dentro de uma frase real valem.
    "hallucinations_exact": [
        "aplausos",
        "legendas pela comunidade",
        "obrigado por assistir",
        "obrigada por assistir",
    ],
}


def _normalize(text: str) -> str:

    text = unicodedata.normalize(
        "NFD",
        (text or "").lower()
    )

    text = "".join(
        char
        for char in text
        if unicodedata.category(char) != "Mn"
    )

    return re.sub(r"[^a-z0-9]+", " ", text).strip()


class GroqSTTError(Exception):

    """Falha do STT na nuvem: o motivo vai para o log do fallback."""


class GroqSTT:

    def __init__(
        self,
        cfg: dict | None = None,
        provider: str | None = None,
        budget=None,
        clock=time.monotonic
    ):

        if cfg is None:
            cfg = config.get("stt", "groq", default={}) or {}

        if provider is None:
            provider = config.get("stt", "provider", default="groq")

        self.cfg = {**DEFAULTS, **cfg}

        # stt.provider: groq (Groq com o Vosk de reserva) ou vosk.
        self.enabled = (
            str(provider or "").strip().lower() == "groq"
            and self.cfg.get("enabled", True) is not False
        )

        self.clock = clock

        self._budget = budget

        self._budget_registered = None

        self._client = None

        self._client_loop = None

        # Sem tentar o Groq até este instante (clock).
        self._cooldown_until = 0.0

        self._cooldown_reason = ""

        self._consecutive_failures = 0

        self._hallucinations = tuple(
            _normalize(item)
            for item in self.cfg.get("hallucinations") or ()
            if _normalize(item)
        )

        self._hallucinations_exact = frozenset(
            _normalize(item)
            for item in self.cfg.get("hallucinations_exact") or ()
            if _normalize(item)
        )

    # ---------------------------------------------------------

    @property
    def model(self) -> str:

        return str(self.cfg["model"])

    def api_key(self) -> str:

        return os.environ.get(
            str(self.cfg["api_key_env"]),
            ""
        ).strip()

    def budget(self):

        if self._budget is None:

            try:

                from cosmo.ai.llm.router import get_llm_router

                self._budget = get_llm_router().budget

            except Exception as error:

                logger.warning(
                    f"STT Groq: orçamento do roteador indisponível "
                    f"({error!r}); usando um contador próprio"
                )

                from cosmo.ai.llm.budget import LLMBudget

                self._budget = LLMBudget(
                    config.get("llm", "budget", default={}) or {}
                )

        if self._budget_registered is not self._budget:

            self._budget.register_provider(
                BUDGET_PROVIDER,
                reset_timezone=self.cfg["reset_timezone"],
                limits={},
                model_limits={
                    self.model: {
                        "daily_requests": int(self.cfg["daily_requests"]),
                        "daily_tokens": int(self.cfg["daily_audio_seconds"]),
                    }
                }
            )

            self._budget_registered = self._budget

        return self._budget

    def unavailable_reason(self) -> str | None:

        """None se pode tentar o Groq agora; senão o motivo."""

        if not self.enabled:
            return "desligado (stt.provider)"

        if not self.api_key():
            return f"sem {self.cfg['api_key_env']}"

        remaining = self._cooldown_until - self.clock()

        if remaining > 0:
            return (
                f"em pausa por mais {remaining:.0f}s "
                f"({self._cooldown_reason})"
            )

        try:

            reason = self.budget().check(
                BUDGET_PROVIDER,
                self.model,
                BUDGET_PURPOSE
            )

        except Exception as error:

            logger.warning(
                f"STT Groq: falha ao consultar o orçamento: {error!r}"
            )

            reason = None

        return reason

    # ---------------------------------------------------------

    def _client_for_loop(self) -> httpx.AsyncClient:

        # Cliente persistente (conexão TLS aquecida); um por event
        # loop (os testes rodam vários asyncio.run).
        loop = asyncio.get_running_loop()

        if self._client is None or self._client_loop is not loop:

            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, connect=5.0)
            )

            self._client_loop = loop

        return self._client

    async def aclose(self) -> None:

        if self._client is not None:

            try:
                await self._client.aclose()

            except Exception:
                pass

        self._client = None
        self._client_loop = None

    def _set_cooldown(
        self,
        seconds: float,
        reason: str
    ) -> None:

        seconds = min(
            float(self.cfg["max_cooldown_seconds"]),
            max(1.0, float(seconds))
        )

        self._cooldown_until = self.clock() + seconds

        self._cooldown_reason = reason

        logger.info(
            f"STT Groq em pausa por {seconds:.0f}s ({reason}); "
            f"usando o Vosk"
        )

    def _network_failure(
        self,
        reason: str
    ) -> None:

        self._consecutive_failures += 1

        seconds = min(
            float(self.cfg["failure_max_cooldown_seconds"]),
            float(self.cfg["failure_cooldown_seconds"])
            * 2 ** (self._consecutive_failures - 1)
        )

        self._set_cooldown(
            seconds,
            reason
        )

    def _record(
        self,
        audio_seconds: float
    ) -> None:

        try:

            self.budget().record(
                BUDGET_PROVIDER,
                self.model,
                BUDGET_PURPOSE,
                tokens=max(
                    MIN_BILLED_SECONDS,
                    math.ceil(audio_seconds)
                )
            )

        except Exception as error:

            logger.warning(
                f"STT Groq: falha ao registrar o uso: {error!r}"
            )

    # ---------------------------------------------------------

    async def transcribe(
        self,
        wav_bytes: bytes,
        audio_seconds: float
    ) -> str:

        """
        Texto transcrito (pode ser vazio). GroqSTTError em qualquer
        falha (quem chama usa o Vosk).
        """

        reason = self.unavailable_reason()

        if reason is not None:
            raise GroqSTTError(reason)

        timeout = (
            float(self.cfg["timeout_seconds"])
            + float(self.cfg["timeout_per_audio_second"]) * audio_seconds
        )

        url = str(self.cfg["base_url"]).rstrip("/") + "/audio/transcriptions"

        data = {
            "model": self.model,
            "language": str(self.cfg["language"]),
            "response_format": "verbose_json",
            "temperature": "0",
        }

        if self.cfg.get("prompt"):
            data["prompt"] = str(self.cfg["prompt"])

        started_at = time.perf_counter()

        try:

            response = await asyncio.wait_for(
                self._client_for_loop().post(
                    url,
                    headers={
                        "Authorization": f"Bearer {self.api_key()}"
                    },
                    data=data,
                    files={
                        "file": ("audio.wav", wav_bytes, "audio/wav")
                    }
                ),
                timeout=timeout
            )

        except asyncio.TimeoutError:

            self._network_failure("timeout")

            raise GroqSTTError(
                f"timeout de {timeout:.1f}s"
            ) from None

        except httpx.HTTPError as error:

            self._network_failure(
                f"rede: {type(error).__name__}"
            )

            raise GroqSTTError(
                f"rede: {type(error).__name__}"
            ) from None

        elapsed = time.perf_counter() - started_at

        status = response.status_code

        if status == 429:

            from cosmo.ai.llm.providers.base import parse_retry_after

            retry_after = parse_retry_after(
                response.headers,
                response.text
            )

            self._set_cooldown(
                retry_after or float(self.cfg["rate_limit_cooldown_seconds"]),
                "429"
            )

            raise GroqSTTError("429 (limite do Groq)")

        # Chegou ao servidor: conta no orçamento.
        self._record(audio_seconds)

        if status in (401, 403):

            self._set_cooldown(
                float(self.cfg["max_cooldown_seconds"]),
                f"HTTP {status} (chave?)"
            )

            raise GroqSTTError(f"HTTP {status}")

        if status >= 500:

            self._network_failure(f"HTTP {status}")

            raise GroqSTTError(f"HTTP {status}")

        if status != 200:

            raise GroqSTTError(
                f"HTTP {status}: {response.text[:120]!r}"
            )

        try:

            payload = response.json()

        except (json.JSONDecodeError, ValueError):

            raise GroqSTTError("resposta não é JSON") from None

        self._consecutive_failures = 0

        try:

            text = self._clean(payload)

        except Exception as error:

            raise GroqSTTError(
                f"resposta inesperada ({type(error).__name__})"
            ) from None

        logger.info(
            f"STT Groq: {elapsed:.2f}s (áudio {audio_seconds:.1f}s, "
            f"{len(wav_bytes) // 1024} KB, {self.model})"
        )

        return text

    def _clean(
        self,
        payload: dict
    ) -> str:

        """
        Texto sem os segmentos que o próprio Whisper marca como
        silêncio (no_speech_prob alto E avg_logprob baixo, a regra
        do Whisper) e sem alucinações conhecidas.
        """

        segments = payload.get("segments")

        if isinstance(segments, list) and segments:

            kept = []

            for segment in segments:

                no_speech = float(segment.get("no_speech_prob") or 0.0)
                avg_logprob = float(segment.get("avg_logprob") or 0.0)

                if (
                    no_speech >= float(self.cfg["no_speech_prob"])
                    and avg_logprob <= float(self.cfg["min_avg_logprob"])
                ):

                    logger.info(
                        f"STT Groq: segmento descartado como silêncio "
                        f"(no_speech {no_speech:.2f}, logprob "
                        f"{avg_logprob:.2f}): {segment.get('text')!r}"
                    )

                    continue

                kept.append(
                    str(segment.get("text") or "").strip()
                )

            text = " ".join(item for item in kept if item)

        else:

            text = str(payload.get("text") or "")

        text = re.sub(r"\s+", " ", text).strip()

        normalized = _normalize(text)

        # Eco do prompt no silêncio (o Whisper devolve o contexto).
        prompt = _normalize(str(self.cfg.get("prompt") or ""))

        if prompt and normalized == prompt:

            logger.info(
                f"STT Groq: eco do prompt descartado: {text!r}"
            )

            return ""

        if normalized in self._hallucinations_exact:

            logger.info(
                f"STT Groq: alucinação descartada: {text!r}"
            )

            return ""

        for phrase in self._hallucinations:

            if phrase in normalized:

                logger.info(
                    f"STT Groq: alucinação descartada: {text!r}"
                )

                return ""

        return text


groq_stt = GroqSTT()
