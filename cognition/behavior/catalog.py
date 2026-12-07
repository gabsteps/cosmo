"""
Catálogo declarativo de comportamentos (F2.3): behaviors.yaml.

Cada comportamento tem gatilho, condições, cooldown, custo (template ou
LLM), prioridade, emoção e as falas. Entradas inválidas são puladas com
um WARNING; o resto do catálogo continua valendo.
"""

import random
import re
import string

from dataclasses import (
    dataclass,
    field
)

from pathlib import Path

import yaml

from cosmo.core.logger.logger_manager import (
    logger
)


DEFAULT_CATALOG_PATH = Path(__file__).resolve().parent / "behaviors.yaml"

TRIGGER_TICK = "tick"
TRIGGER_PERSON_APPEARED = "person_appeared"
TRIGGER_PERSON_LEFT = "person_left"
TRIGGER_MOTION = "motion"
# F4.5: percepção sonora.
TRIGGER_SOUND_LOUD = "sound_loud"
TRIGGER_MUSIC = "music"
TRIGGER_PRESENCE_HINT = "presence_hint"

TRIGGERS = (
    TRIGGER_TICK,
    TRIGGER_PERSON_APPEARED,
    TRIGGER_PERSON_LEFT,
    TRIGGER_MOTION,
    TRIGGER_SOUND_LOUD,
    TRIGGER_MUSIC,
    TRIGGER_PRESENCE_HINT,
)

COST_TEMPLATE = "template"
COST_LLM = "llm"

CONDITIONS = (
    "hours",
    "present",
    "min_silence_s",
    "drives_min",
    "drives_max",
    "not_today",
    "min_absence_s",
    "cpu_min",
    "temp_min",
    # F3.10: algum traço mudou o bastante e ele ainda não comentou.
    "self_perception",
    # F3.8: tem pergunta da lista de curiosidades para fazer agora.
    "curiosity",
    # F4.1: um visitante recorrente sem nome está na frente.
    "unknown_person",
    # F4 R2: true = pessoa reconhecida que pode ser cumprimentada pelo
    # nome (variants pela intimidade); false = ninguém reconhecido.
    "known_person",
    # Evento com pelo menos esta idade (s): dá tempo ao reconhecimento.
    "min_event_age_s",
)


@dataclass
class Behavior:

    id: str
    trigger: str = TRIGGER_TICK
    priority: int = 50
    cooldown_s: float = 1800.0
    cost: str = COST_TEMPLATE
    templates: list = field(default_factory=list)
    instruction: str = ""
    emotion: str = "neutro"
    # Abre a janela de continuação depois da fala (F3.1).
    follow_up: bool = True
    conditions: dict = field(default_factory=dict)
    # Efeito nos drives ao falar (além do "spoke").
    effects: dict = field(default_factory=dict)
    # Falas por chave (F3.10: "humor_up", "sarcasm_down"...): o motor
    # escolhe a chave do momento e sorteia uma fala dela.
    variants: dict = field(default_factory=dict)


def in_hours(
    hour: int,
    hours
) -> bool:

    """[início, fim) em horas locais; pode virar a meia-noite ([22, 6])."""

    start, end = int(hours[0]), int(hours[1])

    if start == end:
        return True

    if start < end:
        return start <= hour < end

    return hour >= start or hour < end


def greeting(hour: int) -> str:

    if 5 <= hour < 12:
        return "bom dia"

    if 12 <= hour < 18:
        return "boa tarde"

    return "boa noite"


class _Values(dict):

    def __missing__(self, key):

        return ""


def render(
    template: str,
    values: dict
) -> str:

    """'Oi! {saudacao}!' -> 'Oi! Boa tarde!' (maiúscula no início das frases)."""

    keys = {
        name
        for _, name, _, _ in string.Formatter().parse(template)
        if name
    }

    text = template.format_map(
        _Values(
            {
                key: values.get(key, "")
                for key in keys
            }
        )
    ).strip()

    # Maiúscula no começo e depois de cada fim de frase.
    return re.sub(
        r"(^|[.!?]\s+)(\w)",
        lambda match: match.group(1) + match.group(2).upper(),
        text
    )


def pick_template(
    behavior: Behavior,
    last: str | None = None,
    rng: random.Random | None = None
) -> str | None:

    templates = list(behavior.templates)

    if not templates:
        return None

    if len(templates) > 1 and last in templates:
        templates.remove(last)

    return (rng or random).choice(templates)


def _parse(
    item: dict
) -> Behavior:

    if not isinstance(item, dict) or not item.get("id"):
        raise ValueError("comportamento sem id")

    trigger = str(item.get("trigger", TRIGGER_TICK))

    if trigger not in TRIGGERS:
        raise ValueError(f"gatilho desconhecido {trigger!r}")

    cost = str(item.get("cost", COST_TEMPLATE))

    if cost not in (COST_TEMPLATE, COST_LLM):
        raise ValueError(f"custo desconhecido {cost!r}")

    templates = [
        str(text).strip()
        for text in item.get("templates") or ()
        if str(text).strip()
    ]

    instruction = str(item.get("instruction") or "").strip()

    variants = {
        str(key): [
            str(text).strip()
            for text in values or ()
            if str(text).strip()
        ]
        for key, values in (item.get("variants") or {}).items()
    }

    variants = {key: values for key, values in variants.items() if values}

    if cost == COST_TEMPLATE and not templates and not variants:
        raise ValueError("custo template sem templates")

    if cost == COST_LLM and not instruction:
        raise ValueError("custo llm sem instruction")

    conditions = dict(item.get("conditions") or {})

    unknown = set(conditions) - set(CONDITIONS)

    if unknown:
        raise ValueError(f"condições desconhecidas {sorted(unknown)}")

    return Behavior(
        id=str(item["id"]),
        trigger=trigger,
        priority=int(item.get("priority", 50)),
        cooldown_s=float(item.get("cooldown_minutes", 30)) * 60.0,
        cost=cost,
        templates=templates,
        instruction=instruction,
        emotion=str(item.get("emotion") or "neutro"),
        follow_up=bool(item.get("follow_up", True)),
        conditions=conditions,
        effects=dict(item.get("effects") or {}),
        variants=variants,
    )


def load_catalog(
    path=None
) -> list[Behavior]:

    path = Path(path) if path else DEFAULT_CATALOG_PATH

    try:

        with open(path, "r", encoding="utf-8") as file:
            data = yaml.safe_load(file) or {}

    except Exception as error:

        logger.warning(
            f"Comportamentos: catálogo {path} ilegível: {error}"
        )

        return []

    behaviors = []
    seen = set()

    for item in data.get("behaviors") or ():

        try:

            behavior = _parse(item)

            if behavior.id in seen:
                raise ValueError("id repetido")

            seen.add(behavior.id)
            behaviors.append(behavior)

        except Exception as error:

            logger.warning(
                f"Comportamentos: entrada ignorada "
                f"({item.get('id') if isinstance(item, dict) else item!r}): "
                f"{error}"
            )

    return behaviors
