"""
Rosto do Cosmo (F3.12): máquina de estados e animação.

Python puro (sem tela e sem numpy): recebe o modo do runtime, sinais de
interação e o envelope de volume da fala, e devolve a "pose" do rosto a
cada quadro. O desenho fica em face_render.py; o processo em
face_process.py.

Ciclo de sono: acordado -> sonolento -> dormindo, pelo tempo sem
interação (mais curto à noite). Qualquer modo diferente de idle/cooldown,
a fala, um rosto visto pela câmera ou a wake word acordam o Cosmo.
"""

import math
import random
import time


AWAKE = "awake"
DROWSY = "drowsy"
ASLEEP = "asleep"

# Modos "parados": contam como tempo sem interação.
RESTING_MODES = ("idle", "cooldown")

DEFAULTS = {
    "fps_awake": 25,
    "fps_drowsy": 15,
    "fps_asleep": 6,
    "drowsy_after_seconds": 180,
    "sleep_after_seconds": 600,
    "night_drowsy_after_seconds": 60,
    "night_sleep_after_seconds": 180,
    "night_start_hour": 22,
    "night_end_hour": 7,
    "drowsy_brightness": 0.75,
    "asleep_brightness": 0.16,
    "mouth": True,
    # Emoção da resposta (F1.6): dura a fala e mais estes segundos.
    "emotion_hold_seconds": 4.0,
}

# Pose neutra (escalas relativas; deslocamentos em fração da altura da tela).
NEUTRAL = {
    "gx": 0.0,        # olhar (fração da altura da tela)
    "gy": 0.0,
    "sw": 1.0,        # escala da largura dos olhos
    "sh": 1.0,        # escala da altura dos olhos
    "lid_top": 0.0,   # pálpebra de cima (0..1 da altura do olho)
    "lid_bot": 0.0,   # pálpebra de baixo
    "tilt": 0.0,      # inclinação da pálpebra de cima (px/px)
    "bright": 1.0,
    "mouth": 0.0,     # abertura da boca (0..1)
    "mouth_vis": 1.0,
    "arc": 0.0,       # olho em arco "^" (0..1): feliz
    "asym": 0.0,      # olho direito maior que o esquerdo (curioso)
}

# Velocidade da interpolação (1/s): maior = mais rápido.
SPEED = {
    "gx": 12.0,
    "gy": 12.0,
    "sw": 9.0,
    "sh": 9.0,
    "lid_top": 5.0,
    "lid_bot": 6.0,
    "tilt": 5.0,
    "bright": 2.5,
    "mouth": 22.0,
    "mouth_vis": 3.0,
    "arc": 7.0,
    "asym": 6.0,
}

# Expressões da resposta (F1.6), por cima do modo. "sonolento" usa o
# estado sonolento que já existe (ver _targets).
EMOTION_POSES = {
    "feliz": {"arc": 1.0, "sh": 0.95, "sw": 1.06, "gy": -0.01},
    "curioso": {"asym": 0.16, "gy": -0.015},
    "surpreso": {"sw": 1.14, "sh": 1.32},
    "triste": {"tilt": -0.42, "lid_top": 0.14, "gy": 0.035, "sh": 0.92},
    "sem_graca": {"gx": 0.085, "gy": 0.035, "sw": 0.84, "sh": 0.78,
                  "lid_bot": 0.08},
    "bravo": {"tilt": 0.48, "lid_top": 0.12, "sh": 0.9},
}

EMOTIONS = (*EMOTION_POSES, "sonolento", "neutro")

# Humor de fundo dos drives (F2.2), só parado (idle/cooldown) e sem
# emoção da resposta por cima. "sonolento" usa a pálpebra caída do
# estado sonolento, sem escurecer.
MOOD_POSES = {
    "entediado": {"lid_top": 0.3, "sh": 0.88, "gy": 0.035, "tilt": -0.12},
}

MOODS = (*MOOD_POSES, "sonolento")

BLINK_MIN = 0.06
JUMP_SECONDS = 0.45
CLOSE_SECONDS = 0.9


def _smoothstep(x: float) -> float:

    x = min(1.0, max(0.0, x))

    return x * x * (3.0 - 2.0 * x)


def _local_hour(now: float) -> int:

    return time.localtime(now).tm_hour


class FaceModel:

    def __init__(
        self,
        cfg: dict | None = None,
        now: float | None = None,
        rng: random.Random | None = None,
        hour_fn=_local_hour
    ):

        self.cfg = dict(DEFAULTS)
        self.cfg.update(
            {
                key: value
                for key, value in (cfg or {}).items()
                if key in DEFAULTS
            }
        )

        now = time.time() if now is None else now

        self.rng = rng or random.Random()
        self.hour_fn = hour_fn

        self.mode = "idle"
        self.last_activity = now
        self.sleep_state = AWAKE

        self.cur = dict(NEUTRAL)
        self.last_update = now

        # Piscar
        self.blink_start = None
        self.blink_dur = (0.07, 0.04, 0.11)
        self.next_blink = now + self.rng.uniform(1.5, 4.0)

        # Olhar em volta (idle)
        self.look_target = (0.0, 0.0)
        self.next_look = now + self.rng.uniform(2.0, 5.0)

        # Pensando: lado do olhar sorteado a cada vez
        self.think_side = 1.0

        # Pulo da wake word
        self.jump_start = None

        # Fala: envelope (0..1) amostrado a cada dt desde t0
        self.speech_t0 = 0.0
        self.speech_dt = 0.04
        self.speech_env: list = []
        self.level = 0.0

        # Emoção da resposta: vale durante a fala e até emotion_until.
        self.emotion = None
        self.emotion_until = None

        # Humor de fundo (drives): vale enquanto parado.
        self.mood = None

        # Desligamento
        self.closing_since = None

    # ------------------------------------------------------------------
    # Entradas
    # ------------------------------------------------------------------

    def is_night(
        self,
        now: float
    ) -> bool:

        hour = self.hour_fn(now)
        start = int(self.cfg["night_start_hour"])
        end = int(self.cfg["night_end_hour"])

        if start == end:
            return False

        if start < end:
            return start <= hour < end

        return hour >= start or hour < end

    def activity(
        self,
        now: float | None = None
    ) -> None:

        now = time.time() if now is None else now

        self.last_activity = now

        if self.sleep_state != AWAKE:
            self.sleep_state = AWAKE
            # Acordando: pisca logo em seguida.
            self.next_blink = now + 0.4

    def set_mode(
        self,
        mode: str,
        now: float | None = None
    ) -> None:

        now = time.time() if now is None else now

        if mode == self.mode:
            return

        self.mode = mode

        # Qualquer mudança de modo é interação (a volta ao idle também
        # conta: o tempo sem interação começa daí).
        self.activity(now)

        if mode == "speaking":
            # A emoção vale a fala inteira (todas as frases).
            self.emotion_until = None

        elif self.emotion is not None:

            if mode in ("wake_detected", "listening", "thinking", "transcribing"):
                # Novo turno: a expressão da resposta anterior sai.
                self.emotion = None

            elif self.emotion_until is None:
                self.emotion_until = now + float(
                    self.cfg["emotion_hold_seconds"]
                )

        if mode == "wake_detected":
            self.jump_start = now
            self.blink_start = None

        elif mode == "thinking":
            self.think_side = self.rng.choice((-1.0, 1.0))

    def speech(
        self,
        t0: float,
        dt: float,
        env: list
    ) -> None:

        self.speech_t0 = float(t0)
        self.speech_dt = max(0.005, float(dt))
        self.speech_env = [
            min(1.0, max(0.0, float(value)))
            for value in env
        ]
        self.activity(t0)

    def speech_stop(self) -> None:

        self.speech_env = []

    def set_emotion(
        self,
        emotion: str | None,
        now: float | None = None
    ) -> None:

        now = time.time() if now is None else now

        if emotion not in EMOTIONS or emotion == "neutro":
            self.emotion = None
            return

        self.emotion = emotion
        self.activity(now)

        # Fora da fala (ex.: chegou depois): vale só o tempo de espera.
        self.emotion_until = (
            None
            if self.mode == "speaking"
            else now + float(self.cfg["emotion_hold_seconds"])
        )

    def set_mood(
        self,
        mood: str | None
    ) -> None:

        self.mood = mood if mood in MOODS else None

    def active_emotion(
        self,
        now: float
    ) -> str | None:

        if self.emotion is None:
            return None

        if self.emotion_until is not None and now >= self.emotion_until:
            self.emotion = None
            self.emotion_until = None
            return None

        return self.emotion

    def close(
        self,
        now: float | None = None
    ) -> None:

        if self.closing_since is None:
            self.closing_since = time.time() if now is None else now

    @property
    def finished(self) -> bool:

        return (
            self.closing_since is not None
            and self.last_update - self.closing_since >= CLOSE_SECONDS
        )

    def frame_interval(self) -> float:

        if self.closing_since is not None:
            fps = self.cfg["fps_awake"]

        elif self.sleep_state == ASLEEP:
            fps = self.cfg["fps_asleep"]

        elif self.sleep_state == DROWSY:
            fps = self.cfg["fps_drowsy"]

        else:
            fps = self.cfg["fps_awake"]

        return 1.0 / max(1.0, float(fps))

    # ------------------------------------------------------------------
    # Atualização
    # ------------------------------------------------------------------

    def _update_sleep(
        self,
        now: float
    ) -> None:

        if self.mode not in RESTING_MODES or self.speech_level(now) > 0:
            self.last_activity = now
            self.sleep_state = AWAKE
            return

        idle_for = now - self.last_activity

        if self.is_night(now):
            drowsy_after = self.cfg["night_drowsy_after_seconds"]
            sleep_after = self.cfg["night_sleep_after_seconds"]

        else:
            drowsy_after = self.cfg["drowsy_after_seconds"]
            sleep_after = self.cfg["sleep_after_seconds"]

        if idle_for >= sleep_after:
            self.sleep_state = ASLEEP

        elif idle_for >= drowsy_after:
            self.sleep_state = DROWSY

        else:
            self.sleep_state = AWAKE

    def speech_level(
        self,
        now: float
    ) -> float:

        if not self.speech_env:
            return 0.0

        index = int((now - self.speech_t0) / self.speech_dt)

        if index < 0 or index >= len(self.speech_env):
            return 0.0

        return self.speech_env[index]

    def _blink_factor(
        self,
        now: float
    ) -> float:

        if self.blink_start is None:

            if now < self.next_blink or self.jump_start is not None:
                return 1.0

            self.blink_start = now

            if self.sleep_state == DROWSY:
                self.blink_dur = (0.35, 0.25, 0.6)

            else:
                self.blink_dur = (0.07, 0.04, 0.11)

        t = now - self.blink_start
        close, hold, opening = self.blink_dur

        if t < close:
            return 1.0 - (1.0 - BLINK_MIN) * _smoothstep(t / close)

        if t < close + hold:
            return BLINK_MIN

        if t < close + hold + opening:
            return BLINK_MIN + (1.0 - BLINK_MIN) * _smoothstep(
                (t - close - hold) / opening
            )

        # Fim da piscada: agenda a próxima (às vezes uma dupla).
        self.blink_start = None

        if self.sleep_state == AWAKE and self.rng.random() < 0.15:
            self.next_blink = now + 0.12

        elif self.mode in ("listening", "follow_up"):
            self.next_blink = now + self.rng.uniform(4.0, 8.0)

        elif self.sleep_state == DROWSY:
            self.next_blink = now + self.rng.uniform(2.5, 6.0)

        else:
            self.next_blink = now + self.rng.uniform(2.0, 6.0)

        return 1.0

    def _targets(
        self,
        now: float
    ) -> dict:

        target = dict(NEUTRAL)
        mode = self.mode
        level = self.level

        if not self.cfg["mouth"]:
            target["mouth_vis"] = 0.0

        if self.sleep_state == ASLEEP:

            breath = 0.5 + 0.5 * math.sin(2 * math.pi * now / 5.0)

            target.update(
                sh=0.07,
                sw=1.04,
                gy=0.03 + 0.004 * breath,
                bright=self.cfg["asleep_brightness"] * (0.7 + 0.6 * breath),
                mouth_vis=0.0,
            )

            return target

        emotion = self.active_emotion(now)

        if self.sleep_state == DROWSY or emotion == "sonolento":

            droop = 0.5 + 0.5 * math.sin(2 * math.pi * now / 7.0)

            target.update(
                lid_top=0.38 + 0.12 * droop,
                gy=0.03,
                bright=self.cfg["drowsy_brightness"],
            )

            if self.sleep_state == DROWSY:
                return target

        if mode == "wake_detected" or mode in ("listening", "follow_up"):

            target.update(
                sw=1.08,
                sh=1.15,
            )

        elif mode == "thinking":

            target.update(
                gx=self.think_side * 0.07
                + 0.012 * math.sin(2 * math.pi * 0.6 * now),
                gy=-0.065 + 0.007 * math.sin(2 * math.pi * 0.9 * now),
                sw=0.96,
                sh=0.9,
            )

        elif mode == "transcribing":

            target.update(
                sh=1.05,
            )

        elif mode in RESTING_MODES:

            if now >= self.next_look:

                if self.rng.random() < 0.45:
                    self.look_target = (0.0, 0.0)

                else:
                    self.look_target = (
                        self.rng.uniform(-0.08, 0.08),
                        self.rng.uniform(-0.05, 0.05),
                    )

                self.next_look = now + self.rng.uniform(2.5, 7.0)

            target["gx"], target["gy"] = self.look_target

        if emotion in EMOTION_POSES:
            target.update(EMOTION_POSES[emotion])

        elif emotion is None and mode in RESTING_MODES and self.mood:

            if self.mood == "sonolento":

                droop = 0.5 + 0.5 * math.sin(2 * math.pi * now / 7.0)

                target.update(
                    lid_top=0.3 + 0.1 * droop,
                    gy=target["gy"] + 0.02,
                )

            else:

                target.update(MOOD_POSES[self.mood])

        if level > 0.0:

            target["sh"] *= 1.0 + 0.08 * level
            target["sw"] *= 1.0 + 0.03 * level

        target["mouth"] = level

        return target

    def update(
        self,
        now: float | None = None
    ) -> dict:

        now = time.time() if now is None else now

        dt = min(0.5, max(0.0, now - self.last_update))
        self.last_update = now

        self._update_sleep(now)

        # Volume da fala com ataque rápido e queda um pouco mais lenta.
        raw = self.speech_level(now)
        speed = 30.0 if raw > self.level else 14.0
        self.level += (raw - self.level) * (1.0 - math.exp(-dt * speed))

        if self.level < 0.005:
            self.level = 0.0

        target = self._targets(now)

        slow = 0.35 if self.sleep_state != AWAKE else 1.0

        for key, value in target.items():

            k = SPEED[key]

            if key in ("lid_top", "sh", "bright", "tilt"):
                k *= slow

            self.cur[key] += (value - self.cur[key]) * (
                1.0 - math.exp(-dt * k)
            )

        pose = dict(self.cur)
        pose["yoff"] = 0.0

        # Pulo da wake word (por cima de tudo).
        if self.jump_start is not None:

            u = (now - self.jump_start) / JUMP_SECONDS

            if u >= 1.0:
                self.jump_start = None

            else:
                bump = math.sin(math.pi * u)
                pose["yoff"] = -0.06 * bump
                pose["sw"] *= 1.0 + 0.12 * bump
                pose["sh"] *= 1.0 + 0.18 * bump

        if self.sleep_state != ASLEEP:
            pose["sh"] *= self._blink_factor(now)

        # Desligamento: fecha os olhos e apaga.
        if self.closing_since is not None:

            u = min(1.0, (now - self.closing_since) / CLOSE_SECONDS)
            shut = _smoothstep(u / 0.6)
            pose["sh"] = pose["sh"] * (1.0 - shut) + 0.06 * shut
            pose["mouth"] *= 1.0 - shut
            pose["bright"] *= 1.0 - _smoothstep((u - 0.5) / 0.5)

        pose["sleep_state"] = self.sleep_state

        return pose
