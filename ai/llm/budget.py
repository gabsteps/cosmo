"""
Orçamento diário de chamadas de LLM (llm_budget).

- Contador por provider/modelo/finalidade, persistido no SQLite.
- Reset diário à meia-noite do fuso do provider
  (reset_timezone: UTC, local ou um nome IANA, ex.:
  America/Los_Angeles para o Gemini).
- Limites diários por provider (limits.daily_requests /
  limits.daily_tokens) e por modelo (models[].daily_requests /
  models[].daily_tokens).
- reserve_for_chat_percent: finalidades fora de protected_purposes
  (padrão: chat e personality_confirmation; ex.: proatividade) só
  usam (100 - reserva)% do limite.
"""

from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

from cosmo.core.logger.logger_manager import logger


PURPOSE_CHAT = "chat"


def _utc_now() -> datetime:

    return datetime.now(timezone.utc)


def _resolve_tz(name):

    if name is None:
        return timezone.utc

    lowered = str(name).strip().lower()

    if lowered in ("utc", "z", "gmt"):
        return timezone.utc

    if lowered == "local":
        return None

    try:
        return ZoneInfo(str(name))

    except Exception:

        logger.warning(
            f"LLM budget: fuso inválido {name!r}; usando UTC"
        )

        return timezone.utc


class _Usage:

    __slots__ = ("requests", "tokens", "purposes")

    def __init__(self):

        self.requests = 0
        self.tokens = 0
        self.purposes: dict[str, int] = {}

    def add(
        self,
        purpose: str,
        requests: int,
        tokens: int
    ) -> None:

        self.requests += requests
        self.tokens += tokens
        self.purposes[purpose] = self.purposes.get(purpose, 0) + requests


class LLMBudget:

    def __init__(
        self,
        cfg: dict | None = None,
        repository=None,
        now_fn=_utc_now
    ):

        cfg = cfg or {}

        self.enabled = bool(cfg.get("enabled", True))
        self.reserve_for_chat_percent = float(
            cfg.get("reserve_for_chat_percent", 0)
        )
        self.retention_days = int(cfg.get("retention_days", 30))
        self.protected_purposes = set(
            cfg.get(
                "protected_purposes",
                [PURPOSE_CHAT, "personality_confirmation"]
            )
        )
        self.persist = bool(cfg.get("persist", True))

        self.now_fn = now_fn
        self._repository = repository

        # provider -> {"tz", "limits", "models": {model: limits}}
        self._providers: dict[str, dict] = {}

        # (day, provider) -> {"total": _Usage, "models": {model: _Usage}}
        self._usage: dict[tuple, dict] = {}

        self._db_warned = False
        self._cleaned = False

    # ---------------------------------------------------------

    @property
    def repository(self):

        if self._repository is None:

            from cosmo.data.database.repositories.llm_budget_repository import (
                llm_budget_repository
            )

            self._repository = llm_budget_repository

        return self._repository

    def register_provider(
        self,
        name: str,
        reset_timezone=None,
        limits: dict | None = None,
        model_limits: dict | None = None
    ) -> None:

        self._providers[name] = {
            "tz": _resolve_tz(reset_timezone),
            "tz_name": str(reset_timezone or "UTC"),
            "limits": dict(limits or {}),
            "models": {
                model: dict(values)
                for model, values in (model_limits or {}).items()
            },
        }

    # ---------------------------------------------------------
    # Tempo
    # ---------------------------------------------------------

    def _local_now(
        self,
        provider: str
    ) -> datetime:

        info = self._providers.get(provider) or {}
        tz = info.get("tz", timezone.utc)
        now = self.now_fn()

        if tz is None:
            return now.astimezone()

        return now.astimezone(tz)

    def day_key(
        self,
        provider: str
    ) -> str:

        return self._local_now(provider).date().isoformat()

    def seconds_until_reset(
        self,
        provider: str
    ) -> float:

        # Conta em UTC: subtrair horários "de parede" do mesmo fuso
        # erra uma hora na troca do horário de verão.
        info = self._providers.get(provider) or {}
        tz = info.get("tz", timezone.utc)
        now_utc = self.now_fn().astimezone(timezone.utc)
        local_now = self._local_now(provider)
        next_day = local_now.date() + timedelta(days=1)

        if tz is None:
            next_midnight = datetime.combine(next_day, dtime()).astimezone()

        else:
            next_midnight = datetime.combine(next_day, dtime(), tzinfo=tz)

        return max(
            1.0,
            (next_midnight.astimezone(timezone.utc) - now_utc).total_seconds()
        )

    # ---------------------------------------------------------
    # Uso
    # ---------------------------------------------------------

    def _bucket(
        self,
        provider: str
    ) -> dict:

        day = self.day_key(provider)
        key = (day, provider)

        bucket = self._usage.get(key)

        if bucket is not None:
            return bucket

        bucket = {
            "total": _Usage(),
            "models": {},
        }

        # Descarta dias antigos da memória.
        for old_key in [
            item for item in self._usage
            if item[1] == provider
        ]:
            del self._usage[old_key]

        self._usage[key] = bucket

        if self.persist:
            self._load(day, provider, bucket)

        return bucket

    def _load(
        self,
        day: str,
        provider: str,
        bucket: dict
    ) -> None:

        try:

            if not self._cleaned:

                self._cleaned = True

                cutoff = (
                    self.now_fn().date()
                    - timedelta(days=self.retention_days)
                ).isoformat()

                self.repository.delete_before(cutoff)

            for row in self.repository.get_day(day, provider):

                model = row["model"] or ""
                purpose = row["purpose"] or PURPOSE_CHAT
                requests = int(row["requests"] or 0)
                tokens = int(row["tokens"] or 0)

                bucket["total"].add(purpose, requests, tokens)

                bucket["models"].setdefault(
                    model,
                    _Usage()
                ).add(purpose, requests, tokens)

        except Exception as error:

            self._warn_db(error)

    def _warn_db(
        self,
        error: Exception
    ) -> None:

        if self._db_warned:
            return

        self._db_warned = True

        logger.warning(
            f"LLM budget: falha ao acessar o banco ({error}); "
            f"contando só em memória"
        )

    def _effective_limit(
        self,
        limit,
        purpose: str
    ):

        if limit is None:
            return None

        limit = float(limit)

        if (
            purpose not in self.protected_purposes
            and self.reserve_for_chat_percent > 0
        ):
            limit = limit * (1 - self.reserve_for_chat_percent / 100.0)

        return limit

    def check(
        self,
        provider: str,
        model: str | None,
        purpose: str = PURPOSE_CHAT
    ) -> str | None:

        """
        None se ainda há orçamento; senão o motivo.
        """

        if not self.enabled:
            return None

        info = self._providers.get(provider)

        if info is None:
            return None

        bucket = self._bucket(provider)

        checks = [
            ("provider", info["limits"], bucket["total"]),
        ]

        if model is not None:

            checks.append(
                (
                    f"modelo {model}",
                    info["models"].get(model, {}),
                    bucket["models"].get(model) or _Usage()
                )
            )

        for label, limits, usage in checks:

            requests_limit = self._effective_limit(
                limits.get("daily_requests"),
                purpose
            )

            if requests_limit is not None and usage.requests >= requests_limit:

                return (
                    f"cota diária de chamadas esgotada ({label}: "
                    f"{usage.requests}/{int(requests_limit)})"
                )

            tokens_limit = self._effective_limit(
                limits.get("daily_tokens"),
                purpose
            )

            if tokens_limit is not None and usage.tokens >= tokens_limit:

                return (
                    f"cota diária de tokens esgotada ({label}: "
                    f"{usage.tokens}/{int(tokens_limit)})"
                )

        return None

    def record(
        self,
        provider: str,
        model: str | None,
        purpose: str = PURPOSE_CHAT,
        tokens: int | None = None,
        requests: int = 1
    ) -> None:

        if provider not in self._providers:
            return

        tokens = int(tokens or 0)
        bucket = self._bucket(provider)
        model_key = model or ""

        bucket["total"].add(purpose, requests, tokens)

        bucket["models"].setdefault(
            model_key,
            _Usage()
        ).add(purpose, requests, tokens)

        if not self.persist:
            return

        try:

            self.repository.increment(
                self.day_key(provider),
                provider,
                model_key,
                purpose,
                requests=requests,
                tokens=tokens
            )

        except Exception as error:

            self._warn_db(error)

    def sync_external(
        self,
        provider: str,
        used: int | None
    ) -> None:

        """
        Ajusta o contador com o uso informado pelo provider
        (ex.: chamadas feitas fora deste processo). Só aumenta.
        """

        if used is None or provider not in self._providers:
            return

        bucket = self._bucket(provider)
        missing = int(used) - bucket["total"].requests

        if missing > 0:

            self.record(
                provider,
                None,
                purpose="external",
                requests=missing
            )

            logger.info(
                f"LLM budget: {provider} informou {used} chamada(s) hoje; "
                f"contador ajustado (+{missing})"
            )

    # ---------------------------------------------------------

    def snapshot(self) -> dict:

        result = {}

        for provider, info in self._providers.items():

            bucket = self._bucket(provider)
            total = bucket["total"]

            result[provider] = {
                "day": self.day_key(provider),
                "reset_timezone": info["tz_name"],
                "reset_in_seconds": int(self.seconds_until_reset(provider)),
                "requests": total.requests,
                "tokens": total.tokens,
                "by_purpose": dict(total.purposes),
                "limits": info["limits"],
                "exhausted": self.check(provider, None) is not None,
                "models": {
                    model or "-": {
                        "requests": usage.requests,
                        "tokens": usage.tokens,
                        "limits": info["models"].get(model, {}),
                    }
                    for model, usage in bucket["models"].items()
                },
            }

        return result
