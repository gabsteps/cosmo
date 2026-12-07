"""
Latência por etapa (F5.9), só para observabilidade (WebUI): nada aqui
muda o fluxo. Cada etapa guarda a última medida e as últimas WINDOW
(média móvel).

- stt: transcrição (stt_manager, Groq ou Vosk);
- llm_first_token: do início da resposta (inclui montar o prompt) até o
  1º trecho de texto do LLM (streaming);
- llm_total: do início da resposta até o LLM terminar (conversation_pipeline);
- tts_first_audio: do início da fala (TTS_STARTED) até o 1º áudio tocar.
"""

import threading
import time
from collections import deque


WINDOW = 20

STAGES = ("stt", "llm_first_token", "llm_total", "tts_first_audio")

LABELS = {
    "stt": "Transcrição",
    "llm_first_token": "LLM 1º trecho",
    "llm_total": "LLM total",
    "tts_first_audio": "Fala 1º áudio",
}


class LatencyTracker:
    def __init__(self, window: int = WINDOW, clock=time.perf_counter):

        self.window = window
        self.clock = clock
        self._lock = threading.Lock()
        self._samples = {stage: deque(maxlen=window) for stage in STAGES}
        self._last_at = {stage: None for stage in STAGES}
        self._marks: dict[str, float] = {}

    def record(self, stage: str, seconds: float | None) -> None:

        if seconds is None or seconds < 0:
            return

        with self._lock:
            samples = self._samples.setdefault(stage, deque(maxlen=self.window))
            samples.append(float(seconds))
            self._last_at[stage] = time.time()

    # Etapa que começa num lugar e termina em outro (TTS).
    def mark(self, name: str) -> None:

        with self._lock:
            self._marks[name] = self.clock()

    def clear_mark(self, name: str) -> None:

        with self._lock:
            self._marks.pop(name, None)

    def finish(self, stage: str, mark_name: str) -> None:
        """Mede desde mark(mark_name) e consome a marca (só a 1ª vez)."""

        with self._lock:
            started = self._marks.pop(mark_name, None)

        if started is not None:
            self.record(stage, self.clock() - started)

    def snapshot(self) -> dict:

        with self._lock:
            stages = {}

            for stage, samples in self._samples.items():
                values = list(samples)

                stages[stage] = {
                    "label": LABELS.get(stage, stage),
                    "last_ms": round(values[-1] * 1000) if values else None,
                    "avg_ms": (
                        round(sum(values) / len(values) * 1000) if values else None
                    ),
                    "count": len(values),
                    "last_at": self._last_at.get(stage),
                }

        return {"window": self.window, "stages": stages}


latency_tracker = LatencyTracker()
