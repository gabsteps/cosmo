import json
import math
import struct
import unicodedata

from vosk import Model
from vosk import KaldiRecognizer

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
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

        # F4.3: gramática restrita (wake words + iscas + "[unk]") no
        # lugar do vocabulário completo: ~1/18 da CPU e o "cosmo" não
        # vira "gosma/no/bom". Iscas (grammar_decoys) são palavras
        # parecidas que nunca acordam: sem elas, "como"/"gosto" viram
        # "cosmo" (falso positivo).
        self.grammar_enabled = (
            config.get(
                "wakeword",
                "grammar",
                default=True
            )
            is not False
        )

        decoys = [
            str(word).lower().strip()
            for word in (
                config.get(
                    "wakeword",
                    "grammar_decoys",
                    default=None
                )
                or ()
            )
            if str(word).strip()
            and self._normalize(str(word)) not in self.wake_words
        ]

        self.grammar = list(
            dict.fromkeys(
                [
                    str(word).lower().strip()
                    for word in config.get(
                        "wakeword",
                        "words"
                    )
                ]
                + decoys
                + ["[unk]"]
            )
        )

        # Confiança mínima do Vosk na wake word (só no resultado
        # final, com a gramática). 0 = sem checagem.
        self.min_confidence = float(
            config.get(
                "wakeword",
                "min_confidence",
                default=0.0
            )
            or 0.0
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

        self.recognizer = self._new_recognizer()

        self._silence_grace_remaining = 0

        self._last_result = None

        # Áudio aceito sem resultado final ainda.
        self._pending_audio = False

    def _new_recognizer(
        self
    ):

        if self.grammar_enabled:

            try:

                recognizer = KaldiRecognizer(
                    self.model,
                    self.sample_rate,
                    json.dumps(
                        self.grammar,
                        ensure_ascii=False
                    )
                )

                if self.min_confidence > 0:
                    recognizer.SetWords(True)

                return recognizer

            except Exception as error:

                # Sem gramática dali em diante (vocabulário completo).
                self.grammar_enabled = False

                logger.warning(
                    f"Gramática da wake word recusada pelo Vosk "
                    f"({error!r}); usando o vocabulário completo"
                )

        return KaldiRecognizer(
            self.model,
            self.sample_rate
        )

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

            if self._pending_audio and self._force_final():

                # Fim da carência de silêncio: fecha o resultado na
                # hora (o endpoint do Vosk pede ~1 s de silêncio e o
                # gate para de alimentar antes disso).
                self._pending_audio = False

                return self._final_result(
                    self.recognizer.FinalResult()
                )

            return None

        if self.recognizer.AcceptWaveform(
            audio_data
        ):

            self._pending_audio = False

            return self._final_result(
                self.recognizer.Result()
            )

        self._pending_audio = True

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

        if detected_word and self._force_final():

            # Parcial não traz confiança: fecha o resultado na hora
            # (latência do parcial) e confere a confiança no final.
            self._pending_audio = False

            return self._final_result(
                self.recognizer.FinalResult()
            )

        if detected_word:

            self._last_result = (
                text,
                False
            )

        return detected_word

    def _force_final(
        self
    ) -> bool:

        return self.require_final_result or (
            self.grammar_enabled
            and self.min_confidence > 0
        )

    def _final_result(
        self,
        raw: str
    ) -> str | None:

        result = json.loads(
            raw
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

        if (
            detected_word
            and self.grammar_enabled
            and self.min_confidence > 0
        ):

            confidence = max(
                (
                    float(item.get("conf") or 0.0)
                    for item in result.get("result") or ()
                    if self._normalize(item.get("word", ""))
                    == detected_word
                ),
                default=0.0
            )

            if confidence < self.min_confidence:

                # Sempre em INFO (calibração), sem o resto do texto.
                logger.info(
                    f"Wake word rejeitada por confiança: "
                    f"{detected_word} {confidence:.2f} < "
                    f"{self.min_confidence:.2f}"
                )

                self._last_result = (
                    f"{text} (confiança {confidence:.2f})",
                    True
                )

                detected_word = None

        # Sem reset aqui: o WakewordManager reinicia o
        # recognizer ao se reinscrever no microfone.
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
