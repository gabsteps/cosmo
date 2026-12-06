"""
Contexto do mundo para o fim do prompt (F3.4): presença, estado dele
(drives só nos extremos) e clima. Leitura simples, sem esperar nada:

    "Tem alguém na sua frente agora. Você tá com sono. Lá fora: 27 graus, chuva."

O prompt compacto (modelo local) leva só a presença.
"""

import sys

from cosmo.core.logger.logger_manager import logger


PRESENT_TEXT = "Tem alguém na sua frente agora."

MOOD_TEXTS = {
    "sonolento": "Você tá com sono.",
    "entediado": "Você tá entediado.",
}

# Teto da linha (~35 tokens; com o espaço, cabe nos 140 do prompt).
MAX_CHARS = 138

_ENGINE_MODULE = "cosmo.cognition.behavior.behavior_engine"


def _loaded_engine():

    """O behavior_engine, se já foi carregado (nunca cria um)."""

    module = sys.modules.get(_ENGINE_MODULE)

    return getattr(module, "behavior_engine", None) if module else None


class WorldContext:

    def __init__(
        self,
        weather=None,
        engine_getter=None
    ):

        self._weather = weather
        self.engine_getter = engine_getter or _loaded_engine

    @property
    def weather(self):

        if self._weather is None:

            from cosmo.cognition.world.weather import weather_service

            self._weather = weather_service

        return self._weather

    def presence(self) -> str:

        engine = self._engine()

        if engine is not None and getattr(engine, "present", None) is True:
            return PRESENT_TEXT

        return ""

    def mood(self) -> str:

        engine = self._engine()

        if engine is None or not getattr(engine, "enabled", True):
            return ""

        try:
            return MOOD_TEXTS.get(engine.current_mood(), "")

        except Exception as error:

            logger.debug(f"Contexto: drives indisponíveis: {error}")

            return ""

    def weather_text(self) -> str:

        try:
            return self.weather.line()

        except Exception as error:

            logger.debug(f"Contexto: clima indisponível: {error}")

            return ""

    def line(
        self,
        compact: bool = False
    ) -> str:

        if compact:
            return self.presence()

        parts = []

        for part in (self.presence(), self.mood(), self.weather_text()):

            if not part:
                continue

            if len(" ".join([*parts, part])) > MAX_CHARS:
                continue

            parts.append(part)

        return " ".join(parts)

    def _engine(self):

        try:
            return self.engine_getter()

        except Exception:
            return None


world_context = WorldContext()
