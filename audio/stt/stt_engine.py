import asyncio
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

    async def transcribe(
        self,
        file_path: str
    ) -> str:

        """
        Roda o Vosk numa thread (~1s de CPU): o event loop segue
        livre. Cancelar a task não para a thread (ela termina e o
        resultado é descartado), mas libera quem esperava na hora.
        """

        return await asyncio.to_thread(
            self._transcribe_blocking,
            file_path
        )

    def _transcribe_blocking(
        self,
        file_path: str
    ) -> str:

        with self._lock:

            # Lê o WAV inteiro antes (no máximo ~1 MB): uma nova
            # captura pode sobrescrever o arquivo depois.
            with wave.open(
                file_path,
                "rb"
            ) as wav:

                sample_rate = wav.getframerate()

                audio = wav.readframes(
                    wav.getnframes()
                )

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


stt_engine = STTEngine()