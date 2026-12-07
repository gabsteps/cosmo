"""
Percepção sonora simples (F4.5), no stream do microfone que já está
aberto (inscrição "sound", sem stream próprio).

Só analisa com o runtime em idle e depois de sound.resume_after_seconds
sem nenhum outro modo (nunca enquanto ouve, pensa, fala ou toca TTS: não
reage à própria voz). Tudo por chunk de 128 ms, em numpy (FFT de 2048
pontos): CPU desprezível.

Eventos (core/events/event_types.py):
- SOUND_LOUD: pico súbito muito acima do ruído de fundo, curto e
  impulsivo (porta batendo, algo caindo). Histerese (rearma só depois de
  um tempo de volta ao fundo) e cooldown.
- MUSIC_PLAYING: som contínuo e estável por music_window_seconds
  (quase sem pausas, espectro parecido de um chunk para o outro e tonal).
  Payload playing=True no início e playing=False no fim.
- LONG_SILENCE: sala em silêncio (nada acima do fundo) por
  long_silence_seconds. active=True no início, active=False quando volta
  a ter som. O BehaviorEngine sobe o tédio mais rápido enquanto durar.
- PRESENCE_HINT: com a presença da câmera em "unknown" (escuro), voz
  (VAD) ou barulho na sala. Só uma pista: não muda a presença.

Resumo por minuto no log (INFO).
"""

import asyncio
import collections
import math
import time

import numpy as np

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)


DEFAULTS = {
    "enabled": True,
    # Depois de qualquer modo != idle (TTS, conversa), espera isto.
    "resume_after_seconds": 2.0,
    # Chunk "ativo" (som na sala): RMS >= max(min, ruído x fator).
    "activity_min_rms": 200.0,
    "activity_factor": 2.5,
    # Barulho: RMS >= max(loud_min_rms, ruído x loud_factor), subindo
    # de um fundo < limiar/5, com no máximo loud_max_seconds acima de
    # limiar/3, fator de crista (pico/RMS) >= loud_min_crest e planura
    # espectral >= loud_min_flatness.
    "loud_min_rms": 1500.0,
    "loud_factor": 12.0,
    "loud_max_seconds": 0.4,
    "loud_min_crest": 5.0,
    # Batida é ruído largo (planura alta); fala/grito é harmônico.
    "loud_min_flatness": 0.2,
    "loud_rearm_seconds": 0.5,
    "loud_cooldown_seconds": 30.0,
    # Música: janela contínua com som em >= active_ratio dos chunks,
    # quedas (< 25% da mediana) em <= max_dips, similaridade espectral
    # mediana entre chunks seguidos >= min_similarity e planura
    # espectral mediana <= max_flatness (tonal).
    "music_window_seconds": 15.0,
    "music_active_ratio": 0.9,
    "music_max_dips": 0.1,
    "music_min_similarity": 0.75,
    "music_max_flatness": 0.3,
    "music_stop_seconds": 10.0,
    # Silêncio longo.
    "long_silence_seconds": 600.0,
    # Pista de presença no escuro: voz (VAD) em >= hint_voice_seconds
    # dos últimos 3 s, ou um barulho; no máximo 1 a cada cooldown.
    "hint_voice_seconds": 0.8,
    "hint_cooldown_seconds": 60.0,
    "summary_interval_seconds": 60.0,
    # Piso de ruído próprio (o do microfone, p20 de 10 s, sobe até o
    # nível da música/TV em ~10 s): p10 dos chunks NÃO ativos dos
    # últimos floor_window_seconds. Ativo sem parar por esse tempo
    # (ventilador novo), reaprende com tudo, exceto com música tocando.
    "floor_window_seconds": 180.0,
    "floor_percentile": 10.0,
}

EVENT_LOUD = "SOUND_LOUD"
EVENT_MUSIC = "MUSIC_PLAYING"
EVENT_SILENCE = "LONG_SILENCE"
EVENT_HINT = "PRESENCE_HINT"

# Bandas log (Hz) para a similaridade espectral.
BAND_EDGES = np.geomspace(100.0, 6000.0, 25)

FLATNESS_RANGE = (100.0, 4000.0)


class SoundAnalyzer:

    """
    Lógica pura (sem microfone nem event bus): process() recebe um chunk
    filtrado e devolve [(nome do evento, payload)]. Relógio vem de fora.
    """

    def __init__(
        self,
        cfg: dict | None = None,
        sample_rate: int = 16000,
        chunk_size: int = 2048,
        vad=None
    ):

        self.cfg = {**DEFAULTS, **(cfg or {})}
        self.sample_rate = int(sample_rate)
        self.chunk_size = int(chunk_size)
        self.chunk_seconds = self.chunk_size / self.sample_rate
        self.vad = vad

        freqs = np.fft.rfftfreq(self.chunk_size, 1.0 / self.sample_rate)

        self._window = np.hanning(self.chunk_size)

        self._band_index = np.clip(
            np.searchsorted(BAND_EDGES, freqs) - 1,
            -1,
            len(BAND_EDGES) - 1
        )

        self._band_ok = (freqs >= BAND_EDGES[0]) & (freqs < BAND_EDGES[-1])

        self._flat_mask = (
            (freqs >= FLATNESS_RANGE[0]) & (freqs < FLATNESS_RANGE[1])
        )

        self._chunks = lambda seconds: max(
            1,
            math.ceil(float(seconds) / self.chunk_seconds - 1e-9)
        )

        self.music_window = self._chunks(self.cfg["music_window_seconds"])

        # Pista só com a câmera no escuro ("unknown" depois de ter
        # enxergado; atualizado pelo monitor). Sem câmera: False.
        self.presence_unknown = False

        self.counts = collections.Counter()

        floor_chunks = self._chunks(self.cfg["floor_window_seconds"])

        # Persistem entre pausas (o fundo da sala não muda com a fala).
        self._floor_samples = collections.deque(maxlen=floor_chunks)
        self._all_levels = collections.deque(maxlen=floor_chunks)
        self._active_streak = 0
        self._floor = None
        self._floor_dirty = 0

        self.music_playing = False
        self.music_since = None

        self._last_loud_at = None
        self._last_hint_at = None

        self.reset()

    def reset(self) -> None:

        """Pausa (runtime ocupado): esquece o que estava em andamento."""

        self._recent = collections.deque(maxlen=8)
        self._armed = True
        self._quiet_run = 0
        self._burst = None
        self._features = collections.deque(maxlen=self.music_window)
        self._prev_bands = None
        self._music_off_run = 0
        self._voice = collections.deque(maxlen=self._chunks(3.0))
        self._active_recent = collections.deque(maxlen=self._chunks(2.0))
        # Ocupado = houve atividade: o silêncio longo acaba (o motor
        # também limpa o dele ao ver o modo mudar).
        self.silence_seconds = 0.0
        self.silence_active = False

    # ---------------------------------------------------------

    def _spectrum(
        self,
        samples: np.ndarray
    ) -> tuple[np.ndarray, float]:

        power = np.abs(
            np.fft.rfft(samples * self._window)
        ) ** 2 + 1e-9

        bands = np.bincount(
            self._band_index[self._band_ok],
            weights=power[self._band_ok],
            minlength=len(BAND_EDGES) - 1
        )[: len(BAND_EDGES) - 1]

        flat = power[self._flat_mask]

        flatness = float(
            np.exp(np.mean(np.log(flat))) / np.mean(flat)
        )

        return np.log10(bands + 1e-6), flatness

    def process(
        self,
        pcm: bytes,
        rms: float,
        now: float,
        noise_floor: float | None = None
    ) -> list[tuple[str, dict]]:

        events = []

        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float64)

        if len(samples) != self.chunk_size:
            return events

        cfg = self.cfg

        floor = self.floor(noise_floor)

        active_level = max(
            float(cfg["activity_min_rms"]),
            floor * float(cfg["activity_factor"])
        )

        active = rms >= active_level

        self._learn_floor(rms, active)

        self.counts["chunks"] += 1
        self.counts["active"] += int(active)

        events += self._loud(samples, rms, now, floor)

        bands, flatness = self._spectrum(samples)

        similarity = None

        if self._prev_bands is not None:

            a = bands - bands.mean()
            b = self._prev_bands - self._prev_bands.mean()

            denominator = float(np.linalg.norm(a) * np.linalg.norm(b))

            similarity = (
                float(np.dot(a, b) / denominator)
                if denominator > 0
                else 0.0
            )

        self._prev_bands = bands

        self._features.append(
            (active, rms, flatness, similarity)
        )

        events += self._music(now)

        events += self._silence(active, now)

        events += self._hint(pcm, active, now)

        self._recent.append(rms)

        return events

    # ---------------------------------------------------------

    def floor(
        self,
        fallback: float | None = None
    ) -> float:

        """
        Piso próprio (p10 dos chunks não ativos); antes de ter 5 s
        deles, o do microfone (ou 100).
        """

        if len(self._floor_samples) < self._chunks(5.0):
            return max(20.0, float(fallback or 0.0) or 100.0)

        if self._floor is None or self._floor_dirty >= 8:

            self._floor = max(
                20.0,
                float(
                    np.percentile(
                        np.fromiter(self._floor_samples, dtype=np.float64),
                        float(self.cfg["floor_percentile"])
                    )
                )
            )

            self._floor_dirty = 0

        return self._floor

    def _learn_floor(
        self,
        rms: float,
        active: bool
    ) -> None:

        self._all_levels.append(rms)

        if not active:

            self._floor_samples.append(rms)
            self._floor_dirty += 1
            self._active_streak = 0

            return

        self._active_streak += 1

        if (
            self._active_streak >= self._all_levels.maxlen
            and not self.music_playing
        ):

            # Ativo sem pausa pela janela inteira e sem música: o fundo
            # mudou (ventilador, chuva). Reaprende com tudo.
            self._floor_samples = collections.deque(
                self._all_levels,
                maxlen=self._all_levels.maxlen
            )
            self._floor = None
            self._active_streak = 0

    def _loud(
        self,
        samples: np.ndarray,
        rms: float,
        now: float,
        floor: float
    ) -> list:

        cfg = self.cfg

        threshold = max(
            float(cfg["loud_min_rms"]),
            floor * float(cfg["loud_factor"])
        )

        events = []

        if self._burst is not None:

            if rms >= threshold / 3:

                self._burst["chunks"] += 1

                if rms > self._burst["peak"]:

                    self._burst["peak"] = rms
                    self._burst["crest"] = _crest(samples, rms)
                    self._burst["flatness"] = self._spectrum(samples)[1]

                return events

            burst = self._burst
            self._burst = None

            seconds = burst["chunks"] * self.chunk_seconds

            if (
                seconds <= float(cfg["loud_max_seconds"]) + 1e-9
                and burst["crest"] >= float(cfg["loud_min_crest"])
                and burst["flatness"] >= float(cfg["loud_min_flatness"])
                and (
                    self._last_loud_at is None
                    or now - self._last_loud_at
                    >= float(cfg["loud_cooldown_seconds"])
                )
            ):

                self._last_loud_at = now
                self.counts["loud"] += 1

                events.append(
                    (
                        EVENT_LOUD,
                        {
                            "at": time.time(),
                            "peak_rms": round(burst["peak"]),
                            "noise_floor": round(floor),
                            "duration_s": round(seconds, 2),
                            "crest": round(burst["crest"], 1),
                            "flatness": round(burst["flatness"], 2),
                        }
                    )
                )

                if self.presence_unknown:
                    events += self._emit_hint(now, "barulho")

            else:

                self.counts["loud_rejected"] += 1

        if rms < threshold / 5:

            self._quiet_run += 1

            if self._quiet_run >= self._chunks(cfg["loud_rearm_seconds"]):
                self._armed = True

            return events

        self._quiet_run = 0

        background = (
            float(np.median(self._recent))
            if self._recent
            else 0.0
        )

        if (
            self._armed
            and rms >= threshold
            and background < threshold / 5
        ):

            self._armed = False

            self._burst = {
                "chunks": 1,
                "peak": rms,
                "crest": _crest(samples, rms),
                "flatness": self._spectrum(samples)[1],
            }

        return events

    def _music(
        self,
        now: float
    ) -> list:

        cfg = self.cfg

        if len(self._features) < self.music_window:
            return []

        features = list(self._features)

        active_ratio = sum(1 for f in features if f[0]) / len(features)

        levels = np.array([f[1] for f in features])

        median_level = float(np.median(levels))

        dips = float(np.mean(levels < 0.25 * median_level))

        similarities = [f[3] for f in features if f[3] is not None]

        similarity = float(np.median(similarities)) if similarities else 0.0

        flatness = float(np.median([f[2] for f in features]))

        candidate = (
            active_ratio >= float(cfg["music_active_ratio"])
            and dips <= float(cfg["music_max_dips"])
            and similarity >= float(cfg["music_min_similarity"])
            and flatness <= float(cfg["music_max_flatness"])
        )

        self.last_music_features = {
            "active": round(active_ratio, 2),
            "dips": round(dips, 2),
            "similarity": round(similarity, 3),
            "flatness": round(flatness, 3),
        }

        if candidate:

            self._music_off_run = 0

            if not self.music_playing:

                self.music_playing = True
                self.music_since = now
                self.counts["music"] += 1

                return [
                    (
                        EVENT_MUSIC,
                        {
                            "at": time.time(),
                            "playing": True,
                            **self.last_music_features,
                        }
                    )
                ]

            return []

        if not self.music_playing:
            return []

        self._music_off_run += 1

        if self._music_off_run < self._chunks(cfg["music_stop_seconds"]):
            return []

        self.music_playing = False

        duration = now - (self.music_since or now)

        self.music_since = None

        return [
            (
                EVENT_MUSIC,
                {
                    "at": time.time(),
                    "playing": False,
                    "duration_s": round(duration),
                }
            )
        ]

    def _silence(
        self,
        active: bool,
        now: float
    ) -> list:

        self._active_recent.append(active)

        # Um estalo solto não quebra o silêncio: 3 chunks ativos em 2 s.
        if sum(self._active_recent) >= 3:

            self.silence_seconds = 0.0

            if self.silence_active:

                self.silence_active = False

                return [
                    (EVENT_SILENCE, {"at": time.time(), "active": False})
                ]

            return []

        self.silence_seconds += self.chunk_seconds

        if (
            not self.silence_active
            and self.silence_seconds
            >= float(self.cfg["long_silence_seconds"])
        ):

            self.silence_active = True
            self.counts["silence"] += 1

            return [
                (
                    EVENT_SILENCE,
                    {
                        "at": time.time(),
                        "active": True,
                        "seconds": round(self.silence_seconds),
                    }
                )
            ]

        return []

    def _hint(
        self,
        pcm: bytes,
        active: bool,
        now: float
    ) -> list:

        voice = False

        if active and self.vad is not None:

            ratio = self.vad.speech_ratio(pcm)

            voice = ratio is not None and ratio >= 0.5

        self._voice.append(voice)

        self.counts["voice"] += int(voice)

        if not self.presence_unknown:
            return []

        if sum(self._voice) * self.chunk_seconds < float(
            self.cfg["hint_voice_seconds"]
        ):
            return []

        return self._emit_hint(now, "voz")

    def _emit_hint(
        self,
        now: float,
        kind: str
    ) -> list:

        if (
            self._last_hint_at is not None
            and now - self._last_hint_at
            < float(self.cfg["hint_cooldown_seconds"])
        ):
            return []

        self._last_hint_at = now
        self.counts["hint"] += 1

        return [
            (EVENT_HINT, {"at": time.time(), "kind": kind})
        ]


def _crest(
    samples: np.ndarray,
    rms: float
) -> float:

    if rms <= 0:
        return 0.0

    return float(np.max(np.abs(samples)) / rms)


class SoundMonitor:

    """Tarefa assíncrona: microfone -> SoundAnalyzer -> event bus."""

    def __init__(
        self,
        cfg: dict | None = None,
        microphone=None,
        runtime=None,
        bus=None,
        clock=time.monotonic
    ):

        settings = dict(DEFAULTS)
        settings.update(
            cfg
            if cfg is not None
            else (config.get("sound", default={}) or {})
        )

        self.cfg = settings
        self.enabled = bool(settings.get("enabled", True))
        self.clock = clock

        self._microphone = microphone
        self._runtime = runtime
        self._bus = bus

        self.analyzer = None
        self._subscription = None
        self._busy_until = 0.0
        self._summary_at = None
        self._levels = []
        self._analyzed = 0
        self._busy_seconds = 0.0
        self._summary_counts = collections.Counter()
        self._subscribed_presence = False
        self.running = False

    # ---------------------------------------------------------

    @property
    def microphone(self):

        if self._microphone is None:

            from cosmo.audio.input.microphone_stream import (
                microphone_stream
            )

            self._microphone = microphone_stream

        return self._microphone

    @property
    def runtime(self):

        if self._runtime is None:

            from cosmo.core.runtime.runtime_state import (
                runtime_state
            )

            self._runtime = runtime_state

        return self._runtime

    @property
    def bus(self):

        if self._bus is None:

            from cosmo.core.events.async_event_bus import (
                async_event_bus
            )

            self._bus = async_event_bus

        return self._bus

    def _make_analyzer(self) -> SoundAnalyzer:

        try:

            from cosmo.audio.vad.vad_engine import VADEngine

            vad = VADEngine(
                aggressiveness=2,
                sample_rate=config.get("audio", "sample_rate") or 16000
            )

        except Exception:

            vad = None

        return SoundAnalyzer(
            self.cfg,
            sample_rate=config.get("audio", "sample_rate") or 16000,
            chunk_size=config.get("audio", "chunk_size") or 2048,
            vad=vad
        )

    @staticmethod
    def _camera_dark() -> bool:

        """
        Estado inicial da pista: a visão rodando e a presença em
        "unknown" por transição (escureceu). O "unknown" do boot, sem a
        câmera ter visto nada (desligada/indisponível), não é escuro.
        """

        try:

            import sys

            module = sys.modules.get("cosmo.vision.vision_stream")
            stream = getattr(module, "vision_stream", None) if module else None

            if stream is None or not getattr(stream, "running", False):
                return False

            presence = stream.presence

            return (
                presence.state == "unknown"
                and presence.state_since is not None
            )

        except Exception:

            return False

    def attach_presence(self) -> None:

        """A pista só sai com a câmera em "unknown" (escuro/sem câmera)."""

        if self._subscribed_presence:
            return

        self._subscribed_presence = True

        from cosmo.core.events import event_types

        def setter(unknown):

            async def handler(data=None):

                if self.analyzer is not None:
                    self.analyzer.presence_unknown = unknown

            return handler

        for name, unknown in (
            ("PRESENCE_UNKNOWN", True),
            ("PRESENCE_RESTORED", False),
            ("PERSON_APPEARED", False),
            ("PERSON_LEFT", False),
            ("MOTION_DETECTED", False),
        ):

            event = getattr(event_types, name, None)

            if event is not None:
                self.bus.subscribe(event, setter(unknown))

    # ---------------------------------------------------------

    async def start(self) -> None:

        if not self.enabled:

            logger.info(
                "Percepção sonora desligada (sound.enabled)"
            )

            return

        if self.analyzer is None:
            self.analyzer = self._make_analyzer()

        self.attach_presence()

        self.analyzer.presence_unknown = self._camera_dark()

        self.running = True

        self._summary_at = self.clock()

        logger.info(
            "Percepção sonora online (barulho, música, silêncio longo, "
            "pista de presença no escuro)"
        )

        try:

            while self.running:

                await self.step()

        finally:

            self.running = False

            self._close()

    async def step(self) -> None:

        """Uma volta do loop (testável)."""

        runtime = self.runtime

        now = self.clock()

        if runtime.mode != runtime.IDLE:

            # Ocupado (ouvindo, pensando, falando, cooldown do TTS):
            # nada de análise, e mais resume_after_seconds depois.
            self._busy_until = now + float(self.cfg["resume_after_seconds"])

            if self._subscription is not None:

                self._close()

                self.analyzer.reset()

            self._maybe_summary(now)

            await asyncio.sleep(0.1)

            self._busy_seconds += 0.1

            return

        if self._subscription is None:

            self._subscription = self.microphone.subscribe(
                "sound"
            )

        chunk = await self._subscription.read(
            timeout=1.0
        )

        now = self.clock()

        if chunk is None:

            self._maybe_summary(now)

            return

        if runtime.mode != runtime.IDLE or now < self._busy_until:

            self._busy_seconds += self.analyzer.chunk_seconds

            self._maybe_summary(now)

            return

        try:

            events = self.analyzer.process(
                chunk.filtered,
                chunk.rms_filtered,
                now,
                getattr(self.microphone, "noise_floor", None)
            )

        except Exception as error:

            logger.warning(
                f"Percepção sonora: falha na análise: {error!r}"
            )

            events = []

        self._analyzed += 1

        self._levels.append(chunk.rms_filtered)

        for name, payload in events:

            await self._emit(name, payload)

        self._maybe_summary(now)

    async def _emit(
        self,
        name: str,
        payload: dict
    ) -> None:

        from cosmo.core.events import event_types

        event = getattr(event_types, name, None)

        if event is None:
            return

        self._summary_counts[name] += 1

        logger.info(
            f"Percepção sonora: {event} {payload}"
        )

        try:

            await self.bus.emit(
                event,
                payload
            )

        except Exception as error:

            logger.warning(
                f"Percepção sonora: falha ao emitir {event}: {error!r}"
            )

    def _maybe_summary(
        self,
        now: float
    ) -> None:

        if self._summary_at is None:

            self._summary_at = now

            return

        if now - self._summary_at < float(self.cfg["summary_interval_seconds"]):
            return

        self._summary_at = now

        analyzer = self.analyzer

        chunk_seconds = analyzer.chunk_seconds if analyzer else 0.128

        if self._levels:

            levels = np.array(self._levels)

            level_text = (
                f"RMS p50={np.percentile(levels, 50):.0f} "
                f"p90={np.percentile(levels, 90):.0f} "
                f"máx={levels.max():.0f}"
            )

        else:

            level_text = "sem análise"

        noise = getattr(self.microphone, "noise_floor", None)

        events = ", ".join(
            f"{name.lower()}={count}"
            for name, count in sorted(self._summary_counts.items())
        ) or "nenhum"

        state = []

        if analyzer is not None:

            if analyzer.music_playing:
                state.append("música tocando")

            state.append(f"silêncio há {analyzer.silence_seconds:.0f}s")

            state.append(f"piso próprio {analyzer.floor(noise):.0f}")

            if analyzer.presence_unknown:
                state.append("câmera no escuro")

        logger.info(
            f"Som (último min): analisado {self._analyzed * chunk_seconds:.0f}s"
            f" (ocupado {self._busy_seconds:.0f}s), "
            f"{level_text}, ruído de fundo "
            f"{'?' if noise is None else f'{noise:.0f}'}, eventos: {events}"
            f"{' | ' + ', '.join(state) if state else ''}"
        )

        self._levels = []
        self._analyzed = 0
        self._busy_seconds = 0.0
        self._summary_counts = collections.Counter()

    def _close(self) -> None:

        if self._subscription is None:
            return

        try:
            self._subscription.close()

        except Exception:
            pass

        self._subscription = None

    async def stop(self) -> None:

        self.running = False

        self._close()


sound_monitor = SoundMonitor()
