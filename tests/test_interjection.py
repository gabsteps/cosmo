"""
F3.7: interjeição ("Hum...") quando a 1ª frase do LLM demora.

Provider lento e rápido (streaming e sem streaming), comando local, não
repetir a última, e a 1ª frase real entrando logo depois da interjeição
(Piper de verdade no controle da vez, com síntese e playback falsos:
nada toca som).

    python -m cosmo.tests.test_interjection
"""

import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

_REAL_DB = Path(__file__).resolve().parents[1] / "data/database/cosmo.db"
_TMP_DIR = tempfile.mkdtemp(prefix="cosmo-interjection-test-")

if "COSMO_DB_PATH" not in os.environ:
    _tmp_db = Path(_TMP_DIR) / "cosmo.db"
    _dst = sqlite3.connect(_tmp_db)

    if _REAL_DB.exists():
        _src = sqlite3.connect(f"file:{_REAL_DB}?mode=ro", uri=True)
        _src.backup(_dst)
        _src.close()

    _dst.close()
    os.environ["COSMO_DB_PATH"] = str(_tmp_db)

if "COSMO_STATE_DIR" not in os.environ:
    os.environ["COSMO_STATE_DIR"] = str(Path(_TMP_DIR) / "state")

import asyncio
import time

import cosmo.cognition.response.response_generator as rg

from cosmo.audio.tts.providers.piper_tts_provider import PiperTTSProvider
from cosmo.audio.tts.speech_normalizer import normalize_speech
from cosmo.audio.tts.tts_manager import tts_manager
from cosmo.audio.tts.tts_phrases import CACHED_PHRASES, INTERJECTIONS
from cosmo.cognition.conversation.conversation_manager import conversation_manager
from cosmo.cognition.response.response_generator import InterjectionTimer
from cosmo.cognition.response.speech_stream import SpeechStream
from cosmo.core.config.settings_manager import config
from cosmo.core.runtime.runtime_state import runtime_state


FAILURES = []

DELAY = 0.2
PLAY_SECONDS = 0.4
SYNTH_SECONDS = 0.15


def check(condition, label):

    print(f"  [{'ok' if condition else 'FALHOU'}] {label}")

    if not condition:
        FAILURES.append(label)


class FakePiper(PiperTTSProvider):
    """Piper real (lock, cache, prefetch), síntese e playback falsos."""

    def __init__(self):

        super().__init__()
        self.inprocess_enabled = True
        self._inprocess_error = None
        self.played = []
        # Como depois do warmup: interjeições no cache.
        self._phrase_cache = {p: p.encode() for p in INTERJECTIONS}

    async def synthesize_pcm(self, text):

        text = (text or "").strip()

        if text in self._phrase_cache:
            return self._phrase_cache[text]

        await asyncio.sleep(SYNTH_SECONDS)

        return text.encode()

    async def _play_pcm(self, pcm):

        start = time.monotonic()
        await asyncio.sleep(PLAY_SECONDS)
        self.played.append((pcm.decode(), start, time.monotonic()))


class StreamLLM:
    supports_stream = True
    supports_purpose = True

    def __init__(self, delay, text="[feliz] Oi, tudo bem com você? Que legal te ver!"):
        self.delay = delay
        self.text = text

    async def generate(self, messages, purpose="chat", sink=None, **kwargs):

        await asyncio.sleep(self.delay)

        for i in range(0, len(self.text), 8):
            await sink.feed(self.text[i : i + 8])
            await asyncio.sleep(0.01)

        class Result:
            truncated = False

        return Result()


class PlainLLM:
    def __init__(self, delay):
        self.delay = delay

    async def generate(self, messages):
        await asyncio.sleep(self.delay)
        return "[feliz] Pronto, achei!"


async def turn(provider, llm, user_text="me conta uma coisa legal", stream=True):
    """Turno como o pipeline faz: thinking, gera, TTS em partes ou inteiro."""

    tts_tasks = []

    async def on_start(speech):
        tts_tasks.append(asyncio.create_task(provider.speak_parts(speech.sentences())))

    speech = (
        SpeechStream(on_start=on_start, text_filter=rg.speech_filter)
        if stream
        else None
    )

    runtime_state.set_thinking(user_text)

    started = time.monotonic()

    reply = await rg.response_generator.generate(
        user_text, llm_provider=llm, speech=speech
    )

    if speech is not None and speech.started:
        speech.close()
    else:
        tts_tasks.append(asyncio.create_task(provider.speak(str(reply))))

    await asyncio.gather(*tts_tasks)
    await asyncio.sleep(0.05)

    runtime_state.set_idle()

    return reply, started


async def test_slow_and_fast(provider):

    print("\n[TEST] provider lento: interjeição e a 1ª frase logo depois; rápido: nada")

    provider.played.clear()

    _, started = await turn(provider, StreamLLM(delay=0.3))

    texts = [text for text, _, _ in provider.played]

    check(
        len(texts) == 3 and texts[0] in INTERJECTIONS,
        f"interjeição antes da resposta ({texts})",
    )
    check(
        texts[1:] == ["Oi, tudo bem com você?", "Que legal te ver!"],
        "depois as frases reais",
    )

    inter_start = provider.played[0][1] - started
    gap = provider.played[1][1] - provider.played[0][2]

    check(
        DELAY - 0.02 <= inter_start < DELAY + 0.15,
        f"interjeição em {inter_start:.2f}s (delay {DELAY}s)",
    )
    check(
        gap < 0.05,
        f"1ª frase real {gap * 1000:.0f} ms depois do fim da interjeição (síntese já feita)",
    )

    provider.played.clear()

    await turn(provider, StreamLLM(delay=0.02))

    texts = [text for text, _, _ in provider.played]
    check(
        texts == ["Oi, tudo bem com você?", "Que legal te ver!"],
        f"rápido: sem interjeição ({texts})",
    )

    print("\n[TEST] sem streaming: lento ganha interjeição, rápido não")

    provider.played.clear()
    await turn(provider, PlainLLM(0.5), stream=False)
    texts = [text for text, _, _ in provider.played]
    check(
        len(texts) == 2 and texts[0] in INTERJECTIONS and texts[1] == "Pronto, achei!",
        f"lento ({texts})",
    )

    provider.played.clear()
    await turn(provider, PlainLLM(0.01), stream=False)
    texts = [text for text, _, _ in provider.played]
    check(texts == ["Pronto, achei!"], f"rápido ({texts})")


async def test_no_repeat(provider):

    print("\n[TEST] interjeição não repete a última")

    picked = []

    for _ in range(6):
        provider.played.clear()
        await turn(provider, StreamLLM(delay=0.4))
        picked.append(provider.played[0][0])

    check(all(a != b for a, b in zip(picked, picked[1:])), f"sequência {picked}")


async def test_local_command(provider):

    print("\n[TEST] comando local: nunca tem interjeição")

    provider.played.clear()

    reply, _ = await turn(provider, StreamLLM(delay=5), user_text="que horas são")

    texts = [text for text, _, _ in provider.played]
    check(
        len(texts) == 1 and texts[0] not in INTERJECTIONS,
        f"só a resposta local ({texts})",
    )


async def test_timer_unit():

    print("\n[TEST] timer: stop desarma; tocando, termina; fora do thinking, nada")

    spoken = []

    async def speak(text):
        spoken.append(text)
        await asyncio.sleep(0.2)

    spawn = lambda coro, name=None: asyncio.create_task(coro, name=name)

    timer = InterjectionTimer(
        lambda: False,
        0.1,
        speak=speak,
        phrases=["Hum..."],
        spawn=spawn,
        allowed=lambda: True,
        cached=lambda p: True,
    )
    await asyncio.sleep(0.05)
    timer.stop()
    await asyncio.sleep(0.2)
    check(spoken == [] and timer.task.cancelled(), "stop antes do tempo: nada")

    timer = InterjectionTimer(
        lambda: False,
        0.05,
        speak=speak,
        phrases=["Hum..."],
        spawn=spawn,
        allowed=lambda: True,
        cached=lambda p: True,
    )
    await asyncio.sleep(0.1)
    timer.stop()
    await timer.task
    check(
        spoken == ["Hum..."] and not timer.task.cancelled(),
        "stop durante a fala: termina",
    )

    spoken.clear()
    timer = InterjectionTimer(
        lambda: True,
        0.05,
        speak=speak,
        phrases=["Hum..."],
        spawn=spawn,
        allowed=lambda: True,
        cached=lambda p: True,
    )
    await timer.task
    check(spoken == [], "pronta antes: nada")

    timer = InterjectionTimer(
        lambda: False,
        0.05,
        speak=speak,
        phrases=["Hum..."],
        spawn=spawn,
        allowed=lambda: False,
        cached=lambda p: True,
    )
    await timer.task
    check(spoken == [], "fora do modo thinking: nada")

    timer = InterjectionTimer(
        lambda: False,
        0.05,
        speak=speak,
        phrases=["Hum..."],
        spawn=spawn,
        allowed=lambda: True,
        cached=lambda p: False,
    )
    await timer.task
    check(spoken == [], "fora do cache do TTS: nada (não atrasa a resposta)")


async def test_empty_reply_waits():

    print(
        "\n[TEST] resposta vazia: idle só depois da interjeição, com reset da wake word"
    )

    from cosmo.audio.wakeword.wakeword_engine import wakeword_engine
    from cosmo.core.events.listeners.tts_listener import on_response_generated

    resets = []
    real_reset = wakeword_engine.reset
    wakeword_engine.reset = lambda: resets.append(runtime_state.mode)

    async def speak(text):
        await asyncio.sleep(0.3)

    spawn = lambda coro, name=None: asyncio.create_task(coro, name=name)

    try:
        runtime_state.set_thinking("x")
        timer = InterjectionTimer(
            lambda: False,
            0.01,
            speak=speak,
            phrases=["Hum..."],
            spawn=spawn,
            allowed=lambda: True,
            cached=lambda p: True,
        )
        await asyncio.sleep(0.1)

        check(rg.playing_interjection() is timer.task, "interjeição tocando é visível")

        await on_response_generated({"text": ""})
        await asyncio.sleep(0.05)
        check(runtime_state.mode == "thinking", "ainda tocando: continua em thinking")

        await timer.task
        await asyncio.sleep(0.05)
        check(
            runtime_state.mode == "idle" and resets == ["idle"],
            f"acabou: idle e reset da wake word ({runtime_state.mode}, {resets})",
        )
        check(rg.playing_interjection() is None, "nada tocando")

        resets.clear()
        runtime_state.set_thinking("y")
        await on_response_generated({"text": ""})
        check(
            runtime_state.mode == "idle" and resets == [],
            "sem interjeição: idle na hora (como antes)",
        )

    finally:
        wakeword_engine.reset = real_reset
        runtime_state.set_idle()


async def test_plain_done_flag(provider):

    print("\n[TEST] sem streaming: a flag 'pronta' marca logo depois do await")

    seen = []
    real_start = rg.response_generator._start_interjection

    def spy(speech, done=None):
        timer = real_start(speech, done)
        seen.append((timer, done))
        return timer

    rg.response_generator._start_interjection = spy

    try:
        provider.played.clear()
        await turn(provider, PlainLLM(0.05), stream=False)

    finally:
        rg.response_generator._start_interjection = real_start

    timer, done = seen[-1]
    check(
        done == {"value": True} and timer.ready() is True,
        "flag marcada e timer vê 'pronta'",
    )
    check(
        [t for t, _, _ in provider.played] == ["Pronto, achei!"], "nada de interjeição"
    )


def test_phrases_and_config():

    print("\n[TEST] frases e config")

    check(
        all(normalize_speech(p) == p for p in INTERJECTIONS),
        "já na forma do normalizador (cache bate)",
    )
    check(set(INTERJECTIONS) <= set(CACHED_PHRASES), "pré-sintetizadas no warmup")
    check(
        all(len(p) <= 15 for p in INTERJECTIONS)
        and "Deixa eu pensar..." not in INTERJECTIONS,
        "só as curtas",
    )

    piper = PiperTTSProvider()
    piper._phrase_cache["Hum..."] = b"x"
    check(
        piper.is_cached("Hum...") and not piper.is_cached("Deixa eu ver..."),
        "Piper.is_cached",
    )

    cfg = config.get("tts", "interjection")
    check(
        cfg and cfg.get("enabled") is True and cfg.get("delay_seconds") == 1.5,
        f"settings: tts.interjection ({cfg})",
    )


async def main():

    real_provider = tts_manager.provider
    real_settings = rg.interjection_settings
    real_emotion = rg.emotion_interjection_settings

    provider = FakePiper()
    tts_manager.provider = provider
    rg.interjection_settings = lambda: (True, DELAY)
    # F3.11 fica de fora destes casos (sorteio): test_emotion_interjection.
    rg.emotion_interjection_settings = lambda: (False, 0.0)

    conversation_manager.clear()

    try:
        test_phrases_and_config()
        await test_timer_unit()
        await test_slow_and_fast(provider)
        await test_no_repeat(provider)
        await test_local_command(provider)
        await test_plain_done_flag(provider)
        await test_empty_reply_waits()

    finally:
        tts_manager.provider = real_provider
        rg.interjection_settings = real_settings
        rg.emotion_interjection_settings = real_emotion
        conversation_manager.clear()
        runtime_state.set_idle()
        shutil.rmtree(_TMP_DIR, ignore_errors=True)

    if FAILURES:
        raise SystemExit(f"\n[TEST] {len(FAILURES)} falha(s): {FAILURES}")

    print("\n[TEST] Interjeição validada com sucesso.")


if __name__ == "__main__":
    asyncio.run(main())
