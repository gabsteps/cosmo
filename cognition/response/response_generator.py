import asyncio
import random
import re
import unicodedata

from cosmo.core.config.settings_manager import config
from cosmo.core.logger.logger_manager import logger

from cosmo.cognition.conversation.conversation_manager import (
    conversation_manager
)

from cosmo.cognition.personality.persona_manager import (
    PersonaManager
)

from cosmo.cognition.personality.prompt_builder import (
    PromptBuilder
)

from cosmo.cognition.personality.personality_state import (
    personality_state
)

from cosmo.core.fallback.fallback_manager import (
    fallback_manager
)

from cosmo.cognition.personality.personality_persistence import (
    merge_parameters,
    personality_persistence
)

from cosmo.core.commands.local_command_parser import (
    local_command_parser
)

from cosmo.core.commands.local_command_handler import (
    local_command_handler
)

from cosmo.cognition.memory.memory_manager import (
    memory_manager
)

from cosmo.ai.llm.prompt_sources import (
    register_system_prompt_source
)

from cosmo.cognition.response.speech_stream import (
    NEUTRAL,
    parse_data_tags,
    parse_emotion
)

from cosmo.cognition.personality.prompt_builder import (
    avoid_budget
)

from cosmo.cognition.response.variety import (
    AVOID_MAX_CHARS,
    FreshPicker,
    recent_phrases
)

from cosmo.cognition.world.world_context import (
    world_context
)


# Emojis e símbolos gráficos: viram ruído na voz (o prompt já proíbe,
# mas o modelo às vezes escapa; validação real de 05/12: "😜").
_EMOJI_JOINERS = re.compile("[\u200d\ufe0e\ufe0f\u20e3]")

# Símbolos "So" que fazem sentido falado.
_KEEP_SYMBOLS = {"°"}


def strip_emojis(text: str) -> str:

    text = _EMOJI_JOINERS.sub("", text or "")

    text = "".join(
        char
        for char in text
        if char in _KEEP_SYMBOLS or not (
            unicodedata.category(char) in ("So", "Cs")
            or 0x1F000 <= ord(char) <= 0x1FAFF
            or 0x1F3FB <= ord(char) <= 0x1F3FF
        )
    )

    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\s+([,.!?])", r"\1", text)

    return text.strip()


def speech_filter(text: str) -> str:

    """
    Filtro de cada frase falada: quebras de linha viram espaço
    ("[triste]\n\nOpa.\n\nTô aqui."), sem emojis nem negrito/itálico.
    """

    text = re.sub(r"\s*\n+\s*", " ", (text or "").replace("*", ""))

    return strip_emojis(text)


# Fala espontânea (F2.3): vai como a "vez" da pessoa, que não disse nada.
SPONTANEOUS_PROMPT = (
    "(Ninguém falou com você agora: é você que vai puxar assunto, em voz "
    "alta, com quem está aí. {instruction} Não cumprimente de novo e não "
    "diga que alguém pediu. Comece com a tag de emoção.)"
)


# Interjeição (F3.7): sem a 1ª frase depois deste tempo, fala "Hum...".
INTERJECTION_DELAY_SECONDS = 1.5

_interjection_picker = FreshPicker()

# Task da interjeição que está tocando agora (ou None).
_playing_task: asyncio.Task | None = None


def playing_interjection() -> asyncio.Task | None:

    """Interjeição tocando agora (quem volta ao idle espera ela acabar)."""

    task = _playing_task

    if task is None or task.done():
        return None

    return task


def _thinking() -> bool:

    from cosmo.core.runtime.runtime_state import runtime_state

    return runtime_state.mode == runtime_state.THINKING


class InterjectionTimer:

    """
    Se a 1ª frase não ficar pronta em `delay` segundos, fala uma
    interjeição curta do cache ("Hum...", sem repetir a última). A
    resposta de verdade espera só o fim dela (o TTS fala uma coisa por
    vez); chegou antes, nada toca. stop() desarma o que ainda não tocou.

    trigger(frase) (F3.11): toca já uma frase escolhida (a interjeição
    da emoção), no lugar da de latência. No máximo UMA por turno.
    delay=None: só pelo trigger.
    """

    def __init__(
        self,
        ready,
        delay: float | None,
        speak=None,
        phrases=None,
        spawn=None,
        allowed=None,
        cached=None
    ):

        self.ready = ready
        # Só num turno de conversa de verdade (modo thinking, depois da
        # transcrição): nunca por cima de outra fala.
        self.allowed = allowed or _thinking
        # Só frases já no cache do TTS: sintetizar agora atrasaria a
        # resposta de verdade (o TTS fala uma coisa por vez).
        self._cached = cached
        self.delay = delay
        self._speak = speak
        self._phrases = phrases
        self.playing = False
        self.phrase = None
        self.forced = False
        self._now = asyncio.Event()

        if spawn is None:

            from cosmo.core.runtime.async_runtime import async_runtime

            spawn = async_runtime.spawn

        self.task = spawn(self._run(), name="Interjection")

    def _tts(self) -> None:

        if self._speak is None or self._cached is None:

            from cosmo.audio.tts.tts_manager import tts_manager

            self._speak = self._speak or tts_manager.speak
            self._cached = self._cached or tts_manager.is_cached

    def is_cached(self, phrase: str) -> bool:

        self._tts()

        return bool(self._cached(phrase))

    def trigger(
        self,
        phrase: str
    ) -> bool:

        """
        Toca `phrase` agora (antes da 1ª frase da resposta). False se
        esta vez já tocou/está tocando, se acabou ou se não é hora.
        """

        global _playing_task

        if (
            self.playing
            or self.forced
            or self.task.done()
            or not phrase
            or not self.allowed()
        ):
            return False

        self.forced = True
        self.phrase = phrase

        # Marca já: a resposta e o idle esperam por ela.
        self.playing = True
        _playing_task = self.task

        self._now.set()

        return True

    async def _wait(self) -> None:

        if self.delay is None:
            await self._now.wait()
            return

        try:
            await asyncio.wait_for(self._now.wait(), self.delay)

        except (asyncio.TimeoutError, TimeoutError):
            pass

    async def _run(self) -> None:

        global _playing_task

        try:
            await self._wait()

        except asyncio.CancelledError:

            if _playing_task is asyncio.current_task():
                _playing_task = None

            raise

        self._tts()

        if self.forced:

            reason = "emoção"

        else:

            if self.ready() or not self.allowed():
                return

            if self._phrases is None:

                from cosmo.audio.tts.tts_phrases import INTERJECTIONS

                self._phrases = INTERJECTIONS

            ready_phrases = [
                phrase
                for phrase in self._phrases
                if self._cached(phrase)
            ]

            if not ready_phrases:

                logger.info(
                    "Interjeição pulada: nenhuma frase no cache do TTS"
                )

                return

            self.phrase = _interjection_picker.pick(
                "interjection",
                ready_phrases
            )

            reason = f"1ª frase não chegou em {self.delay:.1f}s"

        self.playing = True
        _playing_task = asyncio.current_task()

        logger.info(
            f"Interjeição ({reason}): falando {self.phrase!r}"
        )

        try:
            await self._speak(self.phrase)

        except asyncio.CancelledError:
            raise

        except Exception as error:

            logger.warning(f"Interjeição não falada: {error}")

        finally:

            self.playing = False

            if _playing_task is asyncio.current_task():
                _playing_task = None

    def stop(self) -> None:

        # Já tocando: deixa terminar (a resposta entra logo depois).
        if not self.playing and not self.task.done():
            self.task.cancel()


# F3.11: interjeição da emoção, às vezes, antes da 1ª frase.
EMOTION_INTERJECTION_PROBABILITY = 0.3

_emotion_picker = FreshPicker()

# Começos de fala que já são interjeição (sem acento): aí não toca.
_OPENING_WORDS = frozenset({
    "oba", "eba", "uau", "eita", "nossa", "hum", "hmm", "opa", "ue",
    "ah", "ahh", "aah", "oh", "poxa", "puxa", "ei", "po", "hehe", "haha",
    "ih", "ops", "oi", "ai", "caramba", "uhul", "ufa", "ixi", "xi",
    "vixe", "oxe", "ahn", "wow", "legal", "aff", "putz", "nao",
})

_OPENING_PAIRS = frozenset({
    ("que", "legal"), ("que", "bom"), ("que", "massa"), ("que", "demais"),
    ("que", "pena"), ("que", "triste"), ("que", "chato"),
})


def _plain_words(text: str) -> list[str]:

    text = unicodedata.normalize("NFD", (text or "").lower())

    text = "".join(
        char
        for char in text
        if unicodedata.category(char) != "Mn"
    )

    return re.findall(r"[a-z]+", text)


def starts_with_interjection(text: str) -> bool:

    words = _plain_words(text)

    if not words:
        return False

    return (
        words[0] in _OPENING_WORDS
        or tuple(words[:2]) in _OPENING_PAIRS
    )


def emotion_interjection_settings() -> tuple[bool, float]:

    cfg = config.get("tts", "emotion_interjection", default={}) or {}

    return (
        bool(cfg.get("enabled", True)),
        float(cfg.get("probability", EMOTION_INTERJECTION_PROBABILITY)),
    )


def pick_emotion_interjection(
    emotion: str,
    head: str,
    cached=None,
    rng=None,
    probability: float | None = None
) -> str | None:

    """
    Interjeição da emoção para tocar antes da fala, ou None: neutro,
    sorteio (probability), fala que já começa com interjeição ou nada
    da emoção no cache. Não repete a última.
    """

    from cosmo.audio.tts.tts_phrases import EMOTION_INTERJECTIONS

    phrases = EMOTION_INTERJECTIONS.get(emotion or "")

    if not phrases:
        return None

    if probability is None:
        _, probability = emotion_interjection_settings()

    rng = rng or random

    if rng.random() >= float(probability):
        return None

    if starts_with_interjection(head):
        return None

    if cached is not None:
        phrases = [phrase for phrase in phrases if cached(phrase)]

    if not phrases:
        return None

    # Sem repetir a última de nenhuma emoção.
    last = _emotion_picker.last.get("any")
    options = [phrase for phrase in phrases if phrase != last] or list(phrases)

    choice = _emotion_picker.pick(f"emotion:{emotion}", options, rng)
    _emotion_picker.last["any"] = choice

    return choice


def interjection_settings() -> tuple[bool, float]:

    cfg = config.get("tts", "interjection", default={}) or {}

    return (
        bool(cfg.get("enabled", True)),
        float(cfg.get("delay_seconds", INTERJECTION_DELAY_SECONDS)),
    )


class Reply(str):

    """
    Texto da resposta (sem a tag) com a emoção (F1.6) e as marcações de
    dados do fim ([aprendi: ...], [recusou]...; F3.5/F3.8).
    """

    emotion = NEUTRAL
    tags: tuple = ()

    def __new__(
        cls,
        text: str,
        emotion: str = NEUTRAL,
        tags=()
    ):

        reply = super().__new__(cls, text)
        reply.emotion = emotion or NEUTRAL
        reply.tags = tuple(tags or ())

        return reply


async def call_llm(
    llm_provider,
    messages: list[dict[str, str]],
    purpose: str = "chat"
) -> str:

    """
    Chama o LLM e devolve só o texto. Aceita o LLMRouter
    (generate(messages, purpose=...) -> LLMResult) ou qualquer
    objeto com generate(messages) -> str (mocks dos testes).
    """

    if llm_provider is None:

        from cosmo.ai.llm.router import get_llm_router

        llm_provider = get_llm_router()

    if getattr(llm_provider, "supports_purpose", False):

        result = await llm_provider.generate(
            messages,
            purpose=purpose
        )

    else:

        result = await llm_provider.generate(
            messages
        )

    text = getattr(result, "text", result)

    if not isinstance(text, str):
        raise TypeError(
            f"LLM devolveu tipo inesperado: {type(result).__name__}"
        )

    # A tag de emoção do início e as marcações de dados do fim nunca
    # são faladas nem vão ao histórico.
    emotion, text = parse_emotion(text)
    text, tags = parse_data_tags(text)
    text = speech_filter(text)

    if not text:
        raise ValueError("LLM devolveu só a tag de emoção")

    return Reply(text, emotion, tags)


async def stream_llm(
    llm_provider,
    messages: list[dict[str, str]],
    speech,
    purpose: str = "chat"
) -> str:

    """
    Streaming (F1.5): o roteador manda o texto aos pedaços para o
    SpeechStream, que fala frase por frase. Devolve a resposta inteira
    (sem a tag); a emoção fica em speech.emotion.
    """

    result = await llm_provider.generate(
        messages,
        purpose=purpose,
        sink=speech
    )

    await speech.finish(
        drop_partial=bool(getattr(result, "truncated", False))
    )

    if not speech.text:
        raise ValueError("stream sem nada para falar")

    return Reply(
        speech.text,
        speech.emotion,
        getattr(speech, "data_tags", ())
    )


def can_stream(
    llm_provider,
    speech
) -> bool:

    return (
        speech is not None
        and bool(getattr(llm_provider, "supports_stream", False))
    )


class ResponseGenerator:

    def __init__(self):

        self.persona_manager = PersonaManager(
            profiles_path=config.get(
                "personality",
                "profiles_path"
            ),
            active_profile=config.get(
                "personality",
                "active_profile"
            )
        )

        self.prompt_builder = PromptBuilder()

        # Carrega a persona uma única vez na inicialização.
        self.persona = self.persona_manager.persona

        self.load_personality()

        # O modelo local (prompt compacto) usa a mesma persona.
        register_system_prompt_source(
            "persona_compact",
            self.build_compact_prompt
        )

    def build_compact_prompt(self) -> str:

        return self.prompt_builder.build_compact_prompt(
            self.persona,
            since_last_seconds=self._expired_gap_seconds(),
            presence=world_context.line(compact=True)
        )

    def build_system_prompt(self) -> str:

        """
        Prompt da conversa com o que varia por turno no fim: "Evite
        repetir" (F3.3) e o mundo (F3.4), sem esperar rede nenhuma.
        """

        world = world_context.line()

        try:

            avoid = recent_phrases.avoid_line(
                max_chars=min(AVOID_MAX_CHARS, avoid_budget(world))
            )

        except Exception as error:

            logger.debug(f"Sem a linha de frases recentes: {error}")

            avoid = ""

        style = self._person_style()

        return self.prompt_builder.build_system_prompt(
            self.persona,
            since_last_seconds=self._expired_gap_seconds(),
            world=world,
            avoid=avoid,
            offsets=(style or {}).get("offsets"),
            person_line=(style or {}).get("line", "")
        )

    def remember_phrases(
        self,
        text: str
    ) -> None:

        try:
            recent_phrases.record(str(text or ""))

        except Exception as error:

            logger.debug(f"Frases recentes não guardadas: {error}")

    def _expired_gap_seconds(self) -> float | None:

        """
        Tempo desde a última conversa, só quando o histórico já
        expirou (vira a linha "A última conversa foi há 3 h.").
        """

        if conversation_manager.get_history():
            return None

        return conversation_manager.seconds_since_last()

    def load_personality(self) -> None:

        """
        Defaults do YAML + mudanças PERMANENTES já gravadas (overrides),
        mescladas. Não chame dentro de build_messages(), senão as
        mudanças desta execução seriam perdidas.
        """

        self.user_overrides = personality_persistence.load_overrides(
            active_profile=self.persona.id,
            profile_version=self.persona.version,
            defaults=self.persona.parameters,
            legacy_policy=config.get(
                "personality",
                "legacy_state",
                default="discard"
            )
        )

        personality_state.load_from_persona(
            merge_parameters(
                self.persona.parameters,
                self.user_overrides
            )
        )

        if self.user_overrides:
            logger.info(
                "Personalidade moldada carregada: "
                + ", ".join(
                    f"{key}={value}"
                    for key, value in sorted(self.user_overrides.items())
                )
            )

    def save_personality_state(self) -> bool:

        """
        Grava os overrides. Guarda todo parâmetro que já mudou (mesmo
        se igual ao default atual), para que uma versão futura do
        perfil com outro default não apague a personalidade formada.
        """

        return personality_persistence.save(
            active_profile=self.persona.id,
            parameters=self.user_overrides,
            profile_version=self.persona.version
        )

    async def apply_personality_change(
        self,
        param: str,
        value: int,
        reason: str = "",
        source: str = ""
    ) -> tuple[int, int] | None:

        """
        Muda um parâmetro de forma PERMANENTE: aplica, persiste (fora do
        loop, com fsync) e registra no histórico com a origem e o
        motivo. Ponto de entrada da futura personalidade evolutiva (os
        valores mudam por aprendizado/interação, não por comando de
        voz). Ex.: source="interaction", reason="riu de três piadas".

        Devolve (antes, depois), ou None se não conseguiu gravar: aí a
        mudança é desfeita, para o runtime não divergir do disco.
        """

        previous_value = personality_state.get(param)
        had_override = param in self.user_overrides
        previous_override = self.user_overrides.get(param)

        personality_state.set(param, value)

        final_value = personality_state.get(param)

        self.user_overrides[param] = final_value

        saved = await asyncio.to_thread(self.save_personality_state)

        if not saved:
            personality_state.set(param, previous_value)

            if had_override:
                self.user_overrides[param] = previous_override
            else:
                self.user_overrides.pop(param, None)

            logger.warning(
                f"Personalidade: não consegui gravar {param}={final_value}; "
                "mudança desfeita"
            )

            return None

        await asyncio.to_thread(
            personality_persistence.record_change,
            self.persona.id,
            param,
            previous_value,
            final_value,
            reason,
            source,
            self.persona.version
        )

        logger.info(
            f"Personalidade mudou: {param} {previous_value} -> "
            f"{final_value} (origem={source or '?'}, motivo={reason!r})"
        )

        return previous_value, final_value

    def memory_messages(
        self,
        user_text: str
    ) -> list[dict[str, str]]:

        """
        Mensagens de sistema da memória (F3.5/F3.8), depois do prompt:
        memórias gerais (desligadas por padrão), aprendizados relevantes
        (FTS5, até ~3), a pergunta da curiosidade pendente e a regra do
        "[lembrar: ...]" (se a extração estiver ligada). Falha = nada.
        """

        messages = []

        def system(content: str) -> None:
            messages.append({"role": "system", "content": content})

        try:

            memory_context = memory_manager.build_memory_context(
                user_text=user_text,
                person_id=self._person_id()
            )

            if memory_context:
                system(
                    "MEMÓRIAS RELEVANTES:\n"
                    f"{memory_context}\n\n"
                    "Use essas memórias apenas quando forem úteis para responder. "
                    "Não mencione que está usando memória."
                )

        except Exception as error:
            logger.warning(f"Memórias fora do prompt: {error}")

        try:

            learned = memory_manager.learned_context(
                user_text,
                person_id=self._person_id()
            )

            if learned:
                system(
                    "O QUE VOCÊ JÁ APRENDEU COM O PESSOAL DA CASA:\n"
                    f"{learned}\n"
                    "Use só se combinar com a conversa, do seu jeito, sem "
                    "recitar a lista."
                )

        except Exception as error:
            logger.warning(f"Aprendizados fora do prompt: {error}")

        try:

            from cosmo.cognition.curiosity.curiosity_manager import (
                curiosity_manager
            )

            pending = curiosity_manager.pending_prompt()

            if pending:
                system(pending)

        except Exception as error:
            logger.warning(f"Pergunta da curiosidade fora do prompt: {error}")

        rule = memory_manager.extraction_rule()

        if rule:
            system(rule)

        return messages

    def build_messages(
        self,
        user_text: str
    ) -> list[dict[str, str]]:

        system_prompt = self.build_system_prompt()

        messages = [
            {
                "role": "system",
                "content": system_prompt
            }
        ]

        messages.extend(
            self.memory_messages(user_text)
        )

        messages.extend(
            conversation_manager.get_history()
        )

        messages.append(
            {
                "role": "user",
                "content": user_text
            }
        )

        return messages

    async def generate_spontaneous(
        self,
        instruction: str,
        llm_provider=None,
        purpose: str = "proactive",
        max_tokens: int | None = 160
    ) -> "Reply | None":

        """
        Fala por iniciativa própria (F2.3): prompt completo do Cosmo,
        memórias e uma instrução curta do que dizer. Sem histórico (o
        assunto antigo já esfriou). None se só a camada de templates
        respondeu ou se não sobrou texto: quem chama usa a reserva.
        """

        # Mesma pessoa para o prompt e as memórias desta fala. Sem await
        # no meio: não mexe no turno de uma conversa em andamento.
        previous = getattr(self, "_turn", None)
        turn_person = {"person": self._person()}
        self._turn = turn_person

        try:
            system_prompt = self.build_system_prompt()

        finally:
            self._turn = previous

        messages = [
            {
                "role": "system",
                "content": system_prompt
            }
        ]

        try:

            person = turn_person["person"]

            memory_context = memory_manager.build_memory_context(
                user_text=instruction,
                person_id=person["person_id"] if person else None
            )

        except Exception as error:

            logger.debug(
                f"Fala espontânea sem memórias: {error}"
            )

            memory_context = ""

        if memory_context:

            messages.append(
                {
                    "role": "system",
                    "content": (
                        "MEMÓRIAS RELEVANTES:\n"
                        f"{memory_context}\n\n"
                        "Use só se combinar com o assunto. "
                        "Não mencione que está usando memória."
                    )
                }
            )

        messages.append(
            {
                "role": "user",
                "content": SPONTANEOUS_PROMPT.format(
                    instruction=instruction.strip()
                )
            }
        )

        if llm_provider is None:

            from cosmo.ai.llm.router import get_llm_router

            llm_provider = get_llm_router()

        if getattr(llm_provider, "supports_purpose", False):

            result = await llm_provider.generate(
                messages,
                purpose=purpose,
                max_tokens=max_tokens
            )

        else:

            result = await llm_provider.generate(
                messages
            )

        if getattr(result, "layer", None) == "template":
            return None

        text = getattr(result, "text", result)

        if not isinstance(text, str):
            return None

        emotion, text = parse_emotion(text)
        text, _tags = parse_data_tags(text)
        text = speech_filter(text)

        if not text:
            return None

        self.remember_phrases(text)

        return Reply(text, emotion)

    def _start_interjection(
        self,
        speech,
        done: dict | None = None
    ) -> InterjectionTimer | None:

        """
        F3.7 (latência) e F3.11 (emoção), só para o LLM; comandos
        locais nunca chegam aqui. Um timer só: no máximo uma por turno.
        """

        try:

            enabled, delay = interjection_settings()
            emotion_enabled, _ = emotion_interjection_settings()

            if not enabled and not emotion_enabled:
                return None

            if speech is not None:
                ready = lambda: speech.started or speech.finished
            else:
                done = done if done is not None else {"value": False}
                ready = lambda: done["value"]

            timer = InterjectionTimer(ready, delay if enabled else None)

            if emotion_enabled and speech is not None:
                speech.on_emotion = (
                    lambda emotion, head: self._emotion_interjection(
                        timer, emotion, head
                    )
                )

            return timer

        except Exception as error:

            logger.debug(f"Interjeição desligada neste turno: {error}")

            return None

    @staticmethod
    def _emotion_interjection(
        timer: "InterjectionTimer | None",
        emotion: str,
        head: str
    ) -> bool:

        """F3.11: às vezes, uma reação da emoção antes da 1ª frase."""

        if timer is None or timer.playing or timer.forced:
            return False

        try:

            enabled, _ = emotion_interjection_settings()

            if not enabled:
                return False

            phrase = pick_emotion_interjection(
                emotion,
                head,
                cached=timer.is_cached
            )

            return bool(phrase) and timer.trigger(phrase)

        except Exception as error:

            logger.debug(f"Interjeição da emoção pulada: {error}")

            return False

    # ---------------------------------------------------------
    # Pessoa na frente (F4 R2)
    # ---------------------------------------------------------

    def _person(self) -> dict | None:

        """
        Pessoa CONFIRMADA agora ("certo" + rosto visto há pouco); None:
        ninguém, "acho que é" ou rosto sumido (só as memórias globais).
        """

        try:

            from cosmo.vision.recognition.identity import face_identity

            return face_identity.confirmed_person()

        except Exception as error:

            logger.debug(f"Reconhecimento indisponível: {error}")

            return None

    def _turn_person(self) -> dict | None:

        """A pessoa do turno (lida uma vez no começo dele)."""

        turn = getattr(self, "_turn", None)

        if turn is not None:
            return turn["person"]

        return self._person()

    def _person_id(self) -> int | None:

        person = self._turn_person()

        return person["person_id"] if person else None

    def _person_style(self) -> dict | None:

        """Intimidade com quem está na frente: offsets e a linha."""

        try:

            from cosmo.cognition.people.intimacy import intimacy

            return intimacy.profile(self._turn_person())

        except Exception as error:

            logger.debug(f"Intimidade fora do prompt: {error}")

            return None

    def _note_turn(
        self,
        person_id: int | None
    ) -> None:

        try:

            from cosmo.cognition.people.intimacy import intimacy

            intimacy.note_turn(person_id)

        except Exception as error:

            logger.debug(f"Turno fora da intimidade: {error}")

    def _remember_request(
        self,
        user_text: str,
        person_id: int | None
    ) -> int | None:

        try:

            person = self._turn_person()
            name = (
                person["name"]
                if person and not person.get("provisional")
                and person.get("person_id") == person_id
                else None
            )

            return memory_manager.remember_request(
                user_text,
                person_id=person_id,
                name=name
            )

        except Exception as error:

            logger.warning(f"'Lembra que' não gravado: {error}")

            return None

    def _introduction(
        self,
        user_text: str
    ) -> str | None:

        try:

            from cosmo.cognition.people.introductions import (
                introductions
            )

            return introductions.handle_text(user_text)

        except Exception as error:

            logger.warning(f"Apresentação não tratada: {error}")

            return None

    # Comandos que apagam/desligam: na janela de continuação (sem wake
    # word) só valem se a pessoa chamou "cosmo" na frase.
    DESTRUCTIVE_COMMANDS = {
        "system_shutdown",
        "system_restart",
        "memory_clear",
    }

    async def generate(
        self,
        user_text: str,
        llm_provider=None,
        allow_destructive: bool = True,
        speech=None
    ) -> str:

        try:

            return await self._generate(
                user_text,
                llm_provider=llm_provider,
                allow_destructive=allow_destructive,
                speech=speech
            )

        finally:

            # A pessoa do turno não vaza para o próximo.
            self._turn = None

    async def _generate(
        self,
        user_text: str,
        llm_provider=None,
        allow_destructive: bool = True,
        speech=None
    ) -> str:

        """
        Resposta (Reply: texto sem a tag + emoção). Com `speech`
        (SpeechStream) e um LLM com streaming, as frases vão para a fala
        enquanto chegam; comandos locais e erros seguem sem streaming
        (speech.started fica False).
        """

        user_text = user_text.strip()

        if not user_text:
            return fallback_manager.stt_empty()

        # F4 R2: o turno é de quem está na frente agora, confirmado
        # (memória e intimidade por pessoa; None = só as globais). Lido
        # uma vez: prompt, memórias e gravação usam a mesma pessoa.
        self._turn = {"person": self._person()}
        person_id = self._person_id()
        explicit = None

        try:

            # F4.1: "esse sou eu, Gabriel", "não, eu sou X" e a resposta
            # ao "quem é você?" são tratados aqui, sem LLM.
            intro_reply = self._introduction(user_text)

            if intro_reply:

                conversation_manager.add_user_message(
                    user_text
                )

                conversation_manager.add_assistant_message(
                    intro_reply
                )

                return Reply(intro_reply, "feliz")

            local_command = local_command_parser.parse(
                user_text
            )

            if (
                local_command in self.DESTRUCTIVE_COMMANDS
                and not allow_destructive
            ):

                logger.info(
                    f"Comando {local_command} ignorado: veio da janela "
                    f"sem chamar 'cosmo'; segue como conversa"
                )

                local_command = None

            if local_command:

                response_text = local_command_handler.handle(
                    local_command
                )

                if response_text:

                    conversation_manager.add_user_message(
                        user_text
                    )

                    conversation_manager.add_assistant_message(
                        response_text
                    )

                    memory_manager.process_interaction(
                        user_text=user_text,
                        assistant_text=response_text,
                        extract_memories=False,
                        person_id=person_id
                    )

                    self._note_turn(person_id)

                    return response_text

            # "Lembra que X": gravado aqui, sem depender da marcação do
            # LLM (que fica ignorada neste turno para não duplicar).
            explicit = self._remember_request(user_text, person_id)

            messages = self.build_messages(
                user_text
            )

            if llm_provider is None:

                from cosmo.ai.llm.router import get_llm_router

                llm_provider = get_llm_router()

            streaming = can_stream(llm_provider, speech)

            # Sem streaming: "pronta" = a resposta inteira chegou.
            done = {"value": False}

            interjection = self._start_interjection(
                speech if streaming else None,
                done
            )

            try:

                if streaming:

                    response_text = await stream_llm(
                        llm_provider,
                        messages,
                        speech,
                        purpose="chat"
                    )

                else:

                    response_text = await call_llm(
                        llm_provider,
                        messages,
                        purpose="chat"
                    )

                    # F3.11 sem streaming: a emoção só se sabe agora;
                    # a reação toca antes da resposta.
                    self._emotion_interjection(
                        interjection,
                        getattr(response_text, "emotion", NEUTRAL),
                        str(response_text)
                    )

                    done["value"] = True

            finally:

                done["value"] = True

                if interjection is not None:
                    interjection.stop()

            self.remember_phrases(response_text)

            conversation_manager.add_user_message(
                user_text
            )

            conversation_manager.add_assistant_message(
                response_text
            )

            memory_manager.process_interaction(
                user_text=user_text,
                assistant_text=response_text,
                tags=getattr(response_text, "tags", ()),
                person_id=person_id,
                skip_remember=explicit is not None
            )

            self._note_turn(person_id)

            return response_text

        except Exception as error:

            logger.exception(
                f"Erro ao gerar resposta: {error}"
            )

            if speech is not None and speech.started:

                # A fala já começou: não emenda a frase de erro; o turno
                # fica no histórico com o que já foi falado.
                try:

                    conversation_manager.add_user_message(user_text)
                    conversation_manager.add_assistant_message(speech.text)

                except Exception as history_error:

                    logger.warning(
                        f"Falha ao guardar o turno interrompido: {history_error}"
                    )

                return Reply(speech.text, speech.emotion)

            return fallback_manager.llm_error()


response_generator = ResponseGenerator()