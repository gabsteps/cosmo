"""
Curiosidade como mecânica (F3.8) com os limites do personagem (F3.9).

O Cosmo tem uma lista de "coisas que quero saber" (curiosities.yaml +
o que for adicionado em runtime, tabela curiosities). O BehaviorEngine
pergunta UMA de cada vez (comportamento com a condição curiosity: true):
alguém presente, fora do silêncio, dentro do limite de falas por hora e
com cooldown generoso (curiosity.interval_minutes, sorteado).

Depois da pergunta, ela fica pendente: o próximo turno da conversa leva
ao LLM um aviso pedindo a marcação "[aprendi: ...]" (vira memória
category=learned, que volta ao prompt via FTS) ou "[recusou]".

Limites (F3.9; sem filtro de dados sensíveis, decisão do Gabriel):
- aprendizado vazio ou ruído não é guardado (conta como sem resposta);
- sem insistência: ignorada, recusada ou sem resposta clara, a pergunta
  só volta dias depois (retry_days) e desiste após max_attempts;
- "agora não, Cosmo" (frases quiet) ou [recusou]: encerra e a
  curiosidade inteira esfria (decline_cooldown_minutes).
"""

import random
import time

from pathlib import Path

import yaml

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.data.database.repositories.curiosity_repository import (
    STATUS_DROPPED,
    STATUS_LEARNED,
    STATUS_OPEN,
    curiosity_repository
)


DEFAULT_CATALOG_PATH = Path(__file__).resolve().parent / "curiosities.yaml"


def _current_person_id() -> int | None:

    """
    Pessoa confirmada agora ("certo" + rosto visto há pouco), sem
    carregar a visão se não estiver; "acho que é" não conta.
    """

    import sys

    module = sys.modules.get("cosmo.vision.recognition.identity")
    identity = getattr(module, "face_identity", None) if module else None

    return identity.confirmed_person_id() if identity is not None else None

KINDS = ("pessoa", "casa", "palavra", "visto")

OUTCOME_ASKED = "asked"
OUTCOME_LEARNED = "learned"
OUTCOME_DECLINED = "declined"
OUTCOME_IGNORED = "ignored"
OUTCOME_UNCLEAR = "unclear"

STATE_NEXT_AT = "curiosity.next_allowed_at"

# Aprendizado mais curto aceito (o mínimo geral do filtro é maior).
LEARNED_MIN_CHARS = 3

DEFAULTS = {
    "enabled": True,
    # Comportamento do behaviors.yaml que faz as perguntas.
    "behavior_id": "curiosidade",
    # Intervalo entre perguntas (sorteado entre os dois, em minutos).
    "interval_minutes": [30, 60],
    # "Agora não" / [recusou]: a curiosidade toda esfria.
    "decline_cooldown_minutes": 240,
    # Pergunta ignorada (ninguém respondeu).
    "ignored_cooldown_minutes": 90,
    # Quando a MESMA pergunta pode voltar, por desfecho (dias).
    "retry_days": {
        OUTCOME_IGNORED: 3,
        OUTCOME_DECLINED: 14,
        OUTCOME_UNCLEAR: 2,
    },
    # Depois disto, desiste da pergunta.
    "max_attempts": 3,
    # Pergunta pendente sem resposta por este tempo = ignorada.
    "answer_window_seconds": 180,
    "catalog_path": None,
}

PENDING_PROMPT = (
    "PERGUNTA QUE VOCÊ FEZ: você perguntou \"{spoken}\" e quer muito "
    "saber. Se a pessoa responder de verdade, reaja do seu jeito e, no "
    "fim, numa linha separada, escreva [aprendi: só o fato, frase curta em "
    "terceira pessoa, sem dizer quem descobriu]. Resposta vaga (\"sei lá\", "
    "\"depende\"): não marque nada. Se ela não quiser responder, disser "
    "\"agora não\" ou mudar de assunto, aceite na boa, não insista e "
    "escreva no fim [recusou]."
)


class CuriosityManager:

    def __init__(
        self,
        cfg: dict | None = None,
        repository=None,
        clock=time.time,
        rng: random.Random | None = None,
        catalog_path=None,
        memory=None,
        person_getter=None
    ):

        settings = dict(DEFAULTS)
        settings.update(
            cfg
            if cfg is not None
            else (config.get("curiosity", default={}) or {})
        )

        self.cfg = settings
        self.enabled = bool(settings.get("enabled", True))
        self.behavior_id = str(settings.get("behavior_id") or "curiosidade")

        self.repo = repository or curiosity_repository
        self.clock = clock
        self.rng = rng or random.Random()
        self.catalog_path = Path(
            catalog_path
            or settings.get("catalog_path")
            or DEFAULT_CATALOG_PATH
        )
        self._memory = memory
        # Quem está na frente (F4 R2): perguntas "pessoa" são por pessoa.
        self._person_getter = person_getter or _current_person_id

        # {"id", "key", "kind", "question", "person_id", "spoken", "at"}
        self.pending: dict | None = None
        self.next_allowed_at = 0.0
        self.last_outcome: str | None = None
        self.last_kind: str | None = None

        self._loaded = False
        self._attached = False

    # ---------------------------------------------------------
    # Carga
    # ---------------------------------------------------------

    def load(self) -> None:

        if self._loaded:
            return

        self._loaded = True

        try:

            self.sync_catalog()

            self.next_allowed_at = float(
                self.repo.get_state(STATE_NEXT_AT, 0) or 0
            )

        except Exception as error:

            logger.warning(
                f"Curiosidade: lista não carregada ({error})"
            )

    def sync_catalog(self) -> int:

        """
        YAML -> banco (idempotente). Item novo entra; item nunca
        perguntado (0 tentativas) acompanha o texto do YAML e é desativado
        se sumiu dele (ou ficou inválido/sensível). Item já perguntado
        não muda. Devolve quantos entraram.
        """

        try:

            with open(self.catalog_path, "r", encoding="utf-8") as file:
                data = yaml.safe_load(file) or {}

        except Exception as error:

            logger.warning(
                f"Curiosidade: catálogo {self.catalog_path} ilegível: {error}"
            )

            return 0

        added = 0
        updated = 0
        valid_keys = set()

        for item in data.get("curiosities") or ():

            if not isinstance(item, dict):
                continue

            key = str(item.get("key") or "").strip()

            if self.add_item(
                key,
                item.get("kind"),
                item.get("question"),
                source="seed"
            ):
                added += 1
                valid_keys.add(key)
                continue

            kind = str(item.get("kind") or "").strip()
            question = " ".join(str(item.get("question") or "").split())

            if not key or not question or kind not in KINDS:
                continue

            valid_keys.add(key)

            if self.repo.refresh_unasked(key, kind, question):
                updated += 1

        disabled = self.repo.disable_unasked_except(valid_keys)

        if added or updated or disabled:
            logger.info(
                f"Curiosidade: lista sincronizada ({added} novas, "
                f"{updated} atualizadas, {disabled} desativadas)"
            )

        return added

    def add_item(
        self,
        key,
        kind,
        question,
        person_id: int | None = None,
        source: str = "runtime"
    ) -> bool:

        """
        Acrescenta uma coisa que ele quer saber (ex.: algo que a câmera
        viu). True se entrou (chave nova e item válido).
        """

        key = str(key or "").strip()
        kind = str(kind or "").strip()
        question = " ".join(str(question or "").split())

        if not key or not question or kind not in KINDS:

            logger.warning(
                f"Curiosidade: item inválido ignorado ({key or '?'})"
            )

            return False

        return self.repo.add(
            key,
            kind,
            question,
            person_id=person_id,
            source=source
        )

    # ---------------------------------------------------------
    # Escolha e pergunta
    # ---------------------------------------------------------

    def _expire_pending(
        self,
        now: float
    ) -> None:

        if self.pending is None:
            return

        window = float(self.cfg["answer_window_seconds"])

        if now - float(self.pending["at"]) > window:
            self._resolve(OUTCOME_IGNORED, now)

    def next_question(
        self,
        now: float | None = None,
        person_id: int | None = None
    ) -> dict | None:

        """A próxima pergunta, se for hora de perguntar (senão None)."""

        if not self.enabled:
            return None

        self.load()

        now = self.clock() if now is None else now

        self._expire_pending(now)

        # Uma por vez, e com o intervalo generoso entre elas.
        if self.pending is not None or now < self.next_allowed_at:
            return None

        if person_id is None:

            try:
                person_id = self._person_getter()

            except Exception:
                person_id = None

        try:
            items = self.repo.askable(now, person_id)

        except Exception as error:

            logger.warning(f"Curiosidade: lista indisponível ({error})")

            return None

        if not items:
            return None

        # Entre as menos tentadas, sorteia (variando o tipo).
        fewest = min(int(item["attempts"]) for item in items)
        pool = [item for item in items if int(item["attempts"]) == fewest]

        varied = [item for item in pool if item["kind"] != self.last_kind]

        item = self.rng.choice(varied or pool)

        return {
            "id": item["id"],
            "key": item["key"],
            "kind": item["kind"],
            "question": item["question"],
            # Para quem é (a memória do aprendizado vai para esta pessoa).
            "person_id": item.get("target_person_id", item["person_id"]),
            "per_person": bool(item.get("per_person")),
        }

    def has_question(
        self,
        now: float | None = None
    ) -> bool:

        return self.next_question(now) is not None

    def mark_asked(
        self,
        item: dict,
        spoken: str,
        now: float | None = None
    ) -> None:

        """A pergunta foi falada: fica pendente e o intervalo começa."""

        now = self.clock() if now is None else now

        row = self._progress(item)
        attempts = int(row["attempts"] if row else 0) + 1

        # Se o Cosmo reiniciar com ela pendente, volta como "sem
        # resposta clara".
        self._update(
            item,
            attempts=attempts,
            asked_at=now,
            last_outcome=OUTCOME_ASKED,
            cooldown_until=now + self._retry_seconds(OUTCOME_UNCLEAR)
        )

        self.pending = dict(
            item,
            spoken=" ".join(str(spoken or item["question"]).split()),
            at=now,
            attempts=attempts
        )

        low, high = (
            float(value)
            for value in self.cfg["interval_minutes"]
        )

        self.last_kind = item.get("kind")

        self._push_next(now + self.rng.uniform(low, high) * 60.0)

        logger.info(
            f"Curiosidade: perguntou {item['key']} "
            f"(tentativa {attempts})"
        )

    # ---------------------------------------------------------
    # Prompt (turno seguinte)
    # ---------------------------------------------------------

    def pending_prompt(
        self,
        now: float | None = None
    ) -> str:

        if self.pending is None:
            return ""

        self._expire_pending(self.clock() if now is None else now)

        if self.pending is None:
            return ""

        spoken = self.pending["spoken"].replace('"', "'")

        return PENDING_PROMPT.format(spoken=spoken)

    # ---------------------------------------------------------
    # Desfechos
    # ---------------------------------------------------------

    def on_learned(
        self,
        value: str
    ) -> bool:

        """[aprendi: ...] da resposta. True se virou memória."""

        if self.pending is None:

            logger.debug("Curiosidade: [aprendi] sem pergunta pendente")

            return False

        now = self.clock()
        item = self.pending
        value = " ".join(str(value or "").split())

        from cosmo.cognition.memory.memory_filter import (
            memory_filter
        )

        # Vazia ou ruído: como uma resposta sem nada claro. Curta vale
        # ("Azul" para a cor favorita).
        if not memory_filter.is_valid(
            {"content": value},
            min_length=LEARNED_MIN_CHARS
        ):

            logger.info(
                f"Curiosidade: resposta de {item['key']} vaga; sem aprendizado"
            )

            self._resolve(OUTCOME_UNCLEAR, now)

            return False

        memory_id = self._memory_manager().save_memory(
            "learned",
            value,
            importance=4,
            person_id=item.get("person_id"),
            min_length=LEARNED_MIN_CHARS
        )

        self._update(
            item,
            status=STATUS_LEARNED,
            last_outcome=OUTCOME_LEARNED,
            answered_at=now,
            memory_id=memory_id
        )

        self.pending = None
        self.last_outcome = OUTCOME_LEARNED

        logger.info(f"Curiosidade: aprendeu {item['key']}")

        return True

    def on_declined(self) -> None:

        """[recusou] da resposta."""

        if self.pending is None:
            return

        self._resolve(OUTCOME_DECLINED, self.clock())

    def snooze(
        self,
        reason: str = "quiet"
    ) -> None:

        """
        "Agora não, Cosmo" / "fica quieto": encerra a pergunta pendente
        (recusada) e esfria a curiosidade toda.
        """

        if not self.enabled:
            return

        self.load()

        now = self.clock()

        if self.pending is not None:
            self._resolve(OUTCOME_DECLINED, now)

        else:
            self._push_next(
                now + float(self.cfg["decline_cooldown_minutes"]) * 60.0
            )

        logger.info(
            f"Curiosidade em pausa ({reason}) até "
            f"{time.strftime('%H:%M', time.localtime(self.next_allowed_at))}"
        )

    def on_session_ended(
        self,
        meta: dict,
        exchanges: list
    ) -> None:

        """Fim da conversa aberta pela pergunta (add_ended_listener)."""

        meta = meta or {}

        if (
            self.pending is None
            or meta.get("behavior") != self.behavior_id
        ):
            return

        user_turns = sum(
            1
            for exchange in exchanges or ()
            if str(exchange.get("user") or "").strip()
        )

        if meta.get("reason") == "quiet":
            outcome = OUTCOME_DECLINED

        elif user_turns == 0:
            outcome = OUTCOME_IGNORED

        else:
            outcome = OUTCOME_UNCLEAR

        self._resolve(outcome, self.clock())

    def _resolve(
        self,
        outcome: str,
        now: float
    ) -> None:

        item = self.pending
        self.pending = None
        self.last_outcome = outcome

        if item is None:
            return

        attempts = int(item.get("attempts") or 1)
        give_up = attempts >= int(self.cfg["max_attempts"])

        try:

            self._update(
                item,
                status=STATUS_DROPPED if give_up else STATUS_OPEN,
                last_outcome=outcome,
                cooldown_until=now + self._retry_seconds(outcome)
            )

        except Exception as error:

            logger.warning(f"Curiosidade: desfecho não gravado ({error})")

        if outcome == OUTCOME_DECLINED:
            self._push_next(
                now + float(self.cfg["decline_cooldown_minutes"]) * 60.0
            )

        elif outcome == OUTCOME_IGNORED:
            self._push_next(
                now + float(self.cfg["ignored_cooldown_minutes"]) * 60.0
            )

        logger.info(
            f"Curiosidade: {item['key']} {outcome}"
            + (" (desistiu da pergunta)" if give_up else "")
        )

    def _progress(
        self,
        item: dict
    ):

        """Andamento da pergunta (com a pessoa, se for por pessoa)."""

        if item.get("per_person") and item.get("person_id") is not None:
            return self.repo.get_person(item["id"], item["person_id"])

        return self.repo.get(item["id"])

    def _update(
        self,
        item: dict,
        **fields
    ) -> None:

        if item.get("per_person") and item.get("person_id") is not None:

            self.repo.update_person(item["id"], item["person_id"], **fields)

            return

        self.repo.update(item["id"], **fields)

    def _retry_seconds(
        self,
        outcome: str
    ) -> float:

        days = (self.cfg.get("retry_days") or {}).get(
            outcome,
            DEFAULTS["retry_days"].get(outcome, 2)
        )

        return float(days) * 86400.0

    def _push_next(
        self,
        at: float
    ) -> None:

        """Adia a próxima pergunta (nunca antecipa)."""

        self.next_allowed_at = max(self.next_allowed_at, float(at))

        try:
            self.repo.set_state(STATE_NEXT_AT, self.next_allowed_at)

        except Exception as error:

            logger.warning(f"Curiosidade: estado não gravado ({error})")

    def _memory_manager(self):

        if self._memory is not None:
            return self._memory

        from cosmo.cognition.memory.memory_manager import (
            memory_manager
        )

        return memory_manager

    # ---------------------------------------------------------
    # Ligações
    # ---------------------------------------------------------

    def attach(self) -> None:

        if self._attached or not self.enabled:
            return

        self._attached = True

        self.load()

        from cosmo.cognition.conversation.conversation_session import (
            conversation_session
        )

        conversation_session.add_ended_listener(
            self.on_session_ended
        )

    def snapshot(self) -> dict:

        now = self.clock()

        try:
            counts = self.repo.counts()

        except Exception:
            counts = {}

        return {
            "enabled": self.enabled,
            "pending": (self.pending or {}).get("key"),
            "next_in_minutes": round(
                max(0.0, self.next_allowed_at - now) / 60.0,
                1
            ),
            "last_outcome": self.last_outcome,
            "items": counts,
        }


curiosity_manager = CuriosityManager()
