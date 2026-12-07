"""
Contexto do mundo para o fim do prompt (F3.4): presença, estado dele
(drives só nos extremos) e clima. Leitura simples, sem esperar nada:

    "Tem alguém na sua frente agora. Você tá com sono. Lá fora: 27 graus, chuva."

O prompt compacto (modelo local) leva só a presença.
"""

import sys

from cosmo.core.logger.logger_manager import logger


PRESENT_TEXT = "Tem alguém na sua frente agora."

# F4.1: com o reconhecimento facial, pelo nome.
KNOWN_TEXT = "{name} está na sua frente agora."
MAYBE_TEXT = "Acho que é {name} na sua frente agora."
PROVISIONAL_TEXT = "Tem alguém na sua frente que você já viu, mas não sabe o nome."

MOOD_TEXTS = {
    "sonolento": "Você tá com sono.",
    "entediado": "Você tá entediado.",
}

# Teto da linha (~35 tokens; com o espaço, cabe nos 140 do prompt).
MAX_CHARS = 138

_ENGINE_MODULE = "cosmo.cognition.behavior.behavior_engine"
_IDENTITY_MODULE = "cosmo.vision.recognition.identity"


def _loaded_engine():

    """O behavior_engine, se já foi carregado (nunca cria um)."""

    module = sys.modules.get(_ENGINE_MODULE)

    return getattr(module, "behavior_engine", None) if module else None


def _current_person():

    """Pessoa reconhecida agora, se a visão já carregou (nunca a cria)."""

    module = sys.modules.get(_IDENTITY_MODULE)
    identity = getattr(module, "face_identity", None) if module else None

    return identity.current_person() if identity is not None else None


class WorldContext:

    def __init__(
        self,
        weather=None,
        engine_getter=None,
        person_getter=None
    ):

        self._weather = weather
        self.engine_getter = engine_getter or _loaded_engine
        self.person_getter = person_getter or _current_person

    @property
    def weather(self):

        if self._weather is None:

            from cosmo.cognition.world.weather import weather_service

            self._weather = weather_service

        return self._weather

    def presence(self) -> str:

        engine = self._engine()

        if engine is not None and getattr(engine, "present", None) is True:
            return self.who() or PRESENT_TEXT

        return ""

    def who(self) -> str:

        """Quem está na frente pelo nome (F4.1); "" se não se sabe."""

        try:
            person = self.person_getter()

        except Exception as error:

            logger.debug(f"Contexto: reconhecimento indisponível: {error}")

            return ""

        if not person:
            return ""

        if person.get("provisional"):
            return PROVISIONAL_TEXT

        name = person.get("name") or ""

        if not name:
            return ""

        if person.get("confidence") == "acho":
            return MAYBE_TEXT.format(name=name)

        return KNOWN_TEXT.format(name=name)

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
