from cosmo.core.events.event_types import SYSTEM_STARTED

from cosmo.core.logger.logger_manager import logger


async def on_system_started(data):

    logger.info("Sistema iniciado")


HANDLERS = ((SYSTEM_STARTED, on_system_started),)


def register(bus) -> None:
    """Liga os handlers deste módulo (chamado pelo bootstrap)."""

    from cosmo.core.events.listeners import register_handlers

    register_handlers(bus, __name__, HANDLERS)
