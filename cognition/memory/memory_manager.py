# cosmo/cognition/memory/memory_manager.py

"""
Memória do Cosmo (F3.5/F3.6/F3.8).

- Extração: vem da saída estruturada do LLM (marcações no fim da
  resposta, ver speech_stream.DataTagReader), nunca de regex na fala.
  "[lembrar: ...]" só é pedido ao modelo com memory.extraction_enabled;
  "[aprendi: ...]" vem da curiosidade (F3.8).
- Validação: texto vazio, curto ou ruído não é gravado (memory_filter).
- Busca: SQLite FTS5 (memory_repository.search).
- Injeção no prompt: memórias relevantes (memory.retrieval_enabled) e
  aprendizados da curiosidade (até memory.learned_limit).
- person_id (F4 R2): cada memória é de quem estava na frente no turno
  (reconhecimento facial), ou global (None). A busca traz as da pessoa e
  as globais, nunca as de outra pessoa. Visitante provisório também tem.
- "Lembre que X": gravado direto, sem depender do LLM (remember_request).
"""

import re
import unicodedata

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.data.database.repositories.user_repository import (
    user_repository
)

from cosmo.data.database.repositories.memory_repository import (
    memory_repository
)

from cosmo.data.database.repositories.conversation_repository import (
    conversation_repository
)

from cosmo.cognition.memory.memory_filter import (
    memory_filter
)


CATEGORY_LEARNED = "learned"
CATEGORY_EXPLICIT = "explicit"

TAG_LEARNED = "aprendi"
TAG_REMEMBER = "lembrar"
TAG_DECLINED = "recusou"

MAX_MEMORY_CHARS = 200

# F3.5 (desligado por padrão): pedido de "[lembrar: ...]" ao modelo.
# "Cosmo, lembra que eu gosto de pizza" (por frase).
# Pedido para lembrar (por frase, sobre o texto sem acento). Só
# imperativos claros: "lembre (de) que", "lembre-se de que", "guarda",
# "grava", "anota", "não esquece que".
REMEMBER_PATTERN = re.compile(
    r"^ *(?:(?:cosmo|ei|oi) +)*"
    r"(?:lembre(?: +se)?|lembra +se|guarda|grava|anota|nao +esquec[ea])"
    r"(?: +(?:ai|bem|isso))?(?: +(?:de|disso))? +(?:que|isso) +(?P<what>\S.{3,})$"
)

# "Lembra que X" também é pergunta ("lembra que a gente foi no parque?"):
# só vale sem "?" e sem puxar uma lembrança compartilhada.
REMEMBER_WEAK_PATTERN = re.compile(
    r"^ *(?:(?:cosmo|ei|oi) +)*lembra +(?:de +)?que +(?P<what>\S.{3,})$"
)

REMEMBER_WEAK_EXCLUDE = re.compile(
    r"^(?:a +gente|voce|voces|tu|nos|quando|aquel[ea]s?|daquel[ea]s?|"
    r"naquel[ea]s?|aquilo|o +dia|a +vez|da +vez|do +dia|na +vez|no +dia)\b"
    r"|\b(?:ontem|anteontem|aquela +vez|outro +dia)\b"
)

EXTRACTION_RULE = (
    "Se a pessoa pedir para você lembrar de algo ou contar algo duradouro "
    "sobre ela ou a casa (um gosto, o nome de um bicho, uma rotina), "
    "escreva no fim, numa linha separada, [lembrar: frase curta]."
)


def _plain(text: str) -> str:

    """
    Minúsculas sem acento; o que não é letra/número vira espaço. Mesmo
    tamanho do texto: índices valem no original.
    """

    out = []

    for char in (text or "").lower():

        base = unicodedata.normalize("NFD", char)[0]

        out.append(base if base.isalnum() else " ")

    return "".join(out)


def _settings() -> dict:

    return config.get("memory", default={}) or {}


class MemoryManager:

    def __init__(
        self
    ):

        self.default_user_name = "Gabriel"

        try:
            memory_repository.ensure_schema()

        except Exception as error:

            logger.warning(
                f"Memórias: migração do banco falhou ({error})"
            )

        self.default_user = user_repository.get_or_create_user(
            name=self.default_user_name,
            trust_level=10
        )

        self.default_user_id = self.default_user["id"]

    # ---------------------------------------------------------
    # Config
    # ---------------------------------------------------------

    @property
    def retrieval_enabled(self) -> bool:

        return bool(_settings().get("retrieval_enabled", False))

    @property
    def extraction_enabled(self) -> bool:

        return bool(_settings().get("extraction_enabled", False))

    @property
    def learned_enabled(self) -> bool:

        return bool(_settings().get("learned_enabled", True))

    # ---------------------------------------------------------
    # Conversa
    # ---------------------------------------------------------

    def process_interaction(
        self,
        user_text: str,
        assistant_text: str,
        save_conversation: bool = True,
        tags=None,
        person_id: int | None = None,
        **_ignored
    ) -> None:

        """
        Guarda o turno e trata as marcações da resposta (F3.5/F3.8).
        Aceita extract_memories=... por compatibilidade (não há mais
        extração da fala).
        """

        user_text = (user_text or "").strip()
        assistant_text = (assistant_text or "").strip()

        if not user_text or not assistant_text:
            return

        if save_conversation:
            self.save_conversation(
                user_text=user_text,
                assistant_text=assistant_text
            )

        if tags:
            self.handle_tags(
                tags,
                person_id=person_id,
                skip_remember=bool(_ignored.get("skip_remember"))
            )

    def save_conversation(
        self,
        user_text: str,
        assistant_text: str
    ) -> None:

        conversation_repository.add_message(
            user_id=self.default_user_id,
            role="user",
            message=user_text
        )

        conversation_repository.add_message(
            user_id=self.default_user_id,
            role="assistant",
            message=assistant_text
        )

    def handle_tags(
        self,
        tags,
        person_id: int | None = None,
        skip_remember: bool = False
    ) -> None:

        """
        Marcações da resposta: [aprendi]/[recusou] vão para a
        curiosidade (só valem com uma pergunta pendente); [lembrar] vira
        memória se a extração geral estiver ligada.
        """

        for name, value in tags or ():

            try:

                if name in (TAG_LEARNED, TAG_DECLINED):

                    from cosmo.cognition.curiosity.curiosity_manager import (
                        curiosity_manager
                    )

                    if name == TAG_LEARNED:
                        curiosity_manager.on_learned(value)

                    else:
                        curiosity_manager.on_declined()

                elif (
                    name == TAG_REMEMBER
                    and self.extraction_enabled
                    and not skip_remember
                ):

                    self.save_memory(
                        CATEGORY_EXPLICIT,
                        value,
                        importance=4,
                        person_id=person_id
                    )

            except Exception as error:

                logger.warning(
                    f"Memórias: marcação [{name}] não tratada: {error}"
                )

    def save_memory(
        self,
        category: str,
        content: str,
        importance: int = 3,
        person_id: int | None = None,
        min_length: int | None = None
    ) -> int | None:

        """id da memória gravada (None: filtrada, vazia ou repetida)."""

        content = " ".join(str(content or "").split())[:MAX_MEMORY_CHARS]
        content = content.strip().rstrip(".").strip()

        if content:
            content = content[0].upper() + content[1:] + "."

        if not memory_filter.is_valid(
            {"content": content},
            min_length=min_length
        ):

            logger.info(
                f"Memória descartada pelo filtro ({category}, "
                f"{len(content)} caracteres)"
            )

            return None

        memory_id = memory_repository.add_memory_if_new_id(
            user_id=self.default_user_id,
            category=category,
            content=content,
            importance=importance,
            person_id=person_id
        )

        if memory_id is not None:

            logger.info(
                f"Memória salva ({category}"
                f"{f', pessoa {person_id}' if person_id is not None else ''}"
                f"): {content}"
            )

            try:

                from cosmo.cognition.people.intimacy import intimacy

                intimacy.on_memory(person_id, category)

            except Exception as error:

                logger.debug(f"Intimidade não atualizada: {error}")

        return memory_id

    def remember_request(
        self,
        user_text: str,
        person_id: int | None = None,
        name: str | None = None
    ) -> int | None:

        """
        "Lembra que eu gosto de pizza" -> memória explícita da pessoa,
        gravada aqui (o LLM só responde). id ou None se não era pedido.
        """

        if not self.extraction_enabled:
            return None

        # Frases com o pontuador que as fechou ("?" = pergunta).
        for sentence, end in re.findall(
            r"([^.!?;]+)([.!?;]*)",
            user_text or ""
        ):

            question = "?" in end

            plain = _plain(sentence)
            found = REMEMBER_PATTERN.match(plain)

            if not found:

                found = REMEMBER_WEAK_PATTERN.match(plain)

                if (
                    not found
                    or question
                    or REMEMBER_WEAK_EXCLUDE.search(found.group("what"))
                ):
                    continue

            # Mesmo tamanho: o trecho sai do original, com acentos.
            what = sentence[found.start("what"):].strip(" ,:;")

            if name:
                what = f"{name} pediu para lembrar: {what}"

            return self.save_memory(
                CATEGORY_EXPLICIT,
                what,
                importance=5,
                person_id=person_id
            )

        return None

    # ---------------------------------------------------------
    # Prompt
    # ---------------------------------------------------------

    def build_memory_context(
        self,
        user_text: str,
        limit: int | None = None,
        person_id: int | None = None
    ) -> str:

        """
        Memórias gerais relevantes (FTS5). Vazio com
        memory.retrieval_enabled: false (F3.5 adiada).
        """

        if not self.retrieval_enabled:
            return ""

        limit = int(limit or _settings().get("retrieval_limit", 5))

        memories = memory_repository.search(
            user_text,
            limit=limit,
            exclude_categories=(CATEGORY_LEARNED,),
            person_id=person_id
        )

        # Pedidos explícitos da pessoa ("lembra que...") valem sempre,
        # mesmo sem palavra em comum com a fala.
        if person_id is not None:

            seen = {memory["id"] for memory in memories}

            for memory in memory_repository.scoped_memories(person_id, limit):

                if (
                    memory["category"] == CATEGORY_EXPLICIT
                    and memory["id"] not in seen
                    and len(memories) < limit + 2
                ):
                    memories = [*memories, memory]

        return "\n".join(
            f"- {memory['content']}"
            for memory in memories
        )

    def learned_context(
        self,
        user_text: str,
        limit: int | None = None,
        person_id: int | None = None
    ) -> str:

        """Até ~3 aprendizados relevantes à fala (F3.8, via FTS5)."""

        if not self.learned_enabled:
            return ""

        limit = int(limit or _settings().get("learned_limit", 3))

        memories = memory_repository.search(
            user_text,
            limit=limit,
            categories=(CATEGORY_LEARNED,),
            person_id=person_id
        )

        return "\n".join(
            f"- {memory['content']}"
            for memory in memories
        )

    def extraction_rule(self) -> str:

        return EXTRACTION_RULE if self.extraction_enabled else ""

    # ---------------------------------------------------------
    # Comandos locais e WebUI
    # ---------------------------------------------------------

    def get_recent_memories(
        self,
        limit: int = 10,
        person_id: int | None = None
    ) -> list:

        """
        "O que você lembra sobre mim": as de quem está na frente; sem
        ninguém reconhecido, as globais.
        """

        return memory_repository.scoped_memories(
            person_id,
            limit=limit
        )

    def clear_user_memory(
        self
    ) -> None:

        """
        Manutenção/testes: apaga as memórias GLOBAIS. Nenhum comando de
        voz chega aqui (o "esquece tudo sobre mim" usa clear_all_memories
        com a pessoa confirmada).
        """

        memory_repository.delete_scoped(None)

    def list_memory_context(
        self,
        limit: int = 10,
        person_id: int | None = None
    ) -> str:

        memories = self.get_recent_memories(
            limit=limit,
            person_id=person_id
        )

        if not memories:
            return (
                "Não tenho memórias persistentes registradas sobre você."
            )

        return "\n".join(
            f"- [{memory['category']}] {memory['content']}"
            for memory in memories
        )

    def clear_all_memories(
        self,
        person_id: int | None = None
    ) -> int:

        """
        "Esquece tudo sobre mim": só as memórias da pessoa confirmada.
        Sem pessoa (None) não apaga nada: nunca as globais nem as de
        outra pessoa.
        """

        if person_id is None:
            return 0

        return memory_repository.delete_scoped(person_id)


memory_manager = MemoryManager()
