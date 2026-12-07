import asyncio

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.audio.tts.tts_manager import (
    tts_manager
)

from cosmo.audio.wakeword.wakeword_engine import (
    wakeword_engine
)

from cosmo.core.events.async_event_bus import (
    async_event_bus
)

from cosmo.core.events.event_types import (
    TTS_STARTED,
    TTS_FINISHED
)

from cosmo.core.runtime.runtime_state import (
    runtime_state
)

from cosmo.core.config.settings_manager import (
    config
)


class TTSPipeline:

    def __init__(
        self
    ):

        self.post_tts_cooldown = (
            config.get(
                "tts",
                "post_tts_cooldown"
            )
            or 2.0
        )

    async def speak_response(
        self,
        text: str,
        follow_up=None,
        emotion: str | None = None
    ) -> None:

        """
        Fala e termina em cooldown -> idle. Com `follow_up` (janela de
        continuação, cognition/conversation/follow_up.py) e se ele
        permitir ao fim da fala, entra direto na janela (sem cooldown,
        sem idle): follow_up.run_window() garante idle ou transcribing.
        """

        if not text or not text.strip():

            logger.warning(
                "TTS ignorado: texto vazio"
            )

            return

        await self._speak(
            text.strip(),
            None,
            follow_up,
            emotion
        )

    async def speak_stream(
        self,
        stream,
        follow_up=None
    ) -> None:

        """
        Fala em partes (F1.5): uma frase de cada vez, conforme o LLM
        escreve (stream: SpeechStream). Mesmo fim do speak_response:
        cooldown ou janela, só depois da ÚLTIMA frase.
        """

        await self._speak(
            stream.first_text,
            stream,
            follow_up,
            stream.emotion
        )

    async def _speak(
        self,
        text: str,
        stream,
        follow_up,
        emotion: str | None
    ) -> None:

        cancelled = False

        failed = False

        open_window = False

        try:

            runtime_state.set_speaking(
                text
            )

            self._show_emotion(
                emotion
            )

            await async_event_bus.emit(
                TTS_STARTED,
                {
                    "text": text
                },
                priority=async_event_bus.PRIORITY_AUDIO
            )

            if stream is None:

                await tts_manager.speak(
                    text
                )

            else:

                await tts_manager.speak_parts(
                    stream.sentences()
                )

        except asyncio.CancelledError:

            cancelled = True

            raise

        except Exception as error:

            failed = True

            logger.exception(
                f"Erro no TTSPipeline: {error}"
            )

        finally:

            if stream is not None:
                text = stream.text or text

            open_window = self._should_open_window(
                follow_up,
                cancelled,
                failed
            )

            if open_window:

                # A janela já começa aqui: nada de cooldown/idle no
                # meio (a wake word segue desligada).
                runtime_state.set_follow_up(
                    getattr(
                        getattr(follow_up, "sessions", None),
                        "follow_up_seconds",
                        None
                    )
                )

            else:

                runtime_state.set_cooldown(
                    seconds=self.post_tts_cooldown
                )

            wakeword_engine.reset()

            try:

                await async_event_bus.emit(
                    TTS_FINISHED,
                    {
                        "text": text
                    },
                    priority=async_event_bus.PRIORITY_AUDIO
                )

            except asyncio.CancelledError:

                if open_window:

                    # A janela não chegou a abrir: não deixa o modo
                    # preso em follow_up.
                    runtime_state.set_idle()

                raise

            except Exception as error:

                logger.warning(
                    f"Falha ao emitir TTS_FINISHED: {error}"
                )

            if not open_window:

                try:

                    if not cancelled:

                        # Em desligamento/cancelamento não segura o loop no cooldown.
                        await asyncio.sleep(
                            self.post_tts_cooldown
                        )

                finally:

                    runtime_state.set_idle()

        if open_window:

            await follow_up.run_window()

    def _show_emotion(
        self,
        emotion: str | None
    ) -> None:

        """Expressão do rosto durante a fala e um pouco depois (F1.6)."""

        try:

            from cosmo.interfaces.face.face_controller import (
                face_controller
            )

            face_controller.set_emotion(
                emotion or "neutro"
            )

        except Exception as error:

            logger.debug(
                f"Rosto: emoção não enviada: {error}"
            )

    def _should_open_window(
        self,
        follow_up,
        cancelled: bool,
        failed: bool
    ) -> bool:

        if follow_up is None or cancelled:
            return False

        try:

            if failed:

                follow_up.note_speech_failed()

                return False

            return bool(
                follow_up.should_open_window()
            )

        except Exception as error:

            logger.warning(
                f"Falha ao decidir a janela de continuação: {error}"
            )

            return False


tts_pipeline = TTSPipeline()
