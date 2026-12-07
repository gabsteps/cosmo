import math
import os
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

from cosmo.audio.vad.vad_engine import (
    vad_engine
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

    # Início da fala (s desde a inscrição) e duração do 1º ao
    # último chunk acima do limiar; None/0 sem fala.
    speech_start_seconds: float | None = None

    speech_seconds: float = 0.0


def chunks_for(
    seconds: float,
    sample_rate: int,
    chunk_size: int
) -> int:

    """
    Menor número de chunks que cobre `seconds` (ceil, com folga
    para erro de ponto flutuante).
    """

    return max(
        0,
        math.ceil(
            seconds * sample_rate / chunk_size - 1e-9
        )
    )


class AudioCaptureManager:

    """
    Grava a fala a partir do serviço de microfone (não abre
    stream próprio) até detectar silêncio. O início da fala é pelo
    RMS filtrado; o fim (F4.4), pelo VAD WebRTC (chunk sem voz ou
    abaixo de vad_min_rms conta como silêncio), com fallback para o
    RMS se o VAD não estiver disponível ou falhar.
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
        # do "Oi?" ainda saindo do alto-falante). O áudio é gravado.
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

        # Arredonda para cima: 1,5s de silêncio espera >= 1,5s
        # (12 chunks = 1,54s, não 11 = 1,41s). O no_speech e o
        # ignore_start já são comparados pelo tempo dos chunks
        # (equivalem a ceil). max_chunks é teto: fica em int().
        self.max_silent_chunks = chunks_for(
            self.silence_timeout,
            self.sample_rate,
            self.chunk_size
        )

        self.max_chunks = int(
            self.max_record_seconds *
            self.sample_rate /
            self.chunk_size
        )

        # F4.4: "vad" (fim da fala pelo VAD WebRTC) ou "rms".
        self.end_of_speech = str(
            config.get(
                "audio",
                "end_of_speech",
                default="vad"
            )
            or "rms"
        ).strip().lower()

        self.vad_speech_ratio = float(
            config.get(
                "audio",
                "vad_speech_ratio",
                default=0.5
            )
        )

        self.vad_min_rms = float(
            config.get(
                "audio",
                "vad_min_rms",
                default=180
            )
            or 0.0
        )

        # Piso do VAD também relativo ao limiar: max(vad_min_rms,
        # fator x limiar RMS). TV/voz ao fundo abaixo dele é silêncio.
        self.vad_min_rms_ratio = float(
            config.get(
                "audio",
                "vad_min_rms_ratio",
                default=0.6
            )
            or 0.0
        )

        # Teto de chunks seguidos abaixo do limiar RMS mantidos só
        # pelo VAD: voz ao fundo não segura a captura até o máximo.
        self.vad_max_quiet_chunks = chunks_for(
            float(
                config.get(
                    "audio",
                    "vad_max_quiet_seconds",
                    default=3.0
                )
                or 0.0
            ),
            self.sample_rate,
            self.chunk_size
        )

        self.vad = vad_engine

        self.microphone = microphone_stream

        self.last_result = None

        self.output_file = (
            "cosmo/data/cache/audio/input.wav"
        )

    async def capture(
        self,
        no_speech_timeout_seconds: float | None = None,
        ignore_start_seconds: float | None = None,
        preroll_seconds: float | None = None
    ) -> CaptureResult:

        """
        Grava a fala. Sem fala detectada, não grava WAV nem emite
        AUDIO_CAPTURED (não há o que transcrever): quem chamou
        decide voltar ao idle (result.speech_detected=False).

        Os argumentos sobrescrevem a config só nesta captura (janela
        de continuação: o "sem fala" vira a duração da janela).
        """

        logger.info(
            "Iniciando captura de áudio"
        )

        if preroll_seconds is None:
            preroll_seconds = self.preroll_seconds

        # Inscrição ANTES do emit: o emit persiste o evento no
        # SQLite (síncrono) e o início da fala não pode se perder.
        subscription = self.microphone.subscribe(
            "capture",
            preroll_seconds=preroll_seconds
        )

        with subscription:

            await async_event_bus.emit(
                AUDIO_CAPTURE_STARTED,
                priority=async_event_bus.PRIORITY_AUDIO
            )

            result = await self.record(
                subscription,
                no_speech_timeout_seconds=no_speech_timeout_seconds,
                ignore_start_seconds=ignore_start_seconds
            )

        self.last_result = result

        if not result.speech_detected:

            logger.info(
                f"Captura sem fala ({result.stop_reason}): "
                f"nada a transcrever"
            )

            return result

        # data/cache/ fica fora do git (F5.1): a pasta pode não existir
        # num clone novo ou depois de um checkout.
        os.makedirs(
            os.path.dirname(self.output_file),
            exist_ok=True
        )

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
        subscription=None,
        no_speech_timeout_seconds: float | None = None,
        ignore_start_seconds: float | None = None
    ) -> CaptureResult:

        """
        Lê chunks do microfone (pré-roll + áudio de agora em diante)
        até silêncio após fala, max_record_seconds ou falta de áudio.
        Sem fala em no_speech_timeout_seconds, encerra com
        stop_reason="nenhuma fala" e frames vazios.

        O gate de fala ignora o pré-roll e os primeiros
        capture_ignore_start_seconds depois da inscrição (eco do
        "Oi?"); esse áudio continua gravado.
        """

        if subscription is None:

            with self.microphone.subscribe(
                "capture",
                preroll_seconds=self.preroll_seconds
            ) as own_subscription:

                return await self.record(
                    own_subscription,
                    no_speech_timeout_seconds=no_speech_timeout_seconds,
                    ignore_start_seconds=ignore_start_seconds
                )

        if no_speech_timeout_seconds is None:
            no_speech_timeout_seconds = self.no_speech_timeout_seconds

        if ignore_start_seconds is None:
            ignore_start_seconds = self.ignore_start_seconds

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

        speech_start = None

        speech_end = None

        threshold = self.microphone.threshold(
            self.silence_threshold
        )

        use_vad = (
            self.end_of_speech == "vad"
            and self.vad is not None
            and self.vad.available
        )

        vad_floor = max(
            self.vad_min_rms,
            self.vad_min_rms_ratio * threshold
        )

        # Chunks seguidos abaixo do limiar mantidos só pelo VAD.
        quiet_chunks = 0

        end_label = (
            f"VAD (voz >= {self.vad_speech_ratio:.0%}, RMS >= "
            f"{vad_floor:.0f}, até "
            f"{self.vad_max_quiet_chunks * self.chunk_size / self.sample_rate:.1f}s "
            f"abaixo de {threshold:.0f})"
            if use_vad
            else "RMS"
        )

        vad_failures = 0

        logger.info(
            f"Captura iniciada "
            f"(aguardando silêncio, fim da fala por {end_label}, "
            f"limiar RMS {threshold:.0f}, "
            f"pré-roll {preroll_chunks} chunk(s), sem fala em "
            f"{no_speech_timeout_seconds:g}s, ignora o início "
            f"{ignore_start_seconds:g}s)"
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

            if chunk_start < ignore_start_seconds:

                # Pré-roll / eco do "Oi?": grava, mas não é fala.
                continue

            peak_rms = max(
                peak_rms,
                volume
            )

            if speech_detected and use_vad:

                # Fim da fala pelo VAD; falha -> RMS neste chunk.
                ratio = self.vad.speech_ratio(
                    chunk.filtered
                )

                if ratio is None:

                    vad_failures += 1

                    is_speech = volume >= threshold

                else:

                    is_speech = (
                        ratio >= self.vad_speech_ratio
                        and volume >= vad_floor
                    )

                    if volume >= threshold:

                        quiet_chunks = 0

                    elif is_speech:

                        quiet_chunks += 1

            else:

                is_speech = volume >= threshold

            if is_speech:

                speech_detected = True
                silent_chunks = 0

                if speech_start is None:
                    speech_start = chunk_start

                speech_end = chunk_start + chunk_seconds

            elif speech_detected:

                silent_chunks += 1

            elif (
                no_speech_timeout_seconds > 0
                and chunk_start + chunk_seconds
                >= no_speech_timeout_seconds
            ):

                stop_reason = "nenhuma fala"

                break

            if (
                speech_detected and
                silent_chunks >= self.max_silent_chunks
            ):

                stop_reason = "silêncio"

                break

            if (
                use_vad
                and self.vad_max_quiet_chunks > 0
                and quiet_chunks >= self.vad_max_quiet_chunks
            ):

                # Só o VAD segurava (voz baixa demais, provável fundo).
                logger.info(
                    f"Captura: {quiet_chunks} chunks seguidos abaixo do "
                    f"limiar RMS só com o VAD; encerrando como silêncio"
                )

                stop_reason = "silêncio"

                break

        live_chunks = recorded_chunks - min(
            preroll_chunks,
            recorded_chunks
        )

        speech_seconds = (
            speech_end - speech_start
            if speech_start is not None
            else 0.0
        )

        noise_floor = getattr(
            self.microphone,
            "noise_floor",
            None
        )

        speech_info = (
            f"fala em {speech_start:.2f}s por {speech_seconds:.2f}s"
            if speech_start is not None
            else "sem fala"
        )

        if vad_failures:

            logger.warning(
                f"VAD falhou em {vad_failures} chunk(s) da captura "
                f"({self.vad.error!r}); usado o RMS neles"
            )

        logger.info(
            f"Captura encerrada por {stop_reason}: "
            f"{live_chunks * chunk_seconds:.1f}s, {speech_info}, "
            f"{recorded_chunks} chunks (pré-roll {preroll_chunks}), "
            f"pico RMS filtrado {peak_rms:.0f}, ruído de fundo "
            f"{'?' if noise_floor is None else f'{noise_floor:.0f}'}"
            f"{', fim pelo VAD' if use_vad else ''}"
        )

        return CaptureResult(
            frames=frames if speech_detected else [],
            speech_detected=speech_detected,
            stop_reason=stop_reason,
            recorded_chunks=recorded_chunks,
            preroll_chunks=preroll_chunks,
            peak_rms=peak_rms,
            speech_start_seconds=speech_start,
            speech_seconds=speech_seconds
        )


audio_capture_manager = AudioCaptureManager()
