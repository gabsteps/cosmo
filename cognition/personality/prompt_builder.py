# cosmo/cognition/personality/prompt_builder.py
"""
Prompts do Cosmo, todos derivados do mesmo perfil (profiles/*.yaml).

- build_system_prompt: prompt da conversa (~400 tokens). A parte fixa
  (identidade, jeito de falar, limites e exemplos) vem primeiro, igual
  em todo turno, para aproveitar o cache de prefixo do provider; só a
  linha "Seu jeito agora" muda quando a personalidade muda, e a linha
  final "Agora: <dia>, <hora>, <período>." muda com o relógio (F1.7).
  O que varia a cada turno fica no fim: "Evite repetir: ..." (F3.3)
  e, na linha do "Agora", o contexto do mundo (presença, drives e
  clima, F3.4); os dois juntos cabem em EXTRAS_MAX_CHARS.
- build_compact_prompt: versão curta para o modelo local pequeno (do
  mundo, só a presença).

Os parâmetros (0 a 100) viram regras só quando se afastam do neutro
(<= 30 ou >= 70). O texto gerado não usa palavras técnicas: o Cosmo
não sabe que tem "parâmetros".
"""

import math
import re

from datetime import datetime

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


# Data e hora (F1.7), em PT-BR sem depender do locale do sistema.
WEEKDAYS = (
    "segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo"
)

# Só mostra a distância da última conversa a partir deste tempo.
GAP_LINE_MIN_SECONDS = 3600


def day_period(hour: int) -> str:

    if hour < 6:
        return "madrugada"

    if hour < 12:
        return "manhã"

    if hour < 18:
        return "tarde"

    return "noite"


def time_line(now: datetime | None = None) -> str:

    """Ex.: "Agora: sábado, 01:42, madrugada." (fuso local)."""

    now = now or datetime.now()

    return (
        f"Agora: {WEEKDAYS[now.weekday()]}, {now:%H:%M}, "
        f"{day_period(now.hour)}."
    )


def gap_line(seconds: float | None) -> str:

    """Ex.: "A última conversa foi há 3 h." (só a partir de 1 h)."""

    if seconds is None or seconds < GAP_LINE_MIN_SECONDS:
        return ""

    hours = int(seconds // 3600)

    if hours < 48:
        return f"A última conversa foi há {hours} h."

    return f"A última conversa foi há {hours // 24} dias."


def context_line(
    now: datetime | None = None,
    since_last_seconds: float | None = None
) -> str:

    return " ".join(
        part
        for part in (time_line(now), gap_line(since_last_seconds))
        if part
    )


# F3.3 + F3.4: o que entra no fim por turno (mundo + "Evite repetir"),
# no máximo isto a mais que o prompt sem eles (~35 tokens).
EXTRAS_MAX_CHARS = 140


def avoid_budget(world: str = "") -> int:

    """Caracteres que sobram para a linha "Evite repetir" (com a quebra)."""

    used = len(world) + 1 if world else 0

    return max(0, EXTRAS_MAX_CHARS - used - 1)


def fit_extras(
    world: str = "",
    avoid: str = ""
) -> tuple[str, str]:

    """Corta o que passar do teto: primeiro o "Evite repetir", depois o mundo."""

    world = (world or "").strip()
    avoid = (avoid or "").strip()

    if len(world) + 1 > EXTRAS_MAX_CHARS:
        world = ""

    if avoid and len(avoid) > avoid_budget(world):
        avoid = ""

    return world, avoid


# F1.6: a resposta começa com a emoção (vira a expressão do rosto e
# nunca é falada; ver cognition/response/speech_stream.py). Os exemplos
# do perfil já mostram [surpreso], [feliz] e [curioso]; a regra lista
# as outras (cabe nos +80 caracteres do teto do prompt). Só no prompt
# da conversa: o modelo local pequeno quebra com ela.
EMOTION_RULE = (
    "Abra com [emoção]; ou neutro, triste, sem_graca, bravo, sonolento."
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
        persona: Persona,
        now: datetime | None = None,
        since_last_seconds: float | None = None,
        world: str = "",
        avoid: str = "",
        offsets: dict | None = None,
        person_line: str = ""
    ) -> str:

        """
        offsets/person_line (F4 R2): o jeito com quem está na frente,
        pela intimidade. Os offsets mexem nos traços só neste prompt (a
        personalidade global não muda) e a linha vem logo depois.
        """

        world, avoid = fit_extras(world, avoid)

        parameters = self._parameters(persona)

        if offsets:

            parameters = {
                name: max(0, min(100, int(value) + int(offsets.get(name, 0))))
                for name, value in parameters.items()
            }

        sections = [
            self.static_prefix(persona),
            "\n".join(
                part
                for part in (
                    self._current_style_line(
                        parameters,
                        header="Seu jeito agora (vale mais que o resto)"
                    ),
                    (person_line or "").strip(),
                )
                if part
            ),
        ]

        prompt = "\n\n".join(
            section
            for section in sections
            if section
        ).strip()

        if avoid:
            prompt = f"{prompt}\n{avoid}"

        # Hora (e o mundo) no FIM: o prefixo continua igual entre
        # turnos (cache).
        last_line = " ".join(
            part
            for part in (context_line(now, since_last_seconds), world)
            if part
        )

        return f"{prompt}\n{last_line}"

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
            EMOTION_RULE,
        ]

        return "\n\n".join(
            section
            for section in sections
            if section
        )

    def build_compact_prompt(
        self,
        persona: Persona,
        parameters: dict[str, int] | None = None,
        now: datetime | None = None,
        since_last_seconds: float | None = None,
        presence: str = ""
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
            # Sem a regra da [emoção]: o modelo local pequeno quebra
            # (responde só "[feliz]"); sem tag = neutro.
            context_line(now, since_last_seconds),
            presence,
        ]

        return " ".join(
            part.strip()
            for part in parts
            if part and part.strip()
        )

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
