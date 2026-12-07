"""
Lista de curiosidades dinâmica (F3.8): 1 chamada de LLM por dia.

Logo depois da reflexão das 4h (personalidade evolutiva), lê os
aprendizados recentes, o que a pessoa falou nas últimas 24 h e as
perguntas que já existem, e pede até max_new perguntas novas em JSON
[{"kind", "question"}]. Ex.: aprendeu "tem uma gata chamada Mel" ->
"Do que a Mel gosta de brincar?".

- dedupe: texto normalizado igual ou palavras muito parecidas com
  qualquer pergunta que já existe (de qualquer status);
- teto: no máximo max_active perguntas abertas (as mais tentadas e
  velhas saem, status retired);
- origem: source = "llm" (as do YAML são "seed");
- sem LLM remoto ou sem cota: não faz nada (nunca o modelo local nem os
  templates).
"""

import asyncio
import hashlib
import json
import re
import time
import unicodedata

from datetime import datetime

from cosmo.core.config.settings_manager import config

from cosmo.core.logger.logger_manager import logger


DEFAULTS = {
    "enabled": True,
    # Não antes desta hora (e só depois da reflexão do dia, se ligada).
    "hour": 4,
    "max_new": 3,
    "max_active": 40,
    "llm_purpose": "curiosity",
    "llm_max_tokens": 300,
    "llm_timeout_seconds": 20,
    # Aprendizados desta janela entram no pedido.
    "learned_limit": 12,
    "said_hours": 24,
    "said_limit": 30,
    "check_seconds": 60,
}

STATE_DAY = "curiosity.generated_day"

KINDS = ("pessoa", "casa", "palavra", "visto")

# Palavras em comum (Jaccard) a partir das quais é a mesma pergunta.
DUPLICATE_SIMILARITY = 0.6

MIN_QUESTION_CHARS = 8
MAX_QUESTION_CHARS = 140

_STOP = frozenset(
    {
        "a",
        "o",
        "as",
        "os",
        "e",
        "de",
        "do",
        "da",
        "dos",
        "das",
        "que",
        "um",
        "uma",
        "voce",
        "pra",
        "para",
        "com",
        "no",
        "na",
        "em",
        "aqui",
        "eh",
        "qual",
        "quem",
        "como",
        "se",
        "seu",
        "sua",
        "mais",
    }
)

SYSTEM = (
    "Você monta a lista de curiosidades do Cosmo, um menino curioso de 11 "
    "anos que mora numa casa com uma família. Com base no que ele já "
    "aprendeu e no que o pessoal falou com ele, proponha até {max_new} "
    "perguntas NOVAS que ele faria, curtas e do jeito de um menino, que "
    "aprofundem o que ele aprendeu ou puxem um assunto que ele ainda não "
    'sabe, e que continuem valendo nos próximos dias (nada de "hoje" ou '
    '"amanhã"). Não repita nem reformule as perguntas que já existem. Tipos: '
    "pessoa (sobre quem mora aqui), casa (bichos, lugares, rotina), "
    "palavra (palavras ou expressões que ele ouviu), visto (o que ele vê "
    "por ali). Pergunta sobre uma pessoa específica da lista de pessoas: "
    '"kind": "pessoa" e "pessoa_id": o id dela (a pergunta é '
    "feita a ela, em segunda pessoa). "
    "Responda só com JSON, sem mais nada: "
    '[{{"kind": "pessoa", "question": "..."}}]. Se não houver '
    "nada bom, responda []."
)


def normalize(text: str) -> str:

    text = unicodedata.normalize("NFD", (text or "").lower())

    text = "".join(char for char in text if unicodedata.category(char) != "Mn")

    return " ".join(re.findall(r"[a-z0-9]+", text))


def _words(text: str) -> set:

    return {word for word in normalize(text).split() if word not in _STOP}


def is_duplicate(question: str, existing: list[str]) -> bool:

    norm = normalize(question)
    words = _words(question)

    for other in existing:
        if norm == normalize(other):
            return True

        other_words = _words(other)

        union = words | other_words

        if union and len(words & other_words) / len(union) >= DUPLICATE_SIMILARITY:
            return True

    return False


def parse_questions(text: str) -> list[tuple[str, str]]:
    """Resposta do LLM -> [(kind, question)] válidos (JSON tolerante)."""

    return [(kind, question) for kind, question, _ in parse_questions_full(text)]


def parse_questions_full(text: str) -> list[tuple[str, str, int | None]]:
    """Como parse_questions, com o pessoa_id (ou None) de cada uma."""

    text = (text or "").strip()

    start = text.find("[")
    end = text.rfind("]")

    data = None

    if start != -1 and end > start:
        try:
            data = json.loads(text[start : end + 1])

        except ValueError:
            data = None

    if data is None:
        try:
            data = json.loads(text)

        except ValueError:
            return []

    if isinstance(data, dict):
        data = data.get("perguntas") or data.get("questions") or []

    result = []

    for item in data if isinstance(data, list) else ():
        if not isinstance(item, dict):
            continue

        kind = normalize(str(item.get("kind") or ""))
        question = " ".join(str(item.get("question") or "").split())

        if kind not in KINDS:
            continue

        if not (MIN_QUESTION_CHARS <= len(question) <= MAX_QUESTION_CHARS):
            continue

        if "[" in question or "]" in question:
            continue

        if not question.endswith("?"):
            question = question.rstrip(".!") + "?"

        person_id = item.get("pessoa_id", item.get("person_id"))

        try:
            person_id = int(person_id) if person_id is not None else None

        except TypeError, ValueError:
            person_id = None

        if kind != "pessoa":
            person_id = None

        result.append((kind, question, person_id))

    return result


class CuriosityGenerator:
    def __init__(
        self,
        manager=None,
        cfg: dict | None = None,
        clock=time.time,
        now_fn=None,
        llm=None,
        reflection_day=None,
        sources=None,
        persons=None,
    ):

        settings = dict(DEFAULTS)
        settings.update(
            cfg
            if cfg is not None
            else (config.get("curiosity", "generate", default={}) or {})
        )

        self.cfg = settings
        self.enabled = bool(settings.get("enabled", True))
        self.clock = clock
        self.now_fn = now_fn or (lambda: datetime.fromtimestamp(self.clock()))

        self._manager = manager
        # llm(messages) -> texto (None/erro = nada a fazer).
        self._llm = llm or self._call_llm
        # Dia (YYYY-MM-DD) da última reflexão, ou None se ela está
        # desligada (aí só a hora conta).
        self._reflection_day = reflection_day or self._evolution_day
        # sources() -> (aprendizados, falas): os testes injetam.
        self._sources = sources or self._read_sources
        # persons() -> {id: nome} (F4 R2: perguntas para uma pessoa).
        self._persons = persons or self._read_persons

        self._running = False
        self.last_result: dict | None = None

    @property
    def manager(self):

        if self._manager is not None:
            return self._manager

        from cosmo.cognition.curiosity.curiosity_manager import curiosity_manager

        return curiosity_manager

    # ---------------------------------------------------------
    # Agenda
    # ---------------------------------------------------------

    async def run(self) -> None:
        """Task "CuriosityGenerator": confere a hora a cada minuto."""

        if not self.enabled or not self.manager.enabled:
            return

        logger.info(
            "Curiosidade: perguntas novas 1x/dia a partir das "
            f"{int(self.cfg['hour'])}h (depois da reflexão)"
        )

        while True:
            await asyncio.sleep(float(self.cfg["check_seconds"]))

            try:
                await self.maybe_generate()

            except asyncio.CancelledError:
                raise

            except Exception as error:
                logger.warning(f"Curiosidade: geração de perguntas falhou: {error}")

    def due(self) -> bool:

        now = self.now_fn()
        today = now.date().isoformat()

        if now.hour < int(self.cfg["hour"]):
            return False

        if self.manager.repo.get_state(STATE_DAY) == today:
            return False

        reflection = self._reflection_day()

        # Reflexão ligada: espera a de hoje acontecer primeiro.
        return reflection is None or reflection == today

    async def maybe_generate(self) -> list | None:

        if self._running or not self.enabled or not self.manager.enabled:
            return None

        self.manager.load()

        if not self.due():
            return None

        return await self.generate()

    # ---------------------------------------------------------
    # Geração
    # ---------------------------------------------------------

    def build_messages(
        self,
        learned: list[str],
        said: list[str],
        existing: list[str],
        persons: dict | None = None,
    ) -> list[dict]:

        lines = []

        if persons:
            lines.append("PESSOAS QUE ELE CONHECE (id: nome):")
            lines += [f"- {pid}: {name}" for pid, name in persons.items()]

        lines.append("O QUE O COSMO JÁ APRENDEU:")
        lines += [f"- {text}" for text in learned] or ["- (nada ainda)"]

        lines.append("O QUE O PESSOAL FALOU COM ELE (últimas 24 h):")
        lines += [f"- {text}" for text in said] or ["- (nada)"]

        lines.append("PERGUNTAS QUE JÁ EXISTEM (não repita):")
        lines += [f"- {text}" for text in existing] or ["- (nenhuma)"]

        return [
            {
                "role": "system",
                "content": SYSTEM.format(max_new=int(self.cfg["max_new"])),
            },
            {"role": "user", "content": "\n".join(lines)},
        ]

    async def generate(self) -> list:
        """Perguntas novas que entraram (lista de dicts)."""

        self._running = True

        try:
            return await self._generate()

        finally:
            self._running = False

    async def _generate(self) -> list:

        manager = self.manager
        today = self.now_fn().date().isoformat()

        # Marca o dia antes: falha não repete a chamada no mesmo dia.
        manager.repo.set_state(STATE_DAY, today)

        learned, said = self._sources()

        rows = manager.repo.all_questions()
        existing = [row["question"] for row in rows]
        active = [row["question"] for row in rows if row["status"] == "open"]

        if not learned and not said:
            logger.info(
                "Curiosidade: nada aprendido nem conversado; sem perguntas novas"
            )

            self.last_result = {"day": today, "added": 0, "mode": "skip"}

            return []

        try:
            persons = dict(self._persons() or {})

        except Exception as error:
            logger.debug(f"Curiosidade: pessoas indisponíveis ({error})")

            persons = {}

        messages = self.build_messages(learned, said, active[:40], persons)

        try:
            text = await asyncio.wait_for(
                self._llm(messages), timeout=float(self.cfg["llm_timeout_seconds"]) + 5
            )

        except asyncio.CancelledError:
            raise

        except Exception as error:
            logger.info(f"Curiosidade: sem perguntas novas hoje ({error})")

            self.last_result = {"day": today, "added": 0, "mode": "error"}

            return []

        added = []

        for kind, question, person_id in parse_questions_full(text or ""):
            # Só para uma pessoa que existe; senão vale para todo mundo.
            if person_id is not None and person_id not in persons:
                person_id = None

            if len(added) >= int(self.cfg["max_new"]):
                break

            if is_duplicate(question, existing):
                continue

            # Chave pelo texto: estável e única (rodar 2x não colide).
            key = (
                "llm_"
                + hashlib.sha1(normalize(question).encode("utf-8")).hexdigest()[:12]
            )

            if manager.add_item(key, kind, question, person_id=person_id, source="llm"):
                existing.append(question)
                added.append(
                    {
                        "key": key,
                        "kind": kind,
                        "question": question,
                        "person_id": person_id,
                    }
                )

        retired = manager.repo.retire_excess(int(self.cfg["max_active"]))

        self.last_result = {
            "day": today,
            "added": len(added),
            "retired": retired,
            "mode": "llm",
        }

        logger.info(
            f"Curiosidade: {len(added)} perguntas novas do LLM"
            + (f", {retired} aposentadas (teto)" if retired else "")
            + (": " + " | ".join(item["question"] for item in added) if added else "")
        )

        return added

    # ---------------------------------------------------------
    # Padrões reais (os testes injetam os seus)
    # ---------------------------------------------------------

    def _read_sources(self) -> tuple[list[str], list[str]]:

        from cosmo.data.database.repositories.memory_repository import memory_repository

        from cosmo.data.database.repositories.conversation_repository import (
            conversation_repository,
        )

        names = self._read_persons()

        learned = [
            (
                f"({names[row['person_id']]}) {row['content']}"
                if row["person_id"] in names
                else str(row["content"])
            )
            for row in memory_repository.get_memories_by_category("learned")
        ][: int(self.cfg["learned_limit"])]

        said = [
            str(row["message"])[:160]
            for row in conversation_repository.get_user_messages_since(
                hours=int(self.cfg["said_hours"]), limit=int(self.cfg["said_limit"])
            )
        ]

        return learned, said

    @staticmethod
    def _read_persons() -> dict:
        """Pessoas nomeadas {id: nome} (visitantes não entram)."""

        try:
            from cosmo.data.database.repositories.person_repository import (
                person_repository,
            )

            return {
                int(person["id"]): person["name"]
                for person in person_repository.list()
                if not person.get("provisional")
            }

        except Exception:
            return {}

    @staticmethod
    def _evolution_day() -> str | None:

        try:
            from cosmo.cognition.personality.evolution import personality_evolution

            if not personality_evolution.enabled:
                return None

            personality_evolution.load()

            return personality_evolution.state.get("last_reflection_day")

        except Exception:
            return None

    async def _call_llm(self, messages: list[dict]) -> str:

        from cosmo.ai.llm.router import get_llm_router
        from cosmo.ai.llm.types import LAYER_REMOTE

        result = await get_llm_router().generate(
            messages,
            purpose=str(self.cfg["llm_purpose"]),
            max_tokens=int(self.cfg["llm_max_tokens"]),
            timeout=float(self.cfg["llm_timeout_seconds"]),
            allow_local=False,
        )

        if getattr(result, "layer", None) != LAYER_REMOTE:
            raise RuntimeError("nenhum LLM remoto disponível")

        return getattr(result, "text", str(result))

    def snapshot(self) -> dict:

        return {
            "enabled": self.enabled,
            "last": self.last_result,
        }


curiosity_generator = CuriosityGenerator()
