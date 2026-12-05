"""
Filtro passa-alta Butterworth (cascata de biquads) com estado
contínuo entre chunks, vetorizado em numpy (sem scipy e sem loop
Python por amostra).

Cada biquad é calculado em forma direta I:

    v[n] = b0 x[n] + b1 x[n-1] + b2 x[n-2]          (FIR, vetorizado)
    y[n] = v[n] - a1 y[n-1] - a2 y[n-2]             (só polos)

A parte só-polos é resolvida de forma exata para um chunk de N
amostras como:

    y = (v * g)[:N] + y[-1] * c1 + y[-2] * c2

onde g é a resposta ao impulso do filtro só-polos (truncada em N,
o que é exato dentro do chunk) e c1/c2 são as respostas à entrada
nula para cada estado inicial. A convolução é feita por FFT.
O estado (x[-1], x[-2], y[-1], y[-2]) é guardado entre chunks.
"""

import math

import numpy as np


def _butterworth_highpass_sections(
    cutoff_hz: float,
    sample_rate: int,
    order: int
) -> list[tuple[float, float, float, float, float]]:

    """
    Coeficientes (b0, b1, b2, a1, a2) normalizados por a0 de cada
    seção de 2ª ordem (fórmulas do RBJ, transformação bilinear com
    pré-distorção em cutoff_hz). Ordem par: 2, 4, 6...
    """

    if order < 2 or order % 2:

        raise ValueError(
            f"Ordem do passa-alta deve ser par e >= 2: {order}"
        )

    if not 0 < cutoff_hz < sample_rate / 2:

        raise ValueError(
            f"Frequência de corte inválida: {cutoff_hz} Hz"
        )

    w0 = 2.0 * math.pi * cutoff_hz / sample_rate

    cos_w0 = math.cos(w0)
    sin_w0 = math.sin(w0)

    sections = []

    for k in range(order // 2):

        # Q de cada par de polos do Butterworth de ordem "order".
        q = 1.0 / (
            2.0
            * math.cos(
                math.pi * (2 * k + 1) / (2 * order)
            )
        )

        alpha = sin_w0 / (2.0 * q)

        a0 = 1.0 + alpha

        sections.append(
            (
                (1.0 + cos_w0) / 2.0 / a0,
                -(1.0 + cos_w0) / a0,
                (1.0 + cos_w0) / 2.0 / a0,
                -2.0 * cos_w0 / a0,
                (1.0 - alpha) / a0,
            )
        )

    return sections


def _all_pole_responses(
    a1: float,
    a2: float,
    length: int
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:

    """
    Resposta ao impulso (g) e respostas à entrada nula (c1 para
    y[-1]=1, c2 para y[-2]=1) de y[n] = v[n] - a1 y[n-1] - a2 y[n-2].
    Calculadas uma única vez na criação do filtro.
    """

    g = np.zeros(length)
    c1 = np.zeros(length)
    c2 = np.zeros(length)

    # g: impulso em n=0, estados nulos.
    g1 = g2 = 0.0
    # c1: y[-1]=1, y[-2]=0.
    p1, p2 = 1.0, 0.0
    # c2: y[-1]=0, y[-2]=1.
    q1, q2 = 0.0, 1.0

    for n in range(length):

        value = (1.0 if n == 0 else 0.0) - a1 * g1 - a2 * g2
        g[n] = value
        g1, g2 = value, g1

        value = -a1 * p1 - a2 * p2
        c1[n] = value
        p1, p2 = value, p1

        value = -a1 * q1 - a2 * q2
        c2[n] = value
        q1, q2 = value, q1

    return g, c1, c2


class _BiquadSection:

    def __init__(
        self,
        coefficients: tuple[float, float, float, float, float],
        chunk_size: int
    ):

        self.b0, self.b1, self.b2, self.a1, self.a2 = coefficients

        self.chunk_size = chunk_size

        self.fft_size = 1 << (2 * chunk_size - 1).bit_length()

        g, self.c1, self.c2 = _all_pole_responses(
            self.a1,
            self.a2,
            chunk_size
        )

        self.g_fft = np.fft.rfft(
            g,
            self.fft_size
        )

        self.reset()

    def reset(
        self
    ) -> None:

        self.x1 = 0.0
        self.x2 = 0.0
        self.y1 = 0.0
        self.y2 = 0.0

    def process(
        self,
        x: np.ndarray
    ) -> np.ndarray:

        n = len(x)

        if n == 0:
            return x

        if n > self.chunk_size:

            # Chunk maior que o previsto: processa em partes.
            return np.concatenate(
                [
                    self.process(
                        x[start:start + self.chunk_size]
                    )
                    for start in range(0, n, self.chunk_size)
                ]
            )

        # FIR com as duas amostras anteriores do chunk passado.
        extended = np.concatenate(
            (
                (self.x2, self.x1),
                x
            )
        )

        v = (
            self.b0 * extended[2:]
            + self.b1 * extended[1:-1]
            + self.b2 * extended[:-2]
        )

        y = np.fft.irfft(
            np.fft.rfft(v, self.fft_size) * self.g_fft,
            self.fft_size
        )[:n]

        y += self.y1 * self.c1[:n] + self.y2 * self.c2[:n]

        self.x1 = float(extended[-1])
        self.x2 = float(extended[-2])

        # Chunk de 1 amostra: o y[-2] novo é o y[-1] antigo.
        self.y2 = float(y[-2]) if n > 1 else self.y1
        self.y1 = float(y[-1])

        return y


class HighpassFilter:

    """
    Passa-alta Butterworth de ordem par (padrão 4) para áudio
    int16 mono em chunks. Mantém estado entre chamadas.
    """

    def __init__(
        self,
        cutoff_hz: float,
        sample_rate: int,
        chunk_size: int,
        order: int = 4
    ):

        self.cutoff_hz = float(cutoff_hz)
        self.sample_rate = int(sample_rate)
        self.order = int(order)

        self.sections = [
            _BiquadSection(
                coefficients,
                chunk_size
            )
            for coefficients in _butterworth_highpass_sections(
                self.cutoff_hz,
                self.sample_rate,
                self.order
            )
        ]

    @property
    def coefficients(
        self
    ) -> list[tuple[float, float, float, float, float]]:

        return [
            (s.b0, s.b1, s.b2, s.a1, s.a2)
            for s in self.sections
        ]

    def reset(
        self
    ) -> None:

        for section in self.sections:
            section.reset()

    def process(
        self,
        samples: np.ndarray
    ) -> np.ndarray:

        """
        Filtra amostras (qualquer dtype numérico) e devolve float64.
        """

        y = np.asarray(
            samples,
            dtype=np.float64
        )

        for section in self.sections:
            y = section.process(y)

        return y


def rms(
    samples: np.ndarray
) -> float:

    if len(samples) == 0:
        return 0.0

    samples = np.asarray(
        samples,
        dtype=np.float64
    )

    return float(
        np.sqrt(
            np.dot(samples, samples) / len(samples)
        )
    )


def to_int16_bytes(
    samples: np.ndarray
) -> bytes:

    return np.clip(
        np.rint(samples),
        -32768,
        32767
    ).astype(
        "<i2"
    ).tobytes()
