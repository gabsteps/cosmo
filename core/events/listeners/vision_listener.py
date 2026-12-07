from cosmo.core.events.event_types import USER_RECOGNIZED, FACE_UNKNOWN

from cosmo.core.logger.logger_manager import logger


async def on_user_recognized(data):

    user_name = (data or {}).get("name")

    logger.info(f"Usuário reconhecido: {user_name}")


async def on_unknown_face(data):

    logger.info("Rosto desconhecido detectado")


# =========================
# PRESENÇA (F2.5/F2.6)
# =========================
# Só registra as transições no log; quem reage é o motor de comportamento.

from cosmo.core.events.event_types import (
    PERSON_APPEARED,
    PERSON_LEFT,
    MOTION_DETECTED,
    PRESENCE_UNKNOWN,
    PRESENCE_RESTORED,
)


async def on_person_appeared(data):

    data = data or {}

    logger.info(f"Presença: pessoa apareceu (rostos={data.get('face_count')})")


async def on_person_left(data):

    data = data or {}

    logger.info(
        f"Presença: pessoa saiu (ficou {_seconds(data.get('duration_s'))}, "
        f"{data.get('reason') or '?'})"
    )


async def on_motion_detected(data):

    logger.debug("Presença: movimento sem rosto")


async def on_presence_unknown(data):

    data = data or {}

    logger.info(
        f"Presença: escuro, estado desconhecido (antes: {data.get('previous')})"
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


# =========================
# RECONHECIMENTO (F4.1)
# =========================

from cosmo.core.events.event_types import PERSON_RECOGNIZED


async def on_person_recognized(data):

    data = data or {}

    logger.info(
        f"Pessoa reconhecida: {data.get('name')} "
        f"(id {data.get('person_id')}, {data.get('confidence')}, "
        f"{data.get('source')})"
    )


# Fim do cadastro de rosto: o Cosmo fala o resultado quando puder.
from cosmo.core.events.event_types import FACE_ENROLLMENT_FINISHED

from cosmo.cognition.people.announcer import on_enrollment_finished

# Ordem = ordem de registro de antes (legado primeiro).
HANDLERS = (
    (USER_RECOGNIZED, on_user_recognized),
    (FACE_UNKNOWN, on_unknown_face),
    (PERSON_APPEARED, on_person_appeared),
    (PERSON_LEFT, on_person_left),
    (MOTION_DETECTED, on_motion_detected),
    (PRESENCE_UNKNOWN, on_presence_unknown),
    (PRESENCE_RESTORED, on_presence_restored),
    (PERSON_RECOGNIZED, on_person_recognized),
    (FACE_ENROLLMENT_FINISHED, on_enrollment_finished),
)


def register(bus) -> None:
    """Liga os handlers deste módulo (chamado pelo bootstrap)."""

    from cosmo.core.events.listeners import register_handlers

    register_handlers(bus, __name__, HANDLERS)
