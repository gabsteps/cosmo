import math
import time

import numpy as np

from cosmo.audio.input.highpass_filter import (
    HighpassFilter,
    rms
)


SAMPLE_RATE = 16000
CHUNK_SIZE = 2048


def sine(
    frequency: float,
    seconds: float,
    amplitude: float = 1000.0
) -> np.ndarray:

    t = np.arange(
        int(SAMPLE_RATE * seconds)
    ) / SAMPLE_RATE

    return amplitude * np.sin(
        2 * math.pi * frequency * t
    )


def filter_in_chunks(
    hp: HighpassFilter,
    signal: np.ndarray,
    chunk_size: int = CHUNK_SIZE
) -> np.ndarray:

    return np.concatenate(
        [
            hp.process(
                signal[start:start + chunk_size]
            )
            for start in range(0, len(signal), chunk_size)
        ]
    )


def reference_filter(
    hp: HighpassFilter,
    signal: np.ndarray
) -> np.ndarray:

    """
    Biquads amostra por amostra (lento, só para conferência).
    """

    y = [float(v) for v in signal]

    for b0, b1, b2, a1, a2 in hp.coefficients:

        x1 = x2 = y1 = y2 = 0.0

        out = []

        for x in y:

            value = b0 * x + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2

            x2, x1 = x1, x
            y2, y1 = y1, value

            out.append(value)

        y = out

    return np.array(y)


def gain_db(
    frequency: float
) -> float:

    hp = HighpassFilter(
        120,
        SAMPLE_RATE,
        CHUNK_SIZE,
        order=4
    )

    signal = sine(
        frequency,
        3.0
    )

    filtered = filter_in_chunks(
        hp,
        signal
    )

    # Ignora o primeiro segundo (transitório do filtro).
    steady = slice(
        SAMPLE_RATE,
        None
    )

    return 20 * math.log10(
        rms(filtered[steady]) / rms(signal[steady])
    )


def main():

    print(
        "\n[TEST] Passa-alta 120 Hz, 4ª ordem: atenuação"
    )

    for frequency, minimum, maximum in (
        (60, -60.0, -20.0),
        (180, -6.0, 0.5),
        (1000, -0.5, 0.5),
        (3000, -0.5, 0.5),
    ):

        gain = gain_db(
            frequency
        )

        print(
            f"[TEST] {frequency:>5} Hz -> {gain:+.2f} dB"
        )

        if not minimum <= gain <= maximum:
            raise AssertionError(
                f"Ganho em {frequency} Hz fora do esperado: {gain:.2f} dB"
            )

    print(
        "\n[TEST] Vetorizado == referência amostra a amostra "
        "(estado contínuo entre chunks de tamanhos variados)"
    )

    rng = np.random.default_rng(
        42
    )

    signal = (
        rng.normal(0, 800, SAMPLE_RATE)
        + sine(60, 1.0, 3000)
        + 5000  # DC
    )

    hp = HighpassFilter(
        120,
        SAMPLE_RATE,
        CHUNK_SIZE
    )

    expected = reference_filter(
        hp,
        signal
    )

    pieces = []
    position = 0

    for size in (1, 2, 3, 2048, 500, 2048, 4100, 7):

        pieces.append(
            hp.process(
                signal[position:position + size]
            )
        )

        position += size

    pieces.append(
        filter_in_chunks(
            hp,
            signal[position:]
        )
    )

    result = np.concatenate(
        pieces
    )

    max_error = float(
        np.max(
            np.abs(result - expected)
        )
    )

    print(
        f"[TEST] erro máximo = {max_error:.2e}"
    )

    if max_error > 1e-6:
        raise AssertionError(
            f"Filtro vetorizado diverge da referência: {max_error}"
        )

    print(
        "\n[TEST] DC é removido"
    )

    hp.reset()

    dc_out = filter_in_chunks(
        hp,
        np.full(SAMPLE_RATE * 2, 20000.0)
    )

    tail_rms = rms(
        dc_out[SAMPLE_RATE:]
    )

    print(
        f"[TEST] RMS após 1s de DC 20000 = {tail_rms:.4f}"
    )

    if tail_rms > 1.0:
        raise AssertionError(
            "DC não foi removido"
        )

    print(
        "\n[TEST] Custo por chunk de 2048 amostras"
    )

    chunk = rng.normal(
        0,
        1000,
        CHUNK_SIZE
    ).astype(
        np.int16
    )

    runs = 500

    started_at = time.perf_counter()

    for _ in range(runs):
        hp.process(chunk)

    elapsed_ms = (
        (time.perf_counter() - started_at) * 1000 / runs
    )

    print(
        f"[TEST] {elapsed_ms:.3f} ms/chunk "
        f"({elapsed_ms / (CHUNK_SIZE / SAMPLE_RATE * 1000) * 100:.2f}% "
        f"de um núcleo em tempo real)"
    )

    print(
        "\n[TEST] Passa-alta validado."
    )


if __name__ == "__main__":

    main()
