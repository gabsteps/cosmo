"""
Personalidade evolutiva (F3.10).

Cinco traços mudam sozinhos com a convivência: humor, sarcasm, empathy,
curiosity e confidence (honestidade e o resto ficam fixos).

1. Sinais por conversa: no fim de cada sessão (add_ended_listener),
   regras simples contam o óbvio (risada, correção, "acertou",
   tristeza, pergunta do Cosmo respondida ou ignorada, "fica quieto",
   reação negativa a provocação). Vai uma linha por sessão para
   data/state/personality_signals.jsonl, com os textos truncados (só
   até a reflexão, que apaga as linhas processadas).
2. Reflexão diária (padrão às 4h; se o Cosmo estiver ocupado, tenta
   no minuto seguinte): 1 chamada de LLM (purpose "reflection") com as
   trocas resumidas e os sinais, que devolve um JSON pequeno com o
   delta por traço e o motivo. Aplica via apply_personality_change(...,
   source="reflection"). Limites: ±3 por traço por dia e faixa de ±25
   em torno do valor de partida do perfil. LLM falhou: aplica só as
   regras com metade do peso. Sem conversa: nada muda.
3. Proatividade que aprende: taxa de resposta por comportamento do
   behaviors.yaml (sessões "behavior"); a reflexão ajusta um peso
   (0,5-1,5) que o BehaviorEngine multiplica pela prioridade.
4. Auto-percepção: traço que mudou >= 5 pontos nos últimos 7 dias vira
   um comentário dele (comportamento auto_percepcao), no máximo 1 vez
   por semana por traço.

Estado em data/state/personality_evolution.json (COSMO_STATE_DIR nos
testes); resumo de cada reflexão em personality_reflections.jsonl.
"""

import asyncio
import json
import math
import os
import re
import time
import unicodedata

from datetime import datetime, timedelta
from pathlib import Path

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)


BASE_DIR = Path(__file__).resolve().parents[3]

TRAITS = (
    "humor",
    "sarcasm",
    "empathy",
    "curiosity",
    "confidence",
)

TRAIT_LABELS = {
    "humor": "humor",
    "sarcasm": "sarcasmo",
    "empathy": "empatia",
    "curiosity": "curiosidade",
    "confidence": "confiança",
}

SOURCE = "reflection"

SIGNALS_FILE = "personality_signals.jsonl"
STATE_FILE = "personality_evolution.json"
REFLECTIONS_FILE = "personality_reflections.jsonl"

DEFAULTS = {
    "enabled": True,
    # Hora local a partir da qual a reflexão do dia roda.
    "reflection_hour": 4,
    # De quanto em quanto tempo confere se é hora (e se está livre).
    "check_seconds": 60,
    "max_daily_delta": 3,
    "max_drift": 25,
    # LLM falhou: as regras valem com este peso.
    "fallback_factor": 0.5,
    "llm_purpose": "reflection",
    "llm_timeout_seconds": 60,
    "llm_max_tokens": 400,
    # Entrada da reflexão: no máximo tantas trocas, cada fala truncada.
    "max_exchanges": 40,
    "max_chars": 160,
    "weight_min": 0.5,
    "weight_max": 1.5,
    # Quanto o peso anda em direção ao alvo a cada reflexão.
    "weight_rate": 0.3,
    "perception_min_change": 5,
    "perception_days": 7,
    "perception_cooldown_days": 7,
}

# Sinal -> efeito por ocorrência (as regras; o LLM refina).
RULES = {
    "laugh": {"humor": 1.0, "sarcasm": 0.5},
    "tease_negative": {"sarcasm": -1.5, "humor": -0.5, "empathy": 0.5},
    "correction": {"confidence": -1.0},
    "praise": {"confidence": 1.0},
    "sad": {"empathy": 1.0},
    "question_answered": {"curiosity": 0.5},
    "question_ignored": {"curiosity": -0.5},
    "quiet": {"curiosity": -0.5, "sarcasm": -0.5},
}

SIGNAL_LABELS = {
    "laugh": "risadas",
    "tease_negative": "reações ruins a provocação",
    "correction": "correções",
    "praise": "acertos elogiados",
    "sad": "tristeza de alguém",
    "question_answered": "perguntas dele respondidas",
    "question_ignored": "perguntas dele ignoradas",
    "quiet": "pedidos de silêncio",
}


def _norm(text: str) -> str:

    text = unicodedata.normalize("NFKD", str(text or "").lower())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))

    return " " + re.sub(r"[^a-z0-9]+", " ", text).strip() + " "


def _rx(*phrases: str) -> re.Pattern:

    return re.compile(
        "|".join(rf" {phrase} " for phrase in phrases)
    )


_LAUGH = re.compile(
    r" (k{3,}\w*|a?(ha){2,}h?\w*|(he){2,}\w*|(hi){2,}\w*|(rs){2,}\w*) "
    r"| que engracad| muito engracad| morri de rir| boa piada"
    r"| (voce e|vc e|tu e) (muito )?engracad"
)

_CORRECTION = _rx(
    "nao e isso", "nao foi isso", "nao e assim", "ta errado",
    "esta errado", "errado", "errou", "voce errou", "na verdade",
    "nada a ver", "ouviu errado", "entendeu errado", "nao e nao",
)

_PRAISE = _rx(
    "acertou", "isso mesmo", "exatamente", "certinho", "muito bem",
    "isso ai", "correto", "ta certo", "voce esta certo", "mandou bem",
    "parabens", "e verdade", "boa cosmo", "voce e esperto",
)

_SAD = _rx(
    r"triste\w*", r"chatead\w*", "chorando", "chorei", "dia ruim",
    "dia horrivel", r"desanimad\w*", r"deprimid\w*", r"magoad\w*",
    "to mal", "estou mal", "me sinto mal", r"sozinh\w*", "com saudade",
    "pra baixo", "para baixo",
)

_QUIET = _rx(
    "fica quieto", "fica quieta", "fica quietinho", "fica quietinha",
    "cala a boca", "para de falar", "pare de falar", "silencio",
    "agora nao", "nao fala nada", "fica em silencio",
)

_TEASE_NEG = _rx(
    "que chato", "chato", "sem graca", "nao teve graca", "nao tem graca",
    "para de zoar", "nao gostei", "grosso", "que feio", "nao foi legal",
    "para com isso", "isso nao e engracado", "sem nocao",
)


def detect_signals(
    meta: dict,
    exchanges: list[dict]
) -> dict[str, int]:

    """Regras simples: só o óbvio. Contagem por sinal numa sessão."""

    counts: dict[str, int] = {}

    def add(name: str) -> None:
        counts[name] = counts.get(name, 0) + 1

    reason = (meta or {}).get("reason")
    quiet_seen = reason == "quiet"

    for index, exchange in enumerate(exchanges):

        user = _norm(exchange.get("user"))

        if not user.strip():
            continue

        has_previous = index > 0 and bool(
            (exchanges[index - 1].get("cosmo") or "").strip()
        )

        if _QUIET.search(user):
            quiet_seen = True

        if _SAD.search(user):
            add("sad")

        # Reações à fala anterior dele.
        if has_previous:

            if _LAUGH.search(user):
                add("laugh")

            if _TEASE_NEG.search(user):
                add("tease_negative")

            if _CORRECTION.search(user):
                add("correction")

            elif _PRAISE.search(user):
                add("praise")

    if quiet_seen:
        add("quiet")

    # Pergunta do Cosmo: respondida (a pessoa falou depois) ou ignorada
    # (silêncio até a janela fechar, ou "fica quieto").
    for index, exchange in enumerate(exchanges):

        cosmo = str(exchange.get("cosmo") or "").strip().rstrip(" .!)\"'")

        # Só quando ele termina perguntando ("Por que...? Porque...!"
        # é piada, não pergunta).
        if not cosmo.endswith("?"):
            continue

        if index + 1 < len(exchanges):

            reply = _norm(exchanges[index + 1].get("user"))

            if not reply.strip():
                continue

            add(
                "question_ignored"
                if _QUIET.search(reply)
                else "question_answered"
            )

        elif reason == "no_speech":
            add("question_ignored")

    return counts


def _round_half(value: float) -> int:

    """Arredonda metade para longe do zero (1,5 -> 2; -0,5 -> -1)."""

    return int(math.copysign(math.floor(abs(value) + 0.5), value))


def rule_deltas(
    counts: dict[str, int],
    limit: int = 3,
    factor: float = 1.0
) -> dict[str, int]:

    totals = {trait: 0.0 for trait in TRAITS}

    for signal, amount in (counts or {}).items():

        for trait, weight in RULES.get(signal, {}).items():
            totals[trait] += weight * int(amount)

    deltas = {}

    for trait, total in totals.items():

        delta = _round_half(
            max(-limit, min(limit, total)) * factor
        )

        if delta:
            deltas[trait] = delta

    return deltas


def rules_reason(
    counts: dict[str, int],
    trait: str
) -> str:

    parts = [
        f"{counts[signal]} {SIGNAL_LABELS.get(signal, signal)}"
        for signal in RULES
        if counts.get(signal) and trait in RULES[signal]
    ]

    return "regras: " + (", ".join(parts) or "sinais do dia")


def parse_reflection(text: str) -> dict[str, tuple[int, str]]:

    """
    JSON do LLM -> {traço: (delta, motivo)}. Aceita cerca de código e
    texto em volta. Formato pedido: {"humor": {"delta": 2, "motivo":
    "..."}, ...}. Levanta ValueError se não houver JSON utilizável.
    """

    raw = str(text or "")

    start = raw.find("{")
    end = raw.rfind("}")

    if start < 0 or end <= start:
        raise ValueError("sem JSON")

    data = json.loads(raw[start:end + 1])

    if not isinstance(data, dict):
        raise ValueError("JSON não é objeto")

    # Aceita {"mudancas": {...}} também.
    for key in ("mudancas", "changes", "tracos", "traits"):
        if isinstance(data.get(key), dict):
            data = data[key]
            break

    result = {}

    aliases = {
        "sarcasmo": "sarcasm",
        "empatia": "empathy",
        "curiosidade": "curiosity",
        "confianca": "confidence",
        "confiança": "confidence",
    }

    for key, value in data.items():

        trait = aliases.get(str(key).strip().lower(), str(key).strip().lower())

        if trait not in TRAITS:
            continue

        reason = ""

        if isinstance(value, dict):
            delta = value.get("delta", 0)
            reason = str(value.get("motivo") or value.get("reason") or "")

        else:
            delta = value

        try:
            delta = int(round(float(delta)))

        except (TypeError, ValueError):
            continue

        if delta:
            result[trait] = (delta, reason.strip()[:120])

    return result


REFLECTION_SYSTEM = (
    "Você ajuda a personalidade de um personagem a evoluir devagar. O "
    "Cosmo é um menino curioso de uns 11 anos que conversa com a família "
    "da casa. Você recebe as conversas de um dia (resumidas) e os sinais "
    "contados por regras simples, que podem errar. Decida pequenos "
    "ajustes nos traços: humor (brincadeira), sarcasm (provocação de "
    "leve), empathy (cuidado com quem está triste), curiosity (vontade de "
    "perguntar) e confidence (segurança no que diz). Cada delta é um "
    "inteiro de -3 a 3; use 0 sem evidência clara. Ex.: riram das "
    "piadas -> humor sobe; não gostaram da provocação -> sarcasm desce; "
    "alguém triste -> empathy sobe; corrigiram muito -> confidence "
    "desce; ignoraram as perguntas dele -> curiosity desce. Responda SÓ "
    "com um JSON, sem texto em volta, só com os traços que mudam: "
    '{"humor": {"delta": 1, "motivo": "riram das piadas"}}. Motivo '
    "curto e genérico, em português, sem citar falas nem nomes. Nada "
    "mudou: {}."
)


def _state_dir() -> Path:

    if os.environ.get("COSMO_STATE_DIR"):
        return Path(os.environ["COSMO_STATE_DIR"])

    return BASE_DIR / "cosmo" / "data" / "state"


def _truncate(text, limit: int) -> str:

    text = " ".join(str(text or "").split())

    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _parse_at(value) -> float | None:

    try:
        return datetime.fromisoformat(str(value)).timestamp()

    except (TypeError, ValueError):
        return None


class PersonalityEvolution:

    def __init__(
        self,
        cfg: dict | None = None,
        state_dir=None,
        clock=time.time,
        now_fn=None,
        llm=None,
        applier=None,
        values_fn=None,
        base_fn=None,
        history_fn=None,
        busy_fn=None
    ):

        settings = dict(DEFAULTS)

        if cfg is not None:
            settings.update(cfg)

        else:
            settings.update(
                config.get("personality", "evolution", default={}) or {}
            )

        self.cfg = settings
        self.enabled = bool(settings.get("enabled", True))

        self._state_dir = Path(state_dir) if state_dir else None

        self.clock = clock
        self.now_fn = now_fn or (
            lambda: datetime.fromtimestamp(self.clock())
        )

        self._llm = llm or self._call_llm
        self._applier = applier or self._apply_change
        self._values = values_fn or self._current_values
        self._base = base_fn or self._profile_values
        self._history = history_fn or self._read_history
        self._busy = busy_fn or self._is_busy

        self.state: dict = {}
        self._loaded = False
        self._attached = False
        self._reflecting = False

        self._perception_cache = (None, None)
        self._snapshot_cache = (None, None)

        self.last_llm_meta: dict | None = None

    # ---------------------------------------------------------
    # Arquivos
    # ---------------------------------------------------------

    @property
    def state_dir(self) -> Path:

        return self._state_dir or _state_dir()

    @property
    def signals_path(self) -> Path:

        return self.state_dir / SIGNALS_FILE

    @property
    def state_path(self) -> Path:

        return self.state_dir / STATE_FILE

    @property
    def reflections_path(self) -> Path:

        return self.state_dir / REFLECTIONS_FILE

    def load(self) -> None:

        if self._loaded:
            return

        self._loaded = True

        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))

            if isinstance(data, dict):
                self.state = data

        except FileNotFoundError:
            pass

        except Exception as error:
            logger.warning(
                f"Personalidade evolutiva: {self.state_path.name} ilegível "
                f"({error}); começando do zero"
            )

    def save(self) -> None:

        self._snapshot_cache = (None, None)

        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)

            tmp = self.state_path.with_suffix(".json.tmp")

            tmp.write_text(
                json.dumps(self.state, ensure_ascii=False, indent=1),
                encoding="utf-8"
            )

            os.replace(tmp, self.state_path)

        except Exception as error:
            logger.warning(
                f"Personalidade evolutiva: não consegui gravar o estado: {error}"
            )

    def _append(self, path: Path, entry: dict) -> None:

        try:
            path.parent.mkdir(parents=True, exist_ok=True)

            with path.open("a", encoding="utf-8") as file:
                file.write(json.dumps(entry, ensure_ascii=False) + "\n")

        except Exception as error:
            logger.warning(
                f"Personalidade evolutiva: não consegui gravar {path.name}: {error}"
            )

    @staticmethod
    def _read_jsonl(path: Path) -> list[dict]:

        entries = []

        try:
            with path.open("r", encoding="utf-8") as file:
                for line in file:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(item, dict):
                        entries.append(item)

        except FileNotFoundError:
            pass

        except Exception as error:
            logger.warning(
                f"Personalidade evolutiva: {path.name} ilegível: {error}"
            )

        return entries

    def pending_entries(self) -> list[dict]:

        # O que já entrou numa reflexão fica de fora, mesmo se a limpeza
        # do arquivo não chegou a acontecer (crash).
        done = float(self.state.get("last_cutoff") or 0)

        return [
            entry
            for entry in self._read_jsonl(self.signals_path)
            if float(entry.get("at") or 0) > done
        ]

    def _drop_entries_until(self, cutoff: float) -> None:

        """Apaga as sessões já refletidas (os textos não ficam no disco)."""

        keep = [
            entry
            for entry in self.pending_entries()
            if float(entry.get("at") or 0) > cutoff
        ]

        try:
            tmp = self.signals_path.with_suffix(".jsonl.tmp")

            tmp.write_text(
                "".join(
                    json.dumps(entry, ensure_ascii=False) + "\n"
                    for entry in keep
                ),
                encoding="utf-8"
            )

            os.replace(tmp, self.signals_path)

        except FileNotFoundError:
            pass

        except Exception as error:
            logger.warning(
                f"Personalidade evolutiva: não consegui limpar os sinais: {error}"
            )

    # ---------------------------------------------------------
    # 1. Sinais (fim de cada sessão)
    # ---------------------------------------------------------

    def attach(self) -> None:

        if self._attached:
            return

        self._attached = True

        from cosmo.cognition.conversation.conversation_session import (
            conversation_session
        )

        conversation_session.add_ended_listener(
            self.on_session_ended
        )

    def on_session_ended(
        self,
        meta: dict,
        exchanges: list[dict]
    ) -> None:

        self.load()

        meta = meta or {}
        exchanges = exchanges or []

        behavior_id = meta.get("behavior")

        user_turns = sum(
            1 for exchange in exchanges
            if str(exchange.get("user") or "").strip()
        )

        if behavior_id:
            self._record_behavior(
                behavior_id,
                answered=(
                    user_turns > 0 and meta.get("reason") != "quiet"
                )
            )

        if not exchanges:
            return

        signals = detect_signals(meta, exchanges)

        limit = int(self.cfg["max_chars"])

        self._append(
            self.signals_path,
            {
                "at": float(meta.get("ended_at") or self.clock()),
                "session": meta.get("session_id"),
                "trigger": meta.get("trigger"),
                "behavior": behavior_id,
                "reason": meta.get("reason"),
                "user_turns": user_turns,
                "signals": signals,
                "exchanges": [
                    {
                        "user": _truncate(exchange.get("user"), limit),
                        "cosmo": _truncate(exchange.get("cosmo"), limit),
                    }
                    for exchange in exchanges[-12:]
                ],
            }
        )

        if signals:
            logger.info(
                "Personalidade: sinais da conversa "
                + ", ".join(f"{k}={v}" for k, v in sorted(signals.items()))
            )

    def _record_behavior(
        self,
        behavior_id: str,
        answered: bool
    ) -> None:

        for key in ("behavior_pending", "behavior_totals"):

            stats = self.state.setdefault(key, {}).setdefault(
                behavior_id,
                {"spoken": 0, "answered": 0}
            )

            stats["spoken"] += 1

            if answered:
                stats["answered"] += 1

        self.save()

    # ---------------------------------------------------------
    # 3. Pesos da proatividade
    # ---------------------------------------------------------

    def behavior_weights(self) -> dict[str, float]:

        self.load()

        return dict(self.state.get("behavior_weights") or {})

    def _update_weights(self) -> dict[str, float]:

        low = float(self.cfg["weight_min"])
        high = float(self.cfg["weight_max"])
        rate = float(self.cfg["weight_rate"])

        weights = self.state.setdefault("behavior_weights", {})
        changed = {}

        for behavior_id, stats in (self.state.get("behavior_pending") or {}).items():

            spoken = int(stats.get("spoken") or 0)

            if spoken <= 0:
                continue

            answer_rate = int(stats.get("answered") or 0) / spoken

            # Taxa 0 -> 0,5; 0,5 -> 1,0; 1 -> 1,5.
            target = low + (high - low) * answer_rate
            current = float(weights.get(behavior_id, 1.0))

            new = round(
                max(low, min(high, current + rate * (target - current))),
                3
            )

            weights[behavior_id] = new
            changed[behavior_id] = new

        self.state["behavior_pending"] = {}

        return changed

    # ---------------------------------------------------------
    # 2. Reflexão diária
    # ---------------------------------------------------------

    async def run(self) -> None:

        """Task "PersonalityEvolution": confere a hora a cada minuto."""

        self.load()

        if not self.enabled:
            logger.info(
                "Personalidade evolutiva desligada (personality.evolution.enabled)"
            )
            return

        self.attach()

        logger.info(
            "Personalidade evolutiva: reflexão diária a partir das "
            f"{int(self.cfg['reflection_hour'])}h"
        )

        while True:

            await asyncio.sleep(float(self.cfg["check_seconds"]))

            try:
                await self.maybe_reflect()

            except asyncio.CancelledError:
                raise

            except Exception as error:
                logger.exception(
                    f"Personalidade evolutiva: erro na reflexão: {error}"
                )

    def due(self) -> bool:

        self.load()

        now = self.now_fn()

        return (
            now.hour >= int(self.cfg["reflection_hour"])
            and self.state.get("last_reflection_day") != now.date().isoformat()
        )

    async def maybe_reflect(self) -> dict | None:

        self.load()

        if self._reflecting:
            return None

        plan = self.state.get("plan")

        if not plan and not self.due():
            return None

        busy = self._busy()

        if busy:

            if self.state.get("_busy_logged") != self.now_fn().date().isoformat():
                logger.info(
                    f"Personalidade: reflexão adiada ({busy}); tento de novo "
                    "daqui a pouco"
                )
                self.state["_busy_logged"] = self.now_fn().date().isoformat()

            return None

        if plan:

            # Plano já decidido (ficou ocupado depois do LLM, ou o
            # processo caiu no meio): só aplica o que falta.
            self._reflecting = True

            try:
                return await self._apply_plan()

            finally:
                self._reflecting = False

        return await self.reflect()

    async def reflect(self) -> dict:

        self._reflecting = True

        try:
            return await self._reflect()

        finally:
            self._reflecting = False

    async def _reflect(self) -> dict:

        self.load()

        moment = self.now_fn()
        today = moment.date().isoformat()
        cutoff = self.clock()

        entries = [
            entry
            for entry in self.pending_entries()
            if float(entry.get("at") or 0) <= cutoff
        ]

        conversations = [
            entry for entry in entries
            if int(entry.get("user_turns") or 0) > 0
        ]

        self.state["last_reflection_day"] = today
        self.state.pop("_busy_logged", None)

        if not conversations:

            # Sem conversa: os traços não mudam; os pesos da
            # proatividade aprendem com as falas ignoradas.
            summary = {
                "day": today,
                "at": cutoff,
                "mode": "skip",
                "changes": {},
                "weights": self._update_weights(),
            }
            self.state["last_reflection"] = summary
            self.state["last_cutoff"] = cutoff
            self.save()
            self._drop_entries_until(cutoff)

            logger.info("Personalidade: sem conversa desde a última reflexão; nada muda")

            return summary

        counts: dict[str, int] = {}

        for entry in entries:
            for signal, amount in (entry.get("signals") or {}).items():
                counts[signal] = counts.get(signal, 0) + int(amount)

        limit = int(self.cfg["max_daily_delta"])
        values = self._values()
        base = self._base()

        rules = rule_deltas(counts, limit)

        mode = "llm"
        proposals: dict[str, tuple[int, str]] = {}

        try:
            text = await asyncio.wait_for(
                self._llm(
                    self.build_messages(conversations, counts, values, base)
                ),
                timeout=float(self.cfg["llm_timeout_seconds"]) + 5
            )

            proposals = {
                trait: (delta, f"reflexão: {reason}" if reason else "reflexão do dia")
                for trait, (delta, reason) in parse_reflection(text).items()
            }

        except asyncio.CancelledError:
            raise

        except Exception as error:

            mode = "rules"

            logger.warning(
                f"Personalidade: reflexão com LLM falhou ({error}); aplicando "
                "só as regras com metade do peso"
            )

            proposals = {
                trait: (delta, rules_reason(counts, trait))
                for trait, delta in rule_deltas(
                    counts,
                    limit,
                    float(self.cfg["fallback_factor"])
                ).items()
            }

        # Grava o plano ANTES de aplicar: um crash ou um "ocupado" não
        # repete a reflexão nem reaplica o que já foi feito.
        summary = {
            "day": today,
            "at": cutoff,
            "mode": mode,
            "sessions": len(conversations),
            "signals": counts,
            "rules": rules,
            "changes": {},
            "weights": self._update_weights(),
        }

        if mode == "llm" and self.last_llm_meta:
            summary["llm"] = dict(self.last_llm_meta)

        self.state["plan"] = {
            "summary": summary,
            "proposals": {
                trait: [int(delta), str(reason)]
                for trait, (delta, reason) in proposals.items()
            },
        }
        self.state["last_cutoff"] = cutoff
        self._prune_applied(moment)
        self.save()
        self._drop_entries_until(cutoff)

        busy = self._busy()

        if busy:

            logger.info(
                f"Personalidade: reflexão decidida, mas ocupado ({busy}); "
                "aplico quando ficar livre"
            )

            return summary

        return await self._apply_plan()

    async def _apply_plan(self) -> dict:

        plan = self.state.get("plan") or {}
        summary = dict(plan.get("summary") or {})

        proposals = {
            trait: (int(value[0]), str(value[1]))
            for trait, value in (plan.get("proposals") or {}).items()
        }

        changes = await self._apply(
            proposals,
            str(summary.get("day") or self.now_fn().date().isoformat()),
            self._values(),
            self._base()
        )

        summary["changes"] = {**(summary.get("changes") or {}), **changes}

        self.state.pop("plan", None)
        self.state["last_reflection"] = summary
        self.save()

        self._append(self.reflections_path, summary)
        self._prune_reflections()

        logger.info(
            f"Personalidade: reflexão do dia ({summary.get('mode')}) com "
            f"{summary.get('sessions', 0)} conversas; "
            f"sinais={summary.get('signals') or '-'}; mudanças="
            + (
                ", ".join(
                    f"{t} {c['from']}->{c['to']}"
                    for t, c in summary["changes"].items()
                ) or "nenhuma"
            )
        )

        return summary

    def _prune_reflections(self, days: int = 90) -> None:

        keep_after = self.clock() - days * 86400.0

        entries = self._read_jsonl(self.reflections_path)

        kept = [
            entry for entry in entries
            if float(entry.get("at") or 0) >= keep_after
        ]

        if len(kept) == len(entries):
            return

        try:
            tmp = self.reflections_path.with_suffix(".jsonl.tmp")

            tmp.write_text(
                "".join(
                    json.dumps(entry, ensure_ascii=False) + "\n"
                    for entry in kept
                ),
                encoding="utf-8"
            )

            os.replace(tmp, self.reflections_path)

        except Exception as error:
            logger.warning(
                f"Personalidade evolutiva: não consegui podar as reflexões: {error}"
            )

    async def _apply(
        self,
        proposals: dict[str, tuple[int, str]],
        today: str,
        values: dict[str, int],
        base: dict[str, int]
    ) -> dict:

        limit = int(self.cfg["max_daily_delta"])
        drift = int(self.cfg["max_drift"])

        applied_today = self.state.setdefault("applied", {}).setdefault(today, {})

        changes = {}

        for trait in TRAITS:

            if trait not in proposals or trait not in values:
                continue

            delta, reason = proposals[trait]

            used = int(applied_today.get(trait, 0))

            # ±3 por dia (somando o que já foi aplicado hoje).
            delta = max(-limit - used, min(limit - used, int(delta)))

            current = int(values[trait])
            start = int(base.get(trait, current))

            low = max(0, start - drift)
            high = min(100, start + drift)

            # Fora da faixa (o perfil mudou o valor de partida): só
            # anda de volta para dentro, nunca para mais longe.
            if delta > 0:
                new = min(current + delta, max(high, current))

            else:
                new = max(current + delta, min(low, current))

            if new == current:
                self._done_in_plan(trait)
                continue

            result = await self._applier(trait, new, reason, SOURCE)

            if result is None:
                continue

            before, after = result

            applied_today[trait] = used + (after - before)

            changes[trait] = {"from": before, "to": after, "reason": reason}

            # Um traço de cada vez no disco: crash no meio não reaplica.
            self._done_in_plan(trait, changes[trait])
            self.save()

        return changes

    def _done_in_plan(
        self,
        trait: str,
        change: dict | None = None
    ) -> None:

        plan = self.state.get("plan")

        if not plan:
            return

        (plan.get("proposals") or {}).pop(trait, None)

        if change:
            plan.setdefault("summary", {}).setdefault("changes", {})[trait] = change

    def _prune_applied(self, moment: datetime) -> None:

        keep = (moment - timedelta(days=10)).date().isoformat()

        self.state["applied"] = {
            day: value
            for day, value in (self.state.get("applied") or {}).items()
            if day >= keep
        }

    def build_messages(
        self,
        conversations: list[dict],
        counts: dict[str, int],
        values: dict[str, int],
        base: dict[str, int]
    ) -> list[dict]:

        drift = int(self.cfg["max_drift"])
        max_exchanges = int(self.cfg["max_exchanges"])

        lines = ["Traços agora (0 a 100; faixa permitida):"]

        for trait in TRAITS:
            if trait in values:
                start = int(base.get(trait, values[trait]))
                lines.append(
                    f"- {trait}: {values[trait]} "
                    f"({max(0, start - drift)}-{min(100, start + drift)})"
                )

        lines.append("")
        lines.append(
            "Sinais contados por regras: "
            + (
                ", ".join(
                    f"{SIGNAL_LABELS.get(k, k)}={v}" for k, v in sorted(counts.items())
                )
                or "nenhum"
            )
        )
        lines.append("")
        lines.append("Conversas do dia (P = pessoa, C = Cosmo):")

        exchanges = []

        for index, entry in enumerate(conversations, 1):

            for exchange in entry.get("exchanges") or ():
                exchanges.append((index, exchange))

        # As mais recentes, se passar do limite.
        exchanges = exchanges[-max_exchanges:]

        last_session = None

        for index, exchange in exchanges:

            if index != last_session:
                lines.append(f"[conversa {index}]")
                last_session = index

            if exchange.get("user"):
                lines.append(f"P: {exchange['user']}")

            if exchange.get("cosmo"):
                lines.append(f"C: {exchange['cosmo']}")

        return [
            {"role": "system", "content": REFLECTION_SYSTEM},
            {"role": "user", "content": "\n".join(lines)},
        ]

    async def _call_llm(self, messages: list[dict]) -> str:

        from cosmo.ai.llm.router import get_llm_router
        from cosmo.ai.llm.types import LAYER_TEMPLATE

        result = await get_llm_router().generate(
            messages,
            purpose=str(self.cfg["llm_purpose"]),
            max_tokens=int(self.cfg["llm_max_tokens"]),
            timeout=float(self.cfg["llm_timeout_seconds"])
        )

        if getattr(result, "layer", None) == LAYER_TEMPLATE:
            raise RuntimeError("nenhum LLM disponível")

        self.last_llm_meta = {
            "provider": getattr(result, "provider", None),
            "model": getattr(result, "model", None),
            "layer": getattr(result, "layer", None),
            "latency_ms": getattr(result, "latency_ms", None),
        }

        return getattr(result, "text", str(result))

    # Padrões reais (os testes injetam os seus).

    @staticmethod
    async def _apply_change(param, value, reason, source):

        from cosmo.cognition.response.response_generator import (
            response_generator
        )

        return await response_generator.apply_personality_change(
            param,
            value,
            reason=reason,
            source=source
        )

    @staticmethod
    def _current_values() -> dict[str, int]:

        # Importar o ResponseGenerator garante a personalidade carregada.
        from cosmo.cognition.response.response_generator import (  # noqa: F401
            response_generator
        )

        from cosmo.cognition.personality.personality_state import (
            personality_state
        )

        return personality_state.all()

    @staticmethod
    def _profile_values() -> dict[str, int]:

        from cosmo.cognition.response.response_generator import (
            response_generator
        )

        return dict(response_generator.persona.parameters)

    @staticmethod
    def _read_history() -> list[dict]:

        from cosmo.cognition.personality.personality_persistence import (
            personality_persistence
        )

        return personality_persistence.read_history()

    @staticmethod
    def _is_busy() -> str | None:

        from cosmo.core.runtime.runtime_state import runtime_state

        if runtime_state.mode != runtime_state.IDLE:
            return f"mode:{runtime_state.mode}"

        try:
            from cosmo.cognition.conversation.conversation_session import (
                conversation_session
            )

            if conversation_session.current is not None:
                return "conversation"

        except Exception:
            pass

        return None

    # ---------------------------------------------------------
    # 4. Auto-percepção
    # ---------------------------------------------------------

    def _changes_since(self, days: float) -> dict[str, int]:

        """Quanto cada traço andou (pela reflexão) nos últimos dias."""

        since = self.clock() - days * 86400.0

        first: dict[str, int] = {}
        last: dict[str, int] = {}

        for entry in self._history():

            if entry.get("source") != SOURCE:
                continue

            trait = entry.get("parameter")

            if trait not in TRAITS:
                continue

            at = _parse_at(entry.get("at"))

            if at is None or at < since:
                continue

            try:
                if trait not in first:
                    first[trait] = int(entry.get("from"))
                last[trait] = int(entry.get("to"))

            except (TypeError, ValueError):
                continue

        return {
            trait: last[trait] - first[trait]
            for trait in first
            if trait in last
        }

    def pending_perception(self) -> tuple[str, str, int] | None:

        """(traço, "up"/"down", variação) para ele comentar, ou None."""

        now = self.clock()

        cached_at, cached = self._perception_cache

        if cached_at is not None and now - cached_at < 60:
            return cached

        self.load()

        perceived = self.state.get("perceived") or {}
        cooldown = float(self.cfg["perception_cooldown_days"]) * 86400.0
        threshold = int(self.cfg["perception_min_change"])

        best = None

        try:
            changes = self._changes_since(float(self.cfg["perception_days"]))

        except Exception as error:
            logger.debug(f"Auto-percepção: histórico ilegível: {error}")
            changes = {}

        for trait, diff in changes.items():

            if abs(diff) < threshold:
                continue

            if now - float(perceived.get(trait) or 0) < cooldown:
                continue

            if best is None or abs(diff) > abs(best[2]):
                best = (trait, "up" if diff > 0 else "down", diff)

        self._perception_cache = (now, best)

        return best

    def perception_key(self) -> str | None:

        pending = self.pending_perception()

        return f"{pending[0]}_{pending[1]}" if pending else None

    def mark_perceived(self, key: str) -> None:

        trait = str(key or "").rsplit("_", 1)[0]

        if trait not in TRAITS:
            return

        self.load()

        self.state.setdefault("perceived", {})[trait] = self.clock()
        self._perception_cache = (None, None)
        self.save()

    # ---------------------------------------------------------
    # 5. WebUI
    # ---------------------------------------------------------

    def snapshot(self) -> dict:

        now = self.clock()

        cached_at, cached = self._snapshot_cache

        if cached_at is not None and now - cached_at < 30:
            return cached

        self.load()

        values = {}
        base = {}

        try:
            values = self._values()
            base = self._base()

        except Exception:
            pass

        try:
            trend = self._changes_since(7)
            history = [
                {
                    "at": entry.get("at"),
                    "parameter": entry.get("parameter"),
                    "label": TRAIT_LABELS.get(entry.get("parameter")),
                    "from": entry.get("from"),
                    "to": entry.get("to"),
                    "reason": entry.get("reason"),
                }
                for entry in self._history()
                if entry.get("source") == SOURCE
            ][-6:][::-1]

        except Exception:
            trend, history = {}, []

        last = self.state.get("last_reflection") or {}

        snapshot = {
            "enabled": self.enabled,
            "traits": [
                {
                    "name": trait,
                    "label": TRAIT_LABELS[trait],
                    "value": values.get(trait),
                    "base": base.get(trait),
                    "trend_7d": trend.get(trait, 0),
                }
                for trait in TRAITS
            ],
            "recent_changes": history,
            "last_reflection": {
                "day": last.get("day"),
                "mode": last.get("mode"),
                "sessions": last.get("sessions", 0),
            },
            "pending_sessions": len(self.pending_entries()),
            "behavior_weights": self.behavior_weights(),
            "reflection_hour": int(self.cfg["reflection_hour"]),
        }

        self._snapshot_cache = (now, snapshot)

        return snapshot


personality_evolution = PersonalityEvolution()
