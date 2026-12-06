"""
Variedade (F3.3).

- pick_fresh / FreshPicker: sorteio de frases prontas sem repetir a
  última usada (helper genérico; os templates do comportamento e as
  respostas offline já fazem o mesmo do jeito deles).
- RecentPhrases: as últimas aberturas e frases marcantes do Cosmo, em
  memória e num JSON pequeno em data/state/, viram a linha curta
  "Evite repetir: ..." no fim do prompt.
"""

import json
import os
import random
import re

from collections import deque
from pathlib import Path

from cosmo.core.logger.logger_manager import logger


BASE_DIR = Path(__file__).resolve().parents[3]

STATE_FILE_NAME = "recent_phrases.json"

MAX_ITEMS = 8

# Linha inteira: até ~25 tokens.
AVOID_MAX_CHARS = 100

AVOID_PREFIX = "Evite repetir: "

# Abertura: começo da 1ª frase, até estas palavras.
OPENING_WORDS = 3

# Frase marcante: exclamação curta ("Que demais!").
MARK_MAX_WORDS = 4

# Fecho: pergunta do fim, pelo começo ("E você, já viu?" -> "E você, …?").
CLOSING_WORDS = 2


def pick_fresh(
    options,
    last: str | None = None,
    rng=None
):

    """Sorteia uma opção diferente da última (se houver outra)."""

    options = list(options or ())

    if not options:
        return None

    pool = [
        option
        for option in options
        if option != last
    ] or options

    return (rng or random).choice(pool)


class FreshPicker:

    """pick_fresh com a última escolha guardada por chave."""

    def __init__(
        self,
        rng=None
    ):

        self.rng = rng
        self.last: dict[str, str] = {}

    def pick(
        self,
        key: str,
        options,
        rng=None
    ):

        choice = pick_fresh(
            options,
            self.last.get(key),
            rng or self.rng
        )

        if choice is not None:
            self.last[key] = choice

        return choice


def _state_dir() -> Path:

    if os.environ.get("COSMO_STATE_DIR"):
        return Path(os.environ["COSMO_STATE_DIR"])

    return BASE_DIR / "cosmo" / "data" / "state"


_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")


def _key(text: str) -> str:

    return re.sub(r"[^\w ]+", "", text.lower()).strip()


def extract_phrases(text: str) -> list[str]:

    """
    Abertura (começo da 1ª frase) e exclamações curtas da resposta.
    "Nossa, que legal! Eu também gosto. Que demais!" ->
    ["Nossa, que legal", "Que demais!"]
    """

    sentences = [
        part.strip()
        for part in _SENTENCE_END.split((text or "").strip())
        if part.strip()
    ]

    if not sentences:
        return []

    words = sentences[0].split()

    if len(words) <= OPENING_WORDS:
        opening = sentences[0]

    else:
        opening = " ".join(words[:OPENING_WORDS]).rstrip(",;:—-")

    found = [opening]

    for sentence in sentences[1:]:

        if (
            sentence.endswith("!")
            and len(sentence.split()) <= MARK_MAX_WORDS
        ):
            found.append(sentence)

    last = sentences[-1]

    if len(sentences) > 1 and last.endswith("?"):

        words = last.split()

        if len(words) <= CLOSING_WORDS:
            found.append(last)

        else:
            found.append(" ".join(words[:CLOSING_WORDS]) + " …?")

    return found


class RecentPhrases:

    def __init__(
        self,
        path: Path | str | None = None,
        max_items: int = MAX_ITEMS
    ):

        self.path = Path(path) if path else None
        self.items: deque = deque(maxlen=max_items)
        self._loaded = False

    @property
    def file(self) -> Path:

        return self.path or _state_dir() / STATE_FILE_NAME

    def load(self) -> None:

        if self._loaded:
            return

        self._loaded = True

        try:

            if not self.file.exists():
                return

            data = json.loads(self.file.read_text(encoding="utf-8"))

            for item in data.get("items", [])[-self.items.maxlen:]:

                if isinstance(item, str) and item.strip():
                    self.items.append(item.strip())

        except Exception as error:

            logger.info(f"Frases recentes não carregadas: {error}")

    def save(self) -> None:

        try:

            self.file.parent.mkdir(parents=True, exist_ok=True)

            tmp = self.file.with_name(self.file.name + ".tmp")
            tmp.write_text(
                json.dumps({"items": list(self.items)}, ensure_ascii=False),
                encoding="utf-8"
            )
            tmp.replace(self.file)

        except Exception as error:

            logger.info(f"Frases recentes não gravadas: {error}")

    def record(
        self,
        text: str
    ) -> None:

        """Guarda as frases da resposta (a mais nova no fim)."""

        self.load()

        phrases = extract_phrases(text)

        if not phrases:
            return

        for phrase in phrases:

            key = _key(phrase)

            if not key:
                continue

            for old in list(self.items):

                if _key(old) == key:
                    self.items.remove(old)

            self.items.append(phrase)

        self.save()

    def avoid_line(
        self,
        max_chars: int = AVOID_MAX_CHARS
    ) -> str:

        """'Evite repetir: "Nossa, que legal", "Caramba!".' (mais novas primeiro)."""

        self.load()

        chosen = []
        size = len(AVOID_PREFIX) + 1

        for item in reversed(self.items):

            piece = f'"{item}"'
            extra = len(piece) + (2 if chosen else 0)

            if size + extra > max_chars:
                break

            chosen.append(piece)
            size += extra

        if not chosen:
            return ""

        return f"{AVOID_PREFIX}{', '.join(chosen)}."

    def clear(self) -> None:

        self.items.clear()
        self._loaded = True


recent_phrases = RecentPhrases()
