from cosmo.cognition.conversation.conversation_manager import (
    ConversationManager,
    conversation_manager,
    truncate_words,
)


class FakeClock:

    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_limit_from_config():

    conversation_manager.clear()

    for index in range(20):
        conversation_manager.add_user_message(
            f"user {index}"
        )

        conversation_manager.add_assistant_message(
            f"assistant {index}"
        )

    history = conversation_manager.get_history()

    print(
        f"[TEST] tamanho do histórico: {len(history)}"
    )

    # settings.yaml: history_max_messages 6 (3 trocas).
    assert conversation_manager.max_messages == 6
    assert len(history) == 6
    assert history[0]["content"] == "user 17"
    assert history[-1]["content"] == "assistant 19"
    assert set(history[0]) == {"role", "content"}, "sem o timestamp interno"

    conversation_manager.clear()

    print("[TEST] limite de mensagens vindo da config")


def test_expires_by_time():

    clock = FakeClock()
    manager = ConversationManager(
        max_messages=6, max_age_seconds=300, max_chars=300, clock=clock
    )

    manager.add_user_message("oi")
    manager.add_assistant_message("oi!")

    clock.now += 200
    manager.add_user_message("e o gato?")
    manager.add_assistant_message("dormindo")

    assert len(manager.get_history()) == 4

    # A 1ª troca passou da janela; a 2ª ainda vale.
    clock.now += 150
    history = manager.get_history()
    assert [m["content"] for m in history] == ["e o gato?", "dormindo"]

    # Última troca com mais de 300 s: tudo some.
    clock.now += 151
    assert manager.get_history() == []
    assert manager.seconds_since_last() == 301
    assert manager.size() == 4, "guardado, só não vai pro prompt"

    # Resposta solta no início (a pergunta expirou) não entra.
    manager.clear()
    manager.add_user_message("pergunta")
    clock.now += 1
    manager.add_assistant_message("resposta")
    clock.now += 299.5
    assert manager.get_history() == []

    assert ConversationManager(clock=clock).seconds_since_last() is None

    print("[TEST] histórico expira por tempo")


def test_truncates_messages():

    assert truncate_words("curto", 300) == "curto"

    long_text = "palavra " * 60  # 480 caracteres
    cut = truncate_words(long_text, 300)

    assert len(cut) <= 301 and cut.endswith("palavra…"), cut

    manager = ConversationManager(
        max_messages=6, max_age_seconds=300, max_chars=20, clock=FakeClock()
    )
    manager.add_user_message("um dois três quatro cinco seis sete")

    assert manager.get_history()[0]["content"] == "um dois três quatro…"

    print("[TEST] mensagens longas cortadas na palavra com …")


def main():

    test_limit_from_config()
    test_expires_by_time()
    test_truncates_messages()

    print(
        "[TEST] ConversationManager validado com limite de histórico."
    )


if __name__ == "__main__":
    main()
