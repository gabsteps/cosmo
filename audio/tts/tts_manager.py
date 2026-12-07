# cosmo/audio/tts/tts_manager.py

from cosmo.audio.tts.providers.tts_provider_factory import (
    tts_provider_factory
)

from cosmo.audio.tts.speech_normalizer import (
    normalize_speech
)


async def _normalized(parts):

    async for sentence in parts:
        yield normalize_speech(sentence)


class TTSManager:

    def __init__(self):

        self.provider = (
            tts_provider_factory.create()
        )

    async def speak(
        self,
        text: str
    ) -> None:

        # Todo texto passa aqui antes do Piper (ex.: "Hmm" -> "Hum").
        await self.provider.speak(
            normalize_speech(text)
        )

    async def speak_parts(
        self,
        parts
    ) -> None:

        """Fala frases que chegam aos poucos (async iterator)."""

        parts = _normalized(parts)

        speak_parts = getattr(
            self.provider,
            "speak_parts",
            None
        )

        if speak_parts is not None:

            await speak_parts(
                parts
            )

            return

        async for sentence in parts:

            await self.provider.speak(
                sentence
            )

    def is_cached(
        self,
        text: str
    ) -> bool:

        """A frase sai do cache de frases (sem síntese)? Normalizada antes."""

        is_cached = getattr(self.provider, "is_cached", None)

        if is_cached is None:
            return False

        return bool(is_cached(normalize_speech(text)))

    async def warmup(
        self
    ) -> bool:

        # Carrega o modelo de voz e o cache de frases fixas.
        # Deve ser chamado pelo bootstrap; a primeira fala também
        # carrega o modelo de forma preguiçosa, se preciso.
        return await self.provider.warmup()


tts_manager = TTSManager()
