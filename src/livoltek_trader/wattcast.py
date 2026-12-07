"""Wattcast's LV forecast, ranked the same way as our own nights outlook.

Wattcast (wattcast.eu, free public API, no key) publishes a 7-day hourly
p10/p50/p90 forecast for LV from gradient-boosted trees on wind, temperature
and solar for the Baltics, Finland and Sweden, retrained weekly, plus manual
adjustments for outages the model cannot see.

It runs SIDE BY SIDE with `nights.py`, from 2026-12-07, so the two can be
scored against each other. A fair comparison on the past is impossible:
Wattcast archives only its D+1 forecast, not days 2-7. So both picks are
logged every evening (`main.wattcast_ready`) and scored once a few weeks
have accumulated, together with the "always Saturday night" baseline. In
Nov 2026 that baseline beat our model (mean regret 7 vs 20 EUR/MWh).

Settled prices in the payload start at today's local 00:00, so tonight's
night block comes from real prices and later nights from the p50.

Forecast: Wattcast, unofficial and informational. Prices: Nord Pool via
Elering. Weather: Open-Meteo (CC BY 4.0).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import httpx

from livoltek_trader.config import Settings
from livoltek_trader.nights import HORIZON, Hourly, cheapest_block

UTC = timezone.utc
FORECAST_HOURS = 192
"""Enough to reach 07:00 of the last night from a 21:00 run."""


class WattcastError(Exception):
    """Wattcast unavailable or returned something unusable."""


def parse_forecast(payload) -> Hourly:
    """Settled hourly prices, then the p50 for the hours not yet settled."""
    if not isinstance(payload, dict) or "known" not in payload or "forecast" not in payload:
        raise WattcastError(f"unexpected Wattcast payload: {str(payload)[:200]}")
    out: Hourly = {}
    for p in payload["known"]:
        out[datetime.fromtimestamp(p["ts"], tz=UTC)] = float(p["eurMwh"])
    for p in payload["forecast"]:
        out.setdefault(datetime.fromtimestamp(p["ts"], tz=UTC), float(p["p50"]))
    return out


def wattcast_nights(d0: date, prices: Hourly) -> list[tuple[date, float]]:
    """(night, cheapest 3-h block EUR/MWh) for tonight and up to six more nights.

    Stops at the first night the forecast does not fully cover.
    """
    out: list[tuple[date, float]] = []
    for k in range(HORIZON + 1):
        night = d0 + timedelta(days=k)
        block = cheapest_block(prices, night)
        if block is None:
            break
        out.append((night, block[0]))
    return out


async def fetch_wattcast(
    *, settings: Settings, client: httpx.AsyncClient | None = None
) -> Hourly:
    url = f"{settings.wattcast_base_url}/forecast"
    params = {"zone": settings.elering_region.upper(), "resolution": "hour", "hours": FORECAST_HOURS}
    headers = {"User-Agent": "livoltek-trader/1.0"}
    try:
        if client is None:
            async with httpx.AsyncClient(timeout=settings.wattcast_timeout_s) as owned:
                response = await owned.get(url, params=params, headers=headers)
        else:
            response = await client.get(url, params=params, headers=headers)
    except httpx.HTTPError as exc:
        raise WattcastError(f"Wattcast transport error: {exc}") from exc
    if response.status_code != 200:
        raise WattcastError(f"Wattcast HTTP {response.status_code}: {response.text[:200]}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise WattcastError(f"Wattcast returned non-JSON: {exc}") from exc
    return parse_forecast(payload)


async def forecast_wattcast_nights(d0: date, *, settings: Settings) -> list[tuple[date, float]]:
    return wattcast_nights(d0, await fetch_wattcast(settings=settings))
