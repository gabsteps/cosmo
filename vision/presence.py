"""
Presença com histerese (F2.5/F2.6).

Lógica pura, sem câmera nem cv2: recebe a observação de cada frame
(movimento, rostos ou None quando a detecção não rodou, escuro) e devolve
os eventos das transições. Relógio monotônico vem de fora (testável);
o "at" dos eventos é epoch (time.time), como no resto do projeto.
"""

import time

from cosmo.core.events.event_types import (
    PERSON_APPEARED,
    PERSON_LEFT,
    MOTION_DETECTED,
    PRESENCE_UNKNOWN as PRESENCE_UNKNOWN_EVENT,
    PRESENCE_RESTORED,
)


PRESENCE_ABSENT = "absent"
PRESENCE_PRESENT = "present"
PRESENCE_UNKNOWN = "unknown"


class PresenceTracker:

    def __init__(
        self,
        appear_hits: int = 2,
        appear_window: float = 4.0,
        appear_with_motion: bool = True,
        leave_after: float = 15.0,
        motion_cooldown: float = 30.0,
        motion_hold: float = 2.0,
        motion_confirm: float = 1.0,
        max_without_face: float = 180.0,
        appear_strong: bool = True,
        fast_hold: float = 5.0,
        wall_clock=time.time
    ):

        self.appear_hits = max(int(appear_hits), 1)
        self.appear_window = float(appear_window)
        # 1 rosto + movimento recente já confirma: com a câmera real o Haar
        # raramente acerta 2 vezes seguidas em quem só passa.
        self.appear_with_motion = bool(appear_with_motion)
        self.leave_after = float(leave_after)
        self.motion_cooldown = float(motion_cooldown)
        self.motion_hold = float(motion_hold)
        self.motion_confirm = float(motion_confirm)
        # Movimento constante (ventilador, TV) não segura a presença para
        # sempre: sem rosto por este tempo, sai mesmo com movimento.
        self.max_without_face = float(max_without_face)
        # 1 rosto de score alto (YuNet) já confirma a chegada.
        self.appear_strong = bool(appear_strong)
        # Rosto (mesmo fraco) visto há menos disto: detecção rápida.
        self.fast_hold = float(fast_hold)
        self._wall = wall_clock
        self._last_any_face = None

        # Começa "unknown": o primeiro frame claro confirmado gera um
        # presence_restored e o motor sai do desconhecido já no boot.
        self.state = PRESENCE_UNKNOWN
        self.state_since = None
        self._unknown_since = None

        self._hits = []
        self._present_since = None
        self._present_since_wall = None
        self._last_seen = None
        self._last_face = None
        self._last_motion = None
        self._motion_burst_start = None
        self._last_motion_event = None

        self.face_count = 0
        self.last_face_at = None
        self.last_motion_at = None
        self.appeared_count = 0
        self.left_count = 0
        self.motion_event_count = 0

    def _set_state(
        self,
        state: str
    ) -> None:

        if state != self.state:

            self.state = state
            self.state_since = self._wall()

    def wants_fast_face(
        self,
        now: float
    ) -> bool:

        """Presença ativa, candidato pendente ou movimento recente."""

        if self.state == PRESENCE_UNKNOWN:

            return False

        if self.state == PRESENCE_PRESENT or self._hits:

            return True

        if (
            self._last_any_face is not None
            and now - self._last_any_face <= self.fast_hold
        ):
            return True

        return (
            self._last_motion is not None
            and now - self._last_motion <= self.motion_hold
        )

    def update(
        self,
        now: float,
        motion: bool = False,
        faces: int | None = None,
        dark: bool = False,
        weak_faces: int = 0,
        strong: bool = False,
        keepalive: bool = False
    ) -> list[tuple[str, dict]]:

        """
        faces=None: a detecção não rodou ou foi pulada (sem informação),
        diferente de faces=0 (rodou e não achou rosto).
        weak_faces: candidatos de score baixo; não confirmam chegada, mas
        seguram a presença. strong: o melhor rosto tem score alto (1 basta
        para chegar). keepalive: movimento pequeno (pessoa parada
        conversando) que só segura quem já está presente.
        """

        if dark:

            # Escuro: um único presence_unknown na entrada; nada de LEFT
            # nem APPEARED enquanto durar.
            self._hits.clear()
            self.face_count = 0

            if self.state == PRESENCE_UNKNOWN:

                return []

            previous = self.state
            self._set_state(PRESENCE_UNKNOWN)
            self._unknown_since = now
            self._present_since = None
            self._present_since_wall = None

            return [
                (
                    PRESENCE_UNKNOWN_EVENT,
                    {
                        "at": self._wall(),
                        "face_count": 0,
                        "previous": previous,
                    }
                )
            ]

        if self.state == PRESENCE_UNKNOWN:

            # A luz voltou (ou a câmera começou a ver): recomeça de
            # "absent" com um presence_restored; quem estiver aí gera um
            # person_appeared novo pela histerese normal. O primeiro frame
            # claro não conta como movimento (troca de luz).
            self._set_state(PRESENCE_ABSENT)

            unknown_s = (
                round(now - self._unknown_since, 1)
                if self._unknown_since is not None
                else None
            )

            self._unknown_since = None

            return [
                (
                    PRESENCE_RESTORED,
                    {
                        "at": self._wall(),
                        "face_count": 0,
                        "state": PRESENCE_ABSENT,
                        "unknown_s": unknown_s,
                    }
                )
            ]

        events = []

        if motion:

            if (
                self._last_motion is None
                or now - self._last_motion > self.motion_hold
            ):

                self._motion_burst_start = now

            self._last_motion = now
            self.last_motion_at = self._wall()

        weak_faces = int(weak_faces or 0) if faces is not None else 0

        if faces is not None:

            self.face_count = int(faces)

            if faces > 0:

                self._hits.append(now)
                self.last_face_at = self._wall()

            if faces > 0 or weak_faces > 0:
                self._last_any_face = now

        self._hits = [
            hit
            for hit in self._hits
            if now - hit <= self.appear_window
        ]

        if self.state == PRESENCE_ABSENT:

            motion_recent = (
                self._last_motion is not None
                and now - self._last_motion <= self.motion_hold
            )

            if len(self._hits) >= self.appear_hits or (
                self.appear_with_motion
                and self._hits
                and motion_recent
            ) or (
                self.appear_strong
                and strong
                and faces
            ):

                self._set_state(PRESENCE_PRESENT)
                self._present_since = now
                self._present_since_wall = self._wall()
                self._last_seen = now
                self._last_face = now
                self._hits.clear()
                self.appeared_count += 1

                events.append(
                    (
                        PERSON_APPEARED,
                        {
                            "at": self._wall(),
                            "face_count": max(self.face_count, 1),
                        }
                    )
                )

            # Movimento só vira evento se durar motion_confirm s sem rosto
            # candidato: quem entra olhando para a câmera gera só o APPEARED.
            elif motion and not self._hits and (
                now - self._motion_burst_start >= self.motion_confirm
            ) and (
                self._last_motion_event is None
                or now - self._last_motion_event >= self.motion_cooldown
            ):

                self._last_motion_event = now
                self.motion_event_count += 1

                events.append(
                    (
                        MOTION_DETECTED,
                        {
                            "at": self._wall(),
                            "face_count": 0,
                        }
                    )
                )

            return events

        # PRESENT: rosto fraco também conta (histerese: entrar exige
        # rosto bom; ficar, só um sinal de que continua ali).
        seen_face = faces is not None and (faces > 0 or weak_faces > 0)

        if seen_face:

            self._last_face = now

        if motion or keepalive or seen_face:

            self._last_seen = now

        reason = None

        if now - self._last_seen >= self.leave_after:

            reason = "idle"

        elif (
            self._last_face is not None
            and now - self._last_face >= self.max_without_face
        ):

            reason = "no_face"

        if reason is not None:

            duration = now - (
                self._present_since
                if self._present_since is not None
                else now
            )

            self._set_state(PRESENCE_ABSENT)
            self._present_since = None
            self._present_since_wall = None
            self._hits.clear()
            self.face_count = 0
            self.left_count += 1

            events.append(
                (
                    PERSON_LEFT,
                    {
                        "at": self._wall(),
                        "face_count": 0,
                        "duration_s": round(duration, 1),
                        # idle: 15 s sem rosto nem movimento;
                        # no_face: só movimento por max_without_face s.
                        "reason": reason,
                    }
                )
            )

        return events

    def snapshot(
        self
    ) -> dict:

        return {
            "state": self.state,
            "state_since": self.state_since,
            "present_since": self._present_since_wall,
            "face_count": self.face_count,
            "last_face_at": self.last_face_at,
            "last_motion_at": self.last_motion_at,
            "appeared_count": self.appeared_count,
            "left_count": self.left_count,
            "motion_event_count": self.motion_event_count,
        }
