import wave

from dataclasses import (
    dataclass,
    field
)

from cosmo.core.logger.logger_manager import logger
from cosmo.core.config.settings_manager import config

from cosmo.core.events.async_event_bus import (
    async_event_bus
)

from cosmo.core.events.event_types import (
    AUDIO_CAPTURE_STARTED,
    AUDIO_CAPTURED
)

from cosmo.audio.input.microphone_stream import (
    microphone_stream
)


# Sem nenhum chunk do microfone por este tempo, a captura
# termina com o que tiver (microfone caiu ou está reabrindo).
NO_AUDIO_TIMEOUT_SECONDS = 5.0


@dataclass(slots=True)
class CaptureResult:

    # Áudio gravado (pré-roll incluído); vazio se não houve fala.
    frames: list = field(
        default_factory=list
    )

    speech_detected: bool = False

    # "silêncio", "nenhuma fala", "limite de tempo" ou "sem áudio".
    stop_reason: str = ""

    # Chunks lidos, pré-roll incluído.
    recorded_chunks: int = 0

    preroll_chunks: int = 0

    peak_rms: float = 0.0


class AudioCaptureManager:

    """
    Grava a fala a partir do serviço de microfone (não abre
    stream próprio) até detectar silêncio pelo RMS filtrado.
    """

    def __init__(self):

        self.sample_rate = config.get(
            "audio",
            "sample_rate"
        )

        self.chunk_size = config.get(
            "audio",
            "chunk_size"
        )

        self.silence_threshold = config.get(
            "audio",
            "silence_threshold"
        )

        self.silence_timeout = config.get(
            "audio",
            "silence_timeout"
        )

        self.max_record_seconds = config.get(
            "audio",
            "max_record_seconds"
        )

        self.preroll_seconds = float(
            config.get(
                "audio",
                "capture_preroll_seconds",
                default=0.3
            )
            or 0.0
        )

        # Início da captura em que o gate de fala é ignorado (eco
        # do "sim?" ainda saindo do alto-falante). O áudio é gravado.
        self.ignore_start_seconds = float(
            config.get(
                "audio",
                "capture_ignore_start_seconds",
                default=0.35
            )
            or 0.0
        )

        # Sem fala detectada até aqui, encerra (transcrição vazia).
        self.no_speech_timeout_seconds = float(
            config.get(
                "audio",
                "no_speech_timeout_seconds",
                default=6.0
            )
            or 0.0
        )

        # Áudio gravado para o STT: filtrado (passa-alta) ou bruto.
        self.use_filtered_audio = (
            config.get(
                "audio",
                "filter_vosk_audio",
                default=True
            )
            is not False
        )

        self.max_silent_chunks = int(
            self.silence_timeout *
            self.sample_rate /
            self.chunk_size
        )

        self.max_chunks = int(
            self.max_record_seconds *
            self.sample_rate /
            self.chunk_size
        )

        self.microphone = microphone_stream

        self.last_result = None

        self.output_file = (
            "cosmo/data/cache/audio/input.wav"
        )

    async def capture(self) -> CaptureResult:

        """
        Grava a fala. Sem fala detectada, não grava WAV nem emite
        AUDIO_CAPTURED (não há o que transcrever): quem chamou
        decide voltar ao idle (result.speech_detected=False).
        """

        logger.info(
            "Iniciando captura de áudio"
        )

        # Inscrição ANTES do emit: o emit persiste o evento no
        # SQLite (síncrono) e o início da fala não pode se perder.
        subscription = self.microphone.subscribe(
            "capture",
            preroll_seconds=self.preroll_seconds
        )

        with subscription:

            await async_event_bus.emit(
                AUDIO_CAPTURE_STARTED,
                priority=async_event_bus.PRIORITY_AUDIO
            )

            result = await self.record(
                subscription
            )

        self.last_result = result

        if not result.speech_detected:

            logger.info(
                f"Captura sem fala ({result.stop_reason}): "
                f"nada a transcrever"
            )

            return result

        with wave.open(
            self.output_file,
            "wb"
        ) as wav:

            # O serviço de microfone entrega sempre mono int16.
            wav.setnchannels(
                1
            )

            wav.setsampwidth(
                2
            )

            wav.setframerate(
                self.sample_rate
            )

            wav.writeframes(
                b"".join(result.frames)
            )

        logger.info(
            f"Áudio salvo: "
            f"{self.output_file}"
        )

        await async_event_bus.emit(
            AUDIO_CAPTURED,
            {
                "file_path": self.output_file
            },
            priority=async_event_bus.PRIORITY_AUDIO
        )

        return result

    async def record(
        self,
        subscription=None
    ) -> CaptureResult:

        """
        Lê chunks do microfone (pré-roll + áudio de agora em diante)
        até silêncio após fala, max_record_seconds ou falta de áudio.
        Sem fala em no_speech_timeout_seconds, encerra com
        stop_reason="nenhuma fala" e frames vazios.

        O gate de fala ignora o pré-roll e os primeiros
        capture_ignore_start_seconds depois da inscrição (eco do
        "sim?"); esse áudio continua gravado.
        """

        if subscription is None:

            with self.microphone.subscribe(
                "capture",
                preroll_seconds=self.preroll_seconds
            ) as own_subscription:

                return await self.record(
                    own_subscription
                )

        chunk_seconds = (
            self.chunk_size / self.sample_rate
        )

        # Chunks de pré-roll já na fila quando a captura começou.
        preroll_chunks = subscription.pending()

        frames = []

        silent_chunks = 0

        recorded_chunks = 0

        speech_detected = False

        peak_rms = 0.0

        stop_reason = "limite de tempo"

        threshold = self.microphone.threshold(
            self.silence_threshold
        )

        logger.info(
            f"Captura iniciada "
            f"(aguardando silêncio, limiar RMS {threshold:.0f}, "
            f"pré-roll {preroll_chunks} chunk(s))"
        )

        while recorded_chunks < self.max_chunks + preroll_chunks:

            chunk = await subscription.read(
                timeout=NO_AUDIO_TIMEOUT_SECONDS
            )

            if chunk is None:

                logger.warning(
                    f"Captura sem áudio do microfone por "
                    f"{NO_AUDIO_TIMEOUT_SECONDS:.0f}s; encerrando"
                )

                stop_reason = "sem áudio"

                break

            frames.append(
                chunk.filtered
                if self.use_filtered_audio
                else chunk.raw
            )

            # Início deste chunk desde a inscrição (pré-roll < 0).
            chunk_start = (
                (recorded_chunks - preroll_chunks) * chunk_seconds
            )

            recorded_chunks += 1

            volume = chunk.rms_filtered

            if chunk_start < self.ignore_start_seconds:

                # Pré-roll / eco do "sim?": grava, mas não é fala.
                continue

            peak_rms = max(
                peak_rms,
                volume
            )

            if volume >= threshold:

                speech_detected = True
                silent_chunks = 0

            elif speech_detected:

                silent_chunks += 1

            elif (
                self.no_speech_timeout_seconds > 0
                and chunk_start + chunk_seconds
                >= self.no_speech_timeout_seconds
            ):

                stop_reason = "nenhuma fala"

                break

            if (
                speech_detected and
                silent_chunks >= self.max_silent_chunks
            ):

                stop_reason = "silêncio"

                break

        live_chunks = recorded_chunks - min(
            preroll_chunks,
            recorded_chunks
        )

        logger.info(
            f"Captura encerrada por {stop_reason}: "
            f"{live_chunks * chunk_seconds:.1f}s "
            f"(+{preroll_chunks} chunk(s) de pré-roll), "
            f"fala detectada={speech_detected}, "
            f"pico RMS filtrado={peak_rms:.0f}"
        )

        return CaptureResult(
            frames=frames if speech_detected else [],
            speech_detected=speech_detected,
            stop_reason=stop_reason,
            recorded_chunks=recorded_chunks,
            preroll_chunks=preroll_chunks,
            peak_rms=peak_rms
        )


audio_capture_manager = AudioCaptureManager()
