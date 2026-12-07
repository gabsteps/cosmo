"""
Câmera contínua e barata (F2.6) + presença (F2.5).

A cada tick (~4 fps) lê um frame, reduz para ~320x240 e compara com o
anterior (diferença de frames, quase de graça). A análise de qualidade e o
Haar de rosto só rodam em cadência própria: ~2 fps com movimento ou
presença ativa, ~0,5 fps parado. O latest.jpg é regravado a cada ~1 s.
Eventos de presença saem só nas transições (PresenceTracker).

Todo o trabalho com cv2 roda em thread (asyncio.to_thread); o event loop
só emite os eventos e dorme até o próximo tick.
"""

import asyncio
import time

import cv2

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.core.events.async_event_bus import (
    async_event_bus
)

from cosmo.core.events.event_types import (
    VISION_FRAME_CAPTURED,
    PERSON_APPEARED,
    PERSON_LEFT,
    PERSON_RECOGNIZED,
    MOTION_DETECTED,
    PRESENCE_UNKNOWN as PRESENCE_UNKNOWN_EVENT,
    PRESENCE_RESTORED,
)

from cosmo.vision.camera.camera_manager import (
    camera_manager
)

from cosmo.vision.presence import (
    PresenceTracker,
    PRESENCE_UNKNOWN,
)

from cosmo.vision.recognition.identity import (
    face_identity
)


# Falhas de leitura seguidas antes de fechar a câmera para reabrir.
READ_FAILURES_BEFORE_RELEASE = 3

# Backoff entre tentativas quando a câmera falha: 1, 2, 4 ... até o teto.
FAIL_BACKOFF_MAX = 60.0

# Movimento recente que ainda conta como "ativo" para o rosto rápido (s).
MOTION_HOLD = 2.0


def _number(
    key: str,
    default: float,
    minimum: float = 0.0
) -> float:

    value = config.get(
        "vision",
        key,
        default=default
    )

    try:

        value = float(
            value
        )

    except (TypeError, ValueError):

        logger.warning(
            f"vision.{key} inválido ({value!r}); usando {default}"
        )

        return float(default)

    if value <= minimum:

        logger.warning(
            f"vision.{key} fora da faixa ({value}); usando {default}"
        )

        return float(default)

    return value


class VisionStream:

    def __init__(
        self,
        camera=None,
        clock=time.monotonic,
        wall_clock=time.time,
        identity=None
    ):

        self.camera = camera or camera_manager
        # F4.1: quem é o rosto (None nos testes antigos = sem reconhecimento).
        self.identity = identity if identity is not None else face_identity
        self._clock = clock
        self._wall = wall_clock

        self.enabled = (
            config.get(
                "vision",
                "continuous",
                default=True
            )
            is not False
        )

        self.stream_fps = _number("stream_fps", 4.0)
        self.dark_fps = _number("dark_fps", 1.0)
        # YuNet custa ~10 ms (o Haar custava ~50): dá para olhar mais.
        self.face_fps_active = _number("face_fps_active", 2.0)
        self.face_fps_idle = _number("face_fps_idle", 1.0)
        self.snapshot_interval = _number("snapshot_interval", 1.0)

        self.frame_event_interval = _number(
            "capture_interval",
            10.0
        )

        self.stream_width = int(_number("stream_width", 320, minimum=15))
        self.stream_height = int(_number("stream_height", 240, minimum=15))

        # Calibrado com cenas reais do quarto (2026-12-06): 0 falsos
        # positivos em todas as combinações; 0,625 + fator 1.2 + rosto
        # mínimo de 40 px custa ~45-57 ms por Haar no i3.
        self.face_detect_scale = _number("face_detect_scale", 0.625)

        if self.face_detect_scale > 1.0:

            self.face_detect_scale = 1.0

        # Haar mesmo com blur_score baixo (quarto com pouca luz, quem passa
        # sai borrado). A histerese segura os falsos positivos.
        self.face_allow_blurred = config.get(
            "vision",
            "stream_face_allow_blurred",
            default=True
        ) is not False

        # Rosto mínimo menor que o do snapshot (55 px / 1,2% do quadro):
        # quem passa a ~2 m da webcam VGA tem rosto de ~40 px.
        self.face_min_size = int(_number("stream_face_min_size", 40))
        self.face_min_area_ratio = _number(
            "stream_face_min_area_ratio",
            0.005
        )

        self.face_scale_factor = _number(
            "stream_face_scale_factor",
            1.2,
            minimum=1.0
        )

        self.opencv_threads = int(
            _number("opencv_threads", 1, minimum=-1)
        )

        # Histerese do escuro: análises seguidas para entrar/sair (no
        # crepúsculo o frame oscila entre "dark" e "ok").
        self.dark_enter_analyses = int(_number("dark_enter_analyses", 3))
        self.dark_exit_analyses = int(_number("dark_exit_analyses", 3))

        # Ruído do sensor no quarto (2026-12-06, 320x240 com blur 5x5):
        # diferença máxima 5-6 parado. 25 perdia quem passa em cena de
        # pouco contraste; 15 fica com folga acima do ruído.
        self.motion_pixel_threshold = _number("motion_pixel_threshold", 15)
        self.motion_min_ratio = _number("motion_min_ratio", 0.01)
        self.motion_max_ratio = _number("motion_max_ratio", 0.6)
        # Movimento pequeno (cabeça, mãos) que só segura quem já está.
        self.motion_keepalive_ratio = _number("motion_keepalive_ratio", 0.003)
        # Score do YuNet que sozinho confirma a chegada (1 rosto basta).
        self.presence_strong_score = _number("presence_strong_score", 0.85)

        self.presence = PresenceTracker(
            appear_hits=int(_number("presence_appear_hits", 2)),
            appear_window=_number("presence_appear_window", 3.0),
            appear_with_motion=config.get(
                "vision",
                "presence_appear_with_motion",
                default=True
            ) is not False,
            leave_after=_number("presence_leave_after", 15.0),
            appear_strong=config.get(
                "vision",
                "presence_appear_strong",
                default=True
            ) is not False,
            fast_hold=_number("presence_fast_hold", 5.0),
            motion_cooldown=_number("motion_event_cooldown", 30.0),
            motion_hold=MOTION_HOLD,
            motion_confirm=_number("motion_confirm", 1.0),
            max_without_face=_number("presence_max_without_face", 180.0),
            wall_clock=wall_clock
        )

        self.running = False
        self._reset_counters()

    def _reset_counters(
        self
    ) -> None:

        self._prev_small = None
        # Começa como escuro: só depois de dark_exit_analyses análises
        # claras a presença sai de "unknown" (presence_restored).
        self._dark = True
        self._raw_dark = False
        self._dark_flip_count = 0
        self._last_face_check = None
        self._last_snapshot = None
        self._last_frame_event = None
        self._read_failures = 0
        self._fail_streak = 0

        self._diag = self._new_diag()

        self.frames = 0
        self.face_checks = 0
        self.last_motion_ratio = 0.0
        self.last_step_ms = 0.0
        self.avg_step_ms = 0.0
        self.started_at = None

    # =========================
    # UM TICK (bloqueante: roda em thread)
    # =========================

    def step(
        self
    ) -> dict:

        started = time.perf_counter()

        result = self._step()

        elapsed_ms = (time.perf_counter() - started) * 1000.0

        self.last_step_ms = elapsed_ms
        self.avg_step_ms = (
            elapsed_ms
            if self.avg_step_ms == 0.0
            else self.avg_step_ms * 0.95 + elapsed_ms * 0.05
        )

        return result

    def _step(
        self
    ) -> dict:

        camera = self.camera

        if not camera.active:

            if not camera.reopen_for_stream():

                return {"ok": False, "events": []}

            self._prev_small = None

        frame = camera.read_stream_frame()

        if frame is None:

            self._read_failures += 1

            if self._read_failures >= READ_FAILURES_BEFORE_RELEASE:

                camera.release_for_stream()
                self._read_failures = 0

            self._prev_small = None

            return {"ok": False, "events": []}

        self._read_failures = 0
        self.frames += 1

        now = self._clock()

        motion = self._detect_motion(
            frame
        )

        fast = motion or self.presence.wants_fast_face(
            now
        )

        face_interval = 1.0 / (
            self.face_fps_active
            if fast
            else self.face_fps_idle
        )

        if self._enrolling():

            # Cadastro de rosto (F4.1): amostras na cadência do stream.
            face_interval = 1.0 / self.stream_fps

        # Meio tick de folga: com 4 fps, rosto a 2 fps cai a cada 2 ticks
        # (e não a cada 3 por causa do atraso do sleep).
        slack = 0.5 / self.stream_fps

        face_due = (
            self._last_face_check is None
            or now - self._last_face_check >= face_interval - slack
        )

        snapshot_due = (
            self._last_snapshot is None
            or now - self._last_snapshot >= self.snapshot_interval - slack
        )

        analysis = None

        if face_due or snapshot_due:

            analysis = camera.analyze_stream_frame(
                frame
            )

            self._raw_dark = camera.is_dark_state()

            self._update_dark(
                self._raw_dark
            )

            if self._raw_dark or self._dark:

                # Sem referência no escuro: a volta da luz não vira movimento.
                self._prev_small = None
                motion = False

        faces = None
        weak_faces = 0
        strong = False
        detection = None

        if face_due:

            self._last_face_check = now

            if not self._dark and not self._raw_dark:

                detection = camera.detect_stream_faces(
                    frame,
                    analysis,
                    detect_scale=self.face_detect_scale,
                    scale_factor=self.face_scale_factor,
                    allow_blurred=self.face_allow_blurred,
                    min_size=self.face_min_size,
                    min_area_ratio=self.face_min_area_ratio
                )

                self.face_checks += 1

                if (
                    detection.get("detection_ready")
                    and not detection.get("skipped")
                ):

                    faces = int(
                        detection.get("face_count") or 0
                    )

                    weak_faces = int(
                        detection.get("weak_face_count") or 0
                    )

                    strong = bool(faces) and float(
                        detection.get("best_confidence") or 0.0
                    ) >= self.presence_strong_score

        self._diag_update(now, faces, weak_faces, detection)

        keepalive = (
            not self._dark
            and not self._raw_dark
            and self.motion_keepalive_ratio
            <= self.last_motion_ratio
            <= self.motion_max_ratio
        )

        events = self.presence.update(
            now,
            motion=motion and not self._dark,
            faces=faces,
            dark=self._dark,
            weak_faces=weak_faces,
            strong=strong,
            keepalive=keepalive
        )

        events.extend(
            self._recognize(frame, detection, events)
        )

        if snapshot_due:

            self._last_snapshot = now

            path = camera.save_stream_snapshot()

            if path and (
                self._last_frame_event is None
                or now - self._last_frame_event
                >= self.frame_event_interval
            ):

                # Compatibilidade (rosto/atividade "presence"): o evento de
                # frame continua na cadência antiga, não a cada snapshot,
                # porque todo evento é persistido no banco.
                self._last_frame_event = now

                events.append(
                    (
                        VISION_FRAME_CAPTURED,
                        {
                            "snapshot_path": path,
                            "brightness": camera.last_brightness,
                            "image_quality": camera.image_quality,
                            "camera_state": camera.camera_state,
                            "dark": path == camera.dark_snapshot_path,
                        }
                    )
                )

        return {"ok": True, "events": events}

    def _diag_update(
        self,
        now: float,
        faces: int | None,
        weak_faces: int,
        detection: dict | None
    ) -> None:

        """
        Resumo por minuto no log (INFO), só se viu algo: checagens,
        rostos, fracos, melhor score do YuNet e maior movimento. Para
        diagnosticar presença perdida sem ligar o DEBUG.
        """

        diag = self._diag

        if diag["start"] is None:
            diag["start"] = now

        diag["motion_max"] = max(diag["motion_max"], self.last_motion_ratio)

        if faces is not None:

            diag["checks"] += 1
            diag["faces"] += int(faces > 0)
            diag["weak"] += int(weak_faces > 0)
            diag["best"] = max(
                diag["best"],
                float((detection or {}).get("best_confidence") or 0.0)
            )

        if now - diag["start"] < 60.0:
            return

        if diag["faces"] or diag["weak"] or diag["motion_max"] >= 0.003:

            logger.info(
                f"Visão contínua (60 s): {diag['checks']} checagens, "
                f"rosto em {diag['faces']}, fraco em {diag['weak']}, "
                f"melhor score {diag['best']:.2f}, movimento máx "
                f"{diag['motion_max']:.3f}, presença {self.presence.state}"
            )

        self._diag = self._new_diag()

    @staticmethod
    def _new_diag() -> dict:

        return {
            "start": None,
            "checks": 0,
            "faces": 0,
            "weak": 0,
            "best": 0.0,
            "motion_max": 0.0,
        }

    def _enrolling(self) -> bool:

        return getattr(self.identity, "enrollment", None) is not None

    def _recognize(
        self,
        frame,
        detection: dict | None,
        presence_events: list
    ) -> list:

        """
        Reconhecimento (F4.1) no rosto detectado neste tick. A pessoa
        some quando a presença acaba (saiu ou escureceu).
        """

        identity = self.identity

        if identity is None:
            return []

        if any(
            name in (PERSON_LEFT, PRESENCE_UNKNOWN_EVENT)
            for name, _ in presence_events
        ):
            identity.reset("presença")

        usable = (
            detection is not None
            and detection.get("detection_ready")
            and not detection.get("skipped")
            and detection.get("face_count")
        )

        color = getattr(self.camera, "last_color_frame", None)

        try:

            return identity.observe(
                color if color is not None else frame,
                detection if usable else None,
                self._wall()
            )

        except Exception as error:

            logger.warning(
                f"Visão contínua: reconhecimento falhou: {error!r}"
            )

            return []

    def _update_dark(
        self,
        raw_dark: bool
    ) -> None:

        if raw_dark == self._dark:

            self._dark_flip_count = 0

            return

        self._dark_flip_count += 1

        needed = (
            self.dark_enter_analyses
            if raw_dark
            else self.dark_exit_analyses
        )

        if self._dark_flip_count >= needed:

            self._dark = raw_dark
            self._dark_flip_count = 0

    def _detect_motion(
        self,
        frame
    ) -> bool:

        if self._dark or self._raw_dark:

            # No escuro não há referência: a volta da luz não vira movimento.
            self._prev_small = None
            self.last_motion_ratio = 0.0

            return False

        gray = frame

        if len(gray.shape) == 3:

            gray = cv2.cvtColor(
                gray,
                cv2.COLOR_BGR2GRAY
            )

        small = cv2.resize(
            gray,
            (self.stream_width, self.stream_height),
            interpolation=cv2.INTER_AREA
        )

        small = cv2.GaussianBlur(
            small,
            (5, 5),
            0
        )

        previous = self._prev_small
        self._prev_small = small

        if previous is None:

            self.last_motion_ratio = 0.0

            return False

        diff = cv2.absdiff(
            small,
            previous
        )

        _, mask = cv2.threshold(
            diff,
            self.motion_pixel_threshold,
            255,
            cv2.THRESH_BINARY
        )

        ratio = cv2.countNonZero(
            mask
        ) / float(
            mask.size
        )

        self.last_motion_ratio = ratio

        # Mudança no quadro inteiro = troca de luz/autoexposição, não alguém.
        return self.motion_min_ratio <= ratio <= self.motion_max_ratio

    # =========================
    # LOOP (event loop)
    # =========================

    def next_delay(
        self,
        ok: bool,
        elapsed: float
    ) -> float:

        if not ok:

            return min(
                2.0 ** max(self._fail_streak - 1, 0),
                FAIL_BACKOFF_MAX
            )

        fps = (
            self.dark_fps
            if self.presence.state == PRESENCE_UNKNOWN
            else self.stream_fps
        )

        return max(
            1.0 / fps - elapsed,
            0.02
        )

    async def run(
        self,
        should_run=None,
        start_failed: bool = False
    ) -> None:

        """
        Roda até should_run() ficar falso (ou a task ser cancelada).
        start_failed: a abertura inicial falhou; começa já no backoff e o
        primeiro tick reabre a câmera.
        """

        should_run = should_run or (lambda: self.running)

        self.running = True
        self._reset_counters()
        self.started_at = self._wall()

        # Só a visão usa cv2 neste processo. Com o pool padrão (1 thread
        # por núcleo) o i3 gastava ~2x mais CPU em espera ativa do que no
        # trabalho em si (medido: 12,9% -> 6,0% parado).
        if self.opencv_threads > 0:

            try:

                cv2.setNumThreads(
                    self.opencv_threads
                )

            except Exception as error:

                logger.debug(
                    f"cv2.setNumThreads falhou: {error}"
                )

        logger.info(
            f"Visão contínua: {self.stream_fps:g} fps, rosto "
            f"{self.face_fps_active:g}/{self.face_fps_idle:g} fps "
            f"(ativo/parado), snapshot a cada {self.snapshot_interval:g}s"
        )

        try:

            if start_failed:

                self._fail_streak = 1

                await asyncio.sleep(
                    self.next_delay(False, 0.0)
                )

            while should_run():

                tick_started = self._clock()

                try:

                    result = await asyncio.to_thread(
                        self.step
                    )

                except asyncio.CancelledError:

                    raise

                except Exception as error:

                    result = {"ok": False, "events": [], "error": error}

                await self._handle_result(
                    result
                )

                await asyncio.sleep(
                    self.next_delay(
                        result.get("ok", False),
                        self._clock() - tick_started
                    )
                )

        finally:

            self.running = False

    async def _handle_result(
        self,
        result: dict
    ) -> None:

        if result.get("ok"):

            if self._fail_streak:

                logger.info(
                    f"Visão contínua: câmera voltou após "
                    f"{self._fail_streak} falhas"
                )

            self._fail_streak = 0

        else:

            self._fail_streak += 1

            error = result.get("error")
            log = logger.warning if self._fail_streak == 1 else logger.debug

            if error is not None:

                log(
                    f"Visão contínua: erro no tick: {error!r}",
                    exc_info=error if self._fail_streak == 1 else None
                )

            else:

                log(
                    f"Visão contínua: câmera sem frame "
                    f"({self.camera.last_error}); nova tentativa em "
                    f"{self.next_delay(False, 0):.0f}s"
                )

        for name, payload in result.get("events", []):

            if name in (
                PERSON_APPEARED,
                PERSON_RECOGNIZED,
                PERSON_LEFT,
                MOTION_DETECTED,
                PRESENCE_UNKNOWN_EVENT,
                PRESENCE_RESTORED,
            ):

                logger.debug(
                    f"Visão contínua: {name} {payload}"
                )

            try:

                await async_event_bus.emit(
                    name,
                    payload,
                    priority=async_event_bus.PRIORITY_BACKGROUND
                )

            except Exception as error:

                logger.warning(
                    f"Visão contínua: falha ao emitir {name}: {error}"
                )

    def stop(
        self
    ) -> None:

        self.running = False

    def snapshot(
        self
    ) -> dict:

        return {
            "continuous": self.enabled,
            "running": self.running,
            "started_at": self.started_at,
            "frames": self.frames,
            "face_checks": self.face_checks,
            "last_motion_ratio": round(self.last_motion_ratio, 4),
            "avg_step_ms": round(self.avg_step_ms, 1),
            "stream_fps": self.stream_fps,
            "face_fps_active": self.face_fps_active,
            "face_fps_idle": self.face_fps_idle,
            "presence": self.presence.snapshot(),
            "recognition": self._recognition_snapshot(),
        }

    def _recognition_snapshot(self) -> dict | None:

        try:
            return self.identity.snapshot() if self.identity else None

        except Exception as error:

            logger.debug(f"Reconhecimento: snapshot indisponível: {error}")

            return None


vision_stream = VisionStream()
