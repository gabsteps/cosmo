# cosmo/cognition/memory/memory_filter.py

"""
Filtro de memória: validação estrutural do que vai ser guardado (texto
vazio, curto demais ou ruído do STT). Não há filtro de dados sensíveis
(decisão do Gabriel, 2026-12-06): a tabela memory_blocked_terms continua
no banco, mas não é mais usada.
"""

import unicodedata

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.data.database.repositories.memory_filter_repository import (
    memory_filter_repository
)


class MemoryFilter:

    FALLBACK_NOISE_MARKERS = (
        "ha",
        "hum",
        "e e",
        "nao sei",
        "sei la",
        "deixa",
        "esquece",
        "cancelar",
    )

    FALLBACK_MIN_CONTENT_LENGTH = 12

    def is_valid(
        self,
        memory: dict,
        min_length: int | None = None
    ) -> bool:

        """min_length: troca o mínimo do banco (aprendizado curto vale)."""

        content = memory.get(
            "content",
            ""
        ).strip()

        min_content_length = (
            self._get_min_content_length()
            if min_length is None
            else int(min_length)
        )

        if len(content) < min_content_length:
            return False

        normalized = self._normalize(
            content
        )

        if self._looks_like_stt_noise(
            normalized
        ):
            return False

        return True

    def _looks_like_stt_noise(
        self,
        text: str
    ) -> bool:

        return text.strip(" .,!?…") in self._get_noise_markers()

    def _get_noise_markers(
        self
    ) -> tuple[str, ...]:

        try:
            rows = memory_filter_repository.get_noise_markers()

            markers = tuple(
                self._normalize(row["marker"])
                for row in rows
            )

            if markers:
                return markers

        except Exception as error:
            logger.exception(
                f"Falha ao carregar marcadores de ruído de memória: {error}"
            )

        return self.FALLBACK_NOISE_MARKERS

    def _get_min_content_length(
        self
    ) -> int:

        try:
            value = memory_filter_repository.get_setting(
                "min_content_length",
                default=self.FALLBACK_MIN_CONTENT_LENGTH
            )

            return int(
                value
            )

        except Exception as error:
            logger.exception(
                f"Falha ao carregar min_content_length: {error}"
            )

            return self.FALLBACK_MIN_CONTENT_LENGTH

    def _normalize(
        self,
        text: str
    ) -> str:

        text = text.lower().strip()

        text = unicodedata.normalize(
            "NFD",
            text
        )

        text = "".join(
            char
            for char in text
            if unicodedata.category(char) != "Mn"
        )

        return text


memory_filter = MemoryFilter()
