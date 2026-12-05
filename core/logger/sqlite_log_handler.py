import copy
import logging
import logging.handlers
import sqlite3
import traceback

from cosmo.data.database.repositories.log_repository import (
    log_repository
)


class SQLiteQueueHandler(logging.handlers.QueueHandler):

    """
    Enfileira o registro para o SQLiteLogHandler, que roda
    na thread do QueueListener (fora do event loop).

    Diferente do QueueHandler padrão, mantém a mensagem
    limpa e guarda o traceback em um atributo separado,
    para gravar message e exception em colunas distintas.
    """

    def prepare(
        self,
        record
    ):

        exception_text = None

        if record.exc_info:
            exception_text = "".join(
                traceback.format_exception(
                    *record.exc_info
                )
            )

        elif record.exc_text:
            exception_text = record.exc_text

        message = record.getMessage()

        record = copy.copy(
            record
        )

        record.message = message
        record.msg = message
        record.args = None
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        record.cosmo_exception = exception_text

        return record


class SQLiteLogHandler(logging.Handler):

    """
    Grava logs no SQLite reutilizando uma conexão persistente.

    Deve ser usado apenas pela thread do QueueListener:
    a conexão é aberta de forma preguiçosa nessa thread.
    """

    def __init__(
        self,
        level=logging.NOTSET
    ):

        super().__init__(
            level
        )

        self.connection = None

    def _get_connection(
        self
    ):

        if self.connection is None:

            # check_same_thread=False apenas para permitir
            # fechar a conexão no shutdown a partir da thread
            # principal, depois que o listener já parou.
            self.connection = log_repository.open_connection(
                check_same_thread=False
            )

        return self.connection

    def _reset_connection(
        self
    ) -> None:

        connection = self.connection
        self.connection = None

        if connection is None:
            return

        try:
            connection.close()

        except Exception:
            pass

    def emit(
        self,
        record
    ):

        try:

            exception_text = getattr(
                record,
                "cosmo_exception",
                None
            )

            if exception_text is None and record.exc_info:
                exception_text = "".join(
                    traceback.format_exception(
                        *record.exc_info
                    )
                )

            log_repository.insert_log(
                connection=self._get_connection(),
                level=record.levelname,
                logger_name=record.name,
                message=record.getMessage(),
                module=record.module,
                function=record.funcName,
                line=record.lineno,
                exception=exception_text
            )

        except sqlite3.Error:
            # Conexão pode ter ficado inválida: reabre no próximo log.
            self._reset_connection()
            self.handleError(
                record
            )

        except Exception:
            # Nunca deixe o logger quebrar a aplicação.
            self.handleError(
                record
            )

    def close(
        self
    ):

        self.acquire()

        try:
            self._reset_connection()

        finally:
            self.release()

        super().close()
