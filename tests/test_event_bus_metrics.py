import asyncio

from cosmo.core.events.async_event_bus import async_event_bus

from cosmo.core.events.event_types import register_event_name

from cosmo.core.logger.logger_manager import logger


# Nome fora de event_types: precisa ser registrado (F5.5).
TEST_EVENT = register_event_name("test_event")


async def normal_listener(data):

    await asyncio.sleep(1)


async def timeout_listener(data):

    await asyncio.sleep(10)


async def error_listener(data):

    raise Exception("Erro de teste")


async def flood_events():

    for _ in range(200):
        await async_event_bus.emit(TEST_EVENT, {"stress": True})


async def run_test():

    async_event_bus.subscribe(TEST_EVENT, normal_listener)

    async_event_bus.subscribe(TEST_EVENT, timeout_listener)

    async_event_bus.subscribe(TEST_EVENT, error_listener)

    asyncio.create_task(async_event_bus.start())

    await flood_events()

    await asyncio.sleep(15)

    logger.info(f"Metrics finais: {async_event_bus.metrics}")


if __name__ == "__main__":
    asyncio.run(run_test())
