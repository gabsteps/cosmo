import asyncio

from cosmo.cognition.response.response_generator import (
    response_generator
)

from cosmo.cognition.memory.memory_manager import (
    memory_manager
)

from cosmo.data.database.repositories.memory_repository import (
    memory_repository
)

from cosmo.data.database.repositories.conversation_repository import (
    conversation_repository
)

from cosmo.cognition.conversation.conversation_manager import (
    conversation_manager
)


class MockLLMProvider:

    def __init__(self):

        self.calls = 0
        self.last_messages = None

    async def generate(
        self,
        messages
    ):

        self.calls += 1
        self.last_messages = messages

        return "Resposta mock do LLM."


async def main():

    from cosmo.core.config.settings_manager import config

    # Parte da injeção geral desligada (o settings liga na F4 R2; o
    # caminho ligado e por pessoa está em test_people_r2).
    config.data["memory"]["retrieval_enabled"] = False

    user_id = memory_manager.default_user_id

    conversation_manager.clear()

    conversation_repository.clear_history(
        user_id
    )

    memory_manager.clear_user_memory()

    llm_provider = MockLLMProvider()

    response = await response_generator.generate(
        user_text="Eu prefiro respostas curtas e diretas.",
        llm_provider=llm_provider
    )

    assert response == "Resposta mock do LLM."
    assert llm_provider.calls == 1

    # Sem regex na fala (F3.5): nada vira memória sem a marcação do LLM.
    memories = memory_repository.get_recent_memories(
        user_id=user_id,
        limit=10
    )

    assert memories == []

    memory_repository.add_memory_if_new(
        user_id=user_id,
        category="preference",
        content="O Gabriel prefere respostas curtas.",
        importance=3
    )

    llm_provider_2 = MockLLMProvider()

    await response_generator.generate(
        user_text="qual é o próximo passo? respostas curtas, tá?",
        llm_provider=llm_provider_2
    )

    messages = llm_provider_2.last_messages

    # Injeção geral de memórias desligada por config (memory.retrieval_enabled).
    memory_system_messages = [
        message
        for message in messages
        if (
            message["role"] == "system"
            and "MEMÓRIAS RELEVANTES" in message["content"]
        )
    ]

    assert memory_system_messages == []

    # Persona nova: prompt enxuto em PT-BR, com a parte fixa primeiro.
    persona_prompt = messages[0]["content"]

    assert messages[0]["role"] == "system"
    assert persona_prompt.startswith("Você é o Cosmo, ")
    # F1.7: +60 (hora no fim + regra de ouvir errado/não repetir).
    # F1.6: +80 (regra da [emoção] no início).
    # F3.3 + F3.4: +140 ("Evite repetir" e o mundo no fim).
    assert len(persona_prompt) <= 2180, len(persona_prompt)
    assert persona_prompt.splitlines()[-1].startswith("Agora: ")
    assert messages[-1] == {
        "role": "user",
        "content": "qual é o próximo passo? respostas curtas, tá?"
    }

    memory_manager.clear_user_memory()

    print(
        "[TEST] Integração de memória no ResponseGenerator validada com sucesso."
    )


if __name__ == "__main__":
    asyncio.run(
        main()
    )
