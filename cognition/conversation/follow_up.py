"""
Janela de continuação (F3.1).

Depois de falar uma resposta da conversa, o Cosmo continua ouvindo por
conversation.follow_up_seconds SEM exigir a wake word (e sem falar
"Oi?"). Com fala, segue o pipeline normal (STT -> LLM -> fala) e, ao
terminar, abre nova janela; sem fala, a conversa termina e volta ao
idle (wake word ativa).

Quem decide se a janela abre é should_open_window(), chamado pelo
TTSPipeline no fim da fala: não abre sem sessão ativa, depois de uma
despedida, de um comando de desligar/reiniciar ou ao bater um limite.

prepare_turn() trata o texto do turno antes do LLM: remove a wake word
dita no início dentro da janela e reconhece as frases de encerramento.
"""

import asyncio
import re

from dataclasses import (
    dataclass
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

from cosmo.core.runtime.system_control import (
    system_control
)

from cosmo.audio.capture.audio_capture_manager import (
    audio_capture_manager
)

from cosmo.audio.tts.tts_phrases import (
    WAKEWORD_ACK
)

from cosmo.ai.llm.offline_responses import (
    INTENT_FAREWELL,
    INTENT_NOT_UNDERSTOOD,
    INTENT_THANKS,
    OfflineResponder,
    detect_intent
)

from cosmo.cognition.conversation.conversation_session import (
    REASON_CANCELLED,
    REASON_CAPTURE_ERROR,
    REASON_END_PHRASE,
    REASON_NO_SPEECH,
    REASON_QUIET,
    REASON_RESTART,
    REASON_SHUTDOWN,
    REASON_TTS_ERROR,
    conversation_session
)

from cosmo.cognition.conversation.end_phrases import (
    KIND_FAREWELL,
    KIND_QUIET,
    end_phrase_matcher,
    normalize
)


# Respostas curtas que, como frase inteira, são resposta de verdade
# (a uma pergunta do Cosmo), não ruído: vão para o LLM.
SHORT_REPLIES = frozenset({
    "e", "ah e", "ta", "ah ta", "sim", "nao", "uhum", "aham",
})

# Folga do wait_for da captura além da janela + gravação máxima.
CAPTURE_TIMEOUT_MARGIN_SECONDS = 5.0

ACTION_LLM = "llm"
ACTION_ACK = "ack"
ACTION_FAREWELL = "farewell"
ACTION_QUIET = "quiet"


@dataclass(slots=True)
class TurnPlan:

    # ACTION_LLM: segue o fluxo normal com `text`.
    # ACTION_ACK / ACTION_FAREWELL: fala `reply` sem chamar o LLM.
    # ACTION_QUIET: encerra calado.
    action: str

    text: str

    reply: str = ""

    # A pessoa chamou o Cosmo nesta fala (wake word antes do turno ou
    # "cosmo" dito na frase da janela). Sem isso, comandos que apagam
    # ou desligam viram conversa normal.
    addressed: bool = True


def _wake_words() -> set[str]:

    words = config.get(
        "wakeword",
        "words",
        default=None
    ) or ("cosmo", "cosmos", "cosme")

    return {
        normalize(word)
        for word in words
        if normalize(word)
    }


class FollowUpManager:

    def __init__(
        self,
        sessions=conversation_session,
        capture_manager=audio_capture_manager
    ):

        self.sessions = sessions

        self.capture_manager = capture_manager

        self.wake_words = _wake_words()

        self.end_phrases = end_phrase_matcher

        self.responder = OfflineResponder()

    @property
    def enabled(self) -> bool:

        return self.sessions.follow_up_enabled

    # ---------------------------------------------------------
    # Fim da fala: abre a janela?
    # ---------------------------------------------------------

    def should_open_window(
        self
    ) -> bool:

        session = self.sessions.current

        if not self.enabled or session is None:
            return False

        if session.closing_reason:
            return False

        if (
            system_control.pending_action == "shutdown"
            or system_control.shutdown_requested
        ):

            self.sessions.request_end(
                REASON_SHUTDOWN
            )

            return False

        if (
            system_control.pending_action == "restart"
            or system_control.restart_requested
        ):

            self.sessions.request_end(
                REASON_RESTART
            )

            return False

        limit = self.sessions.limit_reason()

        if limit:

            logger.info(
                f"Conversa {session.id}: limite atingido ({limit}); "
                f"sem nova janela"
            )

            self.sessions.request_end(
                limit
            )

            return False

        return True

    def note_speech_failed(
        self
    ) -> None:

        self.sessions.request_end(
            REASON_TTS_ERROR
        )

    # ---------------------------------------------------------
    # A janela
    # ---------------------------------------------------------

    async def run_window(
        self
    ) -> None:

        """
        Captura sem wake word. Sempre termina em transcribing (houve
        fala: o STT segue pelo AUDIO_CAPTURED) ou em idle.
        """

        session = self.sessions.current

        seconds = self.sessions.follow_up_seconds

        try:

            if session is None:

                runtime_state.set_idle()

                return

            if runtime_state.mode != runtime_state.FOLLOW_UP:

                runtime_state.set_follow_up(
                    seconds
                )

            session.windows += 1

            # Se houver fala, o turno é desta janela (antes da
            # captura: o STT pode andar antes de o capture() voltar).
            session.follow_up_turn = True

            logger.info(
                f"Janela de continuação aberta: {seconds:g}s sem wake "
                f"word (conversa {session.id}, turno {session.turns + 1})"
            )

            result = await asyncio.wait_for(
                self.capture_manager.capture(
                    no_speech_timeout_seconds=seconds,
                    ignore_start_seconds=(
                        self.sessions.follow_up_ignore_start_seconds
                    ),
                    # Sem pré-roll: seria o fim da própria fala.
                    preroll_seconds=0.0
                ),
                timeout=(
                    seconds
                    + float(self.capture_manager.max_record_seconds or 30)
                    + CAPTURE_TIMEOUT_MARGIN_SECONDS
                )
            )

            if not result.speech_detected:

                logger.info(
                    f"Janela de continuação terminou sem fala "
                    f"({result.stop_reason}); voltando ao idle"
                )

                self.sessions.end(
                    REASON_NO_SPEECH
                )

                runtime_state.set_idle()

                return

            # Mesma transição única do fluxo da wake word.
            if runtime_state.mode == runtime_state.FOLLOW_UP:

                runtime_state.set_transcribing()

        except asyncio.CancelledError:

            self.sessions.end(
                REASON_CANCELLED
            )

            runtime_state.set_idle()

            raise

        except Exception as error:

            if isinstance(error, (asyncio.TimeoutError, TimeoutError)):

                logger.warning(
                    "Timeout na captura da janela de continuação"
                )

            else:

                logger.exception(
                    f"Erro na janela de continuação: {error}"
                )

            self.sessions.end(
                REASON_CAPTURE_ERROR
            )

            runtime_state.set_idle()

    # ---------------------------------------------------------
    # Texto do turno
    # ---------------------------------------------------------

    def is_noise_transcript(
        self,
        text: str
    ) -> bool:

        """
        Só interjeições ("hum", "a"): ruído/TV, não uma pergunta.
        "é", "tá", "sim", "não", "uhum" sozinhos são resposta.
        """

        if normalize(text) in SHORT_REPLIES:
            return False

        return detect_intent(text) == INTENT_NOT_UNDERSTOOD

    def strip_wake_word(
        self,
        text: str
    ) -> str:

        """'cosmo, que horas são' -> 'que horas são'."""

        words = (text or "").split()

        while words and normalize(words[0]) in self.wake_words:
            words.pop(0)

        return re.sub(
            r"^[\s,.;:!?-]+",
            "",
            " ".join(words)
        ).strip()

    def prepare_turn(
        self,
        text: str
    ) -> TurnPlan:

        text = (text or "").strip()

        session = self.sessions.current

        if not self.enabled or session is None:
            return TurnPlan(ACTION_LLM, text)

        addressed = True

        if session.follow_up_turn:

            # Sem wake word na janela: só vale como "chamado" se a
            # fala trouxer o nome.
            addressed = bool(
                self.wake_words & set(normalize(text).split())
            )

            stripped = self.strip_wake_word(text)

            if not stripped:

                # Só chamou o nome de novo: "Oi?" e nova janela.
                return TurnPlan(ACTION_ACK, text, WAKEWORD_ACK, addressed)

            if stripped != text:

                logger.info(
                    "Wake word removida do início da transcrição"
                )

            text = stripped

        kind = self.end_phrases.match(text)

        if kind == KIND_QUIET:

            return TurnPlan(ACTION_QUIET, text, "", addressed)

        if kind == KIND_FAREWELL:

            intent = (
                INTENT_THANKS
                if self.end_phrases.is_thanks(text)
                else INTENT_FAREWELL
            )

            return TurnPlan(
                ACTION_FAREWELL,
                text,
                self.responder.pick(intent),
                addressed
            )

        return TurnPlan(ACTION_LLM, text, "", addressed)

    def close_with(
        self,
        plan: TurnPlan
    ) -> None:

        """Registra o turno de encerramento e marca o motivo."""

        self.sessions.record_turn(
            plan.text,
            plan.reply
        )

        self.sessions.request_end(
            REASON_QUIET
            if plan.action == ACTION_QUIET
            else REASON_END_PHRASE
        )

        logger.info(
            f"Frase de encerramento ({plan.action}): "
            f"{'sem fala' if plan.action == ACTION_QUIET else 'despedida sem LLM'}"
        )


follow_up_manager = FollowUpManager()
