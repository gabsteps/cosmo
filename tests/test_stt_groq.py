"""
F4.2: STT principal no Groq Whisper com o Vosk de reserva, sem rede
(httpx.MockTransport) e sem som:
- pedido com language=pt, modelo e WAV; texto dos segmentos;
- segmento de silêncio e alucinação ("Amara.org") viram vazio;
- 429 / timeout / erro de rede: GroqSTTError e pausa sem tentar;
- uso contado no orçamento (groq_stt) com teto diário;
- sem chave: nem tenta;
- stt_engine: Groq ok -> texto do Groq; Groq falhou -> Vosk;
- texto pontuado do Whisper ainda casa com os comandos locais.
"""

import asyncio
import os
import tempfile
import wave

import httpx

from cosmo.ai.llm.budget import LLMBudget

from cosmo.audio.stt import stt_engine as stt_engine_module

from cosmo.audio.stt.groq_stt import (
    BUDGET_PROVIDER,
    GroqSTT,
    GroqSTTError
)

from cosmo.audio.stt.stt_engine import (
    stt_engine
)

from cosmo.core.commands.local_command_parser import (
    local_command_parser
)

from cosmo.cognition.conversation.follow_up import (
    follow_up_manager
)


KEY_ENV = "COSMO_TEST_GROQ_KEY"


class Clock:

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make_stt(
    handler,
    clock=None,
    **cfg
) -> tuple[GroqSTT, LLMBudget]:

    budget = LLMBudget(
        {
            "persist": False,
            "protected_purposes": ["chat", "stt"],
        }
    )

    stt = GroqSTT(
        cfg={
            "api_key_env": KEY_ENV,
            "timeout_seconds": 0.5,
            "timeout_per_audio_second": 0.0,
            **cfg
        },
        provider="groq",
        budget=budget,
        clock=clock or Clock()
    )

    stt._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    )

    stt._client_loop = asyncio.get_running_loop()

    return stt, budget


def ok_handler(
    seen: list,
    payload: dict | None = None
):

    async def handler(request: httpx.Request):

        seen.append(request)

        return httpx.Response(
            200,
            json=payload or {
                "text": " Cosmo, que horas são?",
                "segments": [
                    {
                        "text": " Cosmo, que horas são?",
                        "no_speech_prob": 0.01,
                        "avg_logprob": -0.2,
                    }
                ],
            }
        )

    return handler


def usage(
    budget: LLMBudget
) -> tuple[int, int]:

    data = budget.snapshot()[BUDGET_PROVIDER]

    return data["requests"], data["tokens"]


async def test_success_and_budget():

    seen = []

    stt, budget = make_stt(
        ok_handler(seen)
    )

    text = await stt.transcribe(
        b"RIFF-fake-wav",
        2.4
    )

    body = seen[0].content.decode("latin-1")

    print(
        f"[TEST] texto={text!r} uso={usage(budget)}"
    )

    assert text == "Cosmo, que horas são?", text
    assert seen[0].url.path.endswith("/audio/transcriptions")
    assert 'name="language"\r\n\r\npt' in body, body[:400]
    assert "whisper-large-v3-turbo" in body
    assert 'filename="audio.wav"' in body
    assert seen[0].headers["authorization"] == "Bearer test-key"
    # Mínimo cobrado: 10 s de áudio por chamada.
    assert usage(budget) == (1, 10), usage(budget)


async def test_silence_and_hallucination():

    stt, _ = make_stt(
        ok_handler(
            [],
            {
                "text": "oi Cosmo obrigado.",
                "segments": [
                    {"text": " oi Cosmo", "no_speech_prob": 0.1, "avg_logprob": -0.3},
                    {"text": " obrigado.", "no_speech_prob": 0.9, "avg_logprob": -1.4},
                ],
            }
        )
    )

    text = await stt.transcribe(b"x", 1.0)

    assert text == "oi Cosmo", text

    stt, _ = make_stt(
        ok_handler(
            [],
            {"text": " Legendas pela comunidade Amara.org"}
        )
    )

    text = await stt.transcribe(b"x", 1.0)

    assert text == "", text

    # Alucinações clássicas só como fala inteira: "Aplausos." some;
    # dentro de uma frase real, fica.
    for heard, expected in (
        (" Aplausos.", ""),
        ("Legendas pela comunidade.", ""),
        (" Obrigado por assistir!", ""),
        ("Os aplausos foram altos na escola.", "Os aplausos foram altos na escola."),
        ("Obrigado por assistir o filme comigo, Cosmo.", "Obrigado por assistir o filme comigo, Cosmo."),
    ):

        stt, _ = make_stt(ok_handler([], {"text": heard}))

        text = await stt.transcribe(b"x", 1.0)

        assert text == expected, (heard, text)

    # Eco do prompt ("Cosmo.") no silêncio vira vazio; frase com o
    # nome continua.
    for heard, expected in (
        (" Cosmo.", ""),
        ("cosmo", ""),
        (" Cosmo, tudo bem?", "Cosmo, tudo bem?"),
    ):

        stt, _ = make_stt(
            ok_handler([], {"text": heard}),
            prompt="Cosmo."
        )

        text = await stt.transcribe(b"x", 1.0)

        assert text == expected, (heard, text)

    print(
        "[TEST] silêncio, alucinação e eco do prompt descartados"
    )


async def test_rate_limit_pause():

    calls = []

    async def handler(request):

        calls.append(request)

        return httpx.Response(
            429,
            headers={"retry-after": "120"},
            json={"error": {"message": "rate limit"}}
        )

    clock = Clock()

    stt, budget = make_stt(
        handler,
        clock=clock
    )

    try:
        await stt.transcribe(b"x", 1.0)
        raise AssertionError("429 deveria falhar")

    except GroqSTTError as error:
        print(f"[TEST] 429 -> {error}")

    reason = stt.unavailable_reason()

    assert reason and "pausa" in reason, reason

    try:
        await stt.transcribe(b"x", 1.0)
        raise AssertionError("em pausa deveria falhar")

    except GroqSTTError:
        pass

    # Em pausa não chama o Groq; 429 não conta no orçamento.
    assert len(calls) == 1, len(calls)
    assert usage(budget) == (0, 0)

    clock.now += 121

    assert stt.unavailable_reason() is None


async def test_timeout_and_network():

    async def slow(request):

        await asyncio.sleep(2)

        return httpx.Response(200, json={"text": "tarde"})

    clock = Clock()

    stt, _ = make_stt(
        slow,
        clock=clock
    )

    started = asyncio.get_running_loop().time()

    try:
        await stt.transcribe(b"x", 1.0)
        raise AssertionError("timeout deveria falhar")

    except GroqSTTError as error:
        print(f"[TEST] timeout -> {error}")

    elapsed = asyncio.get_running_loop().time() - started

    assert elapsed < 1.0, elapsed
    assert "pausa" in (stt.unavailable_reason() or "")

    async def offline(request):

        raise httpx.ConnectError("sem rede", request=request)

    stt, _ = make_stt(
        offline,
        clock=clock
    )

    try:
        await stt.transcribe(b"x", 1.0)
        raise AssertionError("sem rede deveria falhar")

    except GroqSTTError as error:
        print(f"[TEST] sem rede -> {error}")

    first = stt._cooldown_until - clock.now

    clock.now = stt._cooldown_until + 1

    try:
        await stt.transcribe(b"x", 1.0)

    except GroqSTTError:
        pass

    second = stt._cooldown_until - clock.now

    print(
        f"[TEST] pausas por falha de rede: {first:.0f}s, {second:.0f}s"
    )

    assert first == 30 and second == 60, (first, second)


async def test_daily_cap_and_no_key():

    stt, budget = make_stt(
        ok_handler([]),
        daily_requests=2
    )

    await stt.transcribe(b"x", 1.0)
    await stt.transcribe(b"x", 1.0)

    reason = stt.unavailable_reason()

    print(f"[TEST] teto diário -> {reason}")

    assert reason and "cota" in reason, reason

    os.environ.pop(KEY_ENV)

    try:

        reason = stt.unavailable_reason()

        assert reason == f"sem {KEY_ENV}", reason

    finally:

        os.environ[KEY_ENV] = "test-key"

    off = GroqSTT(
        cfg={"api_key_env": KEY_ENV},
        provider="vosk"
    )

    assert off.unavailable_reason().startswith("desligado")


class FakeGroq:

    def __init__(self, result=None, error=None):

        self.result = result
        self.error = error
        self.calls = []

    def unavailable_reason(self):

        return None

    async def transcribe(self, wav_bytes, audio_seconds):

        self.calls.append(audio_seconds)

        if self.error:
            raise GroqSTTError(self.error)

        return self.result


class FakeRecognizer:

    calls = 0

    def __init__(self, model, sample_rate):
        pass

    def AcceptWaveform(self, data):

        type(self).calls += 1

        return False

    def FinalResult(self):

        return '{"text": "texto do vosk"}'


def write_wav(seconds: float) -> str:

    handle = tempfile.NamedTemporaryFile(
        suffix=".wav",
        delete=False
    )

    handle.close()

    with wave.open(handle.name, "wb") as wav:

        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\x00\x00" * int(16000 * seconds))

    return handle.name


async def test_engine_fallback():

    original_groq = stt_engine_module.groq_stt
    original_recognizer = stt_engine_module.KaldiRecognizer

    stt_engine_module.KaldiRecognizer = FakeRecognizer

    path = write_wav(1.5)

    try:

        fake = FakeGroq(result="Cosmo, tudo bem?")

        stt_engine_module.groq_stt = fake

        text = await stt_engine.transcribe(path)

        assert text == "Cosmo, tudo bem?", text
        assert stt_engine.last_source == "groq"
        assert FakeRecognizer.calls == 0
        assert abs(fake.calls[0] - 1.5) < 1e-6, fake.calls

        stt_engine_module.groq_stt = FakeGroq(error="timeout de 3.0s")

        text = await stt_engine.transcribe(path)

        print(
            f"[TEST] fallback -> {text!r} ({stt_engine.last_source})"
        )

        assert text == "texto do vosk", text
        assert stt_engine.last_source == "vosk"
        assert FakeRecognizer.calls > 0

        # Erro inesperado (bug) também cai no Vosk.
        class Broken(FakeGroq):
            async def transcribe(self, wav_bytes, audio_seconds):
                raise KeyError("segments")

        stt_engine_module.groq_stt = Broken()

        text = await stt_engine.transcribe(path)

        assert text == "texto do vosk", text
        assert stt_engine.last_source == "vosk"

        # Cancelamento não vira fallback.
        class Cancelled(FakeGroq):
            async def transcribe(self, wav_bytes, audio_seconds):
                raise asyncio.CancelledError()

        stt_engine_module.groq_stt = Cancelled()

        try:
            await stt_engine.transcribe(path)
            raise AssertionError("CancelledError deveria passar")

        except asyncio.CancelledError:
            pass

    finally:

        stt_engine_module.groq_stt = original_groq
        stt_engine_module.KaldiRecognizer = original_recognizer

        os.unlink(path)


def test_whisper_text_compat():

    # Whisper pontua e capitaliza; o Vosk não. Os casadores normalizam.
    assert local_command_parser.parse("Que horas são?") == "time_now"
    assert follow_up_manager.strip_wake_word(
        "Cosmo, que horas são?"
    ).lower().startswith("que horas"), follow_up_manager.strip_wake_word(
        "Cosmo, que horas são?"
    )
    assert follow_up_manager.is_noise_transcript("Hum.")

    print(
        "[TEST] texto pontuado do Whisper casa com comandos locais"
    )


async def main():

    os.environ[KEY_ENV] = "test-key"

    try:

        await test_success_and_budget()
        await test_silence_and_hallucination()
        await test_rate_limit_pause()
        await test_timeout_and_network()
        await test_daily_cap_and_no_key()
        await test_engine_fallback()
        test_whisper_text_compat()

    finally:

        os.environ.pop(KEY_ENV, None)

    print(
        "\n[TEST] STT Groq + Vosk de reserva validado."
    )


if __name__ == "__main__":

    asyncio.run(
        main()
    )
