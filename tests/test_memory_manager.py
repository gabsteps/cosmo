from cosmo.cognition.memory.memory_manager import (
    memory_manager
)

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.data.database.repositories.memory_repository import (
    memory_repository
)

from cosmo.data.database.repositories.conversation_repository import (
    conversation_repository
)


def main():

    # Este teste parte da memória desligada (o settings liga na F4 R2) e
    # liga cada parte quando precisa.
    config.data["memory"]["extraction_enabled"] = False
    config.data["memory"]["retrieval_enabled"] = False

    user_id = memory_manager.default_user_id

    conversation_repository.clear_history(
        user_id
    )

    memory_manager.clear_user_memory()

    # Sem regex na fala (F3.5): o turno é guardado, mas nada vira
    # memória sem a marcação estruturada do LLM.
    memory_manager.process_interaction(
        user_text="Eu prefiro respostas curtas e diretas.",
        assistant_text="Entendido.",
        extract_memories=True
    )

    assert memory_repository.get_recent_memories(user_id=user_id, limit=10) == []

    history = conversation_repository.get_recent_conversation_context(
        user_id=user_id,
        limit=2
    )

    assert len(history) == 2

    # [lembrar: ...] só com a extração ligada.
    tags = [("lembrar", "o Gabriel prefere respostas curtas e diretas")]

    memory_manager.process_interaction(
        user_text="lembra que eu prefiro respostas curtas",
        assistant_text="Pode deixar!",
        tags=tags
    )

    assert memory_repository.get_recent_memories(user_id=user_id, limit=10) == []

    config.data["memory"]["extraction_enabled"] = True

    try:

        assert "[lembrar:" in memory_manager.extraction_rule()

        for _ in range(2):
            memory_manager.process_interaction(
                user_text="lembra que eu prefiro respostas curtas",
                assistant_text="Pode deixar!",
                tags=tags
            )

        # Vazia ou ruído não entra.
        memory_manager.process_interaction(
            user_text="lembra disso",
            assistant_text="Hum...",
            tags=[("lembrar", "  "), ("lembrar", "sei lá")]
        )

    finally:
        config.data["memory"]["extraction_enabled"] = False

    memories = memory_repository.get_recent_memories(
        user_id=user_id,
        limit=10
    )

    assert len(memories) == 1, [dict(m) for m in memories]
    assert memories[0]["category"] == "explicit"
    assert memories[0]["content"] == "O Gabriel prefere respostas curtas e diretas."
    assert memories[0]["person_id"] is None

    # Injeção geral desligada por padrão; ligada, busca por FTS5.
    assert memory_manager.build_memory_context("respostas curtas?") == ""

    config.data["memory"]["retrieval_enabled"] = True

    try:

        context = memory_manager.build_memory_context("quero respostas curtas")
        assert "respostas curtas" in context.lower(), context
        assert memory_manager.build_memory_context("qual é o próximo passo?") == ""

    finally:
        config.data["memory"]["retrieval_enabled"] = False

    memory_manager.clear_user_memory()

    print(
        "[TEST] MemoryManager (saída estruturada + FTS5) validado com sucesso."
    )


if __name__ == "__main__":
    main()
