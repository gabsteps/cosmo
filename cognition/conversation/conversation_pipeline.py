# cosmo/cognition/pipeline/conversation_pipeline.py

import asyncio

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.cognition.response.response_generator import (
    response_generator,
    speech_filter
)

from cosmo.cognition.response.speech_stream import (
    NEUTRAL,
    SpeechStream
)

from cosmo.core.events.async_event_bus import (
    async_event_bus
)

from cosmo.core.events.event_types import (
    RESPONSE_GENERATED
)

from cosmo.core.fallback.fallback_manager import (
    fallback_manager
)

from cosmo.core.runtime.runtime_state import (
    runtime_state
)

from cosmo.cognition.conversation.conversation_session import (
    REASON_INTERRUPTED,
    conversation_session
)

from cosmo.cognition.conversation.follow_up import (
    ACTION_ACK,
    ACTION_FAREWELL,
    ACTION_QUIET,
    follow_up_manager
)

class ConversationPipeline:

    def __init__(
        self,
        llm_provider=None,
        timeout_seconds: float = 30.0
    ):
        self.llm_provider = llm_provider
        self.timeout_seconds = timeout_seconds

    def set_llm_provider(
        self,
        llm_provider
    ) -> None:

        self.llm_provider = llm_provider

    async def process_text(
        self,
        text: str
    ) -> None:

        logger.info(
            f"ConversationPipeline iniciado: {text}"
        )

        text = text.strip()

        if not text:
            await self._emit_response(
                response_text=fallback_manager.stt_empty(),
                source_text=text
            )
            return

        # Conversa (F3.1): wake word repetida na janela e frases de
        # encerramento não vão para o LLM. Sem sessão ativa ou com a
        # janela desligada, o texto passa intacto.
        try:

            plan = follow_up_manager.prepare_turn(
                text
            )

            if plan.action == ACTION_QUIET:

                # "Fica quieto" também pausa a proatividade (F2.4).
                self._pause_behavior_if_asked(
                    plan.text
                )

                # "Agora não, Cosmo" encerra a pergunta da curiosidade
                # e ela esfria (F3.9).
                self._snooze_curiosity()

                follow_up_manager.close_with(
                    plan
                )

                conversation_session.end()

                runtime_state.set_idle()

                return

            if plan.action == ACTION_FAREWELL:

                follow_up_manager.close_with(
                    plan
                )

        except Exception as error:

            # Rede de segurança: a sessão não pode ficar aberta nem o
            # modo preso em thinking.
            logger.exception(
                f"Erro ao preparar o turno da conversa: {error}"
            )

            try:

                conversation_session.end(
                    REASON_INTERRUPTED
                )

            except Exception as end_error:

                conversation_session.current = None

                logger.warning(
                    f"Falha ao encerrar a sessão: {end_error}"
                )

            runtime_state.set_idle()

            return

        if plan.action in (ACTION_FAREWELL, ACTION_ACK):

            # Despedida (sessão já marcada para acabar) ou "Oi?" de
            # quem só chamou o nome (não conta turno; a janela reabre).
            await self._emit_response(
                response_text=plan.reply,
                source_text=text
            )

            return

        text = plan.text

        speech = None

        try:

            if self.llm_provider is None:
                from cosmo.ai.llm.router import (
                    get_llm_router
                )

                self.llm_provider = get_llm_router()

            speech = self._new_speech(
                text
            )

            response_text = await asyncio.wait_for(
                response_generator.generate(
                    user_text=text,
                    llm_provider=self.llm_provider,
                    # Janela sem "cosmo" na frase: desligar/reiniciar/
                    # apagar memórias viram conversa.
                    allow_destructive=plan.addressed,
                    speech=speech
                ),
                timeout=self.timeout_seconds
            )

            logger.info(
                f"ConversationPipeline resposta "
                f"[{getattr(response_text, 'emotion', 'neutro')}]: "
                f"{response_text}"
            )

            conversation_session.record_turn(
                text,
                response_text
            )

            if speech is not None and speech.started:

                # A fala já começou frase a frase: só avisa que acabou
                # (a janela de continuação abre depois da última).
                speech.close()

                return

            logger.info(
                "ConversationPipeline emitindo RESPONSE_GENERATED"
            )

            emotion = getattr(response_text, "emotion", None)

            # Neutro é o padrão do TTS: o kwarg só vai quando há emoção
            # (mantém a assinatura antiga de _emit_response nos testes).
            await self._emit_response(
                response_text=response_text,
                source_text=text,
                **(
                    {"emotion": emotion}
                    if emotion and emotion != NEUTRAL
                    else {}
                )
            )

        except (asyncio.TimeoutError, TimeoutError):

            logger.warning(
                f"ConversationPipeline timeout: "
                f"resposta não gerada em "
                f"{self.timeout_seconds}s"
            )

            if self._end_started_speech(text, speech, history=True):
                return

            conversation_session.record_turn(
                text,
                fallback_manager.llm_timeout()
            )

            await self._emit_response(
                response_text=fallback_manager.llm_timeout(),
                source_text=text
            )

        except Exception as error:

            logger.exception(
                f"Erro no ConversationPipeline: {error}"
            )

            if self._end_started_speech(text, speech):
                return

            conversation_session.record_turn(
                text,
                fallback_manager.llm_error()
            )

            await self._emit_response(
                response_text=fallback_manager.llm_error(),
                source_text=text
            )

        finally:

            # Cancelamento (desligamento) com a fala em partes: o TTS
            # não fica esperando frases que não vêm mais.
            if speech is not None and speech.started:
                speech.close()

    def _pause_behavior_if_asked(
        self,
        text: str
    ) -> None:

        try:

            from cosmo.core.commands.local_command_parser import (
                local_command_parser
            )

            if local_command_parser.parse(text) != "behavior_pause":
                return

            from cosmo.cognition.behavior.behavior_engine import (
                behavior_engine
            )

            behavior_engine.pause()

        except Exception as error:

            logger.warning(
                f"Falha ao pausar a proatividade: {error}"
            )

    def _snooze_curiosity(self) -> None:

        try:

            from cosmo.cognition.curiosity.curiosity_manager import (
                curiosity_manager
            )

            curiosity_manager.snooze("quiet")

        except Exception as error:

            logger.warning(
                f"Falha ao pausar a curiosidade: {error}"
            )

    def _new_speech(
        self,
        source_text: str
    ) -> SpeechStream | None:

        """Fala em partes (F1.5), se llm.streaming e o LLM permitirem."""

        if not config.get("llm", "streaming", default=False):
            return None

        if not getattr(self.llm_provider, "supports_stream", False):
            return None

        async def on_start(stream):

            logger.info(
                f"ConversationPipeline: 1ª frase pronta "
                f"[{stream.emotion}]; fala começa (streaming)"
            )

            await self._emit_response(
                response_text=stream.first_text,
                source_text=source_text,
                emotion=stream.emotion,
                stream=stream
            )

        return SpeechStream(
            on_start=on_start,
            text_filter=speech_filter
        )

    def _end_started_speech(
        self,
        text: str,
        speech,
        history: bool = False
    ) -> bool:

        """
        Timeout/erro depois de a fala começar: termina com o que já foi
        dito (sem a frase de erro por cima).
        """

        if speech is None or not speech.started:
            return False

        logger.warning(
            "ConversationPipeline: resposta interrompida depois do início "
            "da fala; fica o que já foi dito"
        )

        conversation_session.record_turn(
            text,
            speech.text
        )

        if history:

            # O ResponseGenerator foi cancelado antes de guardar o turno.
            try:

                from cosmo.cognition.conversation.conversation_manager import (
                    conversation_manager
                )

                conversation_manager.add_user_message(text)
                conversation_manager.add_assistant_message(speech.text)

            except Exception as error:

                logger.warning(
                    f"Falha ao guardar o turno interrompido: {error}"
                )

        speech.close()

        return True

    async def _emit_response(
        self,
        response_text: str,
        source_text: str,
        emotion: str | None = None,
        stream=None
    ) -> None:

        """
        RESPONSE_GENERATED. Com stream (SpeechStream), o texto é só a
        1ª frase: o TTS lê as outras do stream até ele fechar.
        """

        payload = {
            "text": response_text,
            "source_text": source_text
        }

        if emotion:
            payload["emotion"] = emotion

        if stream is not None:
            payload["stream"] = stream

        await async_event_bus.emit(
            RESPONSE_GENERATED,
            payload,
            priority=async_event_bus.PRIORITY_COGNITION
        )


conversation_pipeline = ConversationPipeline()