import asyncio
import collections
import time

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.events.async_event_bus import (
    async_event_bus
)

from cosmo.core.events.event_types import (
    WAKE_WORD_DETECTED
)

from cosmo.audio.wakeword.wakeword_engine import (
    wakeword_engine
)

from cosmo.audio.input.microphone_stream import (
    microphone_stream
)

from cosmo.core.runtime.runtime_state import (
    runtime_state
)


# Espera máxima por um chunk antes de reavaliar o modo
# (o microfone pode estar em warmup ou reabrindo).
CHUNK_WAIT_TIMEOUT = 1.0

# Tempo para o fluxo da wake word tirar o modo de idle após o
# emit; se não tirar, a detecção foi ignorada (sem cooldown).
DETECTION_HANDLED_TIMEOUT = 1.0

# Janela do pico de RMS logado com cada resultado do Vosk: cobre a
# palavra também quando o resultado final só fecha após a carência
# de silêncio (silence_grace_chunks).
PEAK_WINDOW_SECONDS = 1.5

# "ouvido sem wake" em INFO no máximo 1x neste intervalo (o resto
# vai para DEBUG).
UNHEARD_LOG_INTERVAL_SECONDS = 10.0


class WakewordManager:

    """
    Escuta a wake word no áudio do serviço de microfone
    (audio/input/microphone_stream.py). Não abre stream próprio:
    fora do modo idle apenas cancela a inscrição, e o stream
    continua aberto (sem transiente de abertura ao voltar).
    """

    def __init__(
        self
    ):

        self.idle_sleep = (
            config.get(
                "wakeword",
                "idle_sleep"
            )
            or 0.03
        )

        self.detection_cooldown = (
            config.get(
                "wakeword",
                "detection_cooldown"
            )
            or 2.0
        )

        self.energy_threshold = (
            config.get(
                "wakeword",
                "energy_threshold"
            )
            or 250
        )

        # Áudio entregue ao Vosk: filtrado (passa-alta) ou bruto.
        self.use_filtered_audio = (
            config.get(
                "audio",
                "filter_vosk_audio",
                default=True
            )
            is not False
        )

        # Texto de "ouvido sem wake" no log: conversa ambiente (TV,
        # família) que não era para o Cosmo. Desligado: só conta
        # as palavras.
        self.log_unheard_text = (
            config.get(
                "wakeword",
                "log_unheard_text",
                default=False
            )
            is True
        )

        self.microphone = microphone_stream

        self.running = False

        self._subscription = None

        self._engine_failures = 0

        # (captured_at, RMS filtrado) dos chunks recentes.
        self._recent_levels = collections.deque(
            maxlen=64
        )

        self._last_unheard_log_at = None

        self._unheard_suppressed = 0

    async def start(
        self
    ):

        if self.running:

            logger.info(
                "Wakeword manager já está rodando"
            )

            return

        self.running = True

        logger.info(
            "Wakeword manager online"
        )

        try:

            while self.running:

                if runtime_state.mode != "idle":

                    self._stop_listening()

                    await asyncio.sleep(
                        self.idle_sleep
                    )

                    continue

                if self._subscription is None:

                    # Inscrição nova: só áudio de agora em diante.
                    self._subscription = self.microphone.subscribe(
                        "wakeword"
                    )

                    wakeword_engine.reset()

                    self._recent_levels.clear()

                chunk = await self._subscription.read(
                    timeout=CHUNK_WAIT_TIMEOUT
                )

                if chunk is None:

                    continue

                self._recent_levels.append(
                    (
                        chunk.captured_at,
                        chunk.rms_filtered
                    )
                )

                detected_word = self._process_chunk(
                    chunk
                )

                self._log_result(
                    detected_word
                )

                if not detected_word:

                    continue

                await async_event_bus.emit(
                    WAKE_WORD_DETECTED,
                    {
                        "word": detected_word
                    },
                    priority=async_event_bus.PRIORITY_AUDIO
                )

                # Áudio novo e recognizer reiniciado na reinscrição.
                self._stop_listening()

                if not await self._detection_handled():

                    # Fluxo ignorou a detecção (modo seguiu idle):
                    # volta a ouvir já, sem o cooldown.
                    logger.info(
                        "Detecção da wake word ignorada; "
                        "voltando a ouvir sem cooldown"
                    )

                    continue

                await asyncio.sleep(
                    self.detection_cooldown
                )

        finally:

            self.running = False

            self._stop_listening()

            logger.info(
                "Wakeword manager offline"
            )

    async def stop(
        self
    ):

        if not self.running:

            logger.info(
                "Wakeword manager já está pausado"
            )

            return

        logger.info(
            "Parando wakeword manager"
        )

        self.running = False

        self._stop_listening()

        logger.info(
            "Wakeword manager pausado"
        )

    async def shutdown(
        self
    ):

        await self.stop()

        logger.info(
            "Wakeword manager encerrado"
        )

    def _process_chunk(
        self,
        chunk
    ) -> str | None:

        """
        Passa o chunk ao engine. Uma falha do Vosk não derruba a
        task: loga (espaçado) e reinicia o recognizer.
        """

        try:

            return wakeword_engine.process_audio(
                chunk.filtered
                if self.use_filtered_audio
                else chunk.raw,
                rms=chunk.rms_filtered,
                energy_threshold=self.microphone.threshold(
                    self.energy_threshold
                )
            )

        except Exception as error:

            self._engine_failures += 1

            if self._engine_failures == 1 or self._engine_failures % 100 == 0:

                logger.warning(
                    f"Falha no engine da wake word "
                    f"({self._engine_failures}x): {error!r}"
                )

            try:

                wakeword_engine.reset()

            except Exception:
                pass

            return None

    def _recent_peak(
        self
    ) -> float:

        if not self._recent_levels:
            return 0.0

        newest = self._recent_levels[-1][0]

        return max(
            level
            for captured_at, level in self._recent_levels
            if newest - captured_at <= PEAK_WINDOW_SECONDS
        )

    def _log_result(
        self,
        detected_word: str | None
    ) -> None:

        """
        Logs de calibração: a detecção (texto do Vosk, parcial ou
        final, pico e ruído de fundo) e os resultados finais que
        passaram o gate de energia sem wake word.
        """

        try:

            result = wakeword_engine.take_last_result()

        except Exception:

            result = None

        if result is None:

            if detected_word:

                logger.info(
                    f"Wakeword detectada pelo engine: {detected_word}"
                )

            return

        text, is_final = result

        peak = self._recent_peak()

        if detected_word:

            noise_floor = getattr(
                self.microphone,
                "noise_floor",
                None
            )

            noise = (
                "?"
                if noise_floor is None
                else f"{noise_floor:.0f}"
            )

            logger.info(
                f"Wakeword detectada pelo engine: {detected_word} "
                f"({'final' if is_final else 'parcial'}: '{text}', "
                f"pico RMS {peak:.0f}, ruído de fundo {noise})"
            )

            return

        # Com a gramática (F4.3), ruído vira só "[unk]": não loga.
        if not is_final or not text.replace("[unk]", "").strip():
            return

        now = time.monotonic()

        if self.log_unheard_text:

            heard = f"'{text}'"

        else:

            heard = f"{len(text.split())} palavra(s)"

        message = f"ouvido sem wake: {heard} (pico {peak:.0f})"

        if (
            self._last_unheard_log_at is not None
            and now - self._last_unheard_log_at
            < UNHEARD_LOG_INTERVAL_SECONDS
        ):

            self._unheard_suppressed += 1

            logger.debug(
                message
            )

            return

        if self._unheard_suppressed:

            message += (
                f" [+{self._unheard_suppressed} em DEBUG nos "
                f"últimos {now - self._last_unheard_log_at:.0f}s]"
            )

        self._last_unheard_log_at = now

        self._unheard_suppressed = 0

        logger.info(
            message
        )

    async def _detection_handled(
        self
    ) -> bool:

        """
        Depois do emit, espera o listener reagir (o evento passa
        pela fila do event bus). True se o modo saiu de idle.
        """

        loop = asyncio.get_running_loop()

        deadline = (
            loop.time()
            + DETECTION_HANDLED_TIMEOUT
        )

        while loop.time() < deadline:

            if runtime_state.mode != "idle":
                return True

            await asyncio.sleep(
                0.05
            )

        return runtime_state.mode != "idle"

    def _stop_listening(
        self
    ) -> None:

        if self._subscription is None:
            return

        self._subscription.close()

        self._subscription = None


wakeword_manager = WakewordManager()
