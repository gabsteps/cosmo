"""
F3.11 (reduzida): interjeição da emoção com a voz do Piper.

Sorteio/pulos/variedade da escolha, aviso da emoção pelo SpeechStream
antes da 1ª frase, trigger do timer (uma por turno, junto com a da
latência da F3.7) e o turno inteiro com o Piper de controle (síntese e
playback falsos: nada toca som).

    python -m cosmo.tests.test_emotion_interjection
"""

import asyncio
import random

from cosmo.tests.test_interjection import FakePiper, StreamLLM, PlainLLM, turn

import cosmo.cognition.response.response_generator as rg

from cosmo.audio.tts.speech_normalizer import normalize_speech
from cosmo.audio.tts.tts_manager import tts_manager
from cosmo.audio.tts.tts_phrases import (
    CACHED_PHRASES,
    EMOTION_INTERJECTIONS,
    INTERJECTIONS,
)
from cosmo.cognition.conversation.conversation_manager import conversation_manager
from cosmo.cognition.response.response_generator import (
    InterjectionTimer,
    pick_emotion_interjection,
    starts_with_interjection,
)
from cosmo.cognition.response.speech_stream import EMOTIONS, SpeechStream
from cosmo.core.config.settings_manager import config
from cosmo.core.runtime.runtime_state import runtime_state


def test_bank_and_config():

    phrases = [p for group in EMOTION_INTERJECTIONS.values() for p in group]

    assert set(EMOTION_INTERJECTIONS) <= set(EMOTIONS) - {"neutro"}
    assert all(normalize_speech(p) == p for p in phrases), "forma do normalizador"
    assert set(phrases) <= set(CACHED_PHRASES), "no cache do warmup"
    assert len(CACHED_PHRASES) == len(set(CACHED_PHRASES)), "sem repetidas no warmup"
    assert all(len(p) <= 14 for p in phrases)

    cfg = config.get("tts", "emotion_interjection")
    assert cfg == {"enabled": True, "probability": 0.3}, cfg


def test_pick():

    rng = random.Random(5)

    assert pick_emotion_interjection("neutro", "Tá bom.", probability=1.0) is None
    assert (
        pick_emotion_interjection("feliz", "Que dia bonito!", probability=0.0) is None
    )

    phrase = pick_emotion_interjection(
        "surpreso", "Sério que isso aconteceu?", probability=1.0, rng=rng
    )
    assert phrase in EMOTION_INTERJECTIONS["surpreso"], phrase

    # Fala que já começa com interjeição: não toca.
    for head in (
        "Uau, que demais!",
        "Nossa! Sério?",
        "Que legal, me conta!",
        "Ah, não acredito",
        "Hmm, deixa ver",
    ):
        assert starts_with_interjection(head), head
        assert pick_emotion_interjection("surpreso", head, probability=1.0) is None, (
            head
        )

    assert not starts_with_interjection("Sério que isso aconteceu?")
    assert not starts_with_interjection("Que horas são?")

    # Só o que está no cache.
    assert (
        pick_emotion_interjection(
            "triste", "Que pena.", probability=1.0, cached=lambda p: False
        )
        is None
    )
    assert (
        pick_emotion_interjection(
            "bravo", "Isso não vale!", probability=1.0, cached=lambda p: p == "Ei!"
        )
        == "Ei!"
    )

    # Sem repetir em sequência (nem entre emoções).
    picks = [
        pick_emotion_interjection("feliz", "Que dia bonito!", probability=1.0, rng=rng)
        for _ in range(12)
    ]
    assert all(a != b for a, b in zip(picks, picks[1:])), picks
    assert len(set(picks)) >= 2

    # Probabilidade ~30%.
    rng = random.Random(1)
    hits = sum(
        pick_emotion_interjection(
            "curioso", "Por que o céu é azul?", probability=0.3, rng=rng
        )
        is not None
        for _ in range(400)
    )
    assert 80 <= hits <= 160, hits


async def test_stream_notifies_before_first_sentence():

    events = []

    async def on_start(stream):
        events.append(("start", stream.first_text))

    speech = SpeechStream(
        on_start=on_start,
        on_emotion=lambda emotion, head: events.append(("emotion", emotion, head)),
    )

    for chunk in ("[surpreso] Sério que ", "o polvo tem três corações? ", "Que doido."):
        await speech.feed(chunk)

    await speech.finish()

    assert events[0][:2] == ("emotion", "surpreso"), events
    assert events[0][2].startswith("Sério que"), events
    assert events[1] == ("start", "Sério que o polvo tem três corações?"), events
    assert sum(1 for e in events if e[0] == "emotion") == 1

    # Resposta curtinha: avisa no fim, ainda antes da fala.
    events.clear()
    speech = SpeechStream(
        on_start=on_start, on_emotion=lambda e, h: events.append(("emotion", e, h))
    )
    await speech.feed("[feliz] Oba!")
    await speech.finish()
    assert events == [("emotion", "feliz", "Oba!"), ("start", "Oba!")], events


async def test_timer_trigger():

    spoken = []

    async def speak(text):
        spoken.append(text)
        await asyncio.sleep(0.05)

    spawn = lambda coro, name=None: asyncio.create_task(coro)

    # Trigger toca na hora e a da latência não toca mais.
    timer = InterjectionTimer(
        lambda: False,
        0.2,
        speak=speak,
        phrases=["Hum..."],
        spawn=spawn,
        allowed=lambda: True,
        cached=lambda p: True,
    )
    assert timer.trigger("Oba!") is True
    assert rg.playing_interjection() is timer.task
    assert timer.trigger("Eita!") is False
    timer.stop()  # já tocando: não cancela
    await asyncio.sleep(0.4)
    assert spoken == ["Oba!"], spoken
    assert rg.playing_interjection() is None

    # Latência já tocou: o trigger não toca outra.
    spoken.clear()
    timer = InterjectionTimer(
        lambda: False,
        0.01,
        speak=speak,
        phrases=["Hum..."],
        spawn=spawn,
        allowed=lambda: True,
        cached=lambda p: True,
    )
    await asyncio.sleep(0.03)
    assert timer.trigger("Oba!") is False
    await asyncio.sleep(0.1)
    assert spoken == ["Hum..."], spoken

    # Fora de um turno (não thinking): nada.
    timer = InterjectionTimer(
        lambda: False,
        None,
        speak=speak,
        spawn=spawn,
        allowed=lambda: False,
        cached=lambda p: True,
    )
    assert timer.trigger("Oba!") is False
    timer.stop()
    await asyncio.sleep(0.01)
    assert timer.task.done()


async def test_turns(provider):

    real = rg.emotion_interjection_settings

    try:
        # Sempre (probability 1): a reação toca antes da 1ª frase.
        rg.emotion_interjection_settings = lambda: (True, 1.0)
        provider._phrase_cache.update(
            {p: p.encode() for p in EMOTION_INTERJECTIONS["surpreso"]}
        )

        provider.played.clear()
        await turn(
            provider,
            StreamLLM(
                0.02, "[surpreso] Sério que o polvo tem três corações? Que doido."
            ),
        )
        texts = [t for t, _, _ in provider.played]
        assert len(texts) == 3 and texts[0] in EMOTION_INTERJECTIONS["surpreso"], texts
        assert texts[1:] == ["Sério que o polvo tem três corações?", "Que doido."], (
            texts
        )

        # A fala já começa com interjeição: só a resposta.
        provider.played.clear()
        await turn(
            provider, StreamLLM(0.02, "[surpreso] Uau, o polvo tem três corações!")
        )
        assert [t for t, _, _ in provider.played] == ["Uau, o polvo tem três corações!"]

        # Nunca duas: a da emoção ocupa a vez e a da latência não toca...
        real_latency = rg.interjection_settings

        try:
            rg.interjection_settings = lambda: (True, 0.15)
            provider.played.clear()
            await turn(
                provider,
                StreamLLM(0.02, "[surpreso] Sério que o polvo tem três corações?"),
            )
            texts = [t for t, _, _ in provider.played]
            assert len(texts) == 2 and "Hum..." not in texts, texts
            assert texts[0] in EMOTION_INTERJECTIONS["surpreso"], texts

            # ...e com o LLM lento, a da latência toca e a da emoção não.
            rg.interjection_settings = lambda: (True, 0.03)
            provider.played.clear()
            await turn(
                provider,
                StreamLLM(0.15, "[surpreso] Sério que o polvo tem três corações?"),
            )
            texts = [t for t, _, _ in provider.played]
            assert len(texts) == 2 and texts[0] in INTERJECTIONS, texts
            assert texts[1] == "Sério que o polvo tem três corações?", texts

        finally:
            rg.interjection_settings = real_latency

        # Sem streaming: emoção sabida no fim, toca antes da resposta.
        provider._phrase_cache.update(
            {p: p.encode() for p in EMOTION_INTERJECTIONS["feliz"]}
        )
        provider.played.clear()
        await turn(provider, PlainLLM(0.02), stream=False)
        texts = [t for t, _, _ in provider.played]
        assert texts[-1] == "Pronto, achei!" and len(texts) == 2, texts
        assert texts[0] in EMOTION_INTERJECTIONS["feliz"], texts

        # Desligada: nada.
        rg.emotion_interjection_settings = lambda: (False, 1.0)
        provider.played.clear()
        await turn(
            provider, StreamLLM(0.02, "[surpreso] Sério que o polvo tem três corações?")
        )
        assert [t for t, _, _ in provider.played] == [
            "Sério que o polvo tem três corações?"
        ]

    finally:
        rg.emotion_interjection_settings = real


async def main():

    real_provider = tts_manager.provider
    real_settings = rg.interjection_settings

    provider = FakePiper()
    tts_manager.provider = provider
    # Latência longe (2 s): só a da emoção entra nos turnos.
    rg.interjection_settings = lambda: (True, 2.0)

    conversation_manager.clear()

    try:
        test_bank_and_config()
        print("[TEST] banco e config ok")
        test_pick()
        print("[TEST] escolha ok")
        await test_stream_notifies_before_first_sentence()
        print("[TEST] aviso da emoção ok")
        await test_timer_trigger()
        print("[TEST] trigger ok")
        await test_turns(provider)
        print("[TEST] turnos ok")

    finally:
        tts_manager.provider = real_provider
        rg.interjection_settings = real_settings
        conversation_manager.clear()
        runtime_state.set_idle()

    print("[TEST] Interjeição da emoção validada com sucesso.")


if __name__ == "__main__":
    asyncio.run(main())
