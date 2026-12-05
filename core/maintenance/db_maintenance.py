# manutenção periódica do SQLite
# retenção de logs e eventos
# VACUUM condicional (só com o Cosmo ocioso)
# roda fora do event loop (asyncio.to_thread)

import asyncio
import sqlite3
import time

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.core.runtime.runtime_state import (
    runtime_state
)

from cosmo.data.database.database import (
    db
)

from cosmo.data.database.repositories.log_repository import (
    log_repository
)

from cosmo.data.database.repositories.event_repository import (
    event_repository
)


class DBMaintenance:

    def __init__(
        self
    ):

        self.enabled = config.get(
            "maintenance",
            "enabled",
            default=True
        ) is not False

        self.initial_delay_minutes = float(
            config.get(
                "maintenance",
                "initial_delay_minutes",
                default=10
            )
        )

        self.interval_hours = float(
            config.get(
                "maintenance",
                "interval_hours",
                default=24
            )
        )

        self.logs_retention_days = int(
            config.get(
                "maintenance",
                "logs_retention_days",
                default=14
            )
        )

        self.events_retention_days = int(
            config.get(
                "maintenance",
                "events_retention_days",
                default=7
            )
        )

        self.vacuum_min_deleted_rows = int(
            config.get(
                "maintenance",
                "vacuum_min_deleted_rows",
                default=50000
            )
        )

        self.vacuum_retry_minutes = float(
            config.get(
                "maintenance",
                "vacuum_retry_minutes",
                default=5
            )
        )

        self.vacuum_max_retries = int(
            config.get(
                "maintenance",
                "vacuum_max_retries",
                default=6
            )
        )

        # Linhas removidas desde o último VACUUM (acumula entre
        # ciclos quando o VACUUM é adiado por falta de ociosidade).
        self.pending_vacuum_rows = 0

        self.last_summary = None

    async def start(
        self
    ):

        if not self.enabled:

            logger.info(
                "Manutenção do banco desabilitada por configuração"
            )

            return

        logger.info(
            f"Manutenção do banco agendada "
            f"(primeira em {self.initial_delay_minutes:g}min, "
            f"intervalo={self.interval_hours:g}h, "
            f"logs={self.logs_retention_days}d, "
            f"eventos={self.events_retention_days}d)"
        )

        # Não compete com o boot (warmup do TTS, wake word, WebUI).
        await asyncio.sleep(
            max(
                self.initial_delay_minutes,
                0
            ) * 60
        )

        while True:

            try:

                await self.run_once()

            except asyncio.CancelledError:
                raise

            except Exception as error:

                logger.exception(
                    f"Falha na manutenção do banco: {error}"
                )

            await asyncio.sleep(
                max(
                    self.interval_hours,
                    0.01
                ) * 3600
            )

    async def run_once(
        self
    ) -> dict:

        size_before = self._database_size()

        delete_started_at = time.perf_counter()

        logs_deleted, events_deleted = await asyncio.to_thread(
            self._delete_expired
        )

        delete_elapsed = time.perf_counter() - delete_started_at

        self.pending_vacuum_rows += (
            logs_deleted
            + events_deleted
        )

        vacuum = False
        vacuum_elapsed = 0.0

        if (
            self.pending_vacuum_rows > 0
            and self.pending_vacuum_rows >= self.vacuum_min_deleted_rows
        ):

            vacuum_elapsed = await self._vacuum_when_idle()

            vacuum = vacuum_elapsed is not None

            if vacuum:
                self.pending_vacuum_rows = 0

            else:
                vacuum_elapsed = 0.0

        summary = {
            "logs_deleted": logs_deleted,
            "events_deleted": events_deleted,
            "vacuum": vacuum,
            "pending_vacuum_rows": self.pending_vacuum_rows,
            "size_before": size_before,
            "size_after": self._database_size(),
            "delete_elapsed": delete_elapsed,
            "vacuum_elapsed": vacuum_elapsed,
        }

        self.last_summary = summary

        logger.info(
            f"Manutenção do banco concluída: "
            f"logs removidos={logs_deleted}, "
            f"eventos removidos={events_deleted}, "
            f"vacuum={'sim' if vacuum else 'não'}, "
            f"tamanho={self._format_mb(size_before)} -> "
            f"{self._format_mb(summary['size_after'])}, "
            f"tempo=limpeza {delete_elapsed:.2f}s"
            f" + vacuum {vacuum_elapsed:.2f}s"
        )

        return summary

    def _delete_expired(
        self
    ) -> tuple:

        logs_deleted = log_repository.delete_older_than(
            self.logs_retention_days
        )

        events_deleted = event_repository.delete_older_than(
            self.events_retention_days
        )

        return (
            logs_deleted,
            events_deleted,
        )

    @staticmethod
    def _is_idle() -> bool:

        return (
            runtime_state.mode == runtime_state.IDLE
            and not runtime_state.tts_active
            and not runtime_state.llm_active
            and not runtime_state.capture_active
        )

    async def _vacuum_when_idle(
        self
    ) -> float | None:

        """
        VACUUM trava escritas no banco enquanto roda; só executa
        com o Cosmo ocioso. Retorna a duração, ou None se foi
        adiado para o próximo ciclo.
        """

        for attempt in range(
            self.vacuum_max_retries + 1
        ):

            if self._is_idle():

                started_at = time.perf_counter()

                await asyncio.to_thread(
                    self._vacuum
                )

                return time.perf_counter() - started_at

            if attempt >= self.vacuum_max_retries:
                break

            logger.info(
                f"VACUUM adiado: Cosmo ocupado "
                f"(modo={runtime_state.mode}); nova tentativa em "
                f"{self.vacuum_retry_minutes:g}min "
                f"({attempt + 1}/{self.vacuum_max_retries})"
            )

            await asyncio.sleep(
                self.vacuum_retry_minutes * 60
            )

        logger.info(
            f"VACUUM adiado para o próximo ciclo "
            f"({self.pending_vacuum_rows} linhas pendentes)"
        )

        return None

    def _vacuum(
        self
    ) -> None:

        connection = sqlite3.connect(
            str(
                db.path
            ),
            timeout=30
        )

        try:

            connection.execute(
                "VACUUM;"
            )

            # Em WAL o VACUUM reescreve o banco no -wal;
            # o checkpoint devolve esse espaço ao disco.
            connection.execute(
                "PRAGMA wal_checkpoint(TRUNCATE);"
            )

        finally:

            connection.close()

    def _database_size(
        self
    ) -> int:

        total = 0

        for suffix in (
            "",
            "-wal",
            "-shm",
        ):

            path = db.path.with_name(
                db.path.name + suffix
            )

            if path.exists():
                total += path.stat().st_size

        return total

    @staticmethod
    def _format_mb(
        size: int
    ) -> str:

        return f"{size / (1024 * 1024):.1f}MB"


db_maintenance = DBMaintenance()
