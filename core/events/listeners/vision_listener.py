from cosmo.core.events.event_bus import event_bus

from cosmo.core.events.event_types import (
    USER_RECOGNIZED,
    FACE_UNKNOWN
)

from cosmo.core.logger.logger_manager import logger


def on_user_recognized(data):

    user_name = data.get("name")

    logger.info(f"Usuário reconhecido: {user_name}")


def on_unknown_face(data):

    logger.info("Rosto desconhecido detectado")


event_bus.subscribe(
    USER_RECOGNIZED,
    on_user_recognized
)

event_bus.subscribe(
    FACE_UNKNOWN,
    on_unknown_face
)

# =========================
# PRESENÇA (F2.5/F2.6)
# =========================
# Só registra as transições no log; quem reage é o motor de comportamento.

from cosmo.core.events.async_event_bus import async_event_bus

from cosmo.core.events.event_types import (
    PERSON_APPEARED,
    PERSON_LEFT,
    MOTION_DETECTED,
    PRESENCE_UNKNOWN,
    PRESENCE_RESTORED
)


async def on_person_appeared(data):

    data = data or {}

    logger.info(
        f"Presença: pessoa apareceu (rostos={data.get('face_count')})"
    )


async def on_person_left(data):

    data = data or {}

    logger.info(
        f"Presença: pessoa saiu (ficou {_seconds(data.get('duration_s'))}, "
        f"{data.get('reason') or '?'})"
    )


async def on_motion_detected(data):

    logger.debug(
        "Presença: movimento sem rosto"
    )


async_event_bus.subscribe(
    PERSON_APPEARED,
    on_person_appeared
)

async_event_bus.subscribe(
    PERSON_LEFT,
    on_person_left
)

async_event_bus.subscribe(
    MOTION_DETECTED,
    on_motion_detected
)


async def on_presence_unknown(data):

    data = data or {}

    logger.info(
        f"Presença: escuro, estado desconhecido "
        f"(antes: {data.get('previous')})"
    )


async_event_bus.subscribe(
    PRESENCE_UNKNOWN,
    on_presence_unknown
)


def _seconds(value) -> str:

    """12.3 -> "12s"; None/inválido -> "?" (nada de "Nones" no log)."""

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:.0f}s"

    return "?"


async def on_presence_restored(data):

    data = data or {}

    logger.info(
        f"Presença: câmera voltou a enxergar (estado "
        f"{data.get('state') or '?'}, desconhecido por "
        f"{_seconds(data.get('unknown_s'))})"
    )


async_event_bus.subscribe(
    PRESENCE_RESTORED,
    on_presence_restored
)


# =========================
# RECONHECIMENTO (F4.1)
# =========================

from cosmo.core.events.event_types import (
    PERSON_RECOGNIZED
)


async def on_person_recognized(data):

    data = data or {}

    logger.info(
        f"Pessoa reconhecida: {data.get('name')} "
        f"(id {data.get('person_id')}, {data.get('confidence')}, "
        f"{data.get('source')})"
    )


async_event_bus.subscribe(
    PERSON_RECOGNIZED,
    on_person_recognized
)


# Fim do cadastro de rosto: o Cosmo fala o resultado quando puder.
from cosmo.core.events.event_types import (
    FACE_ENROLLMENT_FINISHED
)

from cosmo.cognition.people.announcer import (
    on_enrollment_finished
)

async_event_bus.subscribe(
    FACE_ENROLLMENT_FINISHED,
    on_enrollment_finished
)
