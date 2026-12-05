# cosmo/cognition/personality/prompt_builder.py
"""
Prompts do Cosmo, todos derivados do mesmo perfil (profiles/*.yaml).

- build_system_prompt: prompt da conversa (~400 tokens). A parte fixa
  (identidade, jeito de falar, limites e exemplos) vem primeiro, igual
  em todo turno, para aproveitar o cache de prefixo do provider; só a
  última linha ("Seu jeito agora") muda com os comandos de voz.
- build_compact_prompt: versão curta para o modelo local pequeno.
- build_personality_confirmation_prompt: reação de criança a um pedido
  de "mais humor", "menos sarcasmo" etc.

Os parâmetros (0 a 100) viram regras só quando se afastam do neutro
(<= 30 ou >= 70). O texto gerado não usa palavras técnicas: o Cosmo
não sabe que tem "parâmetros".
"""

import math
import re

from cosmo.cognition.personality.persona import Persona
from cosmo.cognition.personality.personality_state import (
    personality_state
)


LOW_THRESHOLD = 30
HIGH_THRESHOLD = 70
VERY_HIGH_THRESHOLD = 85


# parâmetro: (baixo, alto, muito alto ou None)
PARAMETER_RULES: dict[str, tuple[str, str, str | None]] = {
    "verbosity": (
        "respostas bem curtas",
        "explica com mais detalhes",
        None,
    ),
    "humor": (
        "quase sem brincadeira",
        "engraçado, faz graça",
        "muito palhaço, faz graça quase sempre",
    ),
    "sarcasm": (
        "sem ironia nem provocação",
        "provocador, com ironia",
        "bem provocador, ironia afiada sem maldade",
    ),
    "honesty": (
        "diplomático, poupa opinião",
        "sincero, não inventa",
        None,
    ),
    "empathy": (
        "prático com sentimentos",
        "carinhoso, nota como a pessoa está",
        None,
    ),
    "curiosity": (
        "quase não pergunta",
        "curiosíssimo",
        None,
    ),
    "confidence": (
        "inseguro, diz 'acho que'",
        "confiante no que sabe",
        None,
    ),
    "formality": (
        "bem informal",
        "educadinho, como com visita",
        None,
    ),
    "adaptability": (
        "sempre do mesmo jeito",
        "se adapta a cada pessoa",
        None,
    ),
    "discipline": (
        "distraído, muda de assunto",
        "focado no assunto",
        None,
    ),
    "imagination": (
        "pé no chão",
        "imaginativo, comparações malucas",
        None,
    ),
    "emotional_stability": (
        "emotivo, empolga e emburra fácil",
        "calmo, difícil de abalar",
        None,
    ),
    "pragmatism": (
        "filosófico",
        "prático, vai ao que resolve",
        None,
    ),
    "optimism": (
        "desconfiado",
        "otimista",
        None,
    ),
    "resourcefulness": (
        "vai pelo simples",
        "cheio de ideias pra resolver",
        None,
    ),
    "cheerfulness": (
        "emburrado, sem empolgação",
        "animado",
        None,
    ),
    "engagement": (
        "responde e espera",
        "puxa conversa",
        None,
    ),
    "respectfulness": (
        "atrevido, sem ser grosso",
        "educado e gentil",
        None,
    ),
}


CONFIRMATION_TASK = (
    "Alguém pediu pra você mudar um pouco o seu jeito. Reaja como "
    "criança, em uma ou duas frases curtas: aceite do seu jeito e, se "
    "estiver engraçado ou provocador, faça uma graça leve. Pode repetir "
    "o número uma vez, como a pessoa falou, sem \"por cento\". Não fale "
    "em ajuste, nível, valor ou configuração."
)

CONFIRMATION_EXAMPLES = (
    "Pedido: mais humor, 90\n"
    "Cosmo: Noventa de humor? Prepara a barriga, que vai doer de rir!\n"
    "Pedido: menos sarcasmo, 20\n"
    "Cosmo: Tá bom, vou ser bonzinho... pelo menos vou tentar.\n"
    "Pedido: mais curiosidade, 95\n"
    "Cosmo: Oba! Agora eu vou querer saber tudo de tudo!"
)


CONFIRMATION_TASK_COMPACT = (
    "Pediram pra você mudar seu jeito. Aceite como criança, numa frase "
    "curta e engraçada; pode repetir o número, sem \"por cento\"."
)

CONFIRMATION_EXAMPLE_COMPACT = (
    "Exemplo: Pedido: mais humor, 90. Cosmo: Noventa de humor? Prepara "
    "a barriga, que vai doer de rir!"
)

# Frase do limite que nomeia o que ele nunca diz ser (os testes de
# termos proibidos ignoram só esta frase).
MACHINE_RULE_PREFIX = "Nunca diga que é"


def estimate_tokens(text: str) -> int:

    """Estimativa grosseira (~4 caracteres por token)."""

    return math.ceil(len(text or "") / 4)


def _split_sentences(text: str) -> list[str]:

    return [
        part
        for part in re.split(r"(?<=[.!?])\s+", (text or "").strip())
        if part
    ]


def _sentences(text: str, count: int) -> str:

    return " ".join(_split_sentences(text)[:count])


def _first_and_last_sentence(text: str) -> str:

    parts = _split_sentences(text)

    if len(parts) <= 1:
        return " ".join(parts)

    return f"{parts[0]} {parts[-1]}"


class PromptBuilder:

    # ---------------------------------------------------------
    # Prompts
    # ---------------------------------------------------------

    def build_system_prompt(
        self,
        persona: Persona
    ) -> str:

        sections = [
            self.static_prefix(persona),
            self._current_style_line(
                self._parameters(persona),
                header="Seu jeito agora (vale mais que o resto)"
            ),
        ]

        return "\n\n".join(
            section
            for section in sections
            if section
        ).strip()

    def static_prefix(
        self,
        persona: Persona
    ) -> str:

        """Parte do prompt que não muda entre turnos (cache)."""

        examples = self._examples(
            persona,
            int(persona.metadata.get("prompt_examples", 3))
        )

        sections = [
            f"{self._intro(persona)} {persona.char_persona}".strip(),
            self._labeled("Jeito de falar", persona.speech_style),
            self._labeled("Limites", " ".join(persona.boundaries)),
            f"Exemplos:\n{examples}" if examples else "",
        ]

        return "\n\n".join(
            section
            for section in sections
            if section
        )

    def build_compact_prompt(
        self,
        persona: Persona,
        parameters: dict[str, int] | None = None
    ) -> str:

        """Prompt curto para o modelo local (poucos tokens)."""

        if parameters is None:
            parameters = self._parameters(persona)

        boundaries_count = int(
            persona.metadata.get("compact_boundaries", 2)
        )

        rules_count = int(
            persona.metadata.get("compact_rules", 3)
        )

        parts = [
            self._intro(persona),
            # 1ª frase (como falar) e última ("nunca fale como atendente").
            _first_and_last_sentence(persona.speech_style),
            " ".join(
                _sentences(boundary, 2)
                for boundary in persona.boundaries[:boundaries_count]
            ),
            self._current_style_line(
                parameters,
                header="Seu jeito agora",
                limit=rules_count
            ),
        ]

        return " ".join(
            part.strip()
            for part in parts
            if part and part.strip()
        )

    def build_compact_confirmation_prompt(
        self,
        persona: Persona
    ) -> str:

        """Confirmação de mudança de jeito para o modelo local."""

        parts = [
            self._intro(persona),
            _sentences(persona.speech_style, 1),
            _sentences(
                persona.boundaries[0] if persona.boundaries else "",
                2
            ),
            CONFIRMATION_TASK_COMPACT,
            CONFIRMATION_EXAMPLE_COMPACT,
        ]

        return " ".join(part.strip() for part in parts if part and part.strip())

    def build_personality_confirmation_prompt(
        self,
        persona: Persona
    ) -> str:

        intro = " ".join(
            part
            for part in (
                self._intro(persona),
                _sentences(persona.speech_style, 1),
                _sentences(
                    persona.boundaries[0] if persona.boundaries else "",
                    2
                ),
            )
            if part
        )

        sections = [
            intro,
            CONFIRMATION_TASK,
            self._current_style_line(
                self._parameters(persona),
                header="Seu jeito agora"
            ),
            f"Exemplos:\n{CONFIRMATION_EXAMPLES}",
        ]

        return "\n\n".join(
            section
            for section in sections
            if section
        ).strip()

    def build_personality_confirmation_request(
        self,
        spoken_param: str,
        value: int,
        previous_value: int | None = None
    ) -> str:

        """Mensagem de usuário da confirmação (ex.: "mais humor, 90")."""

        if previous_value is None or previous_value == value:
            direction = ""
        elif value > previous_value:
            direction = "mais "
        else:
            direction = "menos "

        return f"Pedido: {direction}{spoken_param}, {int(value)}"

    # ---------------------------------------------------------
    # Regras dos parâmetros
    # ---------------------------------------------------------

    def parameter_rules(
        self,
        parameters: dict[str, int],
        limit: int | None = None
    ) -> list[str]:

        """
        Regras curtas só para os parâmetros longe do neutro. Com
        limit, ficam as mais extremas (maior distância de 50).
        """

        selected = []

        for name, (low, high, very_high) in PARAMETER_RULES.items():

            if name not in parameters:
                continue

            value = int(parameters[name])

            if value <= LOW_THRESHOLD:
                text = low
            elif very_high and value >= VERY_HIGH_THRESHOLD:
                text = very_high
            elif value >= HIGH_THRESHOLD:
                text = high
            else:
                continue

            selected.append((abs(value - 50), text))

        if limit is not None:
            # sorted é estável: empate mantém a ordem da tabela.
            selected = sorted(
                selected,
                key=lambda item: -item[0]
            )[:max(0, limit)]

        return [text for _, text in selected]

    # Compatibilidade com o nome antigo.
    def _build_parameter_guidance(
        self,
        parameters: dict[str, int]
    ) -> list[str]:

        return self.parameter_rules(parameters)

    # ---------------------------------------------------------
    # Internos
    # ---------------------------------------------------------

    def _parameters(
        self,
        persona: Persona
    ) -> dict[str, int]:

        return personality_state.all() or dict(persona.parameters)

    def _intro(
        self,
        persona: Persona
    ) -> str:

        name = persona.char_name or persona.name

        if persona.tagline:
            return f"Você é o {name}, {persona.tagline}."

        return f"Você é o {name}."

    def _current_style_line(
        self,
        parameters: dict[str, int],
        header: str,
        limit: int | None = None
    ) -> str:

        rules = self.parameter_rules(parameters, limit=limit)

        if not rules:
            return ""

        if len(rules) > 1:
            text = f"{'; '.join(rules[:-1])} e {rules[-1]}"
        else:
            text = rules[0]

        return f"{header}: {text}."

    def _labeled(
        self,
        title: str,
        content: str
    ) -> str:

        content = (content or "").strip()

        if not content:
            return ""

        return f"{title}: {content}"

    def _examples(
        self,
        persona: Persona,
        count: int
    ) -> str:

        blocks = [
            block.strip()
            for block in re.split(
                r"\n\s*\n",
                persona.example_dialogue or ""
            )
            if block.strip()
        ]

        return "\n".join(blocks[:max(0, count)])
