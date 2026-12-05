# cosmo/tests/test_piper_inprocess.py
#
# Valida o Piper carregado no processo SEM tocar áudio:
#   cd ~/staging && ~/zenith/venv/bin/python -m cosmo.tests.test_piper_inprocess
#
# Se o modelo não estiver no caminho padrão (submódulo models/),
# aponte com COSMO_PIPER_MODEL=/caminho/pt_BR-faber-medium.onnx

import asyncio
import os
from pathlib import Path
import statistics
import time

from cosmo.audio.tts.providers.piper_tts_provider import (
    PiperTTSProvider
)

from cosmo.audio.tts.tts_phrases import (
    CACHED_PHRASES,
    WAKEWORD_ACK
)


PHRASE_80 = (
    "Olá! Eu sou o Cosmo, seu robô companheiro. "
    "Hoje o dia está ótimo para aprender algo."
)

RUNS = 3


def rss_mb() -> float:

    with open("/proc/self/status") as status:

        for line in status:

            if line.startswith("VmRSS"):

                return int(line.split()[1]) / 1024

    return 0.0


def make_provider() -> PiperTTSProvider:

    provider = PiperTTSProvider()

    override = os.environ.get(
        "COSMO_PIPER_MODEL"
    )

    if override:

        provider.model_path = Path(
            override
        ).expanduser()

    return provider


async def timed_synthesis(
    provider,
    text: str
) -> list:

    timings = []

    for _ in range(RUNS):

        started_at = time.perf_counter()

        pcm = await provider.synthesize_pcm(
            text
        )

        timings.append(
            time.perf_counter() - started_at
        )

        assert pcm, "síntese sem áudio"

        assert len(pcm) % 2 == 0, "PCM S16 com tamanho ímpar"

    audio_seconds = len(pcm) / 2 / provider.sample_rate

    print(
        f"  {len(text):>3} caracteres: "
        f"{[round(t, 3) for t in timings]} "
        f"média={statistics.mean(timings):.3f}s "
        f"(áudio {audio_seconds:.2f}s)"
    )

    return timings


async def test_inprocess_synthesis():

    provider = make_provider()

    print(f"Modelo: {provider.model_path}")

    assert provider.model_path.exists(), (
        f"Modelo não encontrado: {provider.model_path} "
        f"(defina COSMO_PIPER_MODEL)"
    )

    rss_before = rss_mb()

    started_at = time.perf_counter()

    ready = await provider.warmup()

    warmup_seconds = time.perf_counter() - started_at

    rss_after = rss_mb()

    assert ready, "warmup não carregou a voz no processo"

    assert provider.sample_rate == 22050, (
        f"sample_rate inesperado: {provider.sample_rate}"
    )

    assert set(provider._phrase_cache) == set(CACHED_PHRASES), (
        "cache de frases incompleto"
    )

    print(
        f"Warmup (carga + {len(CACHED_PHRASES)} frases em cache): "
        f"{warmup_seconds:.2f}s"
    )

    print(
        f"RSS: {rss_before:.0f} MB -> {rss_after:.0f} MB "
        f"(+{rss_after - rss_before:.0f} MB)"
    )

    print("Síntese (cache):")

    await timed_synthesis(
        provider,
        WAKEWORD_ACK
    )

    # Sem cache: mede a síntese real do "sim?".
    provider._phrase_cache.pop(
        WAKEWORD_ACK
    )

    provider.phrase_cache_enabled = False

    print("Síntese (sem cache):")

    await timed_synthesis(
        provider,
        WAKEWORD_ACK
    )

    await timed_synthesis(
        provider,
        PHRASE_80
    )

    print(f"RSS final: {rss_mb():.0f} MB")


async def test_playback_cancel_kills_process():

    provider = make_provider()

    task = asyncio.create_task(
        provider._run_aplay(
            [
                "sleep",
                "30"
            ]
        )
    )

    await asyncio.sleep(0.3)

    started_at = time.perf_counter()

    task.cancel()

    try:

        await task

        raise AssertionError("CancelledError não foi relançado")

    except asyncio.CancelledError:

        pass

    elapsed = time.perf_counter() - started_at

    assert elapsed < 2, f"cancelamento lento: {elapsed:.2f}s"

    print(f"Cancelamento do processo de playback em {elapsed:.3f}s: ok")


async def test_signal_interrupt_is_not_error():

    provider = make_provider()

    played = await provider._run_aplay(
        [
            "sh",
            "-c",
            "kill -INT $$"
        ]
    )

    assert played is False

    print("Processo interrompido por SIGINT tratado sem erro: ok")


async def test_missing_model_falls_back():

    provider = make_provider()

    provider.model_path = Path(
        "/tmp/modelo_inexistente_cosmo.onnx"
    )

    ready = await provider.warmup()

    assert ready is False

    assert provider._fallback_mode == "espeak", provider._fallback_mode

    print("Modelo ausente -> fallback espeak: ok")


async def main():

    await test_inprocess_synthesis()

    await test_playback_cancel_kills_process()

    await test_signal_interrupt_is_not_error()

    await test_missing_model_falls_back()

    print("test_piper_inprocess: OK")


if __name__ == "__main__":
    asyncio.run(main())
