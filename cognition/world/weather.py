"""
Clima lá fora (F3.4), via Open-Meteo (grátis, sem chave).

line() nunca espera a rede: devolve o que está no cache ("Lá fora:
27 graus, chuva fraca.") e, se o cache venceu, dispara a atualização em
segundo plano (httpx numa thread). Falhou ou ainda não chegou: "" (o
clima não entra no prompt).

Config: world.weather {enabled, city, lat, lon, refresh_minutes}.
"""

import asyncio
import time

from cosmo.core.config.settings_manager import config
from cosmo.core.logger.logger_manager import logger


URL = "https://api.open-meteo.com/v1/forecast"

DEFAULTS = {
    "enabled": True,
    "city": "Cidade Teste",
    "lat": 10.5,
    "lon": 20.25,
    "refresh_minutes": 45,
}

TIMEOUT_SECONDS = 6.0

# Depois de uma falha, espera isto antes de tentar de novo.
RETRY_AFTER_FAILURE_SECONDS = 300.0

# Código WMO -> texto curto.
WEATHER_CODES = {
    0: "céu limpo",
    1: "quase sem nuvens",
    2: "parcialmente nublado",
    3: "nublado",
    45: "neblina",
    48: "neblina",
    51: "garoa fraca",
    53: "garoa",
    55: "garoa forte",
    56: "garoa",
    57: "garoa",
    61: "chuva fraca",
    63: "chuva",
    65: "chuva forte",
    66: "chuva fraca",
    67: "chuva forte",
    71: "neve",
    73: "neve",
    75: "neve",
    77: "neve",
    80: "pancadas de chuva fracas",
    81: "pancadas de chuva",
    82: "pancadas de chuva fortes",
    85: "neve",
    86: "neve",
    95: "trovoada",
    96: "trovoada com granizo",
    99: "trovoada com granizo",
}


def format_weather(data: dict) -> str:

    """Resposta do Open-Meteo -> "Lá fora: 27 graus, chuva fraca." ("" se faltar algo)."""

    current = (data or {}).get("current") or {}

    temperature = current.get("temperature_2m")

    if not isinstance(temperature, (int, float)):
        return ""

    text = f"Lá fora: {round(temperature)} graus"

    description = WEATHER_CODES.get(current.get("weather_code"))

    if description:
        text = f"{text}, {description}"

    return f"{text}."


def _fetch_sync(
    lat: float,
    lon: float,
    timeout: float
) -> dict:

    import httpx

    response = httpx.get(
        URL,
        params={
            "latitude": lat,
            "longitude": lon,
            "current": "temperature_2m,weather_code",
            "timezone": "America/Sao_Paulo",
        },
        timeout=timeout
    )

    response.raise_for_status()

    return response.json()


async def fetch_open_meteo(
    lat: float,
    lon: float,
    timeout: float = TIMEOUT_SECONDS
) -> dict:

    # Em thread: criar o cliente (contexto TLS) leva ~0,2 s no i3 e
    # travaria o loop bem na hora da resposta.
    return await asyncio.to_thread(_fetch_sync, lat, lon, timeout)


class WeatherService:

    def __init__(
        self,
        cfg: dict | None = None,
        fetch=None,
        clock=time.monotonic
    ):

        settings = dict(DEFAULTS)
        settings.update(
            cfg
            if cfg is not None
            else (config.get("world", "weather", default={}) or {})
        )

        self.enabled = bool(settings.get("enabled", True))
        self.city = str(settings.get("city") or "")
        self.lat = float(settings["lat"])
        self.lon = float(settings["lon"])
        self.refresh_seconds = max(
            60.0,
            float(settings.get("refresh_minutes") or 45) * 60.0
        )
        # Um dado velho ainda serve por até 2 ciclos (rede caiu).
        self.max_age_seconds = 2 * self.refresh_seconds

        # Teto da busca inteira (o httpx já tem o seu, um pouco menor).
        self.timeout_seconds = float(
            settings.get("timeout_seconds") or TIMEOUT_SECONDS + 1
        )

        self.fetch = fetch or fetch_open_meteo
        self.clock = clock

        self.text = ""
        self.fetched_at: float | None = None
        self.failed_at: float | None = None
        self._task: asyncio.Task | None = None

    def _fresh(self, now: float) -> bool:

        return (
            self.fetched_at is not None
            and now - self.fetched_at < self.refresh_seconds
        )

    def line(self) -> str:

        """Texto do cache (nunca espera); agenda a atualização se venceu."""

        if not self.enabled:
            return ""

        now = self.clock()

        if not self._fresh(now):
            self._schedule(now)

        if (
            self.text
            and self.fetched_at is not None
            and now - self.fetched_at < self.max_age_seconds
        ):
            return self.text

        return ""

    def _schedule(self, now: float) -> None:

        if self._task is not None and not self._task.done():
            return

        if (
            self.failed_at is not None
            and now - self.failed_at < RETRY_AFTER_FAILURE_SECONDS
        ):
            return

        try:
            asyncio.get_running_loop()

        except RuntimeError:
            return

        from cosmo.core.runtime.async_runtime import async_runtime

        # Rastreada: cancelada no desligamento.
        self._task = async_runtime.spawn(
            self.refresh(),
            name="WeatherRefresh"
        )

    async def warmup(self) -> str:

        """Busca já no boot (task própria); um turno no meio não duplica."""

        if not self.enabled:
            return ""

        self._task = asyncio.current_task()

        return await self.refresh()

    async def refresh(self) -> str:

        """Busca agora (com timeout). Falha = mantém o que tinha."""

        try:

            data = await asyncio.wait_for(
                self.fetch(self.lat, self.lon),
                timeout=self.timeout_seconds
            )

            text = format_weather(data)

            if not text:
                raise ValueError("resposta sem temperatura")

        except asyncio.CancelledError:
            raise

        except Exception as error:

            self.failed_at = self.clock()

            logger.info(
                f"Clima indisponível ({type(error).__name__}: {error}); "
                "fica fora do prompt"
            )

            return ""

        self.text = text
        self.fetched_at = self.clock()
        self.failed_at = None

        logger.info(f"Clima atualizado ({self.city}): {text}")

        return text


weather_service = WeatherService()
