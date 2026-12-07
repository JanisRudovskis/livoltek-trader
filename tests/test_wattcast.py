"""Tests for the Wattcast side-by-side nights ranking."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from livoltek_trader.config import Settings
from livoltek_trader.wattcast import (
    WattcastError,
    fetch_wattcast,
    parse_forecast,
    wattcast_nights,
)

UTC = timezone.utc
RIGA = ZoneInfo("Europe/Riga")
D0 = date(2026, 12, 7)


def _local(d: date, hour: int) -> datetime:
    return (datetime(d.year, d.month, d.day, tzinfo=RIGA) + timedelta(hours=hour)).astimezone(UTC)


def _flat(first: date, last: date, value: float) -> dict[datetime, float]:
    out, t, end = {}, _local(first, 0), _local(last + timedelta(days=1), 0)
    while t < end:
        out[t] = value
        t += timedelta(hours=1)
    return out


def test_parse_takes_settled_prices_then_the_p50():
    payload = {
        "known": [{"ts": 1796594400, "eurMwh": 129.29}],
        "forecast": [{"ts": 1796684400, "k": 1, "p10": 29.4, "p50": 72.05, "p90": 148.2}],
    }
    out = parse_forecast(payload)
    assert out == {
        datetime(2026, 12, 6, 22, tzinfo=UTC): 129.29,
        datetime(2026, 12, 7, 23, tzinfo=UTC): 72.05,
    }


def test_parse_rejects_a_payload_without_prices():
    with pytest.raises(WattcastError):
        parse_forecast({"detail": "oops"})


def test_nights_are_tonight_plus_six_cheapest_blocks():
    prices = _flat(D0, D0 + timedelta(days=8), 100.0)
    for h in (2, 3, 4):  # cheap block in the night starting on D0+3
        prices[_local(D0 + timedelta(days=4), h)] = 40.0
    out = wattcast_nights(D0, prices)
    assert [n for n, _ in out] == [D0 + timedelta(days=i) for i in range(7)]
    assert min(out, key=lambda x: x[1]) == (D0 + timedelta(days=3), pytest.approx(40.0))


def test_nights_stop_where_the_forecast_runs_out():
    prices = _flat(D0, D0 + timedelta(days=3), 100.0)
    out = wattcast_nights(D0, prices)
    assert [n for n, _ in out] == [D0 + timedelta(days=i) for i in range(3)]


@respx.mock
async def test_fetch_asks_for_hourly_lv_a_week_ahead():
    route = respx.get("https://wattcast.eu/v1/forecast").mock(
        return_value=httpx.Response(200, json={"known": [{"ts": 1796594400, "eurMwh": 1.0}], "forecast": []})
    )
    out = await fetch_wattcast(settings=Settings())
    params = route.calls.last.request.url.params
    assert params["zone"] == "LV" and params["resolution"] == "hour"
    assert int(params["hours"]) >= 192
    assert out == {datetime(2026, 12, 6, 22, tzinfo=UTC): 1.0}


@respx.mock
async def test_fetch_raises_on_http_error():
    respx.get("https://wattcast.eu/v1/forecast").mock(return_value=httpx.Response(429))
    with pytest.raises(WattcastError):
        await fetch_wattcast(settings=Settings())
