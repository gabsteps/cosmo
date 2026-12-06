import asyncio
import re
import unicodedata

from cosmo.core.config.settings_manager import config
from cosmo.core.logger.logger_manager import logger

from cosmo.cognition.conversation.conversation_manager import (
    conversation_manager
)

from cosmo.cognition.personality.persona_manager import (
    PersonaManager
)

from cosmo.cognition.personality.prompt_builder import (
    PromptBuilder
)

from cosmo.cognition.personality.personality_state import (
    personality_state
)

from cosmo.core.fallback.fallback_manager import (
    fallback_manager
)

from cosmo.cognition.personality.personality_persistence import (
    merge_parameters,
    personality_persistence
)

from cosmo.core.commands.local_command_parser import (
    local_command_parser
)

from cosmo.core.commands.local_command_handler import (
    local_command_handler
)

from cosmo.cognition.memory.memory_manager import (
    memory_manager
)

from cosmo.ai.llm.prompt_sources import (
    register_system_prompt_source
)

from cosmo.cognition.response.speech_stream import (
    NEUTRAL,
    parse_emotion
)


# Emojis e símbolos gráficos: viram ruído na voz (o prompt já proíbe,
# mas o modelo às vezes escapa; validação real de 05/12: "😜").
_EMOJI_JOINERS = re.compile("[\u200d\ufe0e\ufe0f\u20e3]")

# Símbolos "So" que fazem sentido falado.
_KEEP_SYMBOLS = {"°"}


def strip_emojis(text: str) -> str:

    text = _EMOJI_JOINERS.sub("", text or "")

    text = "".join(
        char
        for char in text
        if char in _KEEP_SYMBOLS or not (
            unicodedata.category(char) in ("So", "Cs")
            or 0x1F000 <= ord(char) <= 0x1FAFF
            or 0x1F3FB <= ord(char) <= 0x1F3FF
        )
    )

    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\s+([,.!?])", r"\1", text)

    return text.strip()


def speech_filter(text: str) -> str:

    """
    Filtro de cada frase falada: quebras de linha viram espaço
    ("[triste]\n\nOpa.\n\nTô aqui."), sem emojis nem negrito/itálico.
    """

    text = re.sub(r"\s*\n+\s*", " ", (text or "").replace("*", ""))

    return strip_emojis(text)


# Fala espontânea (F2.3): vai como a "vez" da pessoa, que não disse nada.
SPONTANEOUS_PROMPT = (
    "(Ninguém falou com você agora: é você que vai puxar assunto, em voz "
    "alta, com quem está aí. {instruction} Não cumprimente de novo e não "
    "diga que alguém pediu. Comece com a tag de emoção.)"
)


class Reply(str):

    """Texto da resposta (sem a tag) com a emoção (F1.6)."""

    emotion = NEUTRAL

    def __new__(
        cls,
        text: str,
        emotion: str = NEUTRAL
    ):

        reply = super().__new__(cls, text)
        reply.emotion = emotion or NEUTRAL

        return reply


async def call_llm(
    llm_provider,
    messages: list[dict[str, str]],
    purpose: str = "chat"
) -> str:

    """
    Chama o LLM e devolve só o texto. Aceita o LLMRouter
    (generate(messages, purpose=...) -> LLMResult) ou qualquer
    objeto com generate(messages) -> str (mocks dos testes).
    """

    if llm_provider is None:

        from cosmo.ai.llm.router import get_llm_router

        llm_provider = get_llm_router()

    if getattr(llm_provider, "supports_purpose", False):

        result = await llm_provider.generate(
            messages,
            purpose=purpose
        )

    else:

        result = await llm_provider.generate(
            messages
        )

    text = getattr(result, "text", result)

    if not isinstance(text, str):
        raise TypeError(
            f"LLM devolveu tipo inesperado: {type(result).__name__}"
        )

    # A tag de emoção do início nunca é falada nem vai ao histórico.
    emotion, text = parse_emotion(text)
    text = speech_filter(text)

    if not text:
        raise ValueError("LLM devolveu só a tag de emoção")

    return Reply(text, emotion)


async def stream_llm(
    llm_provider,
    messages: list[dict[str, str]],
    speech,
    purpose: str = "chat"
) -> str:

    """
    Streaming (F1.5): o roteador manda o texto aos pedaços para o
    SpeechStream, que fala frase por frase. Devolve a resposta inteira
    (sem a tag); a emoção fica em speech.emotion.
    """

    result = await llm_provider.generate(
        messages,
        purpose=purpose,
        sink=speech
    )

    await speech.finish(
        drop_partial=bool(getattr(result, "truncated", False))
    )

    if not speech.text:
        raise ValueError("stream sem nada para falar")

    return Reply(speech.text, speech.emotion)


def can_stream(
    llm_provider,
    speech
) -> bool:

    return (
        speech is not None
        and bool(getattr(llm_provider, "supports_stream", False))
    )


class ResponseGenerator:

    def __init__(self):

        self.persona_manager = PersonaManager(
            profiles_path=config.get(
                "personality",
                "profiles_path"
            ),
            active_profile=config.get(
                "personality",
                "active_profile"
            )
        )

        self.prompt_builder = PromptBuilder()

        # Carrega a persona uma única vez na inicialização.
        self.persona = self.persona_manager.persona

        self.load_personality()

        # O modelo local (prompt compacto) usa a mesma persona.
        register_system_prompt_source(
            "persona_compact",
            self.build_compact_prompt
        )

    def build_compact_prompt(self) -> str:

        return self.prompt_builder.build_compact_prompt(
            self.persona,
            since_last_seconds=self._expired_gap_seconds()
        )

    def _expired_gap_seconds(self) -> float | None:

        """
        Tempo desde a última conversa, só quando o histórico já
        expirou (vira a linha "A última conversa foi há 3 h.").
        """

        if conversation_manager.get_history():
            return None

        return conversation_manager.seconds_since_last()

    def load_personality(self) -> None:

        """
        Defaults do YAML + mudanças PERMANENTES já gravadas (overrides),
        mescladas. Não chame dentro de build_messages(), senão as
        mudanças desta execução seriam perdidas.
        """

        self.user_overrides = personality_persistence.load_overrides(
            active_profile=self.persona.id,
            profile_version=self.persona.version,
            defaults=self.persona.parameters,
            legacy_policy=config.get(
                "personality",
                "legacy_state",
                default="discard"
            )
        )

        personality_state.load_from_persona(
            merge_parameters(
                self.persona.parameters,
                self.user_overrides
            )
        )

        if self.user_overrides:
            logger.info(
                "Personalidade moldada carregada: "
                + ", ".join(
                    f"{key}={value}"
                    for key, value in sorted(self.user_overrides.items())
                )
            )

    def save_personality_state(self) -> bool:

        """
        Grava os overrides. Guarda todo parâmetro que já mudou (mesmo
        se igual ao default atual), para que uma versão futura do
        perfil com outro default não apague a personalidade formada.
        """

        return personality_persistence.save(
            active_profile=self.persona.id,
            parameters=self.user_overrides,
            profile_version=self.persona.version
        )

    async def apply_personality_change(
        self,
        param: str,
        value: int,
        reason: str = "",
        source: str = ""
    ) -> tuple[int, int] | None:

        """
        Muda um parâmetro de forma PERMANENTE: aplica, persiste (fora do
        loop, com fsync) e registra no histórico com a origem e o
        motivo. Ponto de entrada da futura personalidade evolutiva (os
        valores mudam por aprendizado/interação, não por comando de
        voz). Ex.: source="interaction", reason="riu de três piadas".

        Devolve (antes, depois), ou None se não conseguiu gravar: aí a
        mudança é desfeita, para o runtime não divergir do disco.
        """

        previous_value = personality_state.get(param)
        had_override = param in self.user_overrides
        previous_override = self.user_overrides.get(param)

        personality_state.set(param, value)

        final_value = personality_state.get(param)

        self.user_overrides[param] = final_value

        saved = await asyncio.to_thread(self.save_personality_state)

        if not saved:
            personality_state.set(param, previous_value)

            if had_override:
                self.user_overrides[param] = previous_override
            else:
                self.user_overrides.pop(param, None)

            logger.warning(
                f"Personalidade: não consegui gravar {param}={final_value}; "
                "mudança desfeita"
            )

            return None

        await asyncio.to_thread(
            personality_persistence.record_change,
            self.persona.id,
            param,
            previous_value,
            final_value,
            reason,
            source,
            self.persona.version
        )

        logger.info(
            f"Personalidade mudou: {param} {previous_value} -> "
            f"{final_value} (origem={source or '?'}, motivo={reason!r})"
        )

        return previous_value, final_value

    def build_messages(
        self,
        user_text: str
    ) -> list[dict[str, str]]:

        system_prompt = (
            self.prompt_builder
            .build_system_prompt(
                self.persona,
                since_last_seconds=self._expired_gap_seconds()
            )
        )

        messages = [
            {
                "role": "system",
                "content": system_prompt
            }
        ]

        memory_context = memory_manager.build_memory_context(
            user_text=user_text
        )

        if memory_context:

            messages.append(
                {
                    "role": "system",
                    "content": (
                        "MEMÓRIAS RELEVANTES:\n"
                        f"{memory_context}\n\n"
                        "Use essas memórias apenas quando forem úteis para responder. "
                        "Não mencione que está usando memória."
                    )
                }
            )

        messages.extend(
            conversation_manager.get_history()
        )

        messages.append(
            {
                "role": "user",
                "content": user_text
            }
        )

        return messages

    async def generate_spontaneous(
        self,
        instruction: str,
        llm_provider=None,
        purpose: str = "proactive",
        max_tokens: int | None = 160
    ) -> "Reply | None":

        """
        Fala por iniciativa própria (F2.3): prompt completo do Cosmo,
        memórias e uma instrução curta do que dizer. Sem histórico (o
        assunto antigo já esfriou). None se só a camada de templates
        respondeu ou se não sobrou texto: quem chama usa a reserva.
        """

        system_prompt = self.prompt_builder.build_system_prompt(
            self.persona,
            since_last_seconds=self._expired_gap_seconds()
        )

        messages = [
            {
                "role": "system",
                "content": system_prompt
            }
        ]

        try:

            memory_context = memory_manager.build_memory_context(
                user_text=instruction
            )

        except Exception as error:

            logger.debug(
                f"Fala espontânea sem memórias: {error}"
            )

            memory_context = ""

        if memory_context:

            messages.append(
                {
                    "role": "system",
                    "content": (
                        "MEMÓRIAS RELEVANTES:\n"
                        f"{memory_context}\n\n"
                        "Use só se combinar com o assunto. "
                        "Não mencione que está usando memória."
                    )
                }
            )

        messages.append(
            {
                "role": "user",
                "content": SPONTANEOUS_PROMPT.format(
                    instruction=instruction.strip()
                )
            }
        )

        if llm_provider is None:

            from cosmo.ai.llm.router import get_llm_router

            llm_provider = get_llm_router()

        if getattr(llm_provider, "supports_purpose", False):

            result = await llm_provider.generate(
                messages,
                purpose=purpose,
                max_tokens=max_tokens
            )

        else:

            result = await llm_provider.generate(
                messages
            )

        if getattr(result, "layer", None) == "template":
            return None

        text = getattr(result, "text", result)

        if not isinstance(text, str):
            return None

        emotion, text = parse_emotion(text)
        text = speech_filter(text)

        if not text:
            return None

        return Reply(text, emotion)

    # Comandos que apagam/desligam: na janela de continuação (sem wake
    # word) só valem se a pessoa chamou "cosmo" na frase.
    DESTRUCTIVE_COMMANDS = {
        "system_shutdown",
        "system_restart",
        "memory_clear",
    }

    async def generate(
        self,
        user_text: str,
        llm_provider=None,
        allow_destructive: bool = True,
        speech=None
    ) -> str:

        """
        Resposta (Reply: texto sem a tag + emoção). Com `speech`
        (SpeechStream) e um LLM com streaming, as frases vão para a fala
        enquanto chegam; comandos locais e erros seguem sem streaming
        (speech.started fica False).
        """

        user_text = user_text.strip()

        if not user_text:
            return fallback_manager.stt_empty()

        try:

            local_command = local_command_parser.parse(
                user_text
            )

            if (
                local_command in self.DESTRUCTIVE_COMMANDS
                and not allow_destructive
            ):

                logger.info(
                    f"Comando {local_command} ignorado: veio da janela "
                    f"sem chamar 'cosmo'; segue como conversa"
                )

                local_command = None

            if local_command:

                response_text = local_command_handler.handle(
                    local_command
                )

                if response_text:

                    conversation_manager.add_user_message(
                        user_text
                    )

                    conversation_manager.add_assistant_message(
                        response_text
                    )

                    memory_manager.process_interaction(
                        user_text=user_text,
                        assistant_text=response_text,
                        extract_memories=False
                    )

                    return response_text

            messages = self.build_messages(
                user_text
            )

            if llm_provider is None:

                from cosmo.ai.llm.router import get_llm_router

                llm_provider = get_llm_router()

            if can_stream(llm_provider, speech):

                response_text = await stream_llm(
                    llm_provider,
                    messages,
                    speech,
                    purpose="chat"
                )

            else:

                response_text = await call_llm(
                    llm_provider,
                    messages,
                    purpose="chat"
                )

            conversation_manager.add_user_message(
                user_text
            )

            conversation_manager.add_assistant_message(
                response_text
            )

            memory_manager.process_interaction(
                user_text=user_text,
                assistant_text=response_text,
                extract_memories=True
            )

            return response_text

        except Exception as error:

            logger.exception(
                f"Erro ao gerar resposta: {error}"
            )

            if speech is not None and speech.started:

                # A fala já começou: não emenda a frase de erro; o turno
                # fica no histórico com o que já foi falado.
                try:

                    conversation_manager.add_user_message(user_text)
                    conversation_manager.add_assistant_message(speech.text)

                except Exception as history_error:

                    logger.warning(
                        f"Falha ao guardar o turno interrompido: {history_error}"
                    )

                return Reply(speech.text, speech.emotion)

            return fallback_manager.llm_error()


response_generator = ResponseGenerator()