# cosmo/tests/test_piper_fallback_guards.py
#
# Valida, SEM tocar áudio e sem carregar o modelo real:
#   - API incompatível na primeira síntese -> modo no processo
#     indisponível e fallback selecionado;
#   - síntese com timeout -> novas sínteses no processo bloqueadas
#     até a thread presa liberar.
#
#   cd ~/staging && ~/zenith/venv/bin/python -m cosmo.tests.test_piper_fallback_guards

import asyncio
import time

from cosmo.audio.tts.providers.piper_tts_provider import (
    PiperInProcessUnavailable,
    PiperTTSProvider
)


class FakeAudioChunk:

    def __init__(
        self,
        data: bytes
    ):

        self.audio_int16_bytes = data


class IncompatibleVoice:

    def synthesize(
        self,
        text
    ):

        raise TypeError(
            "synthesize() got an unexpected keyword argument (fake)"
        )


class SlowVoice:

    def __init__(
        self,
        seconds: float
    ):

        self.seconds = seconds

    def synthesize(
        self,
        text
    ):

        time.sleep(
            self.seconds
        )

        yield FakeAudioChunk(
            b"\x00\x00" * 100
        )


def make_provider(
    voice
) -> PiperTTSProvider:

    provider = PiperTTSProvider()

    provider.inprocess_enabled = True

    provider.phrase_cache_enabled = True

    provider._voice = voice

    provider.sample_rate = 22050

    return provider


async def test_incompatible_api_falls_back():

    print(
        "\n[TEST] API incompatível na primeira síntese"
    )

    provider = make_provider(
        IncompatibleVoice()
    )

    ready = await provider.warmup()

    print(
        f"[TEST] warmup={ready} fallback={provider._fallback_mode} "
        f"erro={type(provider._inprocess_error).__name__}"
    )

    assert ready is False

    assert isinstance(
        provider._inprocess_error,
        TypeError
    )

    assert provider._fallback_mode in (
        "cli",
        "espeak",
    )

    print(
        "[TEST] Modo no processo desativado e fallback selecionado: ok"
    )


async def test_stuck_synthesis_blocks_inprocess():

    print(
        "\n[TEST] Síntese presa após timeout"
    )

    provider = make_provider(
        SlowVoice(
            seconds=2.0
        )
    )

    provider.synthesis_timeout = 0.3

    try:

        await provider.synthesize_pcm(
            "frase lenta de teste"
        )

        raise AssertionError(
            "Era esperado timeout"
        )

    except RuntimeError as error:

        print(
            f"[TEST] primeira síntese: {error}"
        )

    assert provider._stuck_synthesis is not None

    try:

        await provider.synthesize_pcm(
            "outra frase"
        )

        raise AssertionError(
            "Síntese no processo deveria estar bloqueada"
        )

    except PiperInProcessUnavailable as error:

        print(
            f"[TEST] segunda síntese bloqueada: {error}"
        )

    await asyncio.sleep(
        2.2
    )

    assert provider._stuck_synthesis is None, "lock não foi liberado"

    provider._voice.seconds = 0.0

    pcm = await provider.synthesize_pcm(
        "frase depois da liberação"
    )

    assert pcm

    print(
        "[TEST] Modo no processo liberado após a thread terminar: ok"
    )


async def main():

    await test_incompatible_api_falls_back()

    await test_stuck_synthesis_blocks_inprocess()

    print(
        "\n[TEST] Proteções de fallback do Piper validadas."
    )


if __name__ == "__main__":

    asyncio.run(
        main()
    )
