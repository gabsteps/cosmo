"""
PromptBuilder: tamanho do prompt (cota do Groq), personagem sem termos
de máquina em nenhuma camada (prompt, prompt compacto,
templates, falas fixas, comandos locais) e estado mesclado/versionado.
"""

import json
import re
import tempfile

from datetime import datetime
from pathlib import Path

from cosmo.cognition.personality.persona_manager import PersonaManager
from cosmo.cognition.personality.prompt_builder import (
    MACHINE_RULE_PREFIX,
    PromptBuilder,
    day_period,
    estimate_tokens,
    gap_line,
    time_line,
)
from cosmo.cognition.personality.personality_state import personality_state
from cosmo.cognition.personality.personality_persistence import (
    PersonalityPersistence,
)


PROFILES = (
    Path(__file__).resolve().parents[1] / "cognition" / "personality" / "profiles"
)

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

# F1.7: +15 (hora no fim + regra de ouvir errado/não repetir).
# F1.6: +20 (+80 caracteres: "Comece com [emoção]: ...").
# F3.3 + F3.4: +35 (+140 caracteres: "Evite repetir" e o mundo no fim;
# compacto: +10, só a presença).
MAX_SYSTEM_TOKENS = 540  # perfil padrão (meta ~450)
MAX_SYSTEM_TOKENS_EXTREME = 655  # todos os parâmetros nos extremos
MAX_COMPACT_TOKENS = 170

# Pior caso do que entra no fim por turno.
FULL_WORLD = (
    "Tem alguém na sua frente agora. Você tá entediado. "
    "Lá fora: 27 graus, pancadas de chuva fortes."
)
# Com o mundo cheio, sobram 43 caracteres para o "Evite repetir".
FULL_AVOID = 'Evite repetir: "Nossa, que legal", "Uau!".'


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

    return PersonaManager(profiles_path=str(PROFILES), active_profile="cosmo").load()


def test_profile_fields(persona):

    assert persona.version == "2.2"
    assert persona.char_name == "Cosmo"
    assert persona.tagline and persona.speech_style and persona.boundaries
    assert len(persona.parameters) == 18

    p = persona.parameters

    assert p["honesty"] >= 85
    assert p["curiosity"] >= 70 and p["imagination"] >= 70
    assert p["cheerfulness"] >= 70 and p["engagement"] >= 70
    assert 35 <= p["humor"] <= 55 and 35 <= p["sarcasm"] <= 55
    assert p["formality"] <= 20 and p["verbosity"] <= 20

    print("[TEST] perfil 2.2 com os 18 parâmetros do personagem")


def test_sizes(persona, builder):

    personality_state.load_from_persona(persona.parameters)

    system = builder.build_system_prompt(persona, world=FULL_WORLD, avoid=FULL_AVOID)
    compact = builder.build_compact_prompt(
        persona, presence="Tem alguém na sua frente agora."
    )

    assert FULL_WORLD in system and FULL_AVOID in system
    assert len(system) - len(builder.build_system_prompt(persona)) <= 140

    # Passou do teto de +140: o "Evite repetir" sai, o mundo fica.
    too_long = builder.build_system_prompt(
        persona, world=FULL_WORLD, avoid=FULL_AVOID[:-2] + ', "Caramba!".'
    )
    assert FULL_WORLD in too_long and "Evite repetir" not in too_long

    print(
        f"[TEST] tokens estimados: conversa={estimate_tokens(system)} "
        f"compacto={estimate_tokens(compact)}"
    )

    assert estimate_tokens(system) <= MAX_SYSTEM_TOKENS, estimate_tokens(system)
    assert estimate_tokens(compact) <= MAX_COMPACT_TOKENS, estimate_tokens(compact)

    for value in (0, 100):
        personality_state.load_from_persona({key: value for key in persona.parameters})
        extreme = builder.build_system_prompt(
            persona, world=FULL_WORLD, avoid=FULL_AVOID
        )
        assert estimate_tokens(extreme) <= MAX_SYSTEM_TOKENS_EXTREME, (
            value,
            estimate_tokens(extreme),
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
    # Pedido para mudar o jeito: não finge que obedeceu.
    assert "finja que mudou" in system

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

    for text in (system, compact):
        rule = RULE_SENTENCE.search(text)
        assert rule, "regra de não se dizer máquina presente"
        for word in ("robô", "assistente", "máquina", "inteligência artificial"):
            assert word in rule.group(0), word

    # Exemplos do prompt: sem termos proibidos nem na fala da pessoa.
    check_clean("exemplos", builder._examples(persona, 3))

    # Gênero e idade fixados (decisão do Gabriel); sem instrução de
    # apelidos (removida a pedido do Gabriel em 2026-12-06).
    assert system.startswith("Você é o Cosmo, um menino de uns 11 anos")
    assert compact.startswith("Você é o Cosmo, um menino de uns 11 anos")
    assert "apelido" not in system and "apelido" not in compact

    print("[TEST] estrutura: prefixo fixo, linha de jeito atual no fim")


def test_time_line(persona, builder):

    personality_state.load_from_persona(persona.parameters)

    # 06/12/2026 é domingo; 05/12, sábado.
    assert time_line(datetime(2026, 12, 5, 1, 42)) == (
        "Agora: sábado, 01:42, madrugada."
    )
    assert time_line(datetime(2026, 12, 7, 9, 5)) == ("Agora: segunda, 09:05, manhã.")
    assert [day_period(h) for h in (0, 5, 6, 11, 12, 17, 18, 23)] == [
        "madrugada",
        "madrugada",
        "manhã",
        "manhã",
        "tarde",
        "tarde",
        "noite",
        "noite",
    ]

    assert gap_line(None) == "" and gap_line(3599) == ""
    assert gap_line(3 * 3600 + 100) == "A última conversa foi há 3 h."
    assert gap_line(3 * 86400) == "A última conversa foi há 3 dias."

    night = datetime(2026, 12, 6, 23, 10)
    prefix = builder.static_prefix(persona)
    system = builder.build_system_prompt(persona, now=night)

    # Hora na ÚLTIMA linha, depois de "Seu jeito agora" (cache).
    assert system.startswith(prefix)
    assert system.splitlines()[-1] == "Agora: domingo, 23:10, noite."
    assert system.index("Seu jeito agora") < system.index("Agora: domingo")

    gap = builder.build_system_prompt(persona, now=night, since_last_seconds=4 * 3600)
    assert gap.endswith("Agora: domingo, 23:10, noite. A última conversa foi há 4 h.")

    compact = builder.build_compact_prompt(persona, now=night)
    assert compact.endswith("Agora: domingo, 23:10, noite.")
    assert "\n" not in compact

    # Sem "now": usa o relógio local.
    assert "Agora: " in builder.build_system_prompt(persona)

    # Regras de ouvir errado e de não se repetir (perfil 2.2).
    assert "peça pra repetir" in system and "peça pra repetir" in compact
    assert "não repita frases" in system

    print("[TEST] linha de data/hora no fim (completo e compacto)")


def test_no_machine_terms_anywhere(persona, builder):

    for parameters in (
        persona.parameters,
        {key: 0 for key in persona.parameters},
        {key: 100 for key in persona.parameters},
    ):
        personality_state.load_from_persona(parameters)
        check_clean("prompt", builder.build_system_prompt(persona))
        check_clean("compacto", builder.build_compact_prompt(persona))

    personality_state.load_from_persona(persona.parameters)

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
                "system": {
                    "temperature_celsius": 50,
                    "cpu_percent": 5,
                    "memory_percent": 40,
                },
                "llm": {"providers": {"groq": "ok"}},
            }
        ),
    )

    print("[TEST] nenhum termo de máquina nos textos do personagem")


def test_state_merge_and_version(persona, builder):

    with tempfile.TemporaryDirectory() as tmp:
        persistence = PersonalityPersistence(state_file=Path(tmp) / "state.json")

        # Estado antigo de produção, sem versão.
        persistence.state_file.write_text(
            json.dumps(
                {
                    "active_profile": "cosmo",
                    "parameters": {"humor": 90, "honesty": 20, "sarcasm": 90},
                }
            ),
            encoding="utf-8",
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
        test_time_line(persona, builder)
        test_no_machine_terms_anywhere(persona, builder)
        test_state_merge_and_version(persona, builder)

    finally:
        personality_state.load_from_persona(original)

    print("\n[TEST] PromptBuilder validado com sucesso.")


if __name__ == "__main__":
    main()
