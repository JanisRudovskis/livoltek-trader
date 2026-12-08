"""Tests for ntfy client and message formatting."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
import respx

from livoltek_trader.config import Settings
from livoltek_trader.notify import (
    NtfyClient,
    NtfyError,
    format_error_message,
    format_plan_message,
)
from livoltek_trader.solar import PvForecast
from livoltek_trader.strategy import CyclePair, DailyPlan, HourlyPrice, TradingWindow

UTC = timezone.utc


@pytest.fixture
def settings() -> Settings:
    return Settings(
        ntfy_base_url="https://ntfy.sh",
        ntfy_topic="livoltek-trader-test-abc123",
        ntfy_token="",
        ntfy_timeout_s=5.0,
    )


def _window(h_start: int, h_end: int, price: float) -> TradingWindow:
    return TradingWindow(
        start=datetime(2026, 5, 9, h_start, 0, tzinfo=UTC),
        end=datetime(2026, 5, 9, h_end, 0, tzinfo=UTC),
        avg_eur_per_kwh=price,
    )


def _cycle(charge_h, disch_h, charge_price, disch_price, net=0.13) -> CyclePair:
    return CyclePair(
        charge=_window(charge_h, charge_h + 2, charge_price),
        discharge=_window(disch_h, disch_h + 2, disch_price),
        gross_revenue_eur=0.63,
        wear_cost_eur=0.50,
        net_profit_eur=net,
    )


# --- NtfyClient.send ---------------------------------------------------------


@respx.mock
async def test_send_posts_json_with_topic_and_message(settings):
    route = respx.post("https://ntfy.sh").mock(return_value=httpx.Response(200))
    client = NtfyClient(settings)
    await client.send("hello world")

    assert route.called
    body = json.loads(route.calls.last.request.content)
    assert body == {
        "topic": "livoltek-trader-test-abc123",
        "message": "hello world",
    }


@respx.mock
async def test_send_includes_title_priority_tags(settings):
    route = respx.post("https://ntfy.sh").mock(return_value=httpx.Response(200))
    client = NtfyClient(settings)
    await client.send("body", title="Hi", priority=5, tags=["battery", "warning"])

    body = json.loads(route.calls.last.request.content)
    assert body["title"] == "Hi"
    assert body["priority"] == 5
    assert body["tags"] == ["battery", "warning"]


@respx.mock
async def test_send_handles_unicode_title(settings):
    route = respx.post("https://ntfy.sh").mock(return_value=httpx.Response(200))
    await NtfyClient(settings).send("body", title="Plāns izlaiž — žēl")
    body = json.loads(route.calls.last.request.content)
    assert body["title"] == "Plāns izlaiž — žēl"


@respx.mock
async def test_send_includes_bearer_token_when_configured(settings):
    settings = settings.model_copy(update={"ntfy_token": "secret-xyz"})
    route = respx.post("https://ntfy.sh").mock(return_value=httpx.Response(200))
    await NtfyClient(settings).send("hi")
    assert route.calls.last.request.headers["Authorization"] == "Bearer secret-xyz"


@respx.mock
async def test_send_omits_priority_field_when_default(settings):
    route = respx.post("https://ntfy.sh").mock(return_value=httpx.Response(200))
    await NtfyClient(settings).send("hi")
    body = json.loads(route.calls.last.request.content)
    assert "priority" not in body


async def test_send_raises_when_topic_empty():
    settings = Settings(ntfy_topic="")
    with pytest.raises(NtfyError, match="NTFY_TOPIC is not configured"):
        await NtfyClient(settings).send("hi")


@respx.mock
async def test_send_raises_on_non_2xx(settings):
    respx.post("https://ntfy.sh").mock(
        return_value=httpx.Response(403, text="forbidden")
    )
    with pytest.raises(NtfyError, match="HTTP 403"):
        await NtfyClient(settings).send("hi")


@respx.mock
async def test_send_raises_on_transport_error(settings):
    respx.post("https://ntfy.sh").mock(
        side_effect=httpx.ConnectError("no route")
    )
    with pytest.raises(NtfyError, match="transport error"):
        await NtfyClient(settings).send("hi")


# --- format_plan_message (minimal slot listing) ---------------------------


def _pv_forecast(kwh: float, cloud_pct: float = 50.0) -> PvForecast:
    return PvForecast(
        target_date=date(2026, 5, 9),
        expected_kwh=kwh,
        shortwave_radiation_mj_m2=kwh / 2.98,
        sunshine_hours=4.0,
        cloud_cover_pct=cloud_pct,
    )


def test_format_plan_message_empty_plan_says_tou_off():
    plan = DailyPlan(
        target_date=date(2026, 5, 10),
        cycles=[],
        skipped_reason="PV forecast 30 kWh covers expected load 22 kWh",
        total_net_profit_eur=0.0,
    )
    title, body, tags = format_plan_message(plan, pv_forecast=_pv_forecast(30.0))
    assert "2026-05-10" in title
    assert "ToU izslēgts" in title
    assert "ToU izslēgts" in body
    assert "PV: 30.0 kWh" in body
    assert "sunny" in tags


def test_format_plan_message_includes_yesterdays_grid_import():
    """The notification must carry the number that answers "is this working?".

    Before this, the message listed slots and the PV forecast — everything
    about the PLAN and nothing about the OUTCOME. The user was left judging the
    system by battery SOC in the app, which is misleading, and reasonably
    concluded it was broken on a day it had imported 0.6 kWh.
    """
    from livoltek_trader.telemetry import DailyTotals

    plan = DailyPlan(
        target_date=date(2026, 5, 10),
        cycles=[],
        skipped_reason="PV covers the day",
        total_net_profit_eur=0.0,
    )
    yesterday = DailyTotals(
        day=date(2026, 5, 9),
        pv_yield_kwh=10.1,
        grid_import_kwh=0.6,
        grid_export_kwh=0.0,
        battery_charged_kwh=6.0,
        battery_discharged_kwh=9.3,
        load_kwh=14.0,
    )
    _, body, _ = format_plan_message(
        plan, pv_forecast=_pv_forecast(30.0), yesterday=yesterday
    )
    assert "0.6" in body, "yesterday's grid import must be in the body"
    assert "14.0" in body
    assert "10.1" in body


def test_format_plan_message_without_yesterday_is_unchanged():
    plan = DailyPlan(
        target_date=date(2026, 5, 10),
        cycles=[],
        skipped_reason="PV covers the day",
        total_net_profit_eur=0.0,
    )
    _, body, _ = format_plan_message(plan, pv_forecast=_pv_forecast(30.0))
    assert "Vakar" not in body


def test_format_plan_message_single_cycle_listed_with_riga_times():
    # UTC 11:00 -> Riga 14:00 (EEST in May)
    plan = DailyPlan(
        target_date=date(2026, 5, 9),
        cycles=[_cycle(charge_h=11, disch_h=18, charge_price=0.006, disch_price=0.144, net=0.13)],
        skipped_reason=None,
        total_net_profit_eur=0.13,
    )
    title, body, tags = format_plan_message(plan, pv_forecast=_pv_forecast(8.0))
    assert "1 cikls" in title
    assert "PV: 8.0 kWh" in body
    assert "14:00-16:00 Charge 100%" in body
    # We no longer show discharge times — only the charge slot is written
    # to the portal; discharge is implicit via Self-use mode.
    assert "21:00" not in body
    assert "battery" in tags


def test_format_plan_message_two_cycles_listed_in_order():
    plan = DailyPlan(
        target_date=date(2026, 5, 9),
        cycles=[
            _cycle(charge_h=2, disch_h=8, charge_price=0.05, disch_price=0.30, net=0.20),
            _cycle(charge_h=12, disch_h=18, charge_price=0.06, disch_price=0.28, net=0.15),
        ],
        skipped_reason=None,
        total_net_profit_eur=0.35,
    )
    title, body, _ = format_plan_message(plan, pv_forecast=_pv_forecast(8.0))
    assert "2 cikli" in title
    # Both charge windows listed, in UTC→Riga order
    assert "05:00-07:00 Charge 100%" in body
    assert "15:00-17:00 Charge 100%" in body


def test_format_plan_message_stop_window_only():
    window = TradingWindow(
        start=datetime(2026, 5, 14, 3, 0, tzinfo=UTC),   # Riga 06:00
        end=datetime(2026, 5, 14, 7, 0, tzinfo=UTC),     # Riga 10:00
        avg_eur_per_kwh=0.08,
    )
    plan = DailyPlan(
        target_date=date(2026, 5, 14),
        cycles=[],
        skipped_reason=None,
        total_net_profit_eur=0.0,
        stop_window=window,
    )
    title, body, tags = format_plan_message(plan, pv_forecast=_pv_forecast(71.0))
    assert "Discharge 15%" in title
    assert "cikls" not in title and "cikli" not in title
    assert "06:00-10:00 Discharge 15%" in body
    assert "PV: 71.0 kWh" in body
    assert "sunny" in tags


def test_format_plan_message_stop_plus_cycle():
    window = TradingWindow(
        start=datetime(2026, 5, 14, 3, 0, tzinfo=UTC),   # Riga 06:00
        end=datetime(2026, 5, 14, 7, 0, tzinfo=UTC),     # Riga 10:00
        avg_eur_per_kwh=0.08,
    )
    plan = DailyPlan(
        target_date=date(2026, 5, 14),
        cycles=[_cycle(charge_h=11, disch_h=18, charge_price=0.01, disch_price=0.14, net=0.50)],
        skipped_reason=None,
        total_net_profit_eur=0.50,
        stop_window=window,
    )
    title, body, tags = format_plan_message(plan, pv_forecast=_pv_forecast(25.0))
    assert "Discharge 15% + 1 cikls" in title
    # Morning Discharge slot first, then the cycle Charge-100 slot
    assert body.index("06:00-10:00 Discharge 15%") < body.index("14:00-16:00 Charge 100%")
    assert "battery" in tags


def test_format_plan_message_omits_pv_line_when_forecast_not_supplied():
    plan = DailyPlan(
        target_date=date(2026, 5, 9),
        cycles=[_cycle(charge_h=2, disch_h=18, charge_price=0.05, disch_price=0.30, net=0.62)],
        skipped_reason=None,
        total_net_profit_eur=0.62,
    )
    _, body, _ = format_plan_message(plan)
    assert "PV:" not in body
    assert "05:00-07:00 Charge 100%" in body


# --- format_error_message ----------------------------------------------------


def test_format_error_message_has_high_priority_and_includes_type():
    title, body, priority = format_error_message(
        "Elering fetch", RuntimeError("upstream timeout")
    )
    assert "Elering fetch" in title
    assert "RuntimeError" in body
    assert "upstream timeout" in body
    assert priority == 4


# --- EV advice ------------------------------------------------------------------


def _ev_advice(*, hold: bool, drains_day: bool):
    from livoltek_trader.ev import EvAdvice, EvOption

    cycle = _cycle(charge_h=8, disch_h=11, charge_price=0.02, disch_price=0.20)
    if hold:
        # UTC 11:00 -> Riga 14:00 in May
        cycle = cycle.model_copy(
            update={"hold_until": datetime(2026, 5, 9, 11, 0, tzinfo=UTC)}
        )
    plan = DailyPlan(
        target_date=date(2026, 5, 9),
        cycles=[cycle],
        skipped_reason=None,
        total_net_profit_eur=cycle.net_profit_eur,
    )
    return EvAdvice(
        options=[
            EvOption(
                label="nakts",
                window=TradingWindow(
                    start=datetime(2026, 5, 8, 23, 0, tzinfo=UTC),
                    end=datetime(2026, 5, 9, 2, 0, tzinfo=UTC),
                    avg_eur_per_kwh=0.041,
                ),
                cost_100km_eur=2.02,
            ),
            EvOption(
                label="diena", window=_window(8, 11, 0.063), cost_100km_eur=2.51,
                drains_battery=drains_day,
            ),
        ],
        best=0,
        plan=plan,
    )


def test_ev_windows_are_listed_with_price_and_cost_per_100km():
    advice = _ev_advice(hold=False, drains_day=False)
    _, body, _ = format_plan_message(advice.plan, ev=advice)
    assert "EV" in body
    assert "⭐ nakts 02:00-05:00" in body  # UTC 23:00 -> Riga 02:00 next day
    assert "4.1 c/kWh" in body
    assert "100 km €2.02" in body
    assert "diena 11:00-14:00" in body and "100 km €2.51" in body


def test_ev_window_that_would_empty_the_house_battery_is_flagged():
    advice = _ev_advice(hold=False, drains_day=True)
    _, body, _ = format_plan_message(advice.plan, ev=advice)
    day_line = next(l for l in body.splitlines() if "diena" in l)
    assert "baterij" in day_line


def test_held_charge_slot_shows_its_real_end_and_why():
    advice = _ev_advice(hold=True, drains_day=False)
    _, body, _ = format_plan_message(advice.plan, ev=advice)
    # Charge 11:00-13:00 Riga, held full until 14:00 for the car.
    assert "11:00-14:00 Charge 100%" in body
    assert "13:00" in body and "EV" in body


def test_no_ev_section_without_advice():
    advice = _ev_advice(hold=False, drains_day=False)
    _, body, _ = format_plan_message(advice.plan)
    assert "EV" not in body


def test_idle_windows_are_listed_and_keep_tou_on_in_the_title():
    plan = DailyPlan(
        target_date=date(2026, 5, 9),
        cycles=[],
        skipped_reason="no cycle nets at least 0.25 EUR",
        total_net_profit_eur=0.0,
        # UTC 22:00-02:00 -> Riga 01:00-05:00 in May
        idle_windows=[
            TradingWindow(
                start=datetime(2026, 5, 8, 22, 0, tzinfo=UTC),
                end=datetime(2026, 5, 9, 2, 0, tzinfo=UTC),
                avg_eur_per_kwh=0.03,
            )
        ],
    )
    title, body, _ = format_plan_message(plan)
    assert "ToU izslēgts" not in title and "ToU izslēgts" not in body
    assert "01:00-05:00 Stop" in body


def test_an_idle_window_starting_tonight_says_so():
    plan = DailyPlan(
        target_date=date(2026, 5, 9),
        cycles=[],
        skipped_reason=None,
        total_net_profit_eur=0.0,
        # UTC 19:00-21:00 on the 8th -> Riga 22:00-24:00, the evening before
        idle_windows=[
            TradingWindow(
                start=datetime(2026, 5, 8, 19, 0, tzinfo=UTC),
                end=datetime(2026, 5, 8, 21, 0, tzinfo=UTC),
                avg_eur_per_kwh=0.03,
            )
        ],
    )
    _, body, _ = format_plan_message(plan)
    assert "šovakar 22:00-00:00 Stop" in body


# --- nights ahead ---------------------------------------------------------------


def _empty_plan() -> DailyPlan:
    return DailyPlan(
        target_date=date(2026, 11, 13), cycles=[], skipped_reason="x", total_net_profit_eur=0.0
    )


def _nights(values: list[float]):
    from datetime import timedelta

    from livoltek_trader.nights import NightOutlook

    d0 = date(2026, 11, 12)  # Thursday
    # tonight's cheapest block starts 03:00 Riga = 01:00 UTC in November
    out = [NightOutlook(d0, values[0], block_start=datetime(2026, 11, 13, 1, 0, tzinfo=UTC))]
    for i, v in enumerate(values[1:], 1):
        out.append(NightOutlook(d0 + timedelta(days=i), v, v - 0.01, v + 0.03))
    return out


def test_nights_outlook_stars_the_cheapest_and_ranks_tonight():
    nights = _nights([0.137, 0.15, 0.136, 0.13, 0.17, 0.16, 0.21])
    _, body, _ = format_plan_message(_empty_plan(), nights=nights)
    assert body.endswith(
        "Naktis uz priekšu (lētākās 3 h, c/kWh):\n"
        "▫️ C→Pk 12.11 · 13.7 · zināma, 03:00-06:00\n"
        "▫️ Pk→S 13.11 · ~15 (14–18)\n"
        "☆ S→Sv 14.11 · ~14 (13–17)\n"
        "⭐ Sv→P 15.11 · ~13 (12–16)\n"
        "▫️ P→O 16.11 · ~17 (16–20)\n"
        "▫️ O→T 17.11 · ~16 (15–19)\n"
        "▫️ T→C 18.11 · ~21 (20–24)\n"
        "Lētākā: Sv→P; šonakt ir 3. vietā"
    )


def test_nights_outlook_says_when_tonight_is_cheapest():
    nights = _nights([0.05, 0.15, 0.14, 0.13, 0.17, 0.16, 0.21])
    _, body, _ = format_plan_message(_empty_plan(), nights=nights)
    assert "⭐ C→Pk 12.11 · 5.0 · zināma, 03:00-06:00" in body
    assert body.endswith("Lētākā: C→Pk (šonakt)")


def test_no_nights_section_without_an_outlook():
    for nights in (None, []):
        _, body, _ = format_plan_message(_empty_plan(), nights=nights)
        assert "Naktis" not in body


# --- Wattcast side by side ------------------------------------------------------


def _wc(values: list[float]):
    d0 = date(2026, 11, 12)
    return [(d0 + timedelta(days=i), v) for i, v in enumerate(values)]


def test_wattcast_pick_follows_our_verdict_and_says_when_it_agrees():
    nights = _nights([0.137, 0.15, 0.136, 0.13, 0.17, 0.16, 0.21])
    wc = _wc([140.0, 150.0, 120.0, 110.0, 170.0, 160.0, 210.0])
    _, body, _ = format_plan_message(_empty_plan(), nights=nights, wattcast=wc)
    assert body.endswith("Lētākā: Sv→P; šonakt ir 3. vietā\nWattcast: Sv→P ~11 (sakrīt)")


def test_wattcast_pick_that_differs_names_its_night_and_date():
    nights = _nights([0.137, 0.15, 0.136, 0.13, 0.17, 0.16, 0.21])
    wc = _wc([140.0, 150.0, 90.0, 110.0, 170.0, 160.0, 210.0])
    _, body, _ = format_plan_message(_empty_plan(), nights=nights, wattcast=wc)
    assert body.endswith("Wattcast: S→Sv 14.11 ~9")


def test_wattcast_says_when_tonight_is_its_cheapest():
    nights = _nights([0.137, 0.15, 0.136, 0.13, 0.17, 0.16, 0.21])
    wc = _wc([50.0, 150.0, 90.0, 110.0, 170.0, 160.0, 210.0])
    _, body, _ = format_plan_message(_empty_plan(), nights=nights, wattcast=wc)
    assert body.endswith("Wattcast: C→Pk 12.11 (šonakt) 5.0")


def test_no_wattcast_line_without_its_forecast():
    nights = _nights([0.137, 0.15, 0.136, 0.13, 0.17, 0.16, 0.21])
    for wc in (None, []):
        _, body, _ = format_plan_message(_empty_plan(), nights=nights, wattcast=wc)
        assert "Wattcast" not in body


def test_held_charge_says_when_the_battery_feeds_the_house():
    advice = _ev_advice(hold=True, drains_day=False)
    _, body, _ = format_plan_message(advice.plan)
    # Full at 13:00, held until 14:00; the drain window is 14:00-16:00 Riga.
    assert "11:00-14:00 Charge 100% (pilna no 13:00, baro māju no 14:00)" in body
    assert "EV dēļ" not in body
