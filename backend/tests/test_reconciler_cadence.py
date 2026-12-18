"""The Applink reconciler polls quickly only while work is plausible."""

import asyncio
import time

from orderfit_mobile.applink.config import ApplinkSettings
from orderfit_mobile.services import pro_reconciliation
from orderfit_mobile.services.pro_reconciliation import (
    FAST_SECONDS,
    IDLE_MAX_SECONDS,
    next_delay,
    nudge_reconciler,
    subscription_reconciler,
)


def test_idle_delay_backs_off_to_a_ceiling_and_work_resets_it():
    delay = FAST_SECONDS
    seen = []
    for _ in range(12):
        delay = next_delay(delay, busy=False)
        seen.append(delay)
    assert seen[0] == FAST_SECONDS * 2
    assert seen == sorted(seen)
    assert seen[-1] == IDLE_MAX_SECONDS
    # The ceiling stays inside the 15-minute renewal recheck the database schedules.
    assert IDLE_MAX_SECONDS < 15 * 60
    assert next_delay(IDLE_MAX_SECONDS, busy=True) == FAST_SECONDS


class _Client:
    settings = ApplinkSettings(cancellation_dispatch_enabled=True)


def test_nudge_runs_a_pass_now_after_an_idle_backoff(monkeypatch):
    passes: list[float] = []
    monkeypatch.setattr(pro_reconciliation, "FAST_SECONDS", 0.05)
    monkeypatch.setattr(pro_reconciliation, "IDLE_MAX_SECONDS", 30.0)
    monkeypatch.setattr(pro_reconciliation, "ACTIVE_WINDOW_SECONDS", 0.0)
    monkeypatch.setattr(
        pro_reconciliation,
        "process_report_settlements",
        lambda engine: passes.append(time.monotonic()),
    )
    monkeypatch.setattr(pro_reconciliation, "reconcile_cancellation", lambda engine, client: False)
    monkeypatch.setattr(pro_reconciliation, "reconcile_subscriptions", lambda engine, client: False)

    async def run() -> None:
        async with subscription_reconciler(object(), _Client()):
            await asyncio.sleep(1.0)
            idle_passes = len(passes)
            # Backing off from 0.05 s doubles each pass, so one second holds only a few.
            assert 2 <= idle_passes <= 6
            # A request thread nudges the loop; the next pass starts at once.
            await asyncio.to_thread(nudge_reconciler)
            await asyncio.sleep(0.3)
            assert len(passes) > idle_passes
        # After shutdown a nudge is a harmless no-op.
        nudge_reconciler()

    asyncio.run(run())


def test_claimed_work_keeps_the_fast_cadence(monkeypatch):
    passes: list[float] = []
    monkeypatch.setattr(pro_reconciliation, "FAST_SECONDS", 0.05)
    monkeypatch.setattr(pro_reconciliation, "ACTIVE_WINDOW_SECONDS", 0.0)
    monkeypatch.setattr(
        pro_reconciliation,
        "process_report_settlements",
        lambda engine: passes.append(time.monotonic()),
    )
    monkeypatch.setattr(pro_reconciliation, "reconcile_cancellation", lambda engine, client: True)
    monkeypatch.setattr(pro_reconciliation, "reconcile_subscriptions", lambda engine, client: False)

    async def run() -> None:
        async with subscription_reconciler(object(), _Client()):
            await asyncio.sleep(0.6)

    asyncio.run(run())
    assert len(passes) >= 8


def test_a_restarted_worker_runs_a_pass_at_once(monkeypatch):
    passes: list[float] = []
    monkeypatch.setattr(pro_reconciliation, "FAST_SECONDS", 30.0)
    monkeypatch.setattr(
        pro_reconciliation,
        "process_report_settlements",
        lambda engine: passes.append(time.monotonic()),
    )
    monkeypatch.setattr(pro_reconciliation, "reconcile_cancellation", lambda engine, client: False)
    monkeypatch.setattr(pro_reconciliation, "reconcile_subscriptions", lambda engine, client: False)

    async def run() -> None:
        # Work left by a previous process is picked up on start, not after a backoff.
        async with subscription_reconciler(object(), _Client()):
            await asyncio.sleep(0.2)
            assert len(passes) == 1

    asyncio.run(run())
