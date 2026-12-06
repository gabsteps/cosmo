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
        f"Presença: pessoa saiu (ficou {data.get('duration_s')}s, "
        f"{data.get('reason')})"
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


async def on_presence_restored(data):

    data = data or {}

    logger.info(
        f"Presença: câmera voltou a enxergar (estado {data.get('state')}, "
        f"desconhecido por {data.get('unknown_s')}s)"
    )


async_event_bus.subscribe(
    PRESENCE_RESTORED,
    on_presence_restored
)
