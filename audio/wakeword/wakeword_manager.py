import asyncio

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

        self.microphone = microphone_stream

        self.running = False

        self._subscription = None

        self._engine_failures = 0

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

                chunk = await self._subscription.read(
                    timeout=CHUNK_WAIT_TIMEOUT
                )

                if chunk is None:

                    continue

                detected_word = self._process_chunk(
                    chunk
                )

                if not detected_word:

                    continue

                logger.info(
                    f"Wakeword detectada pelo engine: {detected_word}"
                )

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
