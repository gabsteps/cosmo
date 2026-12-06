"""
Sessão de conversa (F3.1).

Começa na wake word e termina quando:
- a janela de continuação expira sem fala ("no_speech");
- o usuário diz uma frase de encerramento ("end_phrase" / "quiet");
- bate um limite de segurança ("max_turns" / "max_session_seconds");
- um comando local de desligar/reiniciar é atendido;
- ou o modo volta a idle por qualquer outro caminho (erro, STT vazio,
  cancelamento): o RuntimeState avisa toda volta a idle, então nenhuma
  sessão fica aberta.

No fim emite CONVERSATION_ENDED só com metadados (o evento é persistido
no SQLite) e loga um resumo INFO. Os textos da sessão ficam em memória
e só são entregues aos consumidores internos (add_ended_listener), como
a personalidade evolutiva (F3.10).
"""

import asyncio
import sys
import time
import uuid

from dataclasses import (
    dataclass,
    field
)

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.core.runtime.runtime_state import (
    runtime_state
)


# Motivos de encerramento.
REASON_NO_SPEECH = "no_speech"
REASON_EMPTY_TRANSCRIPT = "empty_transcript"
REASON_END_PHRASE = "end_phrase"
REASON_QUIET = "quiet"
REASON_MAX_TURNS = "max_turns"
REASON_MAX_SECONDS = "max_session_seconds"
REASON_SHUTDOWN = "shutdown"
REASON_RESTART = "restart"
REASON_STT_ERROR = "stt_error"
REASON_TTS_ERROR = "tts_error"
REASON_CAPTURE_ERROR = "capture_error"
REASON_CANCELLED = "cancelled"
# Janela desligada (follow_up_enabled: false): sessão de um turno.
REASON_SINGLE_TURN = "single_turn"
# Voltou a idle por um caminho sem motivo explícito.
REASON_INTERRUPTED = "interrupted"


def _setting(
    key: str,
    default
):

    value = config.get(
        "conversation",
        key,
        default=default
    )

    return default if value is None else value


@dataclass
class ConversationSession:

    id: str

    started_at: float

    trigger: str = "wakeword"

    # [{"user": ..., "cosmo": ..., "at": ...}]
    exchanges: list = field(
        default_factory=list
    )

    # Motivo já decidido (despedida, desligar, limite): a próxima
    # fala não abre janela e a sessão termina com este motivo.
    closing_reason: str | None = None

    # O turno em andamento veio de uma janela de continuação.
    follow_up_turn: bool = False

    windows: int = 0

    # Sessão aberta por uma fala espontânea: qual comportamento (F3.10).
    behavior_id: str | None = None

    @property
    def turns(self) -> int:

        return len(
            self.exchanges
        )

    def elapsed(self) -> float:

        return time.time() - self.started_at


class ConversationSessionManager:

    def __init__(
        self
    ):

        self.follow_up_enabled = (
            _setting("follow_up_enabled", True)
            is True
        )

        self.follow_up_seconds = float(
            _setting("follow_up_seconds", 7.0)
        )

        self.follow_up_ignore_start_seconds = float(
            _setting("follow_up_ignore_start_seconds", 0.5)
        )

        self.max_turns = int(
            _setting("max_turns", 20)
        )

        self.max_session_seconds = float(
            _setting("max_session_seconds", 600.0)
        )

        self.current: ConversationSession | None = None

        # Último payload de CONVERSATION_ENDED (diagnóstico/testes).
        self.last_ended: dict | None = None

        self.sessions_ended = 0

        # callback(metadados, exchanges): ver add_ended_listener.
        self._ended_listeners = []

        runtime_state.add_idle_listener(
            self._on_runtime_idle
        )

    # ---------------------------------------------------------
    # Ciclo de vida
    # ---------------------------------------------------------

    @property
    def active(self) -> bool:

        return self.current is not None

    def start(
        self,
        trigger: str = "wakeword"
    ) -> ConversationSession:

        if self.current is not None:

            self.end(
                REASON_INTERRUPTED
            )

        self.current = ConversationSession(
            id=uuid.uuid4().hex[:12],
            started_at=time.time(),
            trigger=trigger
        )

        logger.info(
            f"Conversa {self.current.id} iniciada ({trigger})"
        )

        return self.current

    def record_turn(
        self,
        user_text: str,
        cosmo_text: str
    ) -> None:

        session = self.current

        if session is None:
            return

        session.exchanges.append(
            {
                "user": (user_text or "").strip(),
                "cosmo": (cosmo_text or "").strip(),
                "at": time.time(),
            }
        )

        session.follow_up_turn = False

    def request_end(
        self,
        reason: str
    ) -> None:

        """A sessão acaba depois da fala em curso (sem nova janela)."""

        session = self.current

        if session is not None and not session.closing_reason:

            session.closing_reason = reason

    def limit_reason(
        self
    ) -> str | None:

        session = self.current

        if session is None:
            return None

        if (
            self.max_turns > 0
            and session.turns >= self.max_turns
        ):
            return REASON_MAX_TURNS

        if (
            self.max_session_seconds > 0
            and session.elapsed() >= self.max_session_seconds
        ):
            return REASON_MAX_SECONDS

        return None

    def in_follow_up_turn(
        self
    ) -> bool:

        return (
            self.follow_up_enabled
            and self.current is not None
            and self.current.follow_up_turn
        )

    def end(
        self,
        reason: str | None = None
    ) -> dict | None:

        """
        Encerra a sessão atual (se houver) e emite CONVERSATION_ENDED.
        Um motivo já decidido (request_end) prevalece.
        """

        session = self.current

        if session is None:
            return None

        self.current = None

        ended_at = time.time()

        final_reason = (
            session.closing_reason
            or reason
            or REASON_INTERRUPTED
        )

        payload = {
            "session_id": session.id,
            "started_at": session.started_at,
            "ended_at": ended_at,
            "duration_seconds": round(
                ended_at - session.started_at,
                2
            ),
            "turns": session.turns,
            "reason": final_reason,
            "trigger": session.trigger,
            "windows": session.windows,
        }

        if session.behavior_id:
            payload["behavior"] = session.behavior_id

        # Os textos NÃO vão no evento (que é persistido no SQLite):
        # só os consumidores internos registrados recebem, em memória.
        exchanges = [
            {
                "user": exchange["user"],
                "cosmo": exchange["cosmo"],
            }
            for exchange in session.exchanges
        ]

        self.last_ended = payload

        self.sessions_ended += 1

        logger.info(
            f"Conversa {session.id} encerrada: motivo={final_reason}, "
            f"turnos={session.turns}, janelas={session.windows}, "
            f"duração={payload['duration_seconds']:.1f}s"
        )

        for callback in tuple(self._ended_listeners):

            try:
                callback(
                    dict(payload),
                    [dict(exchange) for exchange in exchanges]
                )

            except Exception as error:
                logger.warning(
                    f"Consumidor do fim da conversa falhou: {error}"
                )

        self._emit_ended(
            payload
        )

        return payload

    def add_ended_listener(
        self,
        callback
    ) -> None:

        """
        Consumidor interno (ex.: personalidade evolutiva, F3.10):
        callback(metadados, exchanges) chamado no fim de cada sessão,
        com os textos [{"user", "cosmo"}] só em memória.
        """

        if callback not in self._ended_listeners:
            self._ended_listeners.append(
                callback
            )

    def remove_ended_listener(
        self,
        callback
    ) -> None:

        if callback in self._ended_listeners:
            self._ended_listeners.remove(
                callback
            )

    # ---------------------------------------------------------
    # Internos
    # ---------------------------------------------------------

    def _on_runtime_idle(
        self
    ) -> None:

        if self.current is None:
            return

        self.end(
            REASON_INTERRUPTED
            if self.follow_up_enabled
            else REASON_SINGLE_TURN
        )

    def _emit_ended(
        self,
        payload: dict
    ) -> None:

        try:
            asyncio.get_running_loop()

        except RuntimeError:

            # Fora do loop (ex.: teste síncrono): só o log.
            return

        # Desligando: não cria task nova (o runtime já está cancelando
        # as dele). Sem importar o bootstrap se ele não foi carregado.
        bootstrap_module = sys.modules.get(
            "cosmo.core.bootstrap.bootstrap"
        )

        try:

            if bootstrap_module.bootstrap.is_shutdown_requested():
                return

        except Exception:
            pass

        from cosmo.core.events.async_event_bus import (
            async_event_bus
        )

        from cosmo.core.events.event_types import (
            CONVERSATION_ENDED
        )

        from cosmo.core.runtime.async_runtime import (
            async_runtime
        )

        async_runtime.spawn(
            async_event_bus.emit(
                CONVERSATION_ENDED,
                payload,
                priority=async_event_bus.PRIORITY_BACKGROUND
            ),
            name="ConversationEnded"
        )

    def snapshot(
        self
    ) -> dict:

        session = self.current

        return {
            "follow_up_enabled": self.follow_up_enabled,
            "active": session is not None,
            "session_id": session.id if session else None,
            "turns": session.turns if session else 0,
            "windows": session.windows if session else 0,
            "elapsed_seconds": (
                round(session.elapsed(), 1)
                if session
                else None
            ),
            "sessions_ended": self.sessions_ended,
            "last_reason": (
                self.last_ended.get("reason")
                if self.last_ended
                else None
            ),
        }


conversation_session = ConversationSessionManager()
