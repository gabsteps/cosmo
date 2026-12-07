"""
Intimidade por pessoa (F4 R2), de 0 a 100, no banco (persons.intimacy).

Sobe devagar com o convívio, com teto por dia (people.daily_cap):
- conversa encerrada com a pessoa na frente: session_points, mais
  turn_points por turno (até max_turns) e minute_points por minuto (até
  max_minutes);
- memória guardada dela: memory_points; aprendizado (curiosidade):
  learned_points.

Cai muito devagar com ausência longa: depois de decay_after_days sem
interação, decay_per_day por dia (calculado na leitura e gravado na
próxima subida).

Faixas: desconhecido (< 15), conhecido (< 40), amigo (< 70), próximo.
A faixa muda o jeito dele com a pessoa: offsets sobre os traços globais
(F3.10) e uma linha curta no prompt. A reflexão das 4h continua global.
Visitante (provisório) também acumula.
"""

import time

from collections import Counter
from datetime import datetime

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)


BAND_UNKNOWN = "desconhecido"
BAND_KNOWN = "conhecido"
BAND_FRIEND = "amigo"
BAND_CLOSE = "proximo"

BAND_LABELS = {
    BAND_UNKNOWN: "desconhecido",
    BAND_KNOWN: "conhecido",
    BAND_FRIEND: "amigo",
    BAND_CLOSE: "próximo",
}

DEFAULTS = {
    "intimacy_enabled": True,
    "session_points": 1.0,
    "turn_points": 0.4,
    "max_turns": 6,
    "minute_points": 0.3,
    "max_minutes": 10,
    "memory_points": 1.0,
    "learned_points": 1.5,
    "daily_cap": 5.0,
    "decay_after_days": 14,
    "decay_per_day": 0.3,
    # Limites inferiores de conhecido, amigo e próximo.
    "bands": [15, 40, 70],
}

# Offsets sobre os traços globais (0-100) por faixa. Calibrados para
# cruzar os limiares das regras do prompt (<= 30 / >= 70) a partir dos
# traços de 2026-12-07 (humor 50, sarcasmo 40, formalidade 10,
# confiança 50): com desconhecido ele fica educadinho, inseguro e sem
# ironia; com quem é próximo, engraçado e provocador.
OFFSETS = {
    BAND_UNKNOWN: {
        "formality": 60, "sarcasm": -30, "humor": -20, "confidence": -25,
    },
    BAND_KNOWN: {
        "formality": 30, "sarcasm": -15,
    },
    BAND_FRIEND: {
        "formality": -10, "humor": 15, "sarcasm": 10,
    },
    BAND_CLOSE: {
        "formality": -20, "humor": 25, "sarcasm": 35, "empathy": 10,
    },
}

LINES = {
    BAND_UNKNOWN: "Você ainda não conhece {nome} direito: fica mais tímido e educadinho.",
    BAND_KNOWN: "Você já conhece {nome} um pouco: simpático, ainda meio contido.",
    BAND_FRIEND: "{nome} é seu amigo: fica à vontade e brinca.",
    BAND_CLOSE: "Com {nome} você é bem à vontade (amigo próximo): brinca e provoca de leve.",
}

VISITOR_LINE = (
    "Você ainda não sabe o nome de quem está aí: fica mais tímido e educadinho."
)


def _settings(cfg: dict | None) -> dict:

    settings = dict(DEFAULTS)

    settings.update(
        cfg
        if cfg is not None
        else (config.get("people", default={}) or {})
    )

    return settings


class Intimacy:

    def __init__(
        self,
        repo=None,
        cfg: dict | None = None,
        clock=time.time,
        day_fn=None
    ):

        self.cfg = _settings(cfg)
        self._repo = repo
        self.clock = clock
        self.day_fn = day_fn or (
            lambda now: datetime.fromtimestamp(now).date().isoformat()
        )
        # Turnos por sessão: {session_id: Counter(person_id)}.
        self._turns: dict = {}
        self._attached = False

    @property
    def enabled(self) -> bool:

        return bool(self.cfg.get("intimacy_enabled", True))

    @property
    def repo(self):

        if self._repo is None:

            from cosmo.data.database.repositories.person_repository import (
                person_repository
            )

            self._repo = person_repository

        return self._repo

    # ---------------------------------------------------------
    # Valor e faixa
    # ---------------------------------------------------------

    def _decayed(
        self,
        person: dict,
        now: float
    ) -> float:

        value = float(person.get("intimacy") or 0.0)
        last = person.get("last_interaction")

        if last is None:
            return value

        days = (now - float(last)) / 86400.0 - float(self.cfg["decay_after_days"])

        if days <= 0:
            return value

        return max(0.0, value - days * float(self.cfg["decay_per_day"]))

    def value(
        self,
        person_id: int,
        now: float | None = None
    ) -> float:

        now = self.clock() if now is None else now
        person = self.repo.get(person_id)

        return round(self._decayed(person, now), 2) if person else 0.0

    def band(
        self,
        value: float
    ) -> str:

        known, friend, close = (float(x) for x in self.cfg["bands"])

        if value >= close:
            return BAND_CLOSE

        if value >= friend:
            return BAND_FRIEND

        if value >= known:
            return BAND_KNOWN

        return BAND_UNKNOWN

    def profile(
        self,
        person: dict | None,
        now: float | None = None
    ) -> dict | None:

        """
        Jeito dele com a pessoa: {person_id, name, value, band, label,
        offsets, line}. None sem pessoa reconhecida.
        """

        if not person or not self.enabled:
            return None

        now = self.clock() if now is None else now

        row = self.repo.get(person["person_id"]) if "person_id" in person else person

        if not row:
            return None

        value = self._decayed(row, now)
        band = self.band(value)
        provisional = bool(row.get("provisional"))
        name = row.get("name") or ""

        line = VISITOR_LINE if provisional else LINES[band].format(nome=name)
        band_offsets = OFFSETS[band]

        return {
            "person_id": int(row["id"]),
            "name": name,
            "provisional": provisional,
            "value": round(value, 1),
            "band": band,
            "label": BAND_LABELS[band],
            "offsets": dict(band_offsets),
            "line": line,
        }

    # ---------------------------------------------------------
    # Subida
    # ---------------------------------------------------------

    def add(
        self,
        person_id: int | None,
        points: float,
        reason: str = "",
        now: float | None = None
    ) -> float:

        """Soma pontos (com teto do dia). Devolve o quanto entrou."""

        if person_id is None or points <= 0 or not self.enabled:
            return 0.0

        now = self.clock() if now is None else now

        person = self.repo.get(person_id)

        if not person:
            return 0.0

        day = self.day_fn(now)
        today = float(person.get("intimacy_today") or 0.0)

        if person.get("intimacy_day") != day:
            today = 0.0

        room = max(0.0, float(self.cfg["daily_cap"]) - today)
        gained = min(float(points), room)

        value = min(100.0, self._decayed(person, now) + gained)

        self.repo.set_intimacy(
            person_id,
            value,
            day,
            today + gained,
            now
        )

        logger.debug(
            f"Intimidade: {person['name']} (id {person_id}) +{gained:.1f} "
            f"({reason}) -> {value:.1f}"
        )

        return gained

    def note_turn(
        self,
        person_id: int | None,
        session_id=None
    ) -> None:

        """Turno da conversa com esta pessoa na frente."""

        if person_id is None:
            return

        if session_id is None:

            try:

                from cosmo.cognition.conversation.conversation_session import (
                    conversation_session
                )

                current = conversation_session.current
                session_id = current.id if current else None

            except Exception:
                session_id = None

        if session_id is None:
            return

        self._turns.setdefault(session_id, Counter())[int(person_id)] += 1

    def on_session_ended(
        self,
        meta: dict,
        exchanges: list
    ) -> None:

        meta = meta or {}
        counts = self._turns.pop(meta.get("session_id"), None)

        if not counts:
            return

        person_id, turns = counts.most_common(1)[0]
        minutes = float(meta.get("duration_seconds") or 0.0) / 60.0

        points = (
            float(self.cfg["session_points"])
            + float(self.cfg["turn_points"])
            * min(turns, int(self.cfg["max_turns"]))
            + float(self.cfg["minute_points"])
            * min(minutes, float(self.cfg["max_minutes"]))
        )

        self.add(person_id, points, reason=f"conversa ({turns} turnos)")

    def on_memory(
        self,
        person_id: int | None,
        category: str
    ) -> None:

        key = "learned_points" if category == "learned" else "memory_points"

        self.add(person_id, float(self.cfg[key]), reason=f"memória {category}")

    def attach(self) -> None:

        if self._attached:
            return

        self._attached = True

        from cosmo.cognition.conversation.conversation_session import (
            conversation_session
        )

        conversation_session.add_ended_listener(
            self.on_session_ended
        )


intimacy = Intimacy()


def current_profile() -> dict | None:

    """Jeito com quem está na frente agora (None se ninguém)."""

    try:

        from cosmo.vision.recognition.identity import face_identity

        return intimacy.profile(face_identity.confirmed_person())

    except Exception as error:

        logger.debug(f"Intimidade indisponível: {error}")

        return None
