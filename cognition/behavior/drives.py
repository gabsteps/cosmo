"""
Drives internos do Cosmo (F2.2): energia, tédio, curiosidade e
sociabilidade, de 0 a 100.

- energia: cai com o uso (conversa, fala) e no fim do dia; recupera
  parado (sem interação) e, bem mais, no horário silencioso (dormindo);
- tédio: sobe com o silêncio; cai com interação;
- curiosidade: sobe com movimento ou novidade; volta devagar à base;
- sociabilidade: sobe quando alguém aparece e, devagar, quando está
  sozinho; a conversa satisfaz.

As taxas são por minuto e os deltas por acontecimento; os dois podem
ser trocados em behavior.drives.rates / behavior.drives.deltas.
"""

ENERGY = "energy"
BOREDOM = "boredom"
CURIOSITY = "curiosity"
SOCIABILITY = "sociability"

DRIVES = (ENERGY, BOREDOM, CURIOSITY, SOCIABILITY)

DEFAULT_VALUES = {
    ENERGY: 80.0,
    BOREDOM: 20.0,
    CURIOSITY: 40.0,
    SOCIABILITY: 40.0,
}

# Pontos por minuto.
DEFAULT_RATES = {
    # Dia, parado (sem interação há rest_after_seconds).
    "energy_rest": 0.3,
    # Das evening_start_hour até o horário silencioso.
    "energy_evening": -0.4,
    # Horário silencioso: está "dormindo".
    "energy_sleep": 0.6,
    # Silêncio (fora do horário silencioso).
    "boredom_silence": 0.8,
    # Curiosidade e sociabilidade voltam à base devagar.
    "curiosity_decay": 0.3,
    "sociability_decay": 0.3,
    # Sozinho (ninguém presente), fora do horário silencioso.
    "sociability_alone": 0.2,
}

# Delta por acontecimento.
DEFAULT_DELTAS = {
    # Um turno de conversa (a pessoa falou com ele).
    "interaction": {ENERGY: -2, BOREDOM: -30, SOCIABILITY: -10},
    # Uma fala espontânea (o comportamento pode trazer os seus).
    "spoke": {ENERGY: -1, BOREDOM: -15},
    "person_appeared": {SOCIABILITY: 25, CURIOSITY: 10, BOREDOM: -10},
    "motion": {CURIOSITY: 12},
}

BASELINE = {
    CURIOSITY: 30.0,
    SOCIABILITY: 30.0,
}

# Silêncio a partir do qual o tédio sobe e a energia recupera.
BOREDOM_AFTER_SECONDS = 60.0
REST_AFTER_SECONDS = 300.0


def clamp(value) -> float:

    return max(0.0, min(100.0, float(value)))


def _toward(
    value: float,
    target: float,
    step: float
) -> float:

    if value > target:
        return max(target, value - step)

    return min(target, value + step)


class Drives:

    def __init__(
        self,
        rates: dict | None = None,
        deltas: dict | None = None,
        values: dict | None = None
    ):

        self.rates = dict(DEFAULT_RATES)
        self.rates.update(
            {
                key: float(value)
                for key, value in (rates or {}).items()
                if key in DEFAULT_RATES
            }
        )

        self.deltas = {
            name: dict(delta)
            for name, delta in DEFAULT_DELTAS.items()
        }

        for name, delta in (deltas or {}).items():

            if isinstance(delta, dict):
                self.deltas[name] = {
                    key: float(value)
                    for key, value in delta.items()
                    if key in DRIVES
                }

        self.values = dict(DEFAULT_VALUES)
        self.load(values)

    def load(
        self,
        values: dict | None
    ) -> None:

        for key in DRIVES:

            try:

                if values and key in values:
                    self.values[key] = clamp(values[key])

            except (TypeError, ValueError):
                pass

    def get(
        self,
        key: str
    ) -> float:

        return self.values[key]

    def apply(
        self,
        delta
    ) -> None:

        """delta: nome de acontecimento (deltas) ou {drive: pontos}."""

        if isinstance(delta, str):
            delta = self.deltas.get(delta, {})

        for key, value in (delta or {}).items():

            if key in self.values:
                self.values[key] = clamp(
                    self.values[key] + float(value)
                )

    def update(
        self,
        seconds: float,
        quiet: bool,
        evening: bool,
        present: bool | None,
        silence_seconds: float
    ) -> None:

        """Passa o tempo (seconds) com o contexto atual."""

        if seconds <= 0:
            return

        minutes = seconds / 60.0
        rates = self.rates
        values = self.values

        if quiet:
            energy = rates["energy_sleep"]

        elif evening:
            energy = rates["energy_evening"]

        elif silence_seconds >= REST_AFTER_SECONDS:
            energy = rates["energy_rest"]

        else:
            energy = 0.0

        values[ENERGY] = clamp(values[ENERGY] + energy * minutes)

        if not quiet and silence_seconds >= BOREDOM_AFTER_SECONDS:
            values[BOREDOM] = clamp(
                values[BOREDOM] + rates["boredom_silence"] * minutes
            )

        values[CURIOSITY] = _toward(
            values[CURIOSITY],
            BASELINE[CURIOSITY],
            rates["curiosity_decay"] * minutes
        )

        if present is False and not quiet:

            values[SOCIABILITY] = clamp(
                values[SOCIABILITY] + rates["sociability_alone"] * minutes
            )

        else:

            values[SOCIABILITY] = _toward(
                values[SOCIABILITY],
                BASELINE[SOCIABILITY],
                rates["sociability_decay"] * minutes
            )

    def snapshot(self) -> dict:

        return {
            key: round(value)
            for key, value in self.values.items()
        }

    def to_dict(self) -> dict:

        return {
            key: round(value, 2)
            for key, value in self.values.items()
        }
