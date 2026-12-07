"""
Hora e data respondidas sem LLM (F1.8), no jeito do Cosmo.

Respostas curtas com algumas variações; números por extenso só nas
horas (a voz diria "um" e "dois" no masculino: "é uma e dez").
"""

import random
from datetime import datetime

from cosmo.cognition.response.variety import FreshPicker

# Mesmo molde duas vezes seguidas, não (F3.3).
_picker = FreshPicker()


HOUR_WORDS = (
    "meia-noite",
    "uma",
    "duas",
    "três",
    "quatro",
    "cinco",
    "seis",
    "sete",
    "oito",
    "nove",
    "dez",
    "onze",
    "meio-dia",
)

WEEKDAYS = (
    "segunda-feira",
    "terça-feira",
    "quarta-feira",
    "quinta-feira",
    "sexta-feira",
    "sábado",
    "domingo",
)

MONTHS = (
    "janeiro",
    "fevereiro",
    "março",
    "abril",
    "maio",
    "junho",
    "julho",
    "agosto",
    "setembro",
    "outubro",
    "novembro",
    "dezembro",
)

TIME_TEMPLATES = (
    "{hora}!",
    "Agora {hora}.",
    "Deixa eu ver... {hora}.",
    "Tá marcando {hora_min}.",
)

DATE_TEMPLATES = (
    "Hoje é {dia_semana}, {dia} de {mes}.",
    "É {dia_semana}, dia {dia} de {mes}!",
    "{dia_semana}, dia {dia} de {mes}.",
)

WEEKDAY_TEMPLATES = (
    "Hoje é {dia_semana}!",
    "É {dia_semana}.",
    "{dia_semana}, ué!",
)

# Comentário de vez em quando, pelo período (sem LLM, sem repetir sempre).
PERIOD_COMMENTS = {
    "madrugada": ("Ué, você não devia tá dormindo?", "Tá tarde, hein?"),
    "manhã": ("Bom dia, aliás!",),
    "tarde": ("",),
    "noite": ("Já tá de noite, olha só.",),
}

FRIDAY_COMMENTS = ("Quase fim de semana!",)
WEEKEND_COMMENTS = ("Fim de semana!",)


def period(hour: int) -> str:

    if hour < 6:
        return "madrugada"

    if hour < 12:
        return "manhã"

    if hour < 18:
        return "tarde"

    return "noite"


def clock_phrase(now: datetime) -> str:
    """
    14:20 -> "duas e vinte da tarde"; 12:00 -> "meio-dia";
    00:05 -> "meia-noite e 5"; 13:00 -> "uma da tarde em ponto".
    """

    hour = now.hour
    minute = now.minute

    if hour in (0, 12):
        base = HOUR_WORDS[hour]
        suffix = ""

    else:
        base = HOUR_WORDS[hour % 12 or 12]
        suffix = f" da {period(hour)}"

    if minute == 0:
        return f"{base}{suffix}" + (" em ponto" if suffix else "")

    if minute == 30:
        return f"{base} e meia{suffix}"

    return f"{base} e {minute}{suffix}"


def _first_upper(text: str) -> str:

    return text[:1].upper() + text[1:]


def _verb(now: datetime) -> str:

    # "é uma", "é meio-dia", "é meia-noite"; "são duas"...
    return "é" if now.hour in (0, 1, 12, 13) else "são"


def time_answer(now: datetime | None = None, rng: random.Random | None = None) -> str:

    now = now or datetime.now()
    rng = rng or random

    phrase = clock_phrase(now)
    hora = f"{_verb(now)} {phrase}"

    text = _picker.pick("time", TIME_TEMPLATES, rng).format(
        hora=hora,
        hora_min=phrase,
    )

    comment = rng.choice(PERIOD_COMMENTS[period(now.hour)])

    if comment and rng.random() < 0.35:
        text = f"{text} {comment}"

    return _first_upper(text)


def date_answer(now: datetime | None = None, rng: random.Random | None = None) -> str:

    now = now or datetime.now()
    rng = rng or random

    return _first_upper(
        _picker.pick("date", DATE_TEMPLATES, rng).format(
            dia_semana=WEEKDAYS[now.weekday()],
            dia=now.day,
            mes=MONTHS[now.month - 1],
        )
    )


def weekday_answer(
    now: datetime | None = None, rng: random.Random | None = None
) -> str:

    now = now or datetime.now()
    rng = rng or random

    text = _first_upper(
        _picker.pick("weekday", WEEKDAY_TEMPLATES, rng).format(
            dia_semana=WEEKDAYS[now.weekday()],
        )
    )

    comments = (
        FRIDAY_COMMENTS
        if now.weekday() == 4
        else WEEKEND_COMMENTS
        if now.weekday() >= 5
        else ()
    )

    if comments and rng.random() < 0.5:
        text = f"{text} {rng.choice(comments)}"

    return text
