import asyncio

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

from cosmo.cognition.personality.personality_command_parser import (
    personality_command_parser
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

    return text.strip()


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

        register_system_prompt_source(
            "persona_confirmation_compact",
            lambda: self.prompt_builder.build_compact_confirmation_prompt(
                self.persona
            )
        )

    def build_compact_prompt(self) -> str:

        return self.prompt_builder.build_compact_prompt(
            self.persona
        )

    def load_personality(self) -> None:

        """
        Defaults do YAML + ajustes PERMANENTES do usuário (feitos por
        voz), mesclados. Não chame dentro de build_messages(), senão
        os ajustes desta execução seriam perdidos.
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
        Grava os ajustes do usuário. Guarda todo parâmetro que ele já
        ajustou (mesmo se igual ao default atual), para que uma versão
        futura do perfil com outro default não apague a escolha dele.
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
        spoken_text: str = ""
    ) -> tuple[int, int] | None:

        """
        Aplica, persiste (fora do loop, com fsync) e registra no
        histórico. Devolve (antes, depois), ou None se não conseguiu
        gravar: aí a mudança é desfeita, para o runtime não divergir
        do que está salvo.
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
            spoken_text,
            self.persona.version
        )

        logger.info(
            f"Personalidade moldada: {param} {previous_value} -> "
            f"{final_value} ({spoken_text!r})"
        )

        return previous_value, final_value

    def build_messages(
        self,
        user_text: str
    ) -> list[dict[str, str]]:

        system_prompt = (
            self.prompt_builder
            .build_system_prompt(
                self.persona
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

    def build_personality_confirmation_messages(
        self,
        spoken_param: str,
        param: str,
        value: int,
        previous_value: int | None = None
    ) -> list[dict[str, str]]:

        system_prompt = (
            self.prompt_builder
            .build_personality_confirmation_prompt(
                self.persona
            )
        )

        messages = [
            {
                "role": "system",
                "content": system_prompt
            },
            {
                "role": "user",
                "content": (
                    self.prompt_builder
                    .build_personality_confirmation_request(
                        spoken_param=spoken_param,
                        value=value,
                        previous_value=previous_value
                    )
                )
            }
        ]

        return messages

    async def generate_personality_confirmation(
        self,
        spoken_param: str,
        param: str,
        value: int,
        llm_provider,
        previous_value: int | None = None
    ) -> str:

        messages = self.build_personality_confirmation_messages(
            spoken_param=spoken_param,
            param=param,
            value=value,
            previous_value=previous_value
        )

        return await call_llm(
            llm_provider,
            messages,
            purpose="personality_confirmation"
        )

    async def generate(
        self,
        user_text: str,
        llm_provider=None
    ) -> str:

        user_text = user_text.strip()

        if not user_text:
            return fallback_manager.stt_empty()

        try:

            local_command = local_command_parser.parse(
                user_text
            )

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

            parse_result = personality_command_parser.parse(
                user_text
            )

            if (
                parse_result.is_personality_command
                and not parse_result.is_complete
            ):

                response_text = fallback_manager.command_incomplete()

                conversation_manager.add_user_message(
                    user_text
                )

                conversation_manager.add_assistant_message(
                    response_text
                )

                return response_text

            if parse_result.is_complete and parse_result.command:

                command = parse_result.command

                change = await self.apply_personality_change(
                    param=command.param,
                    value=command.value,
                    spoken_text=user_text
                )

                if change is None:
                    # Não gravou: não confirma uma mudança que não ficou.
                    response_text = fallback_manager.personality_save_failed()

                    conversation_manager.add_user_message(
                        user_text
                    )

                    conversation_manager.add_assistant_message(
                        response_text
                    )

                    return response_text

                previous_value, final_value = change

                response_text = await self.generate_personality_confirmation(
                    spoken_param=command.spoken_param,
                    param=command.param,
                    value=final_value,
                    llm_provider=llm_provider,
                    previous_value=previous_value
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
                    extract_memories=False
                )

                return response_text

            messages = self.build_messages(
                user_text
            )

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

            return fallback_manager.llm_error()


response_generator = ResponseGenerator()