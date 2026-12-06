"""
Janela de continuação (F3.1) ponta a ponta, sem hardware e sem som:
wake word -> "Oi?" -> captura -> STT -> LLM -> fala -> janela (sem wake
word) -> ... -> idle, com o evento conversation_ended.

Microfone (stream falso no MicrophoneStream real), STT, LLM e TTS são
falsos: nada toca e nada vai para a rede. Rode com COSMO_DB_PATH e
COSMO_STATE_DIR apontando para cópias descartáveis (a conversa grava
no banco). Os casos "erro de LLM" e "erro de STT" geram logs ERROR
esperados.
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

from cosmo.ai.llm.offline_responses import (
    TEMPLATES
)

from cosmo.core.events.async_event_bus import (
    async_event_bus
)

from cosmo.core.events.event_types import (
    CONVERSATION_ENDED
)

from cosmo.core.events.listeners import (
    wakeword_listener,
    stt_listener,  # noqa: F401
    transcript_listener,  # noqa: F401
    tts_listener,  # noqa: F401
    system_control_listener  # noqa: F401
)

from cosmo.core.fallback.fallback_messages import (
    FallbackMessages
)

from cosmo.core.runtime.async_runtime import (
    async_runtime
)

from cosmo.core.runtime.runtime_state import (
    runtime_state
)

from cosmo.core.runtime.system_control import (
    system_control
)

from cosmo.cognition.conversation.conversation_manager import (
    conversation_manager
)

from cosmo.cognition.conversation.conversation_pipeline import (
    conversation_pipeline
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
    run_capture,
    silence
)


# Fala depois do "Oi?" e fala dentro da janela.
SPEECH = [silence] * 3 + [loud] * 8
WINDOW_SPEECH = [silence] * 5 + [loud] * 8
NOTHING = []

FAREWELLS = set(TEMPLATES["farewell"]) | set(TEMPLATES["thanks"])


class LiveStream:

    """
    Stream falso contínuo (~5 ms por chunk). Cada captura que se
    inscreve recebe o próximo roteiro da fila; depois, silêncio.
    """

    def __init__(
        self
    ):

        self.script = collections.deque()
        self.capture_scripts = collections.deque()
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


class FakeLLM:

    def __init__(
        self
    ):

        self.responses = collections.deque()
        self.calls = []

    async def generate(
        self,
        messages
    ):

        self.calls.append(
            messages
        )

        await asyncio.sleep(
            0.02
        )

        item = (
            self.responses.popleft()
            if self.responses
            else "Resposta padrão."
        )

        if isinstance(item, Exception):
            raise item

        return item


spoken = []
transcripts = collections.deque()
transcribe_calls = []
ended = []
modes = []
captures = []
exits = []

llm = FakeLLM()


async def fake_speak(
    text,
    *args,
    **kwargs
):

    spoken.append(
        text
    )

    await asyncio.sleep(
        0.01
    )


async def fake_transcribe(
    file_path
):

    transcribe_calls.append(
        file_path
    )

    item = transcripts.popleft() if transcripts else ""

    if isinstance(item, Exception):
        raise item

    return item


# Textos da sessão: só pelo consumidor interno (não vão no evento).
exchanges_by_session = {}


def on_session_ended_internal(
    metadata,
    exchanges
):

    exchanges_by_session[metadata["session_id"]] = exchanges


async def on_conversation_ended(
    payload
):

    ended.append(
        payload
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
            0.01
        )

    return condition()


def check(
    condition,
    message: str
) -> None:

    if not condition:
        raise AssertionError(
            message
        )


def settled() -> bool:

    flow = wakeword_listener._wakeword_flow_task

    return (
        runtime_state.mode == runtime_state.IDLE
        and not conversation_session.active
        and wakeword_manager._subscription is not None
        and (flow is None or flow.done())
        and not any(
            not task.done()
            for task in async_runtime.background_tasks
            if task.get_name() in ("TTSResponse", "WakewordFlow")
        )
    )


async def converse(
    stream: LiveStream,
    name: str,
    scripts: list,
    stt_items: list,
    llm_items: list,
    during=None,
    timeout: float = 30.0
) -> dict:

    print(
        f"\n[TEST] {name}"
    )

    spoken.clear()
    transcribe_calls.clear()
    modes.clear()
    captures.clear()
    llm.calls.clear()
    llm.responses = collections.deque(llm_items)
    transcripts.clear()
    transcripts.extend(stt_items)
    stream.capture_scripts = collections.deque(scripts)
    conversation_manager.clear()

    check(settled(), f"{name}: não começou em idle")

    before = len(ended)

    await wakeword_listener.on_wake_word_detected(
        {
            "word": "cosmo"
        }
    )

    if during is not None:
        await during()

    done = await wait_until(
        lambda: len(ended) > before and settled(),
        timeout=timeout
    )

    print(
        f"[TEST] falas={spoken} | STT={len(transcribe_calls)}x | "
        f"capturas={len(captures)} | LLM={len(llm.calls)}x | "
        f"modo={runtime_state.mode}"
    )

    check(
        done,
        f"{name}: não terminou (modo={runtime_state.mode}, "
        f"sessão ativa={conversation_session.active}, "
        f"eventos={len(ended) - before})"
    )

    check(
        len(ended) == before + 1,
        f"{name}: esperado 1 conversation_ended, veio {len(ended) - before}"
    )

    event_payload = ended[-1]

    check(
        "exchanges" not in event_payload,
        "conversation_ended não pode levar os textos (é persistido)"
    )

    payload = dict(
        event_payload,
        exchanges=exchanges_by_session.get(event_payload["session_id"])
    )

    check(payload["exchanges"] is not None, "consumidor interno sem os textos")

    print(
        f"[TEST] conversation_ended: motivo={payload['reason']} "
        f"turnos={payload['turns']} janelas={payload['windows']} "
        f"trocas={payload['exchanges']}"
    )

    # Nada pendente: o modo continua idle (nenhuma janela atrasada).
    await asyncio.sleep(
        0.25
    )

    check(
        runtime_state.mode == runtime_state.IDLE,
        f"{name}: saiu de idle depois do fim ({runtime_state.mode})"
    )

    return payload


def last_user_message(
    messages
) -> str:

    for message in reversed(messages):

        if message["role"] == "user":
            return message["content"]

    return ""


# ---------------------------------------------------------------
# Casos
# ---------------------------------------------------------------

async def case_two_turns(stream):

    payload = await converse(
        stream,
        "Pergunta -> resposta -> janela com fala -> resposta -> janela "
        "sem fala -> idle",
        [SPEECH, WINDOW_SPEECH, NOTHING],
        ["o que é um cometa", "e amanhã vai chover"],
        ["Resposta um.", "Resposta dois."]
    )

    check(
        spoken == ["Oi?", "Resposta um.", "Resposta dois."],
        "deveria falar 'Oi?' só uma vez e as duas respostas"
    )

    check(len(captures) == 3, "3 capturas (wake + 2 janelas)")
    check(len(llm.calls) == 2, "2 chamadas ao LLM")

    check(payload["reason"] == "no_speech", payload["reason"])
    check(payload["turns"] == 2, payload)
    check(payload["windows"] == 2, payload)
    check(
        payload["exchanges"] == [
            {"user": "o que é um cometa", "cosmo": "Resposta um."},
            {"user": "e amanhã vai chover", "cosmo": "Resposta dois."},
        ],
        payload["exchanges"]
    )
    check(payload["session_id"] and payload["ended_at"] >= payload["started_at"], payload)

    # Depois de falar, direto para a janela (sem cooldown, sem idle).
    first_speaking = modes.index("speaking")

    check(
        modes[first_speaking + 1] == "follow_up",
        f"speaking deveria ir direto a follow_up: {modes}"
    )

    check(modes.count("wake_detected") == 1, modes)
    check(modes.count("idle") == 1 and modes[-1] == "idle", modes)


async def case_wakeword_ignored_during_window(stream):

    conversation_session.follow_up_seconds = 30

    observed = {}

    async def during():

        in_window = await wait_until(
            lambda: runtime_state.mode == runtime_state.FOLLOW_UP,
            timeout=10
        )

        check(in_window, "a janela não abriu")

        # O manager da wake word só escuta em idle.
        unsubscribed = await wait_until(
            lambda: wakeword_manager._subscription is None,
            timeout=2
        )

        observed["unsubscribed"] = unsubscribed

        observed["should_ignore"] = runtime_state.should_ignore_wakeword()

        observed["snapshot_mode"] = runtime_state.snapshot()["mode"]

        observed["snapshot_follow_up"] = runtime_state.snapshot()["follow_up"]

        with LogCapture() as logs:

            await wakeword_listener.on_wake_word_detected(
                {
                    "word": "cosmo"
                }
            )

        observed["ignored_log"] = bool(
            logs.messages("Wakeword ignorada pelo runtime_state")
        )

    try:

        payload = await converse(
            stream,
            "Wake word durante a janela é ignorada",
            [SPEECH, NOTHING],
            ["oi"],
            ["Oi!"],
            during=during
        )

    finally:

        conversation_session.follow_up_seconds = 7

    print(
        f"[TEST] durante a janela: {observed}"
    )

    check(observed["unsubscribed"], "wake word devia estar desinscrita")
    check(observed["should_ignore"], "should_ignore_wakeword devia ser True")
    check(observed["snapshot_mode"] == "follow_up", observed)
    check(observed["snapshot_follow_up"] is True, observed)
    check(observed["ignored_log"], "a detecção devia ser ignorada")
    check(spoken == ["Oi?", "Oi!"], "nenhum 'Oi?' extra")
    check(payload["reason"] == "no_speech", payload["reason"])


async def case_end_phrase_in_window(stream):

    payload = await converse(
        stream,
        "Frase de encerramento na janela -> despedida sem LLM -> idle",
        [SPEECH, WINDOW_SPEECH, WINDOW_SPEECH],
        ["me conta uma curiosidade", "valeu cosmo"],
        ["Polvo tem três corações!"]
    )

    check(len(llm.calls) == 1, "a despedida não chama o LLM")
    check(len(spoken) == 3 and spoken[:2] == ["Oi?", "Polvo tem três corações!"], spoken)
    check(spoken[2] in set(TEMPLATES["thanks"]), f"'valeu' -> 'de nada': {spoken[2]}")
    check(len(captures) == 2, "sem janela depois da despedida")
    check(payload["reason"] == "end_phrase", payload["reason"])
    check(payload["turns"] == 2, payload)
    check(payload["exchanges"][-1]["cosmo"] == spoken[2], payload)


async def case_end_phrase_first_turn(stream):

    payload = await converse(
        stream,
        "'tchau' logo depois do 'Oi?' -> despedida -> idle",
        [SPEECH, WINDOW_SPEECH],
        ["tá bom tchau"],
        []
    )

    check(len(llm.calls) == 0, "sem LLM")
    check(len(spoken) == 2 and spoken[1] in set(TEMPLATES["farewell"]), spoken)
    check(len(captures) == 1, "sem janela")
    check(payload["reason"] == "end_phrase" and payload["turns"] == 1, payload)


async def case_quiet(stream):

    payload = await converse(
        stream,
        "'fica quieto' na janela -> encerra calado -> idle",
        [SPEECH, WINDOW_SPEECH, WINDOW_SPEECH],
        ["quanto é dois mais dois", "fica quieto"],
        ["Quatro!"]
    )

    check(spoken == ["Oi?", "Quatro!"], "não fala nada depois de 'fica quieto'")
    check(len(llm.calls) == 1, "sem LLM no 'fica quieto'")
    check(len(captures) == 2, "sem janela")
    check(payload["reason"] == "quiet" and payload["turns"] == 2, payload)


async def case_wake_word_stripped(stream):

    payload = await converse(
        stream,
        "Wake word no início da transcrição da janela é removida",
        [SPEECH, WINDOW_SPEECH, NOTHING],
        ["oi tudo bem", "Cosmo, qual é a cor do céu"],
        ["Tudo!", "Azul, ué!"]
    )

    sent = last_user_message(llm.calls[-1])

    check(sent == "qual é a cor do céu", f"LLM recebeu {sent!r}")
    check(payload["exchanges"][1]["user"] == "qual é a cor do céu", payload)

    # Só o nome: "Oi?" e nova janela (não conta turno).
    payload = await converse(
        stream,
        "Só 'cosmo' na janela -> 'Oi?' e nova janela",
        [SPEECH, WINDOW_SPEECH, WINDOW_SPEECH, NOTHING],
        ["oi", "cosmo", "que dia é o natal"],
        ["Oi!", "Vinte e cinco!"]
    )

    check(spoken == ["Oi?", "Oi!", "Oi?", "Vinte e cinco!"], spoken)
    check(payload["turns"] == 2 and payload["windows"] == 3, payload)


async def case_shutdown_in_window(stream):

    original_exit = system_control._request_process_exit
    original_cleanup = system_control._cleanup_before_exit

    async def no_cleanup():
        return None

    system_control._request_process_exit = (
        lambda reason, exit_code: exits.append((reason, exit_code))
    )
    system_control._cleanup_before_exit = no_cleanup

    try:

        payload = await converse(
            stream,
            "Comando local de desligar na janela -> sem nova janela",
            [SPEECH, WINDOW_SPEECH, WINDOW_SPEECH],
            ["oi", "cosmo desligar"],
            ["Oi!"]
        )

        executed = await wait_until(
            lambda: bool(exits),
            timeout=5
        )

    finally:

        system_control._request_process_exit = original_exit
        system_control._cleanup_before_exit = original_cleanup
        system_control.shutdown_requested = False
        system_control.restart_requested = False
        system_control.pending_action = None

    check(len(llm.calls) == 1, "desligar é comando local (sem LLM)")
    check(spoken[:2] == ["Oi?", "Oi!"] and len(spoken) == 3, spoken)
    check("cochilo" in spoken[2], spoken)
    check(len(captures) == 2, "desligar não abre janela")
    check(payload["reason"] == "shutdown" and payload["turns"] == 2, payload)
    check(executed and exits[-1] == ("comando local: desligar", 0), exits)


async def case_destructive_needs_name_in_window(stream):

    payload = await converse(
        stream,
        "'desligar'/'limpar memórias' na janela SEM 'cosmo' -> conversa",
        [SPEECH, WINDOW_SPEECH, WINDOW_SPEECH, NOTHING],
        ["oi", "desligar", "limpar memórias"],
        ["Oi!", "Desligar o quê?", "Hã, que memórias?"]
    )

    check(not system_control.pending_action, "não pode desligar")
    check(len(llm.calls) == 3, "as duas frases foram ao LLM")
    check(last_user_message(llm.calls[1]) == "desligar", llm.calls[1])
    check(spoken == ["Oi?", "Oi!", "Desligar o quê?", "Hã, que memórias?"], spoken)
    check(payload["reason"] == "no_speech" and payload["turns"] == 3, payload)


async def case_short_replies_and_new_end_phrases(stream):

    payload = await converse(
        stream,
        "'é' e 'só isso' na janela vão ao LLM; 'não, obrigado' encerra",
        [SPEECH, WINDOW_SPEECH, WINDOW_SPEECH, WINDOW_SPEECH],
        ["você sabia que polvo tem três corações", "é", "só isso",
         "não, obrigado"],
        ["Sério? Que demais!", "Muito doido!", "Só isso?"]
    )

    check(len(llm.calls) == 3, f"'é' e 'só isso' vão ao LLM: {len(llm.calls)}")
    check(last_user_message(llm.calls[1]) == "é", llm.calls[1])
    check(spoken[-1] in set(TEMPLATES["thanks"]), spoken)
    check(payload["reason"] == "end_phrase" and payload["turns"] == 4, payload)


async def case_llm_error_in_window(stream):

    payload = await converse(
        stream,
        "Erro de LLM na janela -> fala o fallback -> janela -> idle "
        "(log ERROR esperado)",
        [SPEECH, WINDOW_SPEECH, NOTHING],
        ["oi", "e aí, beleza"],
        ["Oi!", RuntimeError("LLM caiu (simulado)")]
    )

    check(spoken == ["Oi?", "Oi!", FallbackMessages.LLM_ERROR], spoken)
    check(payload["reason"] == "no_speech" and payload["turns"] == 2, payload)


async def case_stt_error_in_window(stream):

    payload = await converse(
        stream,
        "Erro de STT na janela -> idle (log ERROR esperado)",
        [SPEECH, WINDOW_SPEECH],
        ["oi", RuntimeError("STT falhou (simulado)")],
        ["Oi!"]
    )

    check(spoken == ["Oi?", "Oi!"], spoken)
    check(len(transcribe_calls) == 2, transcribe_calls)
    check(payload["reason"] == "stt_error" and payload["turns"] == 1, payload)


async def case_empty_and_noise_in_window(stream):

    for text in ("", "hum"):

        payload = await converse(
            stream,
            f"Transcrição {text!r} na janela -> encerra calado",
            [SPEECH, WINDOW_SPEECH],
            ["oi", text],
            ["Oi!"]
        )

        check(spoken == ["Oi?", "Oi!"], f"sem 'Hã?' na janela: {spoken}")
        check(len(llm.calls) == 1, "ruído não vai ao LLM")
        check(payload["reason"] == "empty_transcript", payload["reason"])


async def case_stt_empty_first_turn_opens_window(stream):

    payload = await converse(
        stream,
        "STT vazio depois do 'Oi?' -> 'Fala de novo?' -> janela -> resposta",
        [SPEECH, WINDOW_SPEECH, NOTHING],
        ["", "agora sim"],
        ["Entendi!"]
    )

    check(spoken == ["Oi?", FallbackMessages.STT_EMPTY, "Entendi!"], spoken)
    check(payload["turns"] == 1 and payload["reason"] == "no_speech", payload)


async def case_max_turns(stream):

    conversation_session.max_turns = 2

    try:

        payload = await converse(
            stream,
            "max_turns=2 -> a 2ª resposta é falada e a janela não abre",
            [SPEECH, WINDOW_SPEECH, WINDOW_SPEECH],
            ["pergunta um", "pergunta dois", "pergunta três"],
            ["R1", "R2", "R3"]
        )

    finally:

        conversation_session.max_turns = 20

    check(spoken == ["Oi?", "R1", "R2"], spoken)
    check(len(captures) == 2, "sem 3ª janela")
    check(payload["reason"] == "max_turns" and payload["turns"] == 2, payload)


async def case_max_session_seconds(stream):

    conversation_session.max_session_seconds = 0.001

    try:

        payload = await converse(
            stream,
            "max_session_seconds estourado -> resposta falada, sem janela",
            [SPEECH, WINDOW_SPEECH],
            ["pergunta"],
            ["Resposta."]
        )

    finally:

        conversation_session.max_session_seconds = 600

    check(spoken == ["Oi?", "Resposta."], spoken)
    check(len(captures) == 1, "sem janela")
    check(payload["reason"] == "max_session_seconds", payload["reason"])


async def case_echo_ignored(stream):

    # Eco/reverberação da própria voz logo no início da janela: o gate
    # de fala ignora os primeiros follow_up_ignore_start_seconds.
    # (3 chunks: robusto a 1 chunk de silêncio "em voo" na inscrição.)
    echo = [loud] * 3

    payload = await converse(
        stream,
        "Eco da própria fala no início da janela é ignorado",
        [SPEECH, echo],
        ["oi"],
        ["Oi!"]
    )

    result = audio_capture_manager.last_result

    check(not result.speech_detected and result.stop_reason == "nenhuma fala", result)

    # A janela (7 s) sobrescreve o no_speech_timeout da config (6 s):
    # 7 / 0,128 -> 55 chunks (6 s seriam 47).
    check(
        result.recorded_chunks - result.preroll_chunks == 55,
        f"janela de 7 s deveria ler 55 chunks: {result.recorded_chunks}"
    )

    check(captures[-1] == 0.0, "janela sem pré-roll (seria a própria voz)")
    check(len(transcribe_calls) == 1, "o eco não vai ao STT")
    check(payload["reason"] == "no_speech", payload["reason"])

    # Determinístico (ScriptedStream): eco de 4 chunks (até 512 ms).
    # Com 0,5 s é ignorado; com 0,35 s (o valor do "Oi?") vira fala.
    four = [loud] * 4

    with_half = await run_capture(
        four,
        ignore_start_seconds=0.5,
        no_speech_timeout_seconds=7.0
    )

    with_035 = await run_capture(
        four,
        ignore_start_seconds=0.35,
        no_speech_timeout_seconds=7.0
    )

    print(
        f"[TEST] eco de 512 ms: 0,5 s -> fala={with_half.speech_detected}; "
        f"0,35 s -> fala={with_035.speech_detected}"
    )

    check(not with_half.speech_detected, "0,5 s deveria ignorar o eco")
    check(with_035.speech_detected, "0,35 s deixaria o eco passar")


async def case_cancel_during_window(stream):

    conversation_session.follow_up_seconds = 30

    async def during():

        check(
            await wait_until(
                lambda: runtime_state.mode == runtime_state.FOLLOW_UP,
                timeout=10
            ),
            "a janela não abriu"
        )

        for task in list(async_runtime.background_tasks):

            if task.get_name() == "TTSResponse":
                task.cancel()

    try:

        payload = await converse(
            stream,
            "Cancelamento durante a janela -> idle",
            [SPEECH, NOTHING],
            ["oi"],
            ["Oi!"],
            during=during
        )

    finally:

        conversation_session.follow_up_seconds = 7

    check(payload["reason"] == "cancelled", payload["reason"])


async def case_disabled(stream):

    conversation_session.follow_up_enabled = False

    try:

        payload = await converse(
            stream,
            "follow_up_enabled: false -> comportamento antigo",
            [SPEECH, WINDOW_SPEECH],
            ["tchau"],
            ["Tchau pra você também!"]
        )

    finally:

        conversation_session.follow_up_enabled = True

    check(spoken == ["Oi?", "Tchau pra você também!"], spoken)
    check(len(llm.calls) == 1, "sem janela, 'tchau' vai ao LLM como antes")
    check(len(captures) == 1, "sem janela")
    check("follow_up" not in modes and "cooldown" in modes, modes)
    check(payload["reason"] == "single_turn" and payload["turns"] == 1, payload)


# ---------------------------------------------------------------

async def main():

    tts_manager.speak = fake_speak

    stt_engine.transcribe = fake_transcribe

    tts_pipeline.post_tts_cooldown = 0.1

    conversation_pipeline.set_llm_provider(
        llm
    )

    conversation_session.follow_up_enabled = True
    conversation_session.follow_up_seconds = 7
    conversation_session.follow_up_ignore_start_seconds = 0.5
    conversation_session.max_turns = 20
    conversation_session.max_session_seconds = 600

    async_event_bus.subscribe(
        CONVERSATION_ENDED,
        on_conversation_ended
    )

    conversation_session.add_ended_listener(
        on_session_ended_internal
    )

    original_set_mode = runtime_state._set_mode

    def tracking_set_mode(
        new_mode,
        reason=""
    ):

        modes.append(
            new_mode
        )

        original_set_mode(
            new_mode,
            reason
        )

    runtime_state._set_mode = tracking_set_mode

    stream = LiveStream()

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

            captures.append(
                kwargs.get("preroll_seconds")
            )

            script = (
                stream.capture_scripts.popleft()
                if stream.capture_scripts
                else []
            )

            stream.script.extend(
                script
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

        check(
            await wait_until(
                lambda: (
                    service.ready
                    and wakeword_manager._subscription is not None
                ),
                timeout=10
            ),
            "Microfone/wake word não ficaram prontos"
        )

        cases = (
            case_two_turns,
            case_wakeword_ignored_during_window,
            case_end_phrase_in_window,
            case_end_phrase_first_turn,
            case_quiet,
            case_wake_word_stripped,
            case_shutdown_in_window,
            case_destructive_needs_name_in_window,
            case_short_replies_and_new_end_phrases,
            case_llm_error_in_window,
            case_stt_error_in_window,
            case_empty_and_noise_in_window,
            case_stt_empty_first_turn_opens_window,
            case_max_turns,
            case_max_session_seconds,
            case_echo_ignored,
            case_cancel_during_window,
            case_disabled,
        )

        for case in cases:
            await case(stream)

        print(
            f"\n[TEST] Janela de continuação validada "
            f"({len(cases)} casos, {len(ended)} conversas)."
        )

    finally:

        runtime_state._set_mode = original_set_mode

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
