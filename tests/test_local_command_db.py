from cosmo.core.commands.local_command_parser import (
    local_command_parser
)


def main():

    assert local_command_parser.parse(
        "diagnóstico"
    ) == "system_status"

    assert local_command_parser.parse(
        "diagnóstico do sistema"
    ) == "system_status"

    assert local_command_parser.parse(
        "o que você lembra sobre mim"
    ) == "memory_list"

    assert local_command_parser.parse(
        "limpar minhas memórias"
    ) == "memory_clear"

    assert local_command_parser.parse(
        "faça uma piada curta"
    ) is None

    # Frase inteira, com cortesias só nas pontas.
    should_match = {
        "cosmo, desligar sistema por favor": "system_shutdown",
        "Desligar.": "system_shutdown",
        "cosmo desligar agora": "system_shutdown",
        "reiniciar, por favor": "system_restart",
        "reiniciar cosmo": "system_restart",
        "cosmo status do sistema": "system_status",
        "Status!": "system_status",
        "ei cosmo, diagnóstico": "system_status",
        "status do cosmo": "system_status",
        "O que você lembra sobre mim?": "memory_list",
        "cosmo, o que você sabe sobre mim?": "memory_list",
        "limpar minhas memórias, por favor": "memory_clear",
        "Cosmo, pode desligar?": "system_shutdown",
        "desligar o sistema agora mesmo": "system_shutdown",
        "obrigado, desligar": "system_shutdown",
        "por gentileza, reiniciar o sistema": "system_restart",
        "favor listar memórias": "memory_list",
        "obrigada cosmo, status": "system_status",
    }

    should_not_match = (
        "você sabe desligar a luz?",
        "como desligar a luz",
        "vou desligar o computador e já volto",
        "precisa reiniciar o roteador",
        "qual o estado do brasil",
        "qual é o status da entrega",
        "você lembra sobre mim quando eu era pequeno?",
        "não quero limpar memórias agora não, só tava falando",
        "cosmo, por que desligar",
        "pode desligar a luz da sala?",
        "obrigado por desligar a tv",
        "o estado mesmo é bonito",
        "status social é bobagem",
    )

    for text, intent in should_match.items():
        result = local_command_parser.parse(text)
        assert result == intent, f"{text!r}: {result!r} (esperado {intent!r})"

    for text in should_not_match:
        result = local_command_parser.parse(text)
        assert result is None, f"{text!r} não devia casar: {result!r}"

    print(
        "[TEST] LocalCommandParser com banco validado com sucesso."
    )


if __name__ == "__main__":
    main()