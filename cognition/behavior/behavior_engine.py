"""
BehaviorEngine (F2.1-F2.5): o Cosmo deixa de ser 100% reativo.

Uma tarefa assíncrona (rastreada pelo async_runtime) faz um tick a cada
behavior.tick_seconds: passa o tempo nos drives (drives.py), atualiza o
humor do rosto e, se puder agir, escolhe no máximo UM comportamento do
catálogo (behaviors.yaml) e fala.

Só age com o runtime em idle, sem sessão de conversa e depois de um
tempo sem atividade: nunca durante listening, thinking, speaking ou a
janela de continuação. Depois da fala espontânea, a janela de
continuação (F3.1) abre para a pessoa responder sem a wake word.

Regras de convivência (F2.4): horário silencioso, até max_per_hour
falas por hora, intervalo mínimo entre falas, nunca a mesma iniciativa
em sequência e "fica quieto" (pause) / "pode falar" (resume).

Percepção (F2.5): consome PERSON_APPEARED, PERSON_LEFT e
MOTION_DETECTED, PRESENCE_UNKNOWN (escuro) e PRESENCE_RESTORED (voltou a
enxergar) da visão. Drives e o estado do motor ficam em data/state/drives.json
(COSMO_STATE_DIR nos testes).
"""

import asyncio
import dataclasses
import json
import os
import random
import time

from collections import deque
from datetime import datetime
from pathlib import Path

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.core.runtime.runtime_state import (
    runtime_state
)

from cosmo.cognition.behavior.catalog import (
    COST_LLM,
    TRIGGER_MOTION,
    TRIGGER_MUSIC,
    TRIGGER_PERSON_APPEARED,
    TRIGGER_PERSON_LEFT,
    TRIGGER_PRESENCE_HINT,
    TRIGGER_SOUND_LOUD,
    TRIGGER_TICK,
    Behavior,
    greeting,
    in_hours,
    load_catalog,
    pick_template,
    render
)

from cosmo.cognition.behavior.drives import (
    BOREDOM,
    ENERGY,
    Drives
)


BASE_DIR = Path(__file__).resolve().parents[3]

STATE_FILE_NAME = "drives.json"

DEFAULTS = {
    "enabled": True,
    "tick_seconds": 5.0,
    "quiet_hours": [23, 8],
    "max_per_hour": 6,
    "min_gap_seconds": 120.0,
    "idle_grace_seconds": 30.0,
    "startup_grace_seconds": 30.0,
    "event_ttl_seconds": 90.0,
    "pause_minutes": 30.0,
    "evening_start_hour": 21,
    "llm_purpose": "proactive",
    "llm_timeout_seconds": 15.0,
    "llm_max_tokens": 160,
    "llm_retry_seconds": 300.0,
    "save_interval_seconds": 60.0,
    "sysinfo_interval_seconds": 30.0,
    "sleepy_energy_below": 25.0,
    "bored_boredom_above": 75.0,
    # O rosto pode ter reiniciado ou perdido a mensagem: reenvia.
    "mood_resend_seconds": 60.0,
    # Escureceu com alguém à vista: por quanto tempo a próxima
    # aparição ainda é "a mesma pessoa" (sem cumprimento).
    "dark_presence_ttl_seconds": 600.0,
    # F4.5: tédio extra por minuto enquanto a sala está em silêncio
    # longo (evento long_silence da percepção sonora).
    "room_silence_boredom_per_minute": 0.8,
}

# Maior salto de tempo aceito num tick (suspensão, relógio ajustado).
MAX_TICK_GAP_SECONDS = 300.0

# Modos parados: não contam como atividade.
RESTING_MODES = (
    runtime_state.IDLE,
    runtime_state.COOLDOWN,
)

MOOD_SLEEPY = "sonolento"
MOOD_BORED = "entediado"


def _state_dir() -> Path:

    if os.environ.get("COSMO_STATE_DIR"):
        return Path(os.environ["COSMO_STATE_DIR"])

    return BASE_DIR / "cosmo" / "data" / "state"


def _event_name(
    name: str
) -> str | None:

    """Constante de core/events/event_types.py (None se não existir)."""

    from cosmo.core.events import event_types

    return getattr(event_types, name, None)


class Context:

    """O que o seletor sabe neste tick."""

    __slots__ = (
        "now", "hour", "today", "present", "silence_s",
        "drives", "absence_s", "cpu", "temp", "ran_today",
    )

    def __init__(self, **values):

        for key in self.__slots__:
            setattr(self, key, values.get(key))


class BehaviorEngine:

    def __init__(
        self,
        cfg: dict | None = None,
        catalog: list[Behavior] | None = None,
        clock=time.time,
        now_fn=None,
        state_path=None,
        speaker=None,
        llm=None,
        sysinfo=None,
        rng: random.Random | None = None,
        weights=None,
        perception=None,
        curiosity=None,
        people=None
    ):

        settings = dict(DEFAULTS)
        settings.update(
            cfg
            if cfg is not None
            else (config.get("behavior", default={}) or {})
        )

        self.cfg = settings
        self.enabled = bool(settings.get("enabled", True))
        self.tick_seconds = max(0.01, float(settings["tick_seconds"]))
        self.max_per_hour = int(settings["max_per_hour"])
        self.pause_seconds = float(settings["pause_minutes"]) * 60.0

        self.clock = clock
        self.now_fn = now_fn or (
            lambda: datetime.fromtimestamp(self.clock())
        )
        self.rng = rng or random.Random()

        self.catalog = (
            catalog
            if catalog is not None
            else load_catalog(settings.get("catalog_path"))
        )

        drives_cfg = settings.get("drives") or {}

        self.drives = Drives(
            rates=drives_cfg.get("rates"),
            deltas=drives_cfg.get("deltas")
        )

        self.state_path = (
            Path(state_path)
            if state_path
            else _state_dir() / STATE_FILE_NAME
        )

        self._speaker = speaker or self._speak
        self._llm = llm or self._generate_llm
        self._sysinfo = sysinfo or self._read_sysinfo

        # F3.10: pesos aprendidos (callable -> {id: 0,5..1,5}) e a
        # auto-percepção (perception_key() / mark_perceived(key)).
        self._weights_fn = weights
        self._perception = perception
        self._perception_key: str | None = None

        # F3.8: lista de curiosidades (next_question / mark_asked).
        self._curiosity = curiosity
        self._curiosity_item: dict | None = None

        # F4.1: "quem é você?" (ask_candidate / mark_asked).
        self._people = people
        self._people_item: dict | None = None
        # F4 R2: quem vai ser cumprimentado pelo nome.
        self._greet_item: dict | None = None

        now = self.clock()

        self.started_at = now
        self.last_tick_at = None
        self.last_saved_at = now
        self.last_activity_at = now

        # Percepção.
        self.present: bool | None = None
        self.last_left_at: float | None = None
        self.absence_s: float | None = None
        self.pending_events: dict[str, float] = {}
        # Escureceu com alguém à vista (sem PERSON_LEFT): o próximo
        # PERSON_APPEARED é a mesma pessoa, não uma chegada.
        self.dark_while_present_at: float | None = None
        # F4.5: sala em silêncio longo (percepção sonora).
        self.room_silent = False
        self._loud_curiosity_at: float | None = None

        # Convivência e histórico.
        self.paused_until = 0.0
        self.last_behavior_id: str | None = None
        self.last_behavior_at: float | None = None
        self.last_text: str | None = None
        self.last_run: dict[str, float] = {}
        self.ran_today: dict[str, str] = {}
        self.last_template: dict[str, str] = {}
        self.spoken_at: deque = deque()
        self.last_block: str | None = None
        self.spoken_total = 0

        self.mood: str | None = None
        self._mood_sent_at = None
        self._sysinfo_cache = (None, None)
        self._sysinfo_at = None

        self._speech_task = None
        self._acting = False
        self._subscribed = False
        self._loaded = False

    # ---------------------------------------------------------
    # Ciclo de vida
    # ---------------------------------------------------------

    async def run(self) -> None:

        """Loop do tick (task "BehaviorEngine")."""

        self.load()

        if not self.enabled:

            logger.info(
                "Comportamentos espontâneos desligados (behavior.enabled)"
            )

            return

        self.attach()

        logger.info(
            f"BehaviorEngine iniciado: {len(self.catalog)} comportamentos, "
            f"tick {self.tick_seconds:g}s, até {self.max_per_hour}/h, "
            f"silêncio {self.cfg['quiet_hours'][0]}h-"
            f"{self.cfg['quiet_hours'][1]}h"
        )

        try:

            while True:

                await asyncio.sleep(self.tick_seconds)

                try:
                    await self.tick()

                except asyncio.CancelledError:
                    raise

                except Exception as error:
                    logger.exception(
                        f"BehaviorEngine: erro no tick: {error}"
                    )

        finally:

            self.save()

    def attach(self) -> None:

        """Liga a percepção (eventos) e a atividade (modo do runtime)."""

        if self._subscribed:
            return

        self._subscribed = True

        runtime_state.add_mode_listener(
            self.on_mode
        )

        from cosmo.core.events.async_event_bus import (
            async_event_bus
        )

        handlers = (
            ("PERSON_APPEARED", self.on_person_appeared),
            ("PERSON_LEFT", self.on_person_left),
            ("MOTION_DETECTED", self.on_motion),
            ("PRESENCE_UNKNOWN", self.on_presence_unknown),
            ("PRESENCE_RESTORED", self.on_presence_restored),
            ("SOUND_LOUD", self.on_sound_loud),
            ("MUSIC_PLAYING", self.on_music),
            ("LONG_SILENCE", self.on_long_silence),
            ("PRESENCE_HINT", self.on_presence_hint),
        )

        missing = []

        for constant, handler in handlers:

            name = _event_name(constant)

            if name is None:
                missing.append(constant)
                continue

            async_event_bus.subscribe(
                name,
                handler
            )

        if missing:

            logger.info(
                "BehaviorEngine: eventos ainda não definidos em "
                f"event_types: {', '.join(missing)}"
            )

    # ---------------------------------------------------------
    # Persistência
    # ---------------------------------------------------------

    def load(self) -> None:

        if self._loaded:
            return

        self._loaded = True

        try:

            data = json.loads(
                self.state_path.read_text(encoding="utf-8")
            )

        except FileNotFoundError:
            return

        except Exception as error:

            logger.warning(
                f"BehaviorEngine: {self.state_path.name} ilegível "
                f"({error}); começando do padrão"
            )

            return

        self.drives.load(data.get("drives"))

        engine = data.get("engine") or {}

        try:

            self.paused_until = float(engine.get("paused_until") or 0.0)
            self.last_behavior_id = engine.get("last_behavior")
            self.last_behavior_at = engine.get("last_behavior_at")
            self.last_run = {
                str(key): float(value)
                for key, value in (engine.get("last_run") or {}).items()
            }
            self.ran_today = {
                str(key): str(value)
                for key, value in (engine.get("ran_today") or {}).items()
            }
            now = self.clock()
            self.spoken_at = deque(
                float(at)
                for at in engine.get("spoken_at") or ()
                if now - float(at) < 3600
            )

        except (TypeError, ValueError) as error:

            logger.warning(
                f"BehaviorEngine: estado do motor inválido ({error})"
            )

    def save(self) -> bool:

        data = {
            "drives": self.drives.to_dict(),
            "engine": {
                "paused_until": self.paused_until,
                "last_behavior": self.last_behavior_id,
                "last_behavior_at": self.last_behavior_at,
                "last_run": self.last_run,
                "ran_today": self.ran_today,
                "spoken_at": list(self.spoken_at),
            },
            "saved_at": self.clock(),
        }

        try:

            self.state_path.parent.mkdir(
                parents=True,
                exist_ok=True
            )

            tmp = self.state_path.with_suffix(".json.tmp")

            tmp.write_text(
                json.dumps(data, ensure_ascii=False, indent=1),
                encoding="utf-8"
            )

            os.replace(tmp, self.state_path)

            self.last_saved_at = self.clock()

            return True

        except Exception as error:

            logger.warning(
                f"BehaviorEngine: não consegui gravar os drives: {error}"
            )

            return False

    # ---------------------------------------------------------
    # Percepção e atividade
    # ---------------------------------------------------------

    def on_mode(
        self,
        mode: str
    ) -> None:

        if mode in RESTING_MODES:
            return

        self.last_activity_at = self.clock()

        self.room_silent = False

        # F4.5: barulho/pista de antes da conversa já não vale.
        self.pending_events.pop(TRIGGER_SOUND_LOUD, None)
        self.pending_events.pop(TRIGGER_PRESENCE_HINT, None)

        # Cada turno da pessoa passa por thinking.
        if mode == runtime_state.THINKING:
            self.drives.apply("interaction")

    async def on_person_appeared(
        self,
        data=None
    ) -> None:

        now = self.clock()

        dark_at = self.dark_while_present_at
        self.dark_while_present_at = None

        if dark_at is not None and now - dark_at <= float(
            self.cfg["dark_presence_ttl_seconds"]
        ):

            # A luz voltou e a pessoa continuava ali: sem cumprimento.
            self.present = True

            return

        self.absence_s = (
            now - self.last_left_at
            if self.last_left_at is not None
            else None
        )

        self.present = True
        self.pending_events[TRIGGER_PERSON_APPEARED] = now
        self.drives.apply("person_appeared")

    async def on_person_left(
        self,
        data=None
    ) -> None:

        now = self.clock()

        self.dark_while_present_at = None
        self.present = False
        self.last_left_at = now
        self.pending_events[TRIGGER_PERSON_LEFT] = now
        self.pending_events.pop(TRIGGER_PERSON_APPEARED, None)

    async def on_motion(
        self,
        data=None
    ) -> None:

        # A visão só manda movimento fora de presença e com a câmera
        # enxergando: se o motor estava em "unknown", agora é ausente.
        if self.present is None:
            self.present = False

        self.pending_events[TRIGGER_MOTION] = self.clock()
        self.drives.apply("motion")

    async def on_presence_unknown(
        self,
        data=None
    ) -> None:

        # Escuro: não dá para saber se tem alguém.
        if self.present is True or (data or {}).get("previous") in (
            True,
            "present",
        ):
            self.dark_while_present_at = self.clock()

        self.present = None
        self.pending_events.pop(TRIGGER_PERSON_APPEARED, None)

    async def on_sound_loud(
        self,
        data=None
    ) -> None:

        now = self.clock()

        self.room_silent = False
        self.pending_events[TRIGGER_SOUND_LOUD] = now

        # +10 de curiosidade no máximo 1 vez a cada 10 min.
        if (
            self._loud_curiosity_at is None
            or now - self._loud_curiosity_at >= 600.0
        ):
            self._loud_curiosity_at = now
            self.drives.apply({"curiosity": 10})

    async def on_music(
        self,
        data=None
    ) -> None:

        self.room_silent = False

        if (data or {}).get("playing", True):
            self.pending_events[TRIGGER_MUSIC] = self.clock()

        else:
            self.pending_events.pop(TRIGGER_MUSIC, None)

    async def on_long_silence(
        self,
        data=None
    ) -> None:

        self.room_silent = bool((data or {}).get("active", True))

    async def on_presence_hint(
        self,
        data=None
    ) -> None:

        # Só uma pista: a presença continua como está. Vale no escuro.
        if self.present is None:
            self.pending_events[TRIGGER_PRESENCE_HINT] = self.clock()

    async def on_presence_restored(
        self,
        data=None
    ) -> None:

        # A câmera voltou a enxergar (luz/boot). A visão recomeça de
        # "absent": não é uma saída (sem PERSON_LEFT nem last_left_at) e
        # dark_while_present_at continua valendo para o próximo APPEARED.
        state = (data or {}).get("state", "absent")

        if state in (True, "present"):
            self.present = True

        elif state in (False, "absent"):
            self.present = False

    # ---------------------------------------------------------
    # Convivência
    # ---------------------------------------------------------

    def is_quiet_time(
        self,
        hour: int | None = None
    ) -> bool:

        if hour is None:
            hour = self.now_fn().hour

        return in_hours(
            hour,
            self.cfg["quiet_hours"]
        )

    def is_paused(self) -> bool:

        return self.clock() < self.paused_until

    def pause(
        self,
        seconds: float | None = None
    ) -> None:

        seconds = self.pause_seconds if seconds is None else seconds

        self.paused_until = self.clock() + float(seconds)

        logger.info(
            f"Proatividade pausada por {seconds / 60:.0f} min"
        )

        self.save()

    def resume(self) -> bool:

        """Retoma. False se não estava pausado."""

        if not self.is_paused():
            return False

        self.paused_until = 0.0

        logger.info(
            "Proatividade retomada"
        )

        self.save()

        return True

    def spoken_last_hour(
        self,
        now: float | None = None
    ) -> int:

        now = self.clock() if now is None else now

        while self.spoken_at and now - self.spoken_at[0] >= 3600:
            self.spoken_at.popleft()

        return len(self.spoken_at)

    def block_reason(
        self,
        now: float,
        hour: int
    ) -> str | None:

        """Por que não pode falar agora (None = pode)."""

        if not self.enabled:
            return "disabled"

        if self._acting or (
            self._speech_task is not None
            and not self._speech_task.done()
        ):
            return "speaking"

        if runtime_state.mode != runtime_state.IDLE:
            return f"mode:{runtime_state.mode}"

        if self._session_active():
            return "conversation"

        if now - self.started_at < float(self.cfg["startup_grace_seconds"]):
            return "startup"

        if now - self.last_activity_at < float(self.cfg["idle_grace_seconds"]):
            return "recent_activity"

        if self.is_quiet_time(hour):
            return "quiet_hours"

        if now < self.paused_until:
            return "paused"

        if self.spoken_last_hour(now) >= self.max_per_hour:
            return "hourly_limit"

        if (
            self.last_behavior_at is not None
            and now - float(self.last_behavior_at)
            < float(self.cfg["min_gap_seconds"])
        ):
            return "min_gap"

        return None

    def _session_active(self) -> bool:

        try:

            from cosmo.cognition.conversation.conversation_session import (
                conversation_session
            )

            return conversation_session.current is not None

        except Exception:
            return False

    # ---------------------------------------------------------
    # Tick e seleção
    # ---------------------------------------------------------

    def context(
        self,
        now: float
    ) -> Context:

        moment = self.now_fn()

        cpu, temp = self._sysinfo_cached(now)

        return Context(
            now=now,
            hour=moment.hour,
            today=moment.date().isoformat(),
            present=self.present,
            silence_s=now - self.last_activity_at,
            drives=dict(self.drives.values),
            absence_s=self.absence_s,
            cpu=cpu,
            temp=temp,
            ran_today=self.ran_today,
        )

    async def tick(self) -> Behavior | None:

        now = self.clock()

        dt = (
            0.0
            if self.last_tick_at is None
            else min(MAX_TICK_GAP_SECONDS, max(0.0, now - self.last_tick_at))
        )

        self.last_tick_at = now

        moment = self.now_fn()

        self.drives.update(
            dt,
            quiet=self.is_quiet_time(moment.hour),
            evening=in_hours(
                moment.hour,
                [
                    int(self.cfg["evening_start_hour"]),
                    int(self.cfg["quiet_hours"][0]),
                ]
            ),
            present=self.present,
            silence_seconds=now - self.last_activity_at
        )

        if self.room_silent and not self.is_quiet_time(moment.hour):

            self.drives.apply(
                {
                    BOREDOM: float(
                        self.cfg["room_silence_boredom_per_minute"]
                    ) * dt / 60.0
                }
            )

        self._update_mood()

        self._expire_events(now)

        if now - self.last_saved_at >= float(self.cfg["save_interval_seconds"]):
            self.save()

        reason = self.block_reason(now, moment.hour)

        self.last_block = reason

        if reason is not None:
            return None

        ctx = self.context(now)

        behavior = self.select(ctx)

        if behavior is None:
            return None

        await self.perform(behavior, ctx)

        return behavior

    def _expire_events(
        self,
        now: float
    ) -> None:

        ttl = float(self.cfg["event_ttl_seconds"])

        for name, at in list(self.pending_events.items()):

            if now - at > ttl:
                del self.pending_events[name]

    def select(
        self,
        ctx: Context
    ) -> Behavior | None:

        candidates = [
            behavior
            for behavior in self.catalog
            if self._eligible(behavior, ctx)
        ]

        if not candidates:
            return None

        # Prioridade efetiva = prioridade x peso aprendido (F3.10).
        weights = self.behavior_weights()

        def score(behavior: Behavior) -> float:
            return round(
                behavior.priority * float(weights.get(behavior.id, 1.0)),
                6
            )

        top = max(score(behavior) for behavior in candidates)

        return self.rng.choice(
            [
                behavior
                for behavior in candidates
                if score(behavior) == top
            ]
        )

    def behavior_weights(self) -> dict[str, float]:

        try:

            if self._weights_fn is not None:
                return dict(self._weights_fn() or {})

            from cosmo.cognition.personality.evolution import (
                personality_evolution
            )

            return personality_evolution.behavior_weights()

        except Exception as error:

            logger.debug(
                f"BehaviorEngine: pesos indisponíveis: {error}"
            )

            return {}

    def _perception_source(self):

        if self._perception is not None:
            return self._perception

        from cosmo.cognition.personality.evolution import (
            personality_evolution
        )

        return personality_evolution

    def _curiosity_source(self):

        if self._curiosity is not None:
            return self._curiosity

        from cosmo.cognition.curiosity.curiosity_manager import (
            curiosity_manager
        )

        return curiosity_manager

    def _curiosity_question(
        self,
        now: float
    ) -> dict | None:

        try:
            return self._curiosity_source().next_question(now)

        except Exception as error:

            logger.debug(
                f"BehaviorEngine: curiosidade indisponível: {error}"
            )

            return None

    def _people_source(self):

        if self._people is not None:
            return self._people

        from cosmo.cognition.people.introductions import (
            introductions
        )

        return introductions

    def _unknown_person(
        self,
        now: float
    ) -> dict | None:

        try:
            return self._people_source().ask_candidate(now)

        except Exception as error:

            logger.debug(
                f"BehaviorEngine: reconhecimento indisponível: {error}"
            )

            return None

    def _eligible(
        self,
        behavior: Behavior,
        ctx: Context
    ) -> bool:

        # Nunca a mesma iniciativa duas vezes seguidas.
        if behavior.id == self.last_behavior_id:
            return False

        if (
            behavior.trigger != TRIGGER_TICK
            and behavior.trigger not in self.pending_events
        ):
            return False

        last = self.last_run.get(behavior.id)

        if last is not None and ctx.now - last < behavior.cooldown_s:
            return False

        return self._conditions_ok(
            behavior.conditions,
            behavior,
            ctx
        )

    def _conditions_ok(
        self,
        conditions: dict,
        behavior: Behavior,
        ctx: Context
    ) -> bool:

        hours = conditions.get("hours")

        if hours and not in_hours(ctx.hour, hours):
            return False

        if "present" in conditions:

            # Escuro/desconhecido (None) não vale nem como presente nem
            # como ausente.
            if ctx.present is None or ctx.present != bool(conditions["present"]):
                return False

        if ctx.silence_s < float(conditions.get("min_silence_s", 0)):
            return False

        for key, value in (conditions.get("drives_min") or {}).items():

            if ctx.drives.get(key, 0.0) < float(value):
                return False

        for key, value in (conditions.get("drives_max") or {}).items():

            if ctx.drives.get(key, 100.0) > float(value):
                return False

        if (
            conditions.get("not_today")
            and ctx.ran_today.get(behavior.id) == ctx.today
        ):
            return False

        if (
            "min_absence_s" in conditions
            and ctx.absence_s is not None
            and ctx.absence_s < float(conditions["min_absence_s"])
        ):
            return False

        if "cpu_min" in conditions and (
            ctx.cpu is None or ctx.cpu < float(conditions["cpu_min"])
        ):
            return False

        if "temp_min" in conditions and (
            ctx.temp is None or ctx.temp < float(conditions["temp_min"])
        ):
            return False

        if conditions.get("self_perception"):

            try:
                key = self._perception_source().perception_key()

            except Exception as error:

                logger.debug(
                    f"BehaviorEngine: auto-percepção indisponível: {error}"
                )

                key = None

            if not key or (
                behavior.variants and key not in behavior.variants
            ):
                return False

        if conditions.get("curiosity") and (
            self._curiosity_question(ctx.now) is None
        ):
            return False

        if conditions.get("unknown_person"):

            person = self._unknown_person(ctx.now)

            if person is None:
                return False

            self._people_item = person

        if "min_event_age_s" in conditions and behavior.trigger != TRIGGER_TICK:

            at = self.pending_events.get(behavior.trigger)

            if at is None or ctx.now - at < float(conditions["min_event_age_s"]):
                return False

        if "known_person" in conditions:

            try:
                person = self._people_source().greet_candidate(
                    ctx.now,
                    anyone=not conditions["known_person"]
                )

            except Exception as error:

                logger.debug(f"BehaviorEngine: pessoa indisponível: {error}")

                person = None

            if conditions["known_person"]:

                if person is None:
                    return False

                self._greet_item = person

            elif person is not None:
                # Alguém reconhecido: quem cumprimenta é o comportamento
                # pelo nome (com o cooldown por pessoa).
                return False

        return True

    # ---------------------------------------------------------
    # Ação
    # ---------------------------------------------------------

    async def perform(
        self,
        behavior: Behavior,
        ctx: Context
    ) -> bool:

        self._acting = True

        try:

            text, emotion = await self._render(
                behavior,
                ctx
            )

            if not text:

                # LLM fora e sem fala de reserva: tenta de novo mais
                # tarde (não no próximo tick).
                retry = float(self.cfg["llm_retry_seconds"])

                self.last_run[behavior.id] = (
                    self.clock() - behavior.cooldown_s + retry
                )

                logger.info(
                    f"Comportamento {behavior.id}: nada para falar; "
                    f"nova tentativa em {retry:.0f}s"
                )

                return False

            # O LLM leva segundos: confere de novo antes de falar (a
            # wake word ou uma conversa podem ter começado).
            now = self.clock()

            self._acting = False

            reason = self.block_reason(now, self.now_fn().hour)

            if reason is not None:

                logger.info(
                    f"Comportamento {behavior.id} desistiu antes de "
                    f"falar ({reason})"
                )

                return False

            self._record(behavior, ctx, text, now)

            logger.info(
                f"Comportamento espontâneo: {behavior.id} "
                f"[{emotion}] {text}"
            )

            result = self._speaker(
                behavior,
                text,
                emotion
            )

            if asyncio.iscoroutine(result):
                await result

            return True

        finally:

            self._acting = False

    def _record(
        self,
        behavior: Behavior,
        ctx: Context,
        text: str,
        now: float
    ) -> None:

        self.last_behavior_id = behavior.id
        self.last_behavior_at = now
        self.last_text = text
        self.last_run[behavior.id] = now
        self.ran_today[behavior.id] = ctx.today
        self.spoken_at.append(now)
        self.spoken_total += 1
        self.last_activity_at = now

        if behavior.trigger != TRIGGER_TICK:
            self.pending_events.pop(behavior.trigger, None)

        if behavior.conditions.get("curiosity") and self._curiosity_item:

            try:
                self._curiosity_source().mark_asked(
                    self._curiosity_item,
                    text,
                    now
                )

            except Exception as error:

                logger.warning(
                    f"BehaviorEngine: pergunta da curiosidade não "
                    f"registrada: {error}"
                )

            self._curiosity_item = None

        if behavior.conditions.get("unknown_person") and self._people_item:

            try:
                self._people_source().mark_asked(
                    self._people_item["id"],
                    now
                )

            except Exception as error:

                logger.warning(
                    f"BehaviorEngine: pergunta do nome não registrada: {error}"
                )

            self._people_item = None

        if behavior.conditions.get("known_person") and self._greet_item:

            try:
                self._people_source().mark_greeted(
                    self._greet_item["id"],
                    now
                )

            except Exception as error:

                logger.warning(
                    f"BehaviorEngine: cumprimento não registrado: {error}"
                )

            self._greet_item = None

        if behavior.variants and self._perception_key:

            try:
                self._perception_source().mark_perceived(
                    self._perception_key
                )

            except Exception as error:

                logger.warning(
                    f"BehaviorEngine: auto-percepção não registrada: {error}"
                )

            self._perception_key = None

        self.drives.apply("spoke")
        self.drives.apply(behavior.effects)

        self._update_mood()

        self.save()

    async def _render(
        self,
        behavior: Behavior,
        ctx: Context
    ) -> tuple[str | None, str]:

        if behavior.conditions.get("curiosity"):

            # F3.8: a pergunta da vez entra na instrução ({pergunta}) e
            # vira a fala de reserva.
            item = self._curiosity_question(ctx.now)

            self._curiosity_item = item

            if item is None:
                return None, behavior.emotion

            behavior = dataclasses.replace(
                behavior,
                instruction=behavior.instruction.replace(
                    "{pergunta}",
                    item["question"]
                ),
                templates=[item["question"]],
                variants={}
            )

        if behavior.cost == COST_LLM:

            try:

                reply = await asyncio.wait_for(
                    self._llm(behavior),
                    timeout=float(self.cfg["llm_timeout_seconds"])
                )

            except asyncio.CancelledError:
                raise

            except Exception as error:

                logger.warning(
                    f"Comportamento {behavior.id}: LLM falhou ({error}); "
                    f"usando fala de reserva"
                )

                reply = None

            if reply:

                return (
                    str(reply),
                    getattr(reply, "emotion", None) or behavior.emotion
                )

        source = behavior
        values = {}

        if behavior.conditions.get("known_person") and self._greet_item:

            # F4 R2: falas pela intimidade (variants por faixa) e o nome.
            item = self._greet_item
            values["nome"] = item.get("name") or ""

            source = Behavior(
                id=behavior.id,
                templates=list(
                    behavior.variants.get(item.get("key"))
                    or behavior.templates
                )
            )

        elif behavior.variants:

            # Auto-percepção (F3.10): falas da chave do momento.
            try:
                key = self._perception_source().perception_key()

            except Exception:
                key = None

            self._perception_key = key

            source = Behavior(
                id=behavior.id,
                templates=list(behavior.variants.get(key) or ())
            )

        template = pick_template(
            source,
            self.last_template.get(behavior.id),
            self.rng
        )

        if template is None:
            return None, behavior.emotion

        self.last_template[behavior.id] = template

        if behavior.conditions.get("curiosity"):
            return template, behavior.emotion

        return (
            render(
                template,
                {
                    "saudacao": greeting(ctx.hour),
                    "temp": (
                        f"{round(ctx.temp)}"
                        if ctx.temp is not None
                        else ""
                    ),
                    "cpu": (
                        f"{round(ctx.cpu)}"
                        if ctx.cpu is not None
                        else ""
                    ),
                    **values,
                }
            ),
            behavior.emotion
        )

    async def _generate_llm(
        self,
        behavior: Behavior
    ):

        from cosmo.cognition.response.response_generator import (
            response_generator
        )

        return await response_generator.generate_spontaneous(
            behavior.instruction,
            purpose=str(self.cfg["llm_purpose"]),
            max_tokens=int(self.cfg["llm_max_tokens"])
        )

    def _speak(
        self,
        behavior: Behavior,
        text: str,
        emotion: str
    ) -> None:

        """
        Fala pelo TTSPipeline, como uma resposta. Com follow_up, abre
        uma sessão de conversa ("behavior") para a janela de
        continuação deixar a pessoa responder sem a wake word.
        """

        from cosmo.audio.tts.tts_pipeline import (
            tts_pipeline
        )

        from cosmo.cognition.conversation.conversation_manager import (
            conversation_manager
        )

        from cosmo.cognition.conversation.conversation_session import (
            conversation_session
        )

        from cosmo.cognition.conversation.follow_up import (
            follow_up_manager
        )

        from cosmo.core.runtime.async_runtime import (
            async_runtime
        )

        follow = (
            behavior.follow_up
            and conversation_session.follow_up_enabled
        )

        if follow:

            session = conversation_session.start("behavior")

            # A personalidade evolutiva mede se responderam (F3.10).
            session.behavior_id = behavior.id

            conversation_session.record_turn(
                "",
                text
            )

        # A resposta da pessoa chega ao LLM com o que ele disse antes.
        conversation_manager.add_assistant_message(
            text,
            spontaneous=True
        )

        # Já fecha a porta para a wake word (ela só escuta em idle).
        runtime_state.set_speaking(text)

        self._speech_task = async_runtime.spawn(
            tts_pipeline.speak_response(
                text,
                follow_up=follow_up_manager if follow else None,
                emotion=emotion
            ),
            name="BehaviorSpeech"
        )

        self._speech_task.add_done_callback(
            self._speech_done
        )

    def _speech_done(
        self,
        task
    ) -> None:

        if task.cancelled():

            # Cancelada antes de o TTSPipeline assumir o modo: não
            # deixa preso em speaking (a wake word só escuta em idle).
            if runtime_state.mode == runtime_state.SPEAKING:
                runtime_state.set_idle()

            return

        error = task.exception()

        if error is not None:

            logger.warning(
                f"BehaviorEngine: fala espontânea falhou: {error}"
            )

            if runtime_state.mode == runtime_state.SPEAKING:
                runtime_state.set_idle()

    # ---------------------------------------------------------
    # Rosto e sistema
    # ---------------------------------------------------------

    def current_mood(self) -> str | None:

        if self.drives.get(ENERGY) < float(self.cfg["sleepy_energy_below"]):
            return MOOD_SLEEPY

        if self.drives.get(BOREDOM) > float(self.cfg["bored_boredom_above"]):
            return MOOD_BORED

        return None

    def _update_mood(self) -> None:

        mood = self.current_mood()

        now = self.clock()

        if mood == self.mood and (
            self._mood_sent_at is not None
            and now - self._mood_sent_at
            < float(self.cfg["mood_resend_seconds"])
        ):
            return

        self.mood = mood
        self._mood_sent_at = now

        try:

            from cosmo.interfaces.face.face_controller import (
                face_controller
            )

            face_controller.set_mood(mood)

        except Exception as error:

            logger.debug(
                f"Rosto: humor não enviado: {error}"
            )

    def _sysinfo_cached(
        self,
        now: float
    ) -> tuple:

        if (
            self._sysinfo_at is None
            or now - self._sysinfo_at
            >= float(self.cfg["sysinfo_interval_seconds"])
        ):

            self._sysinfo_at = now

            try:
                self._sysinfo_cache = tuple(self._sysinfo())

            except Exception:
                self._sysinfo_cache = (None, None)

        return self._sysinfo_cache

    @staticmethod
    def _read_sysinfo() -> tuple:

        """(carga de 1 min em % dos núcleos, temperatura °C)."""

        cpu = None

        try:
            cpu = os.getloadavg()[0] / (os.cpu_count() or 1) * 100.0

        except OSError:
            pass

        temp = None

        try:

            from cosmo.core.system.system_monitor import (
                system_monitor
            )

            temp = system_monitor._get_temperature()

        except Exception:
            pass

        return cpu, temp

    # ---------------------------------------------------------
    # WebUI
    # ---------------------------------------------------------

    def snapshot(self) -> dict:

        now = self.clock()

        return {
            "enabled": self.enabled,
            "drives": self.drives.snapshot(),
            "mood": self.mood,
            "presence": (
                "unknown"
                if self.present is None
                else ("present" if self.present else "absent")
            ),
            "paused": now < self.paused_until,
            "paused_minutes_left": (
                round((self.paused_until - now) / 60.0, 1)
                if now < self.paused_until
                else 0
            ),
            "quiet_hours": list(self.cfg["quiet_hours"]),
            "quiet_now": self.is_quiet_time(),
            "spoken_last_hour": self.spoken_last_hour(now),
            "max_per_hour": self.max_per_hour,
            "last_behavior": self.last_behavior_id,
            "last_behavior_at": self.last_behavior_at,
            "last_text": self.last_text,
            "blocked_by": self.last_block,
            "catalog_size": len(self.catalog),
        }


behavior_engine = BehaviorEngine()
