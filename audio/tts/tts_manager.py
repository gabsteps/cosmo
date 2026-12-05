# cosmo/audio/tts/tts_manager.py

from cosmo.audio.tts.providers.tts_provider_factory import (
    tts_provider_factory
)


class TTSManager:

    def __init__(self):

        self.provider = (
            tts_provider_factory.create()
        )

    async def speak(
        self,
        text: str
    ) -> None:

        await self.provider.speak(
            text
        )

    async def warmup(
        self
    ) -> bool:

        # Carrega o modelo de voz e o cache de frases fixas.
        # Deve ser chamado pelo bootstrap; a primeira fala também
        # carrega o modelo de forma preguiçosa, se preciso.
        return await self.provider.warmup()


tts_manager = TTSManager()