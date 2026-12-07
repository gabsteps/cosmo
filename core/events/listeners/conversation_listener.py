from cosmo.core.events.event_types import COMMAND_RECEIVED

from cosmo.core.logger.logger_manager import logger


async def on_command_received(data):

    command = (data or {}).get("command")

    logger.info(f"Comando recebido: {command}")


HANDLERS = ((COMMAND_RECEIVED, on_command_received),)


def register(bus) -> None:
    """Liga os handlers deste módulo (chamado pelo bootstrap)."""

    from cosmo.core.events.listeners import register_handlers

    register_handlers(bus, __name__, HANDLERS)
