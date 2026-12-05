"""
PromptBuilder: tamanho do prompt (cota do Groq), personagem sem termos
de máquina em nenhuma camada (prompt, prompt compacto, confirmação,
templates, falas fixas, comandos locais) e estado mesclado/versionado.
"""

import json
import re
import tempfile

from pathlib import Path

from cosmo.cognition.personality.persona_manager import PersonaManager
from cosmo.cognition.personality.prompt_builder import (
    MACHINE_RULE_PREFIX,
    PromptBuilder,
    estimate_tokens,
)
from cosmo.cognition.personality.personality_state import personality_state
from cosmo.cognition.personality.personality_persistence import (
    PersonalityPersistence,
)


PROFILES = Path(__file__).resolve().parents[1] / "cognition" / "personality" / "profiles"

# Termos que o Cosmo (e os textos que o guiam) nunca usam.
FORBIDDEN = (
    r"\bIA\b",
    r"(?i)\bassistente",
    r"(?i)\brob[oô]",
    r"(?i)\bpar[aâ]metro",
    r"(?i)\bsistema",
    r"(?i)modelo de linguagem",
    r"(?i)\bprompt\b",
    r"(?i)\byaml\b",
)

MAX_SYSTEM_TOKENS = 460          # perfil padrão (meta ~450)
MAX_SYSTEM_TOKENS_EXTREME = 600  # todos os parâmetros nos extremos
MAX_COMPACT_TOKENS = 160
MAX_CONFIRMATION_TOKENS = 330


RULE_SENTENCE = re.compile(re.escape(MACHINE_RULE_PREFIX) + r"[^.]*\.")


def check_clean(label: str, text: str) -> None:

    """
    Nenhum termo proibido. Só a frase da regra ("Nunca diga que é
    robô, assistente...") pode nomeá-los; ela é retirada antes.
    """

    text = RULE_SENTENCE.sub("", text)

    for pattern in FORBIDDEN:
        match = re.search(pattern, text)
        assert not match, f"{label}: termo proibido {match.group(0)!r} em {text!r}"


def load_persona():

    return PersonaManager(
        profiles_path=str(PROFILES),
        active_profile="cosmo"
    ).load()


def test_profile_fields(persona):

    assert persona.version == "2.0"
    assert persona.char_name == "Cosmo"
    assert persona.tagline and persona.speech_style and persona.boundaries
    assert len(persona.parameters) == 18

    p = persona.parameters

    assert p["honesty"] >= 85
    assert p["curiosity"] >= 70 and p["imagination"] >= 70
    assert p["cheerfulness"] >= 70 and p["engagement"] >= 70
    assert 35 <= p["humor"] <= 55 and 35 <= p["sarcasm"] <= 55
    assert p["formality"] <= 20 and p["verbosity"] <= 20

    print("[TEST] perfil 2.0 com os 18 parâmetros do personagem")


def test_sizes(persona, builder):

    personality_state.load_from_persona(persona.parameters)

    system = builder.build_system_prompt(persona)
    compact = builder.build_compact_prompt(persona)
    confirmation = builder.build_personality_confirmation_prompt(persona)

    print(
        f"[TEST] tokens estimados: conversa={estimate_tokens(system)} "
        f"compacto={estimate_tokens(compact)} "
        f"confirmação={estimate_tokens(confirmation)}"
    )

    assert estimate_tokens(system) <= MAX_SYSTEM_TOKENS, estimate_tokens(system)
    assert estimate_tokens(compact) <= MAX_COMPACT_TOKENS, estimate_tokens(compact)
    assert estimate_tokens(confirmation) <= MAX_CONFIRMATION_TOKENS

    for value in (0, 100):
        personality_state.load_from_persona(
            {key: value for key in persona.parameters}
        )
        extreme = builder.build_system_prompt(persona)
        assert estimate_tokens(extreme) <= MAX_SYSTEM_TOKENS_EXTREME, (
            value, estimate_tokens(extreme)
        )

    personality_state.load_from_persona(persona.parameters)

    print("[TEST] tamanhos dentro do limite (inclusive nos extremos)")


def test_structure_and_cache_prefix(persona, builder):

    personality_state.load_from_persona(persona.parameters)

    system = builder.build_system_prompt(persona)
    prefix = builder.static_prefix(persona)

    assert system.startswith("Você é o Cosmo, ")
    assert system.startswith(prefix), "parte fixa no início (cache de prefixo)"
    assert "Exemplos:" in system and "Pessoa:" in system
    assert "markdown" in system

    # Comando de voz muda só o fim do prompt.
    personality_state.set("sarcasm", 90)
    changed = builder.build_system_prompt(persona)

    assert changed.startswith(prefix)
    assert changed != system
    assert "bem provocador" in changed

    personality_state.set("sarcasm", 10)
    assert "sem ironia" in builder.build_system_prompt(persona)

    # Neutro não gera regra.
    personality_state.set("sarcasm", 50)
    assert "ironia" not in builder.build_system_prompt(persona)

    personality_state.load_from_persona(persona.parameters)

    compact = builder.build_compact_prompt(persona)

    assert compact.startswith("Você é o Cosmo, ")
    assert "\n" not in compact
    assert "atendente" in compact, "compacto: nunca fale como atendente"

    for text in (system, compact, builder.build_compact_confirmation_prompt(persona)):
        rule = RULE_SENTENCE.search(text)
        assert rule, "regra de não se dizer máquina presente"
        for word in ("robô", "assistente", "máquina", "inteligência artificial"):
            assert word in rule.group(0), word

    # Exemplos do prompt: sem termos proibidos nem na fala da pessoa.
    check_clean("exemplos", builder._examples(persona, 3))

    confirmation_compact = builder.build_compact_confirmation_prompt(persona)

    assert "Pediram pra você mudar" in confirmation_compact
    assert estimate_tokens(confirmation_compact) <= MAX_COMPACT_TOKENS

    print("[TEST] estrutura: prefixo fixo, linha de jeito atual no fim")


def test_no_machine_terms_anywhere(persona, builder):

    for parameters in (
        persona.parameters,
        {key: 0 for key in persona.parameters},
        {key: 100 for key in persona.parameters},
    ):
        personality_state.load_from_persona(parameters)
        check_clean("prompt", builder.build_system_prompt(persona))
        check_clean("compacto", builder.build_compact_prompt(persona))
        check_clean("confirmação", builder.build_personality_confirmation_prompt(persona))
        check_clean("confirmação compacta", builder.build_compact_confirmation_prompt(persona))

    personality_state.load_from_persona(persona.parameters)

    check_clean(
        "pedido de confirmação",
        builder.build_personality_confirmation_request("sarcasmo", 80, 40)
    )

    from cosmo.ai.llm.offline_responses import TEMPLATES

    for options in TEMPLATES.values():
        for option in options:
            check_clean("template", option)

    from cosmo.core.fallback.fallback_messages import FallbackMessages

    for name in dir(FallbackMessages):
        if name.isupper():
            check_clean(f"fallback {name}", getattr(FallbackMessages, name))

    from cosmo.audio.tts import tts_phrases

    for phrase in tts_phrases.CACHED_PHRASES:
        check_clean("frase do TTS", phrase)

    from cosmo.core.commands import local_command_handler as module

    handler = module.local_command_handler

    original = (
        module.system_control.request_shutdown,
        module.system_control.request_restart,
    )

    module.system_control.request_shutdown = lambda *a, **k: None
    module.system_control.request_restart = lambda *a, **k: None

    try:
        check_clean("desligar", handler._system_shutdown())
        check_clean("reiniciar", handler._system_restart())

    finally:
        (
            module.system_control.request_shutdown,
            module.system_control.request_restart,
        ) = original

    check_clean(
        "status",
        handler.format_status(
            {
                "uptime_seconds": 60,
                "system": {"temperature_celsius": 50, "cpu_percent": 5, "memory_percent": 40},
                "llm": {"providers": {"groq": "ok"}},
            }
        )
    )

    print("[TEST] nenhum termo de máquina nos textos do personagem")


def test_state_merge_and_version(persona, builder):

    with tempfile.TemporaryDirectory() as tmp:

        persistence = PersonalityPersistence(
            state_file=Path(tmp) / "state.json"
        )

        # Estado antigo de produção, sem versão.
        persistence.state_file.write_text(
            json.dumps(
                {
                    "active_profile": "cosmo",
                    "parameters": {"humor": 90, "honesty": 20, "sarcasm": 90}
                }
            ),
            encoding="utf-8"
        )

        merged = persistence.load_merged("cosmo", persona.version, persona.parameters)

        assert merged == persona.parameters, "estado sem versão descartado"

        persistence.save("cosmo", {"sarcasm": 80}, persona.version)

        merged = persistence.load_merged("cosmo", persona.version, persona.parameters)

        assert merged["sarcasm"] == 80
        assert merged["honesty"] == persona.parameters["honesty"]
        assert len(merged) == 18

        personality_state.load_from_persona(merged)

        assert "provocador" in builder.build_system_prompt(persona)

    personality_state.load_from_persona(persona.parameters)

    print("[TEST] estado legado (sem versão) descartado; ajuste parcial mesclado")


def main():

    persona = load_persona()
    builder = PromptBuilder()
    original = personality_state.all()

    try:
        test_profile_fields(persona)
        test_sizes(persona, builder)
        test_structure_and_cache_prefix(persona, builder)
        test_no_machine_terms_anywhere(persona, builder)
        test_state_merge_and_version(persona, builder)

    finally:
        personality_state.load_from_persona(original)

    print("\n[TEST] PromptBuilder validado com sucesso.")


if __name__ == "__main__":
    main()
