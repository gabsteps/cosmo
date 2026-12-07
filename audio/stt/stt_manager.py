import time

from cosmo.core.logger.logger_manager import logger

from cosmo.core.events.async_event_bus import (
    async_event_bus
)

from cosmo.core.events.event_types import (
    TRANSCRIPT_READY
)

from cosmo.audio.stt.stt_engine import (
    stt_engine
)


class STTManager:

    async def transcribe(
        self,
        file_path: str
    ):

        logger.info(
            f"Transcrevendo áudio: {file_path}"
        )

        started_at = time.perf_counter()

        # Groq Whisper, com o Vosk (em thread) de reserva: não
        # bloqueia o event loop.
        text = await stt_engine.transcribe(
            file_path
        )

        source = getattr(
            stt_engine,
            "last_source",
            None
        ) or "?"

        logger.info(
            f"Texto reconhecido em "
            f"{time.perf_counter() - started_at:.2f}s ({source}): {text}"
        )

        await async_event_bus.emit(
            TRANSCRIPT_READY,
            {
                "text": text,
                "file_path": file_path
            },
            priority=(
                async_event_bus
                .PRIORITY_AUDIO
            )
        )


stt_manager = STTManager()
