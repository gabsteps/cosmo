"""
O Cosmo fala o resultado do cadastro de rosto (F4.1), com frases locais
(sem LLM): deu certo -> "Pronto, agora eu te conheço, X!"; faltou
amostra ou acabou o prazo -> "Não consegui te ver direito...".

Não fala por cima de nada: espera o runtime ficar idle, sem sessão de
conversa e com alguém presente (a conversa do "esse sou eu" costuma
estar aberta quando o cadastro termina: ele fala no fim dela, ou na
próxima brecha). Vale por faces.announce_wait_seconds (10 min); depois
disso desiste (só no log).
"""

import asyncio
import random
import sys
import time

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)


OK_REPLIES = (
    "Pronto, agora eu te conheço, {name}!",
    "Prontinho, {name}! Agora eu não esqueço mais o seu rosto.",
    "Pronto! Agora eu sei quem você é, {name}.",
)

KNOWN_REPLIES = (
    "Pronto, {name}! Agora eu te reconheço ainda melhor.",
    "Prontinho, {name}! Decorei seu rosto mais um pouco.",
)

FAIL_REPLIES = (
    "Não consegui te ver direito... chega mais perto e tenta de novo?",
    "Hum, não deu pra te ver bem. Chega mais pertinho e fala seu nome de novo?",
)

DEFAULT_WAIT_SECONDS = 600.0
POLL_SECONDS = 1.0


def message_for(
    payload: dict,
    rng: random.Random | None = None
) -> tuple[str, str]:

    """(texto, emoção) para o resultado do cadastro."""

    rng = rng or random
    name = (payload or {}).get("name") or ""

    if (payload or {}).get("status") == "ok" and name:

        options = KNOWN_REPLIES if payload.get("known") else OK_REPLIES

        return rng.choice(options).format(name=name), "feliz"

    return rng.choice(FAIL_REPLIES), "sem_graca"


def _can_speak() -> bool:

    from cosmo.core.runtime.runtime_state import runtime_state

    if runtime_state.mode != runtime_state.IDLE:
        return False

    # Saiu da frente da câmera: espera voltar (dentro da validade).
    module = sys.modules.get("cosmo.cognition.behavior.behavior_engine")
    engine = getattr(module, "behavior_engine", None) if module else None

    if engine is not None and getattr(engine, "present", None) is False:
        return False

    try:

        from cosmo.cognition.conversation.conversation_session import (
            conversation_session
        )

        return conversation_session.current is None

    except Exception:
        return True


async def _speak(
    text: str,
    emotion: str
) -> None:

    from cosmo.audio.tts.tts_pipeline import tts_pipeline
    from cosmo.cognition.conversation.conversation_manager import (
        conversation_manager
    )
    from cosmo.core.runtime.runtime_state import runtime_state

    conversation_manager.add_assistant_message(
        text,
        spontaneous=True
    )

    # Fecha a porta para a wake word antes de começar (como o
    # BehaviorEngine); o TTSPipeline termina em cooldown -> idle.
    runtime_state.set_speaking(text)

    try:

        await tts_pipeline.speak_response(
            text,
            emotion=emotion
        )

    except Exception as error:

        logger.warning(f"Cadastro de rosto: aviso não falado: {error}")

        if runtime_state.mode == runtime_state.SPEAKING:
            runtime_state.set_idle()


async def announce(
    payload: dict,
    can_speak=None,
    speak=None,
    wait_seconds: float | None = None,
    poll_seconds: float = POLL_SECONDS,
    clock=time.monotonic,
    rng: random.Random | None = None
) -> bool:

    """Espera uma brecha e fala. True se falou."""

    can_speak = can_speak or _can_speak
    speak = speak or _speak

    if wait_seconds is None:

        wait_seconds = float(
            config.get(
                "faces",
                "announce_wait_seconds",
                default=DEFAULT_WAIT_SECONDS
            )
        )

    text, emotion = message_for(payload, rng)
    deadline = clock() + max(float(wait_seconds), 0.0)

    while True:

        if can_speak():

            logger.info(f"Cadastro de rosto: [{emotion}] {text}")

            await speak(text, emotion)

            return True

        if clock() >= deadline:

            logger.info(
                f"Cadastro de rosto: sem brecha para avisar "
                f"({payload.get('status')}, {payload.get('name')})"
            )

            return False

        await asyncio.sleep(poll_seconds)


async def on_enrollment_finished(payload) -> None:

    from cosmo.core.runtime.async_runtime import async_runtime

    # Em task própria: o barramento não fica esperando a brecha.
    async_runtime.spawn(
        announce(payload or {}),
        name="FaceEnrollmentAnnounce"
    )
