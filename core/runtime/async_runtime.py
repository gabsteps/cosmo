# loop central
# gerenciamento de tasks
# controle de shutdown
# base do scheduler
# coordenação futura

import asyncio

from cosmo.core.logger.logger_manager import logger

from cosmo.core.runtime.runtime_state import (
    runtime_state
)

class AsyncRuntime:

    def __init__(self):

        self.loop = None

        self.tasks = []

        # Tasks curtas de fluxo (TTS, wakeword, comandos):
        # referência forte até terminar, sem log de criação.
        self.background_tasks = set()

        self.running = False

    async def start(self):

        logger.info(
            "Async runtime iniciado"
        )

        self.running = True

        while self.running:

            await asyncio.sleep(1)

    async def shutdown(self):

        logger.info(
            "Encerrando async runtime"
        )

        self.running = False

        await self.cancel_background_tasks()

        pending_tasks = [
            task
            for task in self.tasks
            if not task.done()
        ]

        for task in pending_tasks:

            task.cancel()

        # return_exceptions=True: CancelledError das tasks
        # vira resultado e não é propagado nem logado como erro.
        results = await asyncio.gather(
            *pending_tasks,
            return_exceptions=True
        )

        for task, result in zip(
            pending_tasks,
            results
        ):

            if isinstance(
                result,
                asyncio.CancelledError
            ):
                continue

            if isinstance(
                result,
                Exception
            ):

                logger.warning(
                    f"Task {task.get_name()} terminou com erro "
                    f"durante o encerramento: {result}"
                )

        logger.info(
            f"Async runtime encerrado "
            f"(tasks canceladas={len(pending_tasks)})"
        )

    def spawn(
        self,
        coroutine,
        name=None
    ):

        """
        Cria uma task "dispara e esquece" rastreada: não é coletada
        pelo GC e é cancelada no shutdown. Removida ao terminar.
        """

        task = asyncio.create_task(
            coroutine,
            name=name
        )

        self.background_tasks.add(
            task
        )

        task.add_done_callback(
            self.background_tasks.discard
        )

        return task

    async def cancel_background_tasks(
        self
    ) -> int:

        current_task = asyncio.current_task()

        pending_tasks = [
            task
            for task in self.background_tasks
            if not task.done()
            and task is not current_task
        ]

        for task in pending_tasks:

            task.cancel()

        if pending_tasks:

            await asyncio.gather(
                *pending_tasks,
                return_exceptions=True
            )

            logger.info(
                f"Tasks de fluxo canceladas: {len(pending_tasks)}"
            )

        return len(pending_tasks)

    def get_task(
        self,
        name
    ):

        for task in self.tasks:

            if task.get_name() == name:
                return task

        return None

    async def wait_task(
        self,
        name,
        timeout: float
    ) -> bool:

        """
        Aguarda uma task terminar sozinha, sem cancelá-la.
        Retorna True se terminou dentro do timeout.
        """

        task = self.get_task(
            name
        )

        if task is None or task.done():
            return True

        done, _ = await asyncio.wait(
            {task},
            timeout=timeout
        )

        return task in done

    def create_task(
        self,
        coroutine,
        name=None
    ):

        task = asyncio.create_task(
            coroutine,
            name=name
        )

        self.tasks.append(task)

        logger.info(
            f"Task criada: {name}"
        )

        return task

    async def heartbeat(self):

        self.running = True

        while self.running:

            runtime_state.mark_heartbeat()

            await asyncio.sleep(5)



async_runtime = AsyncRuntime()
