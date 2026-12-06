"""
Histórico curto da conversa (RAM), enviado ao LLM a cada turno.

F1.7: o histórico expira por tempo. Assunto de horas atrás não entra
como se fosse atual: get_history() só devolve as mensagens dos últimos
history_max_age_seconds (se a última troca é mais velha que isso, o
histórico inteiro some). Cada mensagem entra truncada em
history_max_chars (corte na palavra + "…").
"""

import time

from collections import deque

from cosmo.core.config.settings_manager import config


DEFAULT_MAX_MESSAGES = 6
DEFAULT_MAX_AGE_SECONDS = 300
DEFAULT_MAX_CHARS = 300


def truncate_words(text: str, max_chars: int) -> str:

    """Corta em max_chars na última palavra inteira e põe "…"."""

    text = (text or "").strip()

    if max_chars <= 0 or len(text) <= max_chars:
        return text

    cut = text[:max_chars]
    space = cut.rfind(" ")

    if space > 0:
        cut = cut[:space]

    return cut.rstrip(" ,;:.!?-") + "…"


def _setting(key: str, default):

    try:
        value = config.get("conversation", key, default=default)
        return type(default)(value)

    except (TypeError, ValueError):
        return default


class ConversationManager:

    def __init__(
        self,
        max_messages: int | None = None,
        max_age_seconds: float | None = None,
        max_chars: int | None = None,
        clock=time.time
    ):

        if max_messages is None:
            max_messages = _setting(
                "history_max_messages", DEFAULT_MAX_MESSAGES
            )

        if max_age_seconds is None:
            max_age_seconds = _setting(
                "history_max_age_seconds", DEFAULT_MAX_AGE_SECONDS
            )

        if max_chars is None:
            max_chars = _setting(
                "history_max_chars", DEFAULT_MAX_CHARS
            )

        self.max_messages = max(1, int(max_messages))
        self.max_age_seconds = float(max_age_seconds)
        self.max_chars = int(max_chars)
        self.clock = clock

        self.history = deque(
            maxlen=self.max_messages
        )

    def _append(
        self,
        role: str,
        text: str,
        spontaneous: bool = False
    ) -> None:

        text = (text or "").strip()

        if not text:
            return

        message = {
            "role": role,
            "content": text,
            "at": self.clock()
        }

        if spontaneous:
            message["spontaneous"] = True

        self.history.append(
            message
        )

    def add_user_message(
        self,
        text: str
    ) -> None:

        self._append("user", text)

    def add_assistant_message(
        self,
        text: str,
        spontaneous: bool = False
    ) -> None:

        """spontaneous: fala por iniciativa própria (F2.1), sem pergunta."""

        self._append("assistant", text, spontaneous)

    def get_history(
        self
    ) -> list[dict[str, str]]:

        """Mensagens dentro da janela de tempo, truncadas."""

        now = self.clock()

        recent = [
            message
            for message in self.history
            if self.max_age_seconds <= 0
            or now - message["at"] <= self.max_age_seconds
        ]

        # Não começa com resposta solta (a fala que a motivou expirou).
        # A fala espontânea (F2.1) não respondia nada: fica.
        while (
            recent
            and recent[0]["role"] == "assistant"
            and not recent[0].get("spontaneous")
        ):
            recent.pop(0)

        return [
            {
                "role": message["role"],
                "content": truncate_words(
                    message["content"],
                    self.max_chars
                )
            }
            for message in recent
        ]

    def seconds_since_last(
        self
    ) -> float | None:

        """Segundos desde a última mensagem (None sem histórico)."""

        if not self.history:
            return None

        return max(0.0, self.clock() - self.history[-1]["at"])

    def clear(
        self
    ) -> None:

        self.history.clear()

    def size(
        self
    ) -> int:

        return len(
            self.history
        )


conversation_manager = ConversationManager()
