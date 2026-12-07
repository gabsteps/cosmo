"""
F4.3: wake word com gramática restrita no Vosk (modelo real, sem
microfone e sem som):
- o recognizer usa a gramática (wake words + iscas + "[unk]");
- "[unk]" e as iscas não acordam; "cosmo" acorda;
- resultado final com confiança < min_confidence não acorda;
- ruído alto passa pelo gate e não acorda;
- gramática recusada pelo Vosk -> vocabulário completo, com WARNING;
"""

import json

import numpy as np

from cosmo.audio.wakeword import wakeword_engine as engine_module

from cosmo.audio.wakeword.wakeword_engine import (
    wakeword_engine
)

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.tests.test_microphone_stream import (
    LogCapture
)


def main():

    engine = wakeword_engine

    engine.reset()

    print(
        f"[TEST] gramática={engine.grammar} min_conf={engine.min_confidence}"
    )

    assert engine.grammar_enabled
    assert "cosmo" in engine.grammar and engine.grammar[-1] == "[unk]"

    assert engine._detect_word_from_text("[unk]") is None
    assert engine._detect_word_from_text("[unk] cosmo") == "cosmo"

    for decoy in config.get("wakeword", "grammar_decoys", default=None) or ():

        assert decoy in engine.grammar, decoy
        assert engine._detect_word_from_text(decoy) is None, decoy

    print(
        "\n[TEST] Confiança mínima no resultado final"
    )

    class FakeFinal:

        def __init__(self, conf):
            self.conf = conf

        def AcceptWaveform(self, data):
            return True

        def Result(self):
            return json.dumps({
                "text": "cosmo",
                "result": [{"word": "cosmo", "conf": self.conf}],
            })

    real_recognizer = engine.recognizer

    loud = (np.ones(2048) * 3000).astype("<i2").tobytes()

    try:

        engine.min_confidence = 0.7

        engine.recognizer = FakeFinal(0.55)

        low = engine.process_audio(loud, rms=3000.0, energy_threshold=400)

        low_log = engine.take_last_result()

        engine.recognizer = FakeFinal(0.93)

        high = engine.process_audio(loud, rms=3000.0, energy_threshold=400)

    finally:

        engine.recognizer = real_recognizer

        engine.min_confidence = float(
            config.get("wakeword", "min_confidence", default=0.0) or 0.0
        )

    print(
        f"[TEST] conf 0.55 -> {low} ({low_log}); conf 0.93 -> {high}"
    )

    assert low is None and "confiança 0.55" in low_log[0], low_log
    assert high == "cosmo", high

    print(
        "\n[TEST] Parcial com a wake word fecha o final na hora"
    )

    class FakePartial(FakeFinal):

        finals = 0

        def AcceptWaveform(self, data):
            return False

        def PartialResult(self):
            return json.dumps({"partial": "cosmo"})

        def FinalResult(self):
            type(self).finals += 1
            return self.Result()

    handler = LogCapture()

    logger.addHandler(handler)

    try:

        engine.min_confidence = 0.6

        engine.recognizer = FakePartial(0.4)

        rejected = engine.process_audio(loud, rms=3000.0, energy_threshold=400)

        engine.recognizer = FakePartial(0.8)

        accepted = engine.process_audio(loud, rms=3000.0, energy_threshold=400)

    finally:

        engine.recognizer = real_recognizer

        engine.min_confidence = float(
            config.get("wakeword", "min_confidence", default=0.0) or 0.0
        )

        logger.removeHandler(handler)

    rejections = [
        message
        for level, message in handler.records
        if "rejeitada por confiança" in message
    ]

    print(
        f"[TEST] parcial: conf 0.4 -> {rejected}, conf 0.8 -> "
        f"{accepted}, FinalResult {FakePartial.finals}x, logs={rejections}"
    )

    assert rejected is None and accepted == "cosmo"
    assert FakePartial.finals == 2
    assert rejections == ["Wake word rejeitada por confiança: cosmo 0.40 < 0.60"], rejections

    # Ruído branco alto (passa o gate de energia) por 3 s.
    rng = np.random.default_rng(1)

    detected = []

    for _ in range(24):

        chunk = rng.normal(0, 2000, 2048).clip(-32768, 32767).astype("<i2")

        word = engine.process_audio(
            chunk.tobytes(),
            rms=2000.0,
            energy_threshold=400
        )

        if word:
            detected.append(word)

    final = json.loads(
        engine.recognizer.FinalResult()
    ).get("text", "")

    print(
        f"[TEST] ruído: detecções={detected}, final={final!r}"
    )

    assert not detected, detected

    print(
        "\n[TEST] Gramática recusada -> vocabulário completo"
    )

    original = engine_module.KaldiRecognizer

    class Picky:

        def __init__(self, model, sample_rate, *grammar):

            if grammar:
                raise RuntimeError("gramática inválida")

            self.inner = original(model, sample_rate)

    handler = LogCapture()

    logger.addHandler(handler)

    engine_module.KaldiRecognizer = Picky

    try:

        engine.reset()

    finally:

        engine_module.KaldiRecognizer = original

        logger.removeHandler(handler)

    warnings = [
        message
        for level, message in handler.records
        if "Gramática da wake word recusada" in message
    ]

    assert not engine.grammar_enabled
    assert isinstance(engine.recognizer, Picky)
    assert len(warnings) == 1, warnings

    engine.grammar_enabled = True

    engine.reset()

    assert not isinstance(engine.recognizer, Picky)

    print(
        "\n[TEST] Gramática da wake word validada."
    )


if __name__ == "__main__":

    main()
