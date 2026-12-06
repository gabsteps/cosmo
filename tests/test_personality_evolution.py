"""
Personalidade permanente sem comandos de voz.

- "Aumenta o humor para 70" é conversa normal: vai para o LLM e não
  muda nada.
- apply_personality_change (ponto de entrada da futura personalidade
  evolutiva) persiste cada mudança, acumula, sobrevive a um restart e
  registra origem e motivo no histórico; se não grava, desfaz.
"""

import asyncio
import json

from cosmo.cognition.personality.personality_persistence import (
    personality_persistence
)

from cosmo.cognition.response.response_generator import (
    ResponseGenerator,
    response_generator
)

from cosmo.cognition.conversation.conversation_manager import (
    conversation_manager
)

from cosmo.cognition.personality.personality_state import (
    personality_state
)


class MockLLMProvider:

    def __init__(self):
        self.calls = 0
        self.last_messages = None

    async def generate(self, messages):
        self.calls += 1
        self.last_messages = messages
        return "Resposta mock do LLM."


async def test_voice_commands_are_just_conversation():

    print("\n[TEST] pedidos de mudança de jeito viram conversa")

    before = personality_state.all()

    for text in (
        "aumenta o humor para 70",
        "reduza a honestidade para",
        "abaixe o sarcasmo para vinte por cento",
        "Cosmo, coloca a curiosidade em 90, por favor",
    ):
        conversation_manager.clear()

        llm = MockLLMProvider()

        response = await response_generator.generate(
            user_text=text,
            llm_provider=llm
        )

        assert response == "Resposta mock do LLM.", (text, response)
        assert llm.calls == 1, text
        assert llm.last_messages[-1] == {"role": "user", "content": text}
        assert llm.last_messages[0]["content"].startswith("Você é o Cosmo")

    assert personality_state.all() == before, "nada mudou"
    assert not personality_persistence.state_file.exists(), "nada foi gravado"
    assert personality_persistence.read_history() == []

    print("[TEST] 4 pedidos foram para a conversa; estado intacto")


async def test_changes_persist_accumulate_and_survive_restart():

    print("\n[TEST] apply_personality_change: persiste, acumula, restart")

    defaults = response_generator.persona.parameters

    first = await response_generator.apply_personality_change(
        "humor", 70, reason="riu muito hoje", source="interaction"
    )
    second = await response_generator.apply_personality_change(
        "curiosity", 95, reason="aprendeu sobre planetas", source="learning"
    )

    assert first == (defaults["humor"], 70), first
    assert second == (defaults["curiosity"], 95), second

    expected = {"humor": 70, "curiosity": 95}

    data = json.loads(
        personality_persistence.state_file.read_text(encoding="utf-8")
    )

    assert data["parameters"] == expected, data
    assert data["version"] == response_generator.persona.version

    # "Restart": um ResponseGenerator novo relê o disco.
    personality_state.load_from_persona({})

    restarted = ResponseGenerator()

    assert restarted.user_overrides == expected, restarted.user_overrides
    assert personality_state.get("humor") == 70
    assert personality_state.get("curiosity") == 95
    assert personality_state.get("imagination") == defaults["imagination"]
    assert len(personality_state.all()) == len(defaults)

    history = personality_persistence.read_history()

    assert [(h["parameter"], h["from"], h["to"], h["source"], h["reason"]) for h in history] == [
        ("humor", defaults["humor"], 70, "interaction", "riu muito hoje"),
        ("curiosity", defaults["curiosity"], 95, "learning", "aprendeu sobre planetas"),
    ], history

    print("[TEST] 2 mudanças acumuladas, restart preservou, histórico com origem e motivo")


async def test_save_failure_reverts():

    print("\n[TEST] falha ao gravar desfaz a mudança")

    working_file = personality_persistence.state_file
    before_overrides = dict(response_generator.user_overrides)
    before_humor = personality_state.get("humor")
    before_history = len(personality_persistence.read_history())

    blocker = working_file.parent / "bloqueio"
    blocker.write_text("x", encoding="utf-8")

    personality_persistence.state_file = blocker / "personality_state.json"

    try:
        result = await response_generator.apply_personality_change(
            "humor", 5, reason="teste", source="test"
        )

    finally:
        personality_persistence.state_file = working_file

    assert result is None
    assert personality_state.get("humor") == before_humor
    assert response_generator.user_overrides == before_overrides
    assert len(personality_persistence.read_history()) == before_history

    print("[TEST] sem gravação: runtime e histórico intactos")


async def test_emojis_never_reach_the_voice():

    print("\n[TEST] emojis da resposta do LLM não vão para a voz")

    from cosmo.cognition.response.response_generator import strip_emojis

    class EmojiLLM(MockLLMProvider):
        async def generate(self, messages):
            self.calls += 1
            return "Oi! Tô animado, tipo um foguete 🚀! Já tô correndo na imaginação! 😜👍🏽"

    conversation_manager.clear()

    response = await response_generator.generate(
        user_text="me conta uma novidade",
        llm_provider=EmojiLLM()
    )

    assert response == "Oi! Tô animado, tipo um foguete! Já tô correndo na imaginação!", response
    assert strip_emojis("Coração ❤️ e estrela ⭐ ok") == "Coração e estrela ok"
    assert strip_emojis("Ação, pão, você, é 1º!") == "Ação, pão, você, é 1º!"
    assert strip_emojis("Lá fora tá 25 °C.") == "Lá fora tá 25 °C."

    print("[TEST] emojis removidos; acentos mantidos")


async def main():

    # Estado de teste numa pasta temporária (COSMO_STATE_DIR, definido
    # em tests/__init__.py): nunca o data/state/ real.
    original_overrides = response_generator.user_overrides
    original_parameters = personality_state.all()

    response_generator.user_overrides = {}
    personality_state.load_from_persona(response_generator.persona.parameters)

    for path in (
        personality_persistence.state_file,
        personality_persistence.history_file,
    ):
        if path.exists():
            path.unlink()

    try:
        await test_voice_commands_are_just_conversation()
        await test_changes_persist_accumulate_and_survive_restart()
        await test_save_failure_reverts()
        await test_emojis_never_reach_the_voice()

    finally:
        response_generator.user_overrides = original_overrides
        personality_state.load_from_persona(original_parameters)
        conversation_manager.clear()

    print("\n[TEST] Personalidade permanente (sem comandos de voz) validada com sucesso.")


if __name__ == "__main__":
    asyncio.run(main())
