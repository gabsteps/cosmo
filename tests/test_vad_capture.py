"""
F4.4: fim da fala pelo VAD WebRTC na captura (início pelo RMS),
sem hardware e sem som (microfone falso do test_audio_capture):
- barulho alto sem voz (VAD 0) não segura a captura: para no
  silêncio como se fosse silêncio;
- fala baixa (abaixo do limiar RMS) com voz no VAD segue gravando;
- VAD falhando (None) -> RMS no chunk, com WARNING;
- VAD real: ruído de 60 Hz filtrado não é fala; speech_ratio de
  áudio curto é None.
"""

import asyncio

import numpy as np

from cosmo.audio.capture import audio_capture_manager as capture_module

from cosmo.audio.vad.vad_engine import (
    VADEngine
)

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.tests.test_audio_capture import (
    CHUNK_SECONDS,
    loud,
    run_capture
)

from cosmo.tests.test_microphone_stream import (
    CHUNK_SIZE,
    SAMPLE_RATE,
    LogCapture,
    make_chunk
)


MAX_SILENT = 12


def soft(index: int) -> bytes:

    # 1 kHz baixo: RMS filtrado ~320 (< limiar 450 do teste, > piso
    # max(180, 0,6 x 450) = 270).
    return make_chunk(
        index,
        amplitude=450.0,
        frequency=1000.0
    )


def background(index: int) -> bytes:

    # Voz/TV ao fundo: RMS ~240, entre vad_min_rms (180) e o piso
    # relativo ao limiar (270).
    return make_chunk(
        index,
        amplitude=340.0,
        frequency=1000.0
    )


class ScriptedVAD:

    available = True

    error = None

    def __init__(self, ratios):

        self.ratios = list(ratios)
        self.calls = 0

    def speech_ratio(self, pcm):

        value = (
            self.ratios[self.calls]
            if self.calls < len(self.ratios)
            else self.ratios[-1]
        )

        self.calls += 1

        return value


async def capture_with(vad, script):

    original = capture_module.vad_engine

    capture_module.vad_engine = vad

    try:

        return await run_capture(
            script,
            ignore_start_seconds=0.0
        )

    finally:

        capture_module.vad_engine = original


async def main():

    print(
        "\n[TEST] Barulho alto sem voz não segura a captura"
    )

    # 1º loud abre a fala pelo RMS; o VAD diz voz nos 2 seguintes e
    # depois nada (barulho alto, mas sem voz).
    script = [loud] * 25

    result = await capture_with(
        ScriptedVAD([1.0, 1.0, 0.0]),
        script
    )

    live = result.recorded_chunks - result.preroll_chunks

    print(
        f"[TEST] {result.stop_reason}: {live} chunks, fala "
        f"{result.speech_seconds:.2f}s"
    )

    assert result.stop_reason == "silêncio", result.stop_reason
    assert live == 3 + MAX_SILENT, live
    assert abs(result.speech_seconds - 3 * CHUNK_SECONDS) < 1e-6

    print(
        "\n[TEST] Fala baixa com voz no VAD segue gravando"
    )

    script = [loud] + [soft] * 20

    result = await capture_with(
        ScriptedVAD([1.0] * 20 + [0.0]),
        script
    )

    live = result.recorded_chunks - result.preroll_chunks

    print(
        f"[TEST] {result.stop_reason}: {live} chunks, fala "
        f"{result.speech_seconds:.2f}s"
    )

    assert result.stop_reason == "silêncio"
    assert live == 21 + MAX_SILENT, live
    assert abs(result.speech_seconds - 21 * CHUNK_SECONDS) < 1e-6

    print(
        "\n[TEST] Mesmo roteiro pelo RMS corta na fala baixa"
    )

    class RMSOnly(ScriptedVAD):
        available = False

    result = await capture_with(
        RMSOnly([1.0]),
        script
    )

    live = result.recorded_chunks - result.preroll_chunks

    print(
        f"[TEST] RMS: {live} chunks"
    )

    assert live == 1 + MAX_SILENT, live

    print(
        "\n[TEST] Fundo abaixo do piso relativo ao limiar é silêncio"
    )

    result = await capture_with(
        ScriptedVAD([1.0]),
        [loud] + [background] * 40
    )

    live = result.recorded_chunks - result.preroll_chunks

    print(
        f"[TEST] fundo: {result.stop_reason}, {live} chunks"
    )

    assert result.stop_reason == "silêncio"
    assert live == 1 + MAX_SILENT, live

    print(
        "\n[TEST] Voz baixa contínua só no VAD para em ~3 s"
    )

    result = await capture_with(
        ScriptedVAD([1.0]),
        [loud] + [soft] * 200
    )

    live = result.recorded_chunks - result.preroll_chunks

    quiet = capture_module.chunks_for(3.0, SAMPLE_RATE, CHUNK_SIZE)

    print(
        f"[TEST] voz baixa contínua: {result.stop_reason}, {live} "
        f"chunks ({live * CHUNK_SECONDS:.1f}s; teto {quiet} chunks)"
    )

    assert result.stop_reason == "silêncio"
    assert live == 1 + quiet, live

    print(
        "\n[TEST] VAD falhando -> RMS no chunk, com WARNING"
    )

    handler = LogCapture()

    logger.addHandler(handler)

    try:

        failing = ScriptedVAD([None])

        failing.error = RuntimeError("frame inválido")

        result = await capture_with(
            failing,
            [loud] * 5
        )

    finally:

        logger.removeHandler(handler)

    live = result.recorded_chunks - result.preroll_chunks

    warnings = [
        message
        for level, message in handler.records
        if "VAD falhou" in message
    ]

    print(
        f"[TEST] VAD falhando: {live} chunks, avisos={warnings}"
    )

    assert live == 5 + MAX_SILENT, live
    assert len(warnings) == 1, warnings

    print(
        "\n[TEST] VAD real"
    )

    vad = VADEngine(
        aggressiveness=2,
        sample_rate=SAMPLE_RATE
    )

    assert vad.available
    assert vad.speech_ratio(b"\x00\x00" * 100) is None

    quiet = np.zeros(CHUNK_SIZE, dtype="<i2").tobytes()

    ratio = vad.speech_ratio(quiet)

    print(
        f"[TEST] silêncio digital: VAD {ratio}"
    )

    assert ratio == 0.0, ratio

    print(
        "\n[TEST] Fim da fala pelo VAD validado."
    )


if __name__ == "__main__":

    asyncio.run(
        main()
    )
