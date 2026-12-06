"""
Normalizador da fala: o que o Piper soletra ("Hmm" -> "agá eme eme")
vira forma falada antes de qualquer síntese, pela fala inteira e pelo
streaming. Sem som: provider falso.
"""

import asyncio

from cosmo.audio.tts.speech_normalizer import (
    normalize_speech
)

from cosmo.audio.tts.tts_manager import (
    TTSManager
)


CASES = {
    "Hmm, quem passou ali?": "Hum, quem passou ali?",
    "hmm": "hum",
    "Hm.": "Hum.",
    "HMMM... ninguém?": "Hum... ninguém?",
    "Hmmmm, deixa eu ver": "Hum, deixa eu ver",
    "kkk que engraçado": "ká ká ká que engraçado",
    "KKKKK": "Ká ká ká",
    "Que legal rsrs": "Que legal",
    "rsrs, que legal": "que legal",
    "Shh, fala baixo": "Xiu, fala baixo",
    "Pssst, vem cá": "Psiu, vem cá",
    "Zzz... tô com sono": "tô com sono",
    "vc viu? tb quero, pq sim. blz?": "você viu? também quero, por que sim. beleza?",
    # Já falados pelo Piper (ou palavras normais): intactos.
    "Hum, quem passou ali?": "Hum, quem passou ali?",
    "Hã? Ahn, aham, uhum, hein?": "Hã? Ahn, aham, uhum, hein?",
    "Hahaha, que vacilo": "Hahaha, que vacilo",
    "O homem humilde comeu kiwi.": "O homem humilde comeu kiwi.",
    "Tchau, até amanhã!": "Tchau, até amanhã!",
    "Lá fora: 27 °C, chuva fraca.": "Lá fora: 27 graus, chuva fraca.",
    "Tá 30ºC hoje!": "Tá 30 graus hoje!",
    "": "",
}


class FakeProvider:

    def __init__(self):

        self.spoken = []

    async def speak(self, text):

        self.spoken.append(text)

    async def speak_parts(self, parts):

        async for sentence in parts:
            self.spoken.append(sentence)

    async def warmup(self):

        return True


async def _parts():

    for sentence in ("Hmm, olha só.", "kkk, que doido!", "Tá bom."):
        yield sentence


def main():

    for text, expected in CASES.items():
        result = normalize_speech(text)
        assert result == expected, f"{text!r} -> {result!r} (esperado {expected!r})"

    # Idempotente.
    for text in CASES:
        once = normalize_speech(text)
        assert normalize_speech(once) == once, text

    manager = TTSManager.__new__(TTSManager)
    manager.provider = FakeProvider()

    asyncio.run(manager.speak("Hmm, quem passou ali?"))
    asyncio.run(manager.speak_parts(_parts()))

    assert manager.provider.spoken == [
        "Hum, quem passou ali?",
        "Hum, olha só.",
        "ká ká ká, que doido!",
        "Tá bom.",
    ], manager.provider.spoken

    # Provider sem speak_parts: frase a frase, também normalizado.
    class Plain:
        def __init__(self):
            self.spoken = []

        async def speak(self, text):
            self.spoken.append(text)

    manager.provider = Plain()
    asyncio.run(manager.speak_parts(_parts()))
    assert manager.provider.spoken[0] == "Hum, olha só.", manager.provider.spoken

    # Falas prontas sem "Hmm".
    from pathlib import Path
    import cosmo

    root = Path(cosmo.__file__).resolve().parent

    for relative in (
        "cognition/behavior/behaviors.yaml",
        "ai/llm/offline_responses.py",
        "core/fallback/fallback_messages.py",
        "core/commands/local_command_handler.py",
    ):
        assert '"Hmm' not in (root / relative).read_text(encoding="utf-8"), relative

    # Log da presença sem "Nones".
    from cosmo.core.events.listeners.vision_listener import _seconds

    assert _seconds(None) == "?"
    assert _seconds(12.4) == "12s"

    print("[TEST] Normalizador da fala validado com sucesso.")


if __name__ == "__main__":
    main()
