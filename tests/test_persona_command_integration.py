import asyncio
import json
import re
import tempfile

from pathlib import Path

from cosmo.cognition.response.response_generator import (
    response_generator
)

from cosmo.cognition.conversation.conversation_manager import (
    conversation_manager
)

from cosmo.cognition.personality.personality_state import (
    personality_state
)

from cosmo.cognition.personality.personality_persistence import (
    personality_persistence
)

from cosmo.core.fallback.fallback_manager import (
    fallback_manager
)


FORBIDDEN_IN_CONFIRMATION = (
    r"par[aâ]metro",
    r"%",
    r"nome interno",
    r"\bhonesty\b",
    r"\bsarcasm\b",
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

        return (
            "Resposta mock do LLM."
        )


async def test_incomplete_command_does_not_call_llm():

    print(
        "\n[TEST] comando incompleto não deve chamar LLM"
    )

    conversation_manager.clear()

    llm_provider = MockLLMProvider()

    response = await response_generator.generate(
        user_text="reduza o nível de honestidade para",
        llm_provider=llm_provider
    )

    print(
        f"[TEST] resposta: {response}"
    )

    assert llm_provider.calls == 0

    assert response == fallback_manager.command_incomplete()

    history = conversation_manager.get_history()

    assert history[-2]["role"] == "user"
    assert history[-1]["role"] == "assistant"

    print(
        "[TEST] comando incompleto bloqueado corretamente"
    )


async def test_complete_command_changes_runtime_state():

    print(
        "\n[TEST] comando completo deve alterar personality_state"
    )

    conversation_manager.clear()

    llm_provider = MockLLMProvider()

    personality_state.set(
        "honesty",
        95
    )

    response = await response_generator.generate(
        user_text="abaixe honestidade para vinte por cento",
        llm_provider=llm_provider
    )

    print(
        f"[TEST] resposta: {response}"
    )

    assert personality_state.get(
        "honesty"
    ) == 20

    assert llm_provider.calls == 1

    # Confirmação: pedido em linguagem de criança, sem termos técnicos.
    system_prompt = llm_provider.last_messages[0]["content"]
    request = llm_provider.last_messages[-1]["content"]

    print(f"[TEST] pedido de confirmação: {request}")

    assert request == "Pedido: menos honestidade, 20", request

    for term in FORBIDDEN_IN_CONFIRMATION:
        assert not re.search(term, system_prompt.lower()), term
        assert not re.search(term, request.lower()), term

    # Estado salvo: só os ajustes do usuário (overrides), com a versão
    # do perfil; o runtime continua com os 18 parâmetros.
    data = json.loads(
        personality_persistence.state_file.read_text(encoding="utf-8")
    )

    assert data["version"] == response_generator.persona.version
    assert data["parameters"] == {"honesty": 20}, data
    assert len(personality_state.all()) == len(
        response_generator.persona.parameters
    )

    print(
        "[TEST] comando completo alterou runtime corretamente"
    )


async def test_informal_command_is_recognized():

    print(
        "\n[TEST] imperativo informal ('aumenta o sarcasmo para 80')"
    )

    conversation_manager.clear()

    llm_provider = MockLLMProvider()

    personality_state.set("sarcasm", 40)

    await response_generator.generate(
        user_text="aumenta o sarcasmo para 80",
        llm_provider=llm_provider
    )

    assert personality_state.get("sarcasm") == 80
    assert llm_provider.calls == 1
    assert llm_provider.last_messages[-1]["content"] == "Pedido: mais sarcasmo, 80"

    print("[TEST] imperativo informal reconhecido")


async def test_restart_preserves_and_accumulates():

    print(
        "\n[TEST] ajustes acumulam e sobrevivem a um restart"
    )

    from cosmo.cognition.response.response_generator import (
        ResponseGenerator
    )

    conversation_manager.clear()

    llm_provider = MockLLMProvider()

    await response_generator.generate(
        user_text="aumenta o humor para 70",
        llm_provider=llm_provider
    )

    await response_generator.generate(
        user_text="diminui a curiosidade para 30",
        llm_provider=llm_provider
    )

    expected = {"honesty": 20, "sarcasm": 80, "humor": 70, "curiosity": 30}

    data = json.loads(
        personality_persistence.state_file.read_text(encoding="utf-8")
    )

    assert data["parameters"] == expected, data

    # "Restart": um ResponseGenerator novo relê o estado do disco.
    personality_state.load_from_persona({})

    restarted = ResponseGenerator()

    assert restarted.user_overrides == expected, restarted.user_overrides

    for param, value in expected.items():
        assert personality_state.get(param) == value, param

    defaults = restarted.persona.parameters

    assert personality_state.get("imagination") == defaults["imagination"]
    assert len(personality_state.all()) == len(defaults)

    history = personality_persistence.read_history()

    assert [(h["parameter"], h["to"]) for h in history] == [
        ("honesty", 20), ("sarcasm", 80), ("humor", 70), ("curiosity", 30)
    ], history
    assert history[-1]["spoken"] == "diminui a curiosidade para 30"
    assert history[-1]["from"] == defaults["curiosity"]

    print("[TEST] restart preservou os 4 ajustes; histórico com 4 mudanças")


async def test_save_failure_does_not_confirm():

    print(
        "\n[TEST] falha ao gravar: não confirma e desfaz a mudança"
    )

    conversation_manager.clear()

    llm_provider = MockLLMProvider()

    working_file = personality_persistence.state_file
    before_overrides = dict(response_generator.user_overrides)
    before_humor = personality_state.get("humor")

    blocker = working_file.parent / "bloqueio"
    blocker.write_text("x", encoding="utf-8")

    personality_persistence.state_file = blocker / "personality_state.json"

    try:
        response = await response_generator.generate(
            user_text="aumenta o humor para 99",
            llm_provider=llm_provider
        )

    finally:
        personality_persistence.state_file = working_file

    print(f"[TEST] resposta: {response}")

    assert response == fallback_manager.personality_save_failed()
    assert llm_provider.calls == 0
    assert personality_state.get("humor") == before_humor
    assert response_generator.user_overrides == before_overrides

    print("[TEST] sem confirmação falsa; runtime igual ao que está salvo")


async def test_common_text_goes_to_llm():

    print(
        "\n[TEST] texto comum deve ir para LLM"
    )

    conversation_manager.clear()

    llm_provider = MockLLMProvider()

    response = await response_generator.generate(
        user_text="faça uma piada curta",
        llm_provider=llm_provider
    )

    print(
        f"[TEST] resposta: {response}"
    )

    assert llm_provider.calls == 1

    assert response == (
        "Resposta mock do LLM."
    )

    assert llm_provider.last_messages[0]["content"].startswith(
        "Você é o Cosmo"
    )

    print(
        "[TEST] texto comum encaminhado ao LLM corretamente"
    )


async def main():

    original_state_file = personality_persistence.state_file
    original_parameters = personality_state.all()

    with tempfile.TemporaryDirectory() as tmp:

        # Estado de teste numa pasta temporária (nunca o data/state/ real).
        personality_persistence.state_file = (
            Path(tmp) / "personality_state.json"
        )
        original_overrides = response_generator.user_overrides
        response_generator.user_overrides = {}

        try:
            await test_incomplete_command_does_not_call_llm()

            await test_complete_command_changes_runtime_state()

            await test_informal_command_is_recognized()

            await test_restart_preserves_and_accumulates()

            await test_save_failure_does_not_confirm()

            await test_common_text_goes_to_llm()

        finally:
            personality_persistence.state_file = original_state_file
            response_generator.user_overrides = original_overrides
            personality_state.load_from_persona(original_parameters)
            conversation_manager.clear()

    print(
        "\n[TEST] Integração de comandos de personalidade validada com sucesso."
    )


if __name__ == "__main__":
    asyncio.run(
        main()
    )
