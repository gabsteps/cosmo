import asyncio
import contextlib
import logging
import os
import signal
import sys
from pathlib import Path

# F5.6: o settings.yaml é validado antes de montar qualquer componente
# (vários módulos leem a config já no import). Erro: sai aqui.
from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.config.validation import (
    check_settings_or_exit
)

CONFIG_WARNINGS = check_settings_or_exit(
    config.data
)

from cosmo.core.bootstrap.bootstrap import (  # noqa: E402
    bootstrap
)

from cosmo.core.logger.logger_manager import (
    logger,
    shutdown_logging
)

from cosmo.core.runtime.system_control import (
    RESTART_EXIT_CODE
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


SHUTDOWN_SIGNALS = (
    signal.SIGINT,
    signal.SIGTERM,
)

# Definido no unit do systemd (deploy/cosmo.service): quem
# reinicia o processo no código 75 é o supervisor.
SUPERVISED_ENV = "COSMO_SUPERVISED"


def _is_supervised() -> bool:

    return os.environ.get(
        SUPERVISED_ENV
    ) == "1"


def _disable_uvicorn_signal_capture() -> None:

    # O uvicorn (>= 0.29) troca os handlers de SIGINT/SIGTERM
    # durante o serve() e relança o sinal ao sair, o que pareceria
    # um segundo sinal. Os sinais ficam só com o Cosmo; a WebUI
    # é encerrada pelo bootstrap (should_exit).
    try:

        import uvicorn

    except ImportError:

        return

    if hasattr(
        uvicorn.Server,
        "capture_signals"
    ):

        uvicorn.Server.capture_signals = (
            lambda self: contextlib.nullcontext()
        )


def _on_shutdown_signal(
    sig
) -> None:

    if bootstrap.is_shutdown_requested():

        # Segundo sinal durante o desligamento: sai na hora.
        bootstrap.force_exit(
            1,
            f"segundo sinal {sig.name} durante o desligamento"
        )

        return

    bootstrap.request_shutdown(
        f"sinal {sig.name}"
    )


def _install_signal_handlers(
    loop
) -> None:

    # KeyboardInterrupt não chega à coroutine com asyncio.run:
    # SIGINT/SIGTERM são tratados no próprio loop.
    for sig in SHUTDOWN_SIGNALS:

        loop.add_signal_handler(
            sig,
            _on_shutdown_signal,
            sig
        )


def _exit_process(
    exit_code: int
) -> None:

    """
    Fim do processo depois do shutdown gracioso. Não volta para
    o asyncio.run, que esperaria threads presas do executor
    (LLM via urllib, stream.read, síntese).
    """

    try:

        shutdown_logging()

        logging.shutdown()

        sys.stdout.flush()

        sys.stderr.flush()

    except Exception:
        pass

    # Sem supervisor não há quem reinicie: reexecuta aqui.
    if (
        exit_code == RESTART_EXIT_CODE
        and not _is_supervised()
    ):

        os.chdir(
            PROJECT_ROOT
        )

        os.execv(
            sys.executable,
            [
                sys.executable,
                "-m",
                "cosmo.main"
            ]
        )

    os._exit(
        exit_code
    )


async def main():

    for warning in CONFIG_WARNINGS:

        logger.warning(
            warning
        )

    _disable_uvicorn_signal_capture()

    _install_signal_handlers(
        asyncio.get_running_loop()
    )

    try:

        await bootstrap.start()

    except Exception as error:

        logger.exception(
            f"Falha fatal no Cosmo: {error}"
        )

        bootstrap.request_shutdown(
            "falha fatal",
            exit_code=1
        )

    finally:

        # Se o loop principal terminou por sinal, aguarda o
        # shutdown já agendado; caso contrário, inicia agora.
        await bootstrap.request_shutdown(
            "fim do loop principal"
        )

    _exit_process(
        bootstrap.exit_code
    )


if __name__ == "__main__":

    asyncio.run(main())
