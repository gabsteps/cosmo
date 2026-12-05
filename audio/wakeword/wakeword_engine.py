import json
import math
import struct
import unicodedata

from vosk import Model
from vosk import KaldiRecognizer

from cosmo.core.config.settings_manager import (
    config
)


class WakewordEngine:

    def __init__(
        self
    ):

        self.model_path = (
            "cosmo/models/vosk/vosk-model-small-pt-0.3"
        )

        self.model = Model(
            self.model_path
        )

        self.sample_rate = config.get(
            "audio",
            "sample_rate"
        )

        self.wake_words = tuple(
            self._normalize(word)
            for word in config.get(
                "wakeword",
                "words"
            )
        )

        self.energy_threshold = (
            config.get(
                "wakeword",
                "energy_threshold"
            )
            or 250
        )

        self.silence_grace_chunks = (
            config.get(
                "wakeword",
                "silence_grace_chunks"
            )
            or 8
        )

        self.require_final_result = (
            config.get(
                "wakeword",
                "require_final_result"
            )
            is True
        )

        self.recognizer = None
        self._silence_grace_remaining = 0

        # Último resultado relevante do Vosk (detecção ou resultado
        # final), para os logs de calibração: (texto, é_final).
        self._last_result = None

        self.reset()

    def reset(
        self
    ) -> None:

        self.recognizer = KaldiRecognizer(
            self.model,
            self.sample_rate
        )

        self._silence_grace_remaining = 0

        self._last_result = None

    def take_last_result(
        self
    ) -> tuple[str, bool] | None:

        """
        (texto do Vosk, é_final) do último process_audio que
        detectou a wake word ou fechou um resultado final; None se
        não houve. Limpa ao ler.
        """

        result = self._last_result

        self._last_result = None

        return result

    def process_audio(
        self,
        audio_data: bytes,
        rms: float | None = None,
        energy_threshold: float | None = None
    ) -> str | None:

        """
        rms: energia já calculada pelo serviço de microfone
        (sobre o áudio filtrado pelo passa-alta). Sem ela, calcula
        sobre audio_data.

        energy_threshold: limiar efetivo (ex.: adaptativo); sem
        ele, usa wakeword.energy_threshold.
        """

        if not audio_data:
            return None

        if rms is None:

            rms = self._calculate_rms(
                audio_data
            )

        if energy_threshold is None:

            energy_threshold = self.energy_threshold

        if rms >= energy_threshold:

            self._silence_grace_remaining = (
                self.silence_grace_chunks
            )

        elif self._silence_grace_remaining > 0:

            self._silence_grace_remaining -= 1

        else:

            return None

        if self.recognizer.AcceptWaveform(
            audio_data
        ):

            result = json.loads(
                self.recognizer.Result()
            )

            text = result.get(
                "text",
                ""
            )

            self._last_result = (
                text,
                True
            )

            detected_word = self._detect_word_from_text(
                text
            )

            # Sem reset aqui: o WakewordManager reinicia o
            # recognizer ao se reinscrever no microfone.
            return detected_word

        if self.require_final_result:

            return None

        partial = json.loads(
            self.recognizer.PartialResult()
        )

        text = partial.get(
            "partial",
            ""
        )

        detected_word = self._detect_word_from_text(
            text
        )

        if detected_word:

            self._last_result = (
                text,
                False
            )

        return detected_word

    def _detect_word_from_text(
        self,
        text: str
    ) -> str | None:

        normalized_text = self._normalize(
            text
        )

        if not normalized_text:
            return None

        words = normalized_text.split()

        for wake_word in self.wake_words:

            if wake_word in words:
                return wake_word

        return None

    def _calculate_rms(
        self,
        audio_data: bytes
    ) -> float:

        sample_count = len(
            audio_data
        ) // 2

        if sample_count <= 0:
            return 0.0

        samples = struct.unpack(
            f"<{sample_count}h",
            audio_data
        )

        square_sum = sum(
            sample * sample
            for sample in samples
        )

        return math.sqrt(
            square_sum / sample_count
        )

    def _normalize(
        self,
        text: str
    ) -> str:

        text = text.lower().strip()

        text = unicodedata.normalize(
            "NFD",
            text
        )

        return "".join(
            char
            for char in text
            if unicodedata.category(char) != "Mn"
        )


wakeword_engine = WakewordEngine()