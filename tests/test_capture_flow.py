"""
Fluxo ponta a ponta sem hardware e sem som:
wake word -> captura -> (sem fala | transcript vazio | erro no STT)
-> o modo volta a idle e a wake word volta a se inscrever.

O TTS e o STT são trocados por falsos (nada toca no alto-falante).
O caso "erro no STT" gera um log ERROR esperado.
"""

import asyncio
import collections
import time

from cosmo.audio.input.microphone_stream import (
    MicrophoneStream
)

from cosmo.audio.tts.tts_manager import (
    tts_manager
)

from cosmo.audio.tts.tts_pipeline import (
    tts_pipeline
)

from cosmo.audio.stt.stt_engine import (
    stt_engine
)

from cosmo.audio.capture.audio_capture_manager import (
    audio_capture_manager
)

from cosmo.audio.wakeword.wakeword_manager import (
    wakeword_manager
)

from cosmo.core.events.async_event_bus import (
    async_event_bus
)

from cosmo.core.events.listeners import (
    wakeword_listener,
    stt_listener,
    transcript_listener
)

from cosmo.core.runtime.runtime_state import (
    runtime_state
)

from cosmo.cognition.conversation.conversation_session import (
    conversation_session
)

from cosmo.tests.test_microphone_stream import (
    CHUNK_SIZE,
    SAMPLE_RATE,
    FakePyAudio,
    LogCapture
)

from cosmo.tests.test_audio_capture import (
    loud,
    silence
)


class LiveStream:

    """
    Stream falso contínuo (~5ms por chunk): silêncio, ou o roteiro
    carregado quando a captura se inscreve.
    """

    def __init__(
        self
    ):

        self.script = collections.deque()
        self.index = 0

    def read(
        self,
        chunk_size,
        exception_on_overflow=False
    ):

        time.sleep(
            0.005
        )

        self.index += 1

        try:

            builder = self.script.popleft()

        except IndexError:

            builder = silence

        return builder(
            self.index % 30000
        )

    def stop_stream(
        self
    ):
        pass

    def close(
        self
    ):
        pass


spoken = []

transcribe_calls = []


async def fake_speak(
    text,
    *args,
    **kwargs
):

    # Nada toca: só registra o texto.
    spoken.append(
        text
    )

    await asyncio.sleep(
        0.01
    )


async def wait_until(
    condition,
    timeout: float
) -> bool:

    deadline = time.perf_counter() + timeout

    while time.perf_counter() < deadline:

        if condition():
            return True

        await asyncio.sleep(
            0.02
        )

    return condition()


async def run_case(
    name: str,
    stream: LiveStream,
    script: list,
    transcribe
) -> None:

    print(
        f"\n[TEST] {name}"
    )

    spoken.clear()

    transcribe_calls.clear()

    stt_engine.transcribe = transcribe

    previous_subscription = wakeword_manager._subscription

    if previous_subscription is None:
        raise AssertionError(
            "Wake word deveria estar inscrita antes do caso"
        )

    # O roteiro entra quando a captura se inscrever.
    stream.pending_script = script

    await wakeword_listener.on_wake_word_detected(
        {
            "word": "cosmo"
        }
    )

    left_idle = await wait_until(
        lambda: runtime_state.mode != "idle",
        timeout=2
    )

    back = await wait_until(
        lambda: (
            runtime_state.mode == "idle"
            and wakeword_manager._subscription is not None
            and wakeword_manager._subscription is not previous_subscription
            and (
                wakeword_listener._wakeword_flow_task is None
                or wakeword_listener._wakeword_flow_task.done()
            )
        ),
        timeout=15
    )

    result = audio_capture_manager.last_result

    print(
        f"[TEST] saiu de idle={left_idle}; voltou a idle e "
        f"reinscreveu={back}; captura='{result.stop_reason}' "
        f"({result.recorded_chunks} chunks); STT chamado="
        f"{len(transcribe_calls)}x; falas={spoken}"
    )

    if not (left_idle and back):
        raise AssertionError(
            f"{name}: modo={runtime_state.mode}, wake word "
            f"inscrita={wakeword_manager._subscription is not None}"
        )

    # Deixa passar o cooldown curto do TTS antes do próximo caso.
    await asyncio.sleep(
        0.3
    )

    return result


async def main():

    tts_manager.speak = fake_speak

    tts_pipeline.post_tts_cooldown = 0.1

    # Fluxo de uma pergunta por wake word (janela de continuação
    # desligada = comportamento de antes). Com a janela ligada, o
    # "Fala de novo?" abre a janela: ver test_follow_up_flow.
    conversation_session.follow_up_enabled = False

    stream = LiveStream()

    stream.pending_script = []

    service = MicrophoneStream(
        pyaudio_factory=lambda: FakePyAudio(stream=stream)
    )

    service.sample_rate = SAMPLE_RATE
    service.chunk_size = CHUNK_SIZE
    service.channels = 1
    service.chunk_seconds = CHUNK_SIZE / SAMPLE_RATE
    service.warmup_discard_seconds = 0.0
    service.warmup_max_extra_seconds = 0.0

    original_subscribe = service.subscribe

    def subscribe(
        name,
        *args,
        **kwargs
    ):

        subscription = original_subscribe(
            name,
            *args,
            **kwargs
        )

        if name == "capture":

            stream.script.extend(
                stream.pending_script
            )

        return subscription

    service.subscribe = subscribe

    audio_capture_manager.microphone = service

    wakeword_manager.microphone = service

    runtime_state.set_idle()

    tasks = [
        asyncio.create_task(async_event_bus.start()),
        asyncio.create_task(service.start()),
        asyncio.create_task(wakeword_manager.start()),
    ]

    try:

        if not await wait_until(
            lambda: (
                service.ready
                and wakeword_manager._subscription is not None
            ),
            timeout=10
        ):
            raise AssertionError(
                "Microfone/wake word não ficaram prontos"
            )

        # 1) Falso positivo + silêncio: sem STT, sem fala, idle.
        async def never_called(
            file_path
        ):

            transcribe_calls.append(
                file_path
            )

            return "não deveria ser chamado"

        result = await run_case(
            "Sem fala: volta a idle sem STT e sem falar",
            stream,
            [],
            never_called
        )

        if (
            result.stop_reason != "nenhuma fala"
            or result.recorded_chunks - result.preroll_chunks != 47
            or transcribe_calls
            or len(spoken) != 1
        ):
            raise AssertionError(
                "Sem fala: deveria parar em 47 chunks (6s), sem STT "
                "e só com o 'Oi?'"
            )

        # 2) Fala detectada, mas o STT não reconhece nada.
        async def empty_transcript(
            file_path
        ):

            transcribe_calls.append(
                file_path
            )

            return ""

        with LogCapture() as logs:

            result = await run_case(
                "Transcript vazio: fala o stt_empty e volta a idle",
                stream,
                [silence] * 3 + [loud] * 8,
                empty_transcript
            )

        if (
            result.stop_reason != "silêncio"
            or len(transcribe_calls) != 1
            or len(spoken) != 2
        ):
            raise AssertionError(
                "Transcript vazio: deveria transcrever 1x e falar "
                "o stt_empty"
            )

        transitions = logs.messages(
            "-> transcribing"
        )

        print(
            f"[TEST] transições para transcribing: {transitions}"
        )

        if (
            len(transitions) != 1
            or "listening -> transcribing" not in transitions[0]
        ):
            raise AssertionError(
                "Deveria haver uma única transição listening -> "
                "transcribing"
            )

        if not logs.messages("Captura encerrada por silêncio: "):
            raise AssertionError(
                "Faltou o log de fim da captura"
            )

        # 3) Exceção no STT (gera log ERROR esperado).
        async def failing_transcribe(
            file_path
        ):

            transcribe_calls.append(
                file_path
            )

            raise RuntimeError(
                "STT falhou (simulado)"
            )

        result = await run_case(
            "Exceção no STT: volta a idle (log ERROR esperado)",
            stream,
            [silence] * 3 + [loud] * 8,
            failing_transcribe
        )

        if len(transcribe_calls) != 1 or len(spoken) != 1:
            raise AssertionError(
                "Exceção no STT: deveria tentar 1x e não falar"
            )

        # 4) Detecção ignorada (modo segue idle): sem cooldown.
        print(
            "\n[TEST] Detecção ignorada: sem cooldown de 2s"
        )

        started_at = time.perf_counter()

        handled = await wakeword_manager._detection_handled()

        elapsed = time.perf_counter() - started_at

        print(
            f"[TEST] tratada={handled} em {elapsed:.2f}s"
        )

        if handled or elapsed > 1.5:
            raise AssertionError(
                "Detecção com modo idle deveria contar como ignorada"
            )

        print(
            "\n[TEST] Fluxo captura -> idle validado."
        )

    finally:

        for task in tasks:
            task.cancel()

        await asyncio.gather(
            *tasks,
            return_exceptions=True
        )


if __name__ == "__main__":

    asyncio.run(
        main()
    )
