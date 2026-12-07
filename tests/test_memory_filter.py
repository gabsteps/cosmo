from cosmo.cognition.memory.memory_filter import (
    memory_filter
)


def main():

    assert memory_filter.is_valid(
        {
            "content": "Preferência do usuário: Eu prefiro respostas curtas."
        }
    ) is True

    # Sem filtro de dados sensíveis (decisão de 2026-12-06): só a
    # validação estrutural (tamanho mínimo e ruído do STT).
    assert memory_filter.is_valid(
        {
            "content": "Minha senha é 123456"
        }
    ) is True

    assert memory_filter.is_valid(
        {
            "content": "hum"
        }
    ) is False

    assert memory_filter.is_valid(
        {
            "content": "não sei"
        }
    ) is False

    assert memory_filter.is_valid({"content": ""}) is False

    # Aprendizado curto ("Azul") vale com min_length menor.
    assert memory_filter.is_valid({"content": "Azul"}) is False
    assert memory_filter.is_valid({"content": "Azul"}, min_length=3) is True
    assert memory_filter.is_valid({"content": "sei lá."}, min_length=3) is False

    print(
        "[TEST] MemoryFilter com banco validado com sucesso."
    )


if __name__ == "__main__":
    main()
