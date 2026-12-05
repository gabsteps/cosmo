"""
PersonalityCommandParser: formato estrito (verbo no início, parâmetro
logo depois, número só depois de preposição), com o banco do robô e
só com as listas reserva (sem banco).
"""

from pathlib import Path

from cosmo.cognition.personality import personality_command_parser as module
from cosmo.cognition.personality.personality_command_parser import (
    personality_command_parser
)
from cosmo.cognition.personality.persona_manager import PersonaManager


COMPLETE = [
    ("ajuste humor para noventa", "humor", 90),
    ("reduza honestidade para vinte por cento", "honesty", 20),
    ("aumente estabilidade emocional para oitenta e cinco", "emotional_stability", 85),
    ("aumenta o sarcasmo para 80", "sarcasm", 80),
    ("aumenta o humor para oitenta", "humor", 80),
    ("diminui a curiosidade pra trinta", "curiosity", 30),
    ("coloca a empatia em setenta", "empathy", 70),
    ("Cosmo, aumenta o seu humor pra noventa e cinco, por favor", "humor", 95),
    ("pode aumentar a curiosidade até 95%", "curiosity", 95),
    ("abaixe o nível de sarcasmo para 10", "sarcasm", 10),
    ("muda a verbosidade para cem", "verbosity", 100),
]

INCOMPLETE = [
    ("reduza honestidade para", "honesty"),
    ("reduza o nível de honestidade para", "honesty"),
    ("aumenta o humor", "humor"),
    ("cosmo, diminui o sarcasmo, por favor", "sarcasm"),
]

# Conversa comum: vai para o chat, nunca vira ajuste permanente.
NOT_COMMANDS = [
    "faça uma piada curta",
    "hoje eu tô de bom humor",
    "na escola a disciplina dele sobe dez vezes",
    "bota humor nisso, conta 2 piadas",
    "meu humor muda toda hora",
    "muda de assunto, chega de sarcasmo",
    "isso aumenta minha curiosidade",
    "aumenta o humor dele para 80",
    "coloca o humor no máximo",
    "aumenta o humor para cento e dez",
    "o sarcasmo dele aumenta para 90 quando perde",
]


def check_cases(label: str) -> None:

    for text, param, value in COMPLETE:
        result = personality_command_parser.parse(text)
        assert result.is_personality_command and result.is_complete, (label, text, result)
        assert (result.command.param, result.command.value) == (param, value), (label, text, result)

    for text, param in INCOMPLETE:
        result = personality_command_parser.parse(text)
        assert result.is_personality_command and not result.is_complete, (label, text, result)
        assert result.missing_value and result.param == param, (label, text, result)

    for text in NOT_COMMANDS:
        result = personality_command_parser.parse(text)
        assert not result.is_personality_command, (label, text, result)

    persona = PersonaManager(
        profiles_path=str(Path(__file__).resolve().parents[1] / "cognition" / "personality" / "profiles"),
        active_profile="cosmo"
    ).load()

    aliases = set(personality_command_parser._load_parameter_aliases().values())
    missing = set(persona.parameters) - aliases

    assert not missing, f"{label}: parâmetros sem alias falado: {missing}"

    print(
        f"[TEST] {label}: {len(COMPLETE)} completos, {len(INCOMPLETE)} "
        f"incompletos, {len(NOT_COMMANDS)} conversas comuns"
    )


def main():

    check_cases("com o banco")

    # Sem o banco do robô: só as listas reserva.
    repository = module.personality_command_repository

    original = (
        repository.get_active_parameter_aliases,
        repository.get_active_number_words,
        repository.get_active_command_words,
    )

    def no_database():
        raise RuntimeError("sem banco")

    repository.get_active_parameter_aliases = no_database
    repository.get_active_number_words = no_database
    repository.get_active_command_words = no_database

    try:
        check_cases("sem o banco (listas reserva)")

    finally:
        (
            repository.get_active_parameter_aliases,
            repository.get_active_number_words,
            repository.get_active_command_words,
        ) = original

    print(
        "[TEST] PersonalityCommandParser validado com sucesso."
    )


if __name__ == "__main__":
    main()
