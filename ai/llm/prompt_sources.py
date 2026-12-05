"""
Fontes de system prompt para providers com prompt compacto.

O provider local (modelo pequeno) não usa um texto próprio: no
settings.yaml ele aponta para uma fonte (system_prompt_source), e quem
conhece a persona registra a função que gera o texto:

    register_system_prompt_source("persona_compact", fn)

Assim a persona é uma só em todas as camadas, e o roteador não
depende do módulo de personalidade.
"""

from collections.abc import Callable

from cosmo.core.logger.logger_manager import logger


_SOURCES: dict[str, Callable[[], str]] = {}


def register_system_prompt_source(
    name: str,
    factory: Callable[[], str]
) -> None:

    _SOURCES[str(name)] = factory


def unregister_system_prompt_source(name: str) -> None:

    _SOURCES.pop(str(name), None)


def resolve_system_prompt_source(name: str | None) -> str | None:

    """Texto da fonte, ou None (sem fonte registrada ou falha)."""

    if not name:
        return None

    factory = _SOURCES.get(str(name))

    if factory is None:
        logger.warning(
            f"Fonte de prompt '{name}' não registrada; usando o prompt "
            "da conversa"
        )
        return None

    try:
        text = str(factory() or "").strip()

    except Exception as error:
        logger.exception(
            f"Falha ao gerar o prompt da fonte '{name}': {error}"
        )
        return None

    return text or None
