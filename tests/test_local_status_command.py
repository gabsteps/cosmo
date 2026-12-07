import asyncio

from cosmo.cognition.response.response_generator import (
    response_generator
)

from cosmo.cognition.conversation.conversation_manager import (
    conversation_manager
)

from cosmo.core.runtime.runtime_state import (
    runtime_state
)


class MockLLMProvider:

    def __init__(self):
        self.calls = 0

    async def generate(
        self,
        messages
    ):
        self.calls += 1
        return "Resposta do LLM. Isso não deveria aparecer."


async def main():

    conversation_manager.clear()

    runtime_state.set_idle()

    llm_provider = MockLLMProvider()

    response = await response_generator.generate(
        user_text="cosmo status do sistema",
        llm_provider=llm_provider
    )

    print(
        response
    )

    assert llm_provider.calls == 0

    # Na voz do Cosmo, mas com a informação útil para o operador.
    assert "Tô" in response
    assert "Acordei faz" in response
    assert "tropeço" in response.lower()

    lowered = response.lower()

    for term in ("sistema", "status", "cpu", "listener", "runtime", "robô"):
        assert term not in lowered, term

    from cosmo.core.commands.local_command_handler import (
        local_command_handler,
        format_duration
    )

    assert format_duration(3725) == "1 hora e 2 minutos"
    assert format_duration(30) == "menos de um minuto"

    text = local_command_handler.format_status(
        {
            "uptime_seconds": 7260,
            "system": {
                "temperature_celsius": 72.4,
                "cpu_percent": 41.0,
                "memory_percent": 80.2,
                "disk_percent": 91,
            },
            "llm": {
                "providers": {
                    "groq": "ok",
                    "gemini": "cooling",
                    "openrouter": "no_quota",
                    "cloudflare": "disabled",
                }
            },
            "queue_size": 2,
            "listener_errors": 1,
            "listener_timeouts": 0,
            "events_failed": 0,
            "last_error": "TimeoutError no listener",
        }
    )

    print(text)

    assert "2 horas" in text
    assert "quente, uns 72 graus" in text
    assert "força 41 de 100" in text
    assert "80 por cento cheia" in text
    assert "91 por cento" in text
    assert "Das minhas 3 fontes de ideias, 1 tá funcionando" in text
    assert "gemini e openrouter tão de folga" in text
    assert "2 coisas na fila" in text
    assert "1 erro" in text
    assert "TimeoutError no listener" in text

    print(
        "[TEST] Comando local de status validado com sucesso."
    )


if __name__ == "__main__":
    asyncio.run(
        main()
    )
