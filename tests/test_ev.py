"""Tests for EV charging advice and the house-battery hold that syncs with it."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from livoltek_trader.config import Settings
from livoltek_trader.ev import (
    advise_ev,
    cheapest_block,
    cost_per_100km_eur,
)
from livoltek_trader.strategy import HourlyPrice, plan_day

RIGA = ZoneInfo("Europe/Riga")
FRI = date(2026, 11, 13)


def _at(d: date, h: int) -> datetime:
    return datetime.combine(d, time(h), tzinfo=RIGA)


def _hours(d: date, prices: list[float], first_hour: int = 0) -> list[HourlyPrice]:
    return [
        HourlyPrice(start=_at(d, first_hour + i), eur_per_kwh=p)
        for i, p in enumerate(prices)
    ]


@pytest.fixture
def settings() -> Settings:
    return Settings(
        ev_charge_hours=3,
        ev_consumption_kwh_per_100km=20.0,
        ev_charging_efficiency=0.9,
    )


# --- cheapest block ------------------------------------------------------------


def test_cheapest_block_stays_inside_its_horizon():
    hourly = _hours(FRI, [0.30, 0.01, 0.01, 0.01, 0.20, 0.20, 0.20, 0.20])
    block = cheapest_block(hourly, 3, _at(FRI, 4), _at(FRI, 8))
    assert (block.start, block.end) == (_at(FRI, 4), _at(FRI, 7))


def test_cheapest_block_needs_contiguous_hours():
    hourly = _hours(FRI, [0.10, 0.10]) + _hours(FRI, [0.10], first_hour=5)
    assert cheapest_block(hourly, 3, _at(FRI, 0), _at(FRI, 8)) is None


# --- cost per 100 km -------------------------------------------------------------


def test_cost_per_100km_includes_charging_losses_and_the_buy_margin(settings):
    # 20 kWh/100km at 90 % = 22.22 kWh from the grid, at spot 0.04 + 0.05
    assert cost_per_100km_eur(0.04, settings) == pytest.approx(22.222 * 0.09, rel=1e-3)


# --- night / day windows -----------------------------------------------------------


def _week_night_prices() -> list[HourlyPrice]:
    """Thursday evening dear, Friday night cheapest 02-05, Friday day mid,
    Friday evening peak."""
    tonight = _hours(FRI - timedelta(days=1), [0.25, 0.22, 0.20], first_hour=21)
    friday = _hours(
        FRI,
        [0.10, 0.09, 0.03, 0.02, 0.03, 0.12, 0.20, 0.30, 0.32, 0.30,
         0.25, 0.20, 0.08, 0.07, 0.08, 0.20, 0.35, 0.40, 0.42, 0.40,
         0.30, 0.20, 0.15, 0.12],
    )
    return tonight + friday


def test_advice_offers_the_cheapest_night_and_day_windows(settings):
    hourly = _week_night_prices()
    plan = plan_day([h for h in hourly if h.start.date() == FRI], FRI, settings)
    advice = advise_ev(plan, hourly, settings)
    night, day = advice.options
    assert (night.label, night.window.start, night.window.end) == (
        "nakts", _at(FRI, 2), _at(FRI, 5),
    )
    assert (day.label, day.window.start) == ("diena", _at(FRI, 12))
    assert advice.best == 0  # night is cheaper here


def test_ev_disabled_gives_no_advice(settings):
    hourly = _week_night_prices()
    plan = plan_day([h for h in hourly if h.start.date() == FRI], FRI, settings)
    advice = advise_ev(plan, hourly, settings.model_copy(update={"ev_charge_hours": 0}))
    assert advice.options == [] and advice.plan == plan


# --- syncing the house battery with the EV ---------------------------------------------
#
# In Self-use the inverter feeds ANY load from the battery, an 11 kW EV
# included. If the EV charges right after the house battery filled, the
# battery is emptied into the car at night/midday prices within the hour and
# is gone before the peak it was bought for (2026-11-06: 6.5 kWh at 16:05,
# just before a 32-37 c evening). A Charge slot keeps a full battery full
# while the house and car run from the grid, so extending the slot over the
# EV window "holds" it.


def _scenario(settings, prices_fri: list[float], tonight=(0.25, 0.22, 0.20)):
    hourly = _hours(FRI - timedelta(days=1), list(tonight), first_hour=21) + _hours(
        FRI, prices_fri
    )
    plan = plan_day([h for h in hourly if h.start.date() == FRI], FRI, settings)
    return plan, hourly


def test_house_charge_is_held_through_the_recommended_ev_window(settings):
    """House charges 11-13, the cheapest EV window is 11-14. Unheld, 13-14
    would pour the battery into the car at 9 c; held, it serves 14-21 at
    ~18.5 c."""
    prices = [0.15] * 7 + [0.128, 0.124, 0.074, 0.117, 0.091, 0.064, 0.090,
                           0.228, 0.273, 0.237, 0.276, 0.113, 0.109, 0.057,
                           0.069, 0.059]
    plan, hourly = _scenario(settings, prices)
    assert [(c.charge.start.hour, c.charge.end.hour) for c in plan.cycles] == [(11, 13)]
    advice = advise_ev(plan, hourly, settings)
    best = advice.options[advice.best]
    assert (best.window.start, best.window.end) == (_at(FRI, 11), _at(FRI, 14))
    cycle = advice.plan.cycles[0]
    assert cycle.hold_until == _at(FRI, 14)
    assert cycle.discharge.start == _at(FRI, 14)  # revalued on the later drain
    assert advice.plan.total_net_profit_eur == pytest.approx(cycle.net_profit_eur)
    assert best.drains_battery is False


def test_hold_is_skipped_when_the_later_drain_cannot_be_valued(settings):
    """Charge 15-17, EV cheapest 15-18. Holding to 18:00 would push the drain
    past midnight, where there are no prices to value it — so no hold, and the
    advice must say this EV window will empty the house battery."""
    prices = [0.20] * 15 + [0.02, 0.02, 0.03] + [0.40] * 6
    plan, hourly = _scenario(settings, prices)
    assert [(c.charge.start.hour, c.charge.end.hour) for c in plan.cycles] == [(15, 17)]
    advice = advise_ev(plan, hourly, settings)
    best = advice.options[advice.best]
    assert best.window.start == _at(FRI, 15)
    assert advice.plan.cycles[0].hold_until is None
    assert best.drains_battery is True


def test_ev_window_before_the_battery_is_full_needs_no_hold(settings):
    """The house charges 01-03 and is already held until 14:00, so the car
    (00-03) never meets a full battery in Self-use."""
    prices = [0.03] * 3 + [0.07] * 9 + [0.04, 0.04] + [0.30] * 10
    plan, hourly = _scenario(settings, prices)
    assert [(c.charge.start.hour, c.charge.end.hour) for c in plan.cycles] == [(1, 3)]
    assert plan.cycles[0].hold_until == _at(FRI, 14)
    advice = advise_ev(plan, hourly, settings)
    assert advice.options[advice.best].window.start == _at(FRI, 0)
    assert advice.plan.cycles == plan.cycles
    assert not any(o.drains_battery for o in advice.options)


# --- Stop over the recommended window's sunless hours ----------------------------------
#
# Whatever the battery holds at night (PV left over, an earlier charge), an
# 11 kW car would take it at the cheapest prices of the day. Stop keeps it
# idle; the house runs from the grid at those same cheap prices. Only in
# sunless hours, where PV routing cannot matter.


def _windows(plan):
    return [(w.start, w.end) for w in plan.idle_windows]


def test_battery_is_idled_across_a_night_ev_window(settings):
    """EV 00-03; the house Charge slot owns 01-03, so Stop covers only 00-01."""
    prices = [0.03] * 3 + [0.07] * 9 + [0.04, 0.04] + [0.30] * 10
    plan, hourly = _scenario(settings, prices)
    advice = advise_ev(plan, hourly, settings)
    assert _windows(advice.plan) == [(_at(FRI, 0), _at(FRI, 1))]


def test_idle_window_is_split_at_midnight(settings):
    # Tonight 22-24 and 00-01 are the cheapest night hours; the day is too
    # flat for a house charge, so nothing else claims those hours.
    prices = [0.02] + [0.05] * 23
    plan, hourly = _scenario(settings, prices, tonight=(0.25, 0.02, 0.02))
    advice = advise_ev(plan, hourly, settings)
    best = advice.options[advice.best]
    assert (best.window.start, best.window.end) == (
        _at(FRI - timedelta(days=1), 22), _at(FRI, 1),
    )
    assert _windows(advice.plan) == [
        (_at(FRI - timedelta(days=1), 22), _at(FRI, 0)),
        (_at(FRI, 0), _at(FRI, 1)),
    ]


def test_no_stop_in_daylight_hours(settings):
    """A daytime Stop would turn away the PV the battery should be storing."""
    prices = [0.20] * 12 + [0.01, 0.01, 0.01] + [0.20] * 9
    plan, hourly = _scenario(settings, prices)
    advice = advise_ev(plan, hourly, settings)
    assert advice.options[advice.best].label == "diena"
    assert advice.plan.idle_windows == []


def test_stop_never_overlaps_a_house_charge_slot(settings):
    """EV cheapest 02-05, house charges 04-06: the Stop stops where the
    Charge begins — two slots must never cover the same minute."""
    prices = [0.20, 0.20, 0.01, 0.01, 0.02, 0.03] + [0.35] * 18
    plan, hourly = _scenario(settings, prices)
    charge = plan.cycles[0].charge
    advice = advise_ev(plan, hourly, settings)
    best = advice.options[advice.best].window
    assert best.start <= charge.start < best.end  # the scenario does overlap
    for s, e in _windows(advice.plan):
        assert e <= charge.start or s >= (advice.plan.cycles[0].hold_until or charge.end)


def test_battery_protection_can_be_switched_off(settings):
    prices = [0.03] * 3 + [0.07] * 9 + [0.04, 0.04] + [0.30] * 10
    plan, hourly = _scenario(settings, prices)
    off = settings.model_copy(update={"ev_protect_battery": False})
    assert advise_ev(plan, hourly, off).plan.idle_windows == []


def test_cheapest_block_sorts_and_dedupes_its_input():
    # Unsorted input once let [00h, 05h, 02h] pass as a "contiguous" block
    # (last - first == 2 h) and report the wrong average.
    h = {i: HourlyPrice(start=_at(FRI, i), eur_per_kwh=p)
         for i, p in enumerate([0.01, 0.50, 0.01, 0.50, 0.50, 0.01])}
    scrambled = [h[0], h[5], h[2], h[1], h[3], h[4], h[2]]
    block = cheapest_block(scrambled, 3, _at(FRI, 0), _at(FRI, 6))
    assert block.avg_eur_per_kwh == pytest.approx((0.01 + 0.50 + 0.01) / 3)


def test_ev_hold_never_shortens_the_planners_own_hold(settings):
    """House charges 00-02 and the planner already holds it until 14:00. A
    car at 02-05 meets no full battery in Self-use, so the EV logic must not
    re-hold the cycle to 05:00 and drain it into cheaper morning hours."""
    from livoltek_trader.ev import _hold
    from livoltek_trader.strategy import TradingWindow

    prices = [0.01, 0.01] + [0.02] * 3 + [0.10] * 9 + [0.30] * 10
    plan, hourly = _scenario(settings, prices)
    assert plan.cycles[0].hold_until == _at(FRI, 14)
    car = TradingWindow(start=_at(FRI, 2), end=_at(FRI, 5), avg_eur_per_kwh=0.02)
    price = {h.start: h.eur_per_kwh for h in hourly}
    held = _hold(plan, car, price, settings, None)
    assert held.cycles[0].hold_until == _at(FRI, 14)
