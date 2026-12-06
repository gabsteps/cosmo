# cosmo/cognition/pipeline/conversation_pipeline.py

import asyncio

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.cognition.response.response_generator import (
    response_generator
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

        try:

            if self.llm_provider is None:
                from cosmo.ai.llm.router import (
                    get_llm_router
                )

                self.llm_provider = get_llm_router()

            response_text = await asyncio.wait_for(
                response_generator.generate(
                    user_text=text,
                    llm_provider=self.llm_provider,
                    # Janela sem "cosmo" na frase: desligar/reiniciar/
                    # apagar memórias viram conversa.
                    allow_destructive=plan.addressed
                ),
                timeout=self.timeout_seconds
            )

            logger.info(
                f"ConversationPipeline resposta: {response_text}"
            )

            logger.info(
                "ConversationPipeline emitindo RESPONSE_GENERATED"
            )

            conversation_session.record_turn(
                text,
                response_text
            )

            await self._emit_response(
                response_text=response_text,
                source_text=text
            )

        except (asyncio.TimeoutError, TimeoutError):

            logger.warning(
                f"ConversationPipeline timeout: "
                f"resposta não gerada em "
                f"{self.timeout_seconds}s"
            )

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

            conversation_session.record_turn(
                text,
                fallback_manager.llm_error()
            )

            await self._emit_response(
                response_text=fallback_manager.llm_error(),
                source_text=text
            )

    async def _emit_response(
        self,
        response_text: str,
        source_text: str
    ) -> None:

        await async_event_bus.emit(
            RESPONSE_GENERATED,
            {
                "text": response_text,
                "source_text": source_text
            },
            priority=async_event_bus.PRIORITY_COGNITION
        )


conversation_pipeline = ConversationPipeline()