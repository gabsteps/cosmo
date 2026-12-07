"""
Listeners do event bus (F5.4): cada módulo expõe register(bus), e quem
liga é o composition root (core/bootstrap/bootstrap.py), não o import.

register_all(bus) registra todos na ordem de antes (a ordem do import no
bootstrap), uma vez por bus: chamar de novo não duplica.
"""

# Ordem de registro = ordem dos listeners de um mesmo evento.
CORE_LISTENERS = (
    "vision_listener",
    "system_listener",
    "conversation_listener",
    "system_async_listener",
    "wakeword_listener",
    "stt_listener",
    "transcript_listener",
    "tts_listener",
    "system_control_listener",
)


def register_handlers(bus, owner: str, handlers) -> bool:
    """Assina (evento, callback) em bus, uma vez por (bus, owner)."""

    # Guardado no próprio bus: um bus novo (testes) começa vazio.
    registered = getattr(bus, "_registered_owners", None)

    if registered is None:
        registered = set()
        bus._registered_owners = registered

    if owner in registered:
        return False

    registered.add(owner)

    for event_name, callback in handlers:
        bus.subscribe(event_name, callback)

    return True


def register_all(bus, modules=CORE_LISTENERS) -> None:

    import importlib

    for name in modules:
        module = importlib.import_module(f"cosmo.core.events.listeners.{name}")
        module.register(bus)
