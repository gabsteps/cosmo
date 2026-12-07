import asyncio
import io
import json
import threading
import wave

from vosk import (
    Model,
    KaldiRecognizer
)

from pathlib import Path

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.audio.stt.groq_stt import (
    GroqSTTError,
    groq_stt
)


BASE_DIR = Path(__file__).resolve().parents[2]

MODEL_PATH = (
    BASE_DIR
    / "models"
    / "vosk"
    / "vosk-model-small-pt-0.3"
)


class STTEngine:

    def __init__(self):

        logger.info(
            "Carregando modelo STT"
        )

        self.model = Model(
            str(MODEL_PATH)
        )

        logger.info(
            "STT engine inicializada"
        )

        # Uma transcrição por vez (CPU/RAM do notebook). Também
        # segura uma nova transcrição enquanto a thread de uma
        # cancelada ainda termina.
        self._lock = threading.Lock()

        # "groq" ou "vosk": quem fez a última transcrição.
        self.last_source = None

        self._last_permanent_reason = None

    async def transcribe(
        self,
        file_path: str
    ) -> str:

        """
        F4.2: Groq Whisper primeiro; em qualquer falha (sem chave,
        teto diário, 429, timeout curto, rede) o Vosk local.

        O Vosk roda numa thread (~1s de CPU): o event loop segue
        livre. Cancelar a task não para a thread (ela termina e o
        resultado é descartado), mas libera quem esperava na hora.
        """

        # Lê o WAV inteiro antes (no máximo ~1 MB): uma nova
        # captura pode sobrescrever o arquivo depois.
        wav_bytes, sample_rate, audio = _read_wav(
            file_path
        )

        audio_seconds = len(audio) / 2 / max(1, sample_rate)

        reason = groq_stt.unavailable_reason()

        if reason is None:

            try:

                text = await groq_stt.transcribe(
                    wav_bytes,
                    audio_seconds
                )

                self.last_source = "groq"

                return text

            except GroqSTTError as error:

                reason = str(error)

            except Exception as error:

                # Bug ou resposta inesperada: nunca fica sem texto.
                # (CancelledError não é Exception: o cancelamento passa.)
                reason = (
                    f"erro inesperado no Groq: "
                    f"{type(error).__name__}: {error}"
                )

        self._log_fallback(
            reason
        )

        self.last_source = "vosk"

        return await asyncio.to_thread(
            self._transcribe_blocking,
            sample_rate,
            audio
        )

    def _log_fallback(
        self,
        reason: str
    ) -> None:

        # Motivos permanentes (desligado/sem chave) só uma vez.
        permanent = (
            reason.startswith("desligado")
            or reason.startswith("sem ")
        )

        if permanent and reason == self._last_permanent_reason:
            return

        if permanent:
            self._last_permanent_reason = reason

        logger.info(
            f"STT: usando o Vosk ({reason})"
        )

    def _transcribe_blocking(
        self,
        sample_rate: int,
        audio: bytes
    ) -> str:

        with self._lock:

            # Recognizer novo a cada chamada (nunca compartilhado).
            recognizer = KaldiRecognizer(
                self.model,
                sample_rate
            )

            step = 8000

            for start in range(0, len(audio), step):

                recognizer.AcceptWaveform(
                    audio[start:start + step]
                )

            result = json.loads(
                recognizer.FinalResult()
            )

            return (
                result
                .get("text", "")
                .strip()
            )


def _read_wav(
    file_path: str
) -> tuple[bytes, int, bytes]:

    """(arquivo WAV inteiro, sample rate, PCM)."""

    with open(
        file_path,
        "rb"
    ) as handle:

        wav_bytes = handle.read()

    with wave.open(
        io.BytesIO(wav_bytes),
        "rb"
    ) as wav:

        sample_rate = wav.getframerate()

        audio = wav.readframes(
            wav.getnframes()
        )

    return wav_bytes, sample_rate, audio


stt_engine = STTEngine()
