"""
Fala em partes (F1.5) e emoção da resposta (F1.6).

A resposta do LLM começa com a emoção entre colchetes, por exemplo
"[curioso] Sério? Como assim?". A tag vira a expressão do rosto e nunca
é falada nem vai para o histórico. Tag ausente, desconhecida ou mal
formada = "neutro".

No streaming, SpeechStream recebe o texto aos pedaços (do LLMRouter),
separa a tag do início, corta frases completas e entrega cada uma à fala
(fila lida pelo TTSPipeline), para a 1ª frase tocar enquanto o resto
ainda chega.
"""

import asyncio
import re
import unicodedata


NEUTRAL = "neutro"

EMOTIONS = (
    "neutro",
    "feliz",
    "curioso",
    "surpreso",
    "triste",
    "sem_graca",
    "bravo",
    "sonolento",
)

# Variações que o modelo às vezes usa (já normalizadas).
EMOTION_ALIASES = {
    "neutra": "neutro",
    "normal": "neutro",
    "calmo": "neutro",
    "feliz": "feliz",
    "alegre": "feliz",
    "animado": "feliz",
    "empolgado": "feliz",
    "contente": "feliz",
    "rindo": "feliz",
    "curiosa": "curioso",
    "pensativo": "curioso",
    "intrigado": "curioso",
    "confuso": "curioso",
    "surpresa": "surpreso",
    "surpresa_boa": "surpreso",
    "espantado": "surpreso",
    "chocado": "surpreso",
    "tristeza": "triste",
    "chateado": "triste",
    "preocupado": "triste",
    "preocupada": "triste",
    "sem_jeito": "sem_graca",
    "sem_graca": "sem_graca",
    "semgraca": "sem_graca",
    "envergonhado": "sem_graca",
    "timido": "sem_graca",
    "constrangido": "sem_graca",
    "brava": "bravo",
    "irritado": "bravo",
    "zangado": "bravo",
    "emburrado": "bravo",
    "com_raiva": "bravo",
    "sono": "sonolento",
    "com_sono": "sonolento",
    "cansado": "sonolento",
    "sonolenta": "sonolento",
}

# Uma tag no início: espaços, negrito/itálico, "[...]" ou "(...)",
# negrito de novo e ":" ou "-" opcionais.
_LEADING_TAG = re.compile(
    r"^\s*[*_]*\s*[\[(]\s*([^\[\]()\n.!?]{1,24}?)\s*[\])]\s*[*_]*\s*[:\-–]?\s*",
)

_NAMES = "|".join(
    sorted(
        {*EMOTIONS, "sem graça", *EMOTION_ALIASES},
        key=len,
        reverse=True
    )
).replace("_", "[ _]")

# Tag sem fecho, mas com nome conhecido ("[feliz Oi!").
_LOOSE_TAG = re.compile(
    r"^\s*[*_]*\s*[\[(]\s*(" + _NAMES + r")\b\s*[\])]?\s*[*_]*\s*[:\-–]?\s*",
    re.IGNORECASE
)

# Tag de emoção conhecida no meio do texto (o modelo às vezes repete).
_INLINE_TAG = re.compile(
    r"\s*[*_]*[\[(]\s*(?:" + _NAMES + r")\s*[\])][*_]*",
    re.IGNORECASE
)

# Quanto texto esperar pela tag antes de desistir (no streaming).
TAG_WAIT_CHARS = 40

# Fim de frase: . ! ? … (repetidos), aspas/parênteses de fecho e espaço.
_BOUNDARY = re.compile(
    r"[.!?…]+[\"'”’)\]]*\s+"
)

MIN_SENTENCE_CHARS = 12


def _normalize(name: str) -> str:

    name = unicodedata.normalize("NFD", name.lower().strip())

    name = "".join(
        char
        for char in name
        if unicodedata.category(char) != "Mn"
    )

    return re.sub(r"[\s\-]+", "_", name)


def emotion_from_name(name: str | None) -> str:

    """Nome da tag -> emoção conhecida (desconhecida = neutro)."""

    if not name:
        return NEUTRAL

    key = _normalize(name)

    if key in EMOTIONS:
        return key

    return EMOTION_ALIASES.get(key, NEUTRAL)


def strip_inline_tags(text: str) -> str:

    return _INLINE_TAG.sub("", text or "")


def parse_emotion(text: str) -> tuple[str, str]:

    """
    "[Feliz] Oi!" -> ("feliz", "Oi!"). Sem tag: ("neutro", texto).
    Tag com cara de tag mas desconhecida sai do texto do mesmo jeito.
    """

    text = text or ""

    match = _LEADING_TAG.match(text) or _LOOSE_TAG.match(text)

    if match is None:
        return NEUTRAL, strip_inline_tags(text).strip()

    return (
        emotion_from_name(match.group(1)),
        strip_inline_tags(text[match.end():]).strip(),
    )


class TagReader:

    """Separa a tag do início de um texto que chega aos pedaços."""

    def __init__(self):

        self.buffer = ""
        self.resolved = False
        self.emotion = NEUTRAL

    def feed(
        self,
        chunk: str
    ) -> str:

        """Devolve o texto já livre da tag ("" enquanto espera)."""

        if self.resolved:
            return chunk

        self.buffer += chunk

        head = self.buffer.lstrip().lstrip("*_").lstrip()

        if not head:
            return ""

        if head[0] not in "[(":
            return self._resolve(None)

        match = _LEADING_TAG.match(self.buffer)

        if match is not None:

            # Espera o caractere seguinte: "**" e ":" depois da tag
            # também saem.
            rest = self.buffer[match.end():]

            if rest or len(self.buffer) >= TAG_WAIT_CHARS:
                return self._resolve(match)

            return ""

        closing = any(mark in head for mark in "])")

        if closing or len(self.buffer) >= TAG_WAIT_CHARS:
            # Mal formada: neutro, a não ser que o nome seja conhecido.
            return self._resolve(_LOOSE_TAG.match(self.buffer))

        return ""

    def flush(self) -> str:

        if self.resolved:
            return ""

        return self._resolve(
            _LEADING_TAG.match(self.buffer)
            or _LOOSE_TAG.match(self.buffer)
        )

    def _resolve(
        self,
        match
    ) -> str:

        self.resolved = True

        if match is None:
            text = self.buffer

        else:
            self.emotion = emotion_from_name(match.group(1))
            text = self.buffer[match.end():]

        self.buffer = ""

        return text


class SentenceSplitter:

    """
    Corta frases completas: . ! ? ou … seguidos de espaço (ou o fim do
    stream). Frase com menos de min_chars junta com a seguinte.
    """

    def __init__(
        self,
        min_chars: int = MIN_SENTENCE_CHARS
    ):

        self.min_chars = min_chars
        self.buffer = ""

    def feed(
        self,
        chunk: str
    ) -> list[str]:

        self.buffer += chunk or ""

        sentences = []
        start = 0

        for match in _BOUNDARY.finditer(self.buffer):

            candidate = self.buffer[start:match.end()].strip()

            if len(candidate) < self.min_chars:
                continue

            sentences.append(candidate)
            start = match.end()

        self.buffer = self.buffer[start:]

        return sentences

    def flush(self) -> str:

        rest = self.buffer.strip()
        self.buffer = ""

        return rest


def split_sentences(
    text: str,
    min_chars: int = MIN_SENTENCE_CHARS
) -> list[str]:

    splitter = SentenceSplitter(min_chars)

    parts = splitter.feed(text)
    rest = splitter.flush()

    if rest:
        parts.append(rest)

    return parts


class SpeechStream:

    """
    Destino do texto do LLM em streaming (sink do LLMRouter).

    - feed(texto): tag do início -> emoção; frases completas -> fala;
    - committed: alguma frase já foi para a fala (o roteador não troca
      mais de provider);
    - reset(): falha antes da 1ª frase; o próximo provider começa do zero;
    - finish(): fim do stream (com drop_partial, o pedaço sem fim de
      frase de um stream que caiu não é falado);
    - sentences(): frases para o TTS até close().
    """

    def __init__(
        self,
        on_start=None,
        text_filter=None,
        min_chars: int = MIN_SENTENCE_CHARS
    ):

        self.on_start = on_start
        self.text_filter = text_filter
        self.min_chars = min_chars

        self.queue: asyncio.Queue = asyncio.Queue()
        self.parts: list[str] = []
        self.started = False
        self.closed = False
        self.finished = False

        self._new_parsers()

    def _new_parsers(self) -> None:

        self._tag = TagReader()
        self._splitter = SentenceSplitter(self.min_chars)

    @property
    def committed(self) -> bool:

        return self.started

    @property
    def emotion(self) -> str:

        return self._tag.emotion

    @property
    def text(self) -> str:

        return " ".join(self.parts).strip()

    @property
    def first_text(self) -> str:

        return self.parts[0] if self.parts else ""

    async def feed(
        self,
        chunk: str
    ) -> None:

        if self.finished or not chunk:
            return

        text = self._tag.feed(chunk)

        if not text:
            return

        for sentence in self._splitter.feed(text):
            await self._emit(sentence)

    def reset(self) -> None:

        if self.started:
            return

        self._new_parsers()

    async def finish(
        self,
        drop_partial: bool = False
    ) -> None:

        if self.finished:
            return

        text = self._tag.flush()

        for sentence in self._splitter.feed(text):
            await self._emit(sentence)

        rest = self._splitter.flush()

        self.finished = True

        if rest and not drop_partial:
            await self._emit(rest)

    async def _emit(
        self,
        sentence: str
    ) -> None:

        sentence = strip_inline_tags(sentence)

        if self.text_filter is not None:
            sentence = self.text_filter(sentence)

        sentence = (sentence or "").strip()

        if not sentence:
            return

        self.parts.append(sentence)

        if not self.started:

            self.started = True

            if self.on_start is not None:
                await self.on_start(self)

        if not self.closed:
            self.queue.put_nowait(sentence)

    def close(self) -> None:

        """Sem mais frases: o TTS termina depois da última."""

        if not self.closed:

            self.closed = True
            self.queue.put_nowait(None)

    async def sentences(self):

        while True:

            sentence = await self.queue.get()

            if sentence is None:
                return

            yield sentence
