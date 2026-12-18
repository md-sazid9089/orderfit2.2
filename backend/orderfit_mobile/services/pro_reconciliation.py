"""Background reconciliation of subscriber-specific Applink state."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager

from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

from orderfit_mobile.applink.client import ApplinkClient
from orderfit_mobile.applink.config import ApplinkService
from orderfit_mobile.services.decision_reports import process_report_settlements
from orderfit_mobile.services.pro_activation import PROVIDER_ERRORS
from orderfit_mobile.services.pro_cancellation import reconcile_cancellation
from orderfit_mobile.services.pro_sms import dispatch_alert

logger = logging.getLogger(__name__)
STATES = {"REGISTERED", "TRIAL", "REG_PENDING", "TEMPORARY_BLOCKED", "UNREGISTERED"}

# Polling every 5 s around the clock kept the serverless database awake even with no
# subscriber activity. Poll fast only while Applink work is plausible: for a window after
# an Applink request or callback (OTP expiry, REG_PENDING checks and cancellation retries
# all fall inside it), or while a pass still finds work. Otherwise back off to a ceiling
# that still serves the 15-minute renewal recheck and lets the database suspend.
FAST_SECONDS = 5.0
IDLE_MAX_SECONDS = 600.0
ACTIVE_WINDOW_SECONDS = 900.0
_wake: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None


def nudge_reconciler() -> None:
    """Start a fast reconciliation window. Safe to call from any thread."""
    target = _wake
    if target is None:
        return
    loop, event = target
    try:
        loop.call_soon_threadsafe(event.set)
    except RuntimeError:
        pass  # The loop is shutting down.


def next_delay(previous: float, *, busy: bool) -> float:
    return FAST_SECONDS if busy else min(max(previous, FAST_SECONDS) * 2, IDLE_MAX_SECONDS)


def reconcile_subscriptions(engine: Engine, client: ApplinkClient) -> bool:
    """Return True when a subscriber was due, so the caller keeps polling quickly."""
    with engine.begin() as db:
        db.execute(text("SELECT mobile.applink_expire_signup()"))
        rows = (
            db.execute(text("SELECT * FROM mobile.applink_claim_reconciliation()")).mappings().all()
        )
    if not rows:
        return False
    try:
        response = client.charging_info([row["subscriber_id"] for row in rows])
    except PROVIDER_ERRORS:
        logger.warning("Applink subscription lookup unavailable")
        return True

    with engine.begin() as db:
        for row in rows:
            matches = [
                entry
                for entry in response.subscriberChargingInfo
                if entry.subscriberId == row["subscriber_id"]
            ]
            if len(matches) != 1 or matches[0].statusCode != "S1000":
                continue
            state = (matches[0].subscriptionStatus or "").strip().rstrip(".").upper()
            if state == "INITIAL":
                state = "REG_PENDING"
            if state in STATES:
                db.execute(
                    text("""
                    SELECT mobile.applink_apply_reconciliation(:business_id, :subscriber_id,
                                                               :lease, :state)
                """),
                    {**row, "state": state},
                )


@asynccontextmanager
async def subscription_reconciler(engine: Engine, client: ApplinkClient):
    global _wake
    stop = asyncio.Event()
    wake = asyncio.Event()
    _wake = (asyncio.get_running_loop(), wake)

    async def work() -> None:
        delay = FAST_SECONDS
        active_until = time.monotonic() + ACTIVE_WINDOW_SECONDS
        while not stop.is_set():
            busy = False
            try:
                await asyncio.to_thread(process_report_settlements, engine)
                if client.settings.cancellation_dispatch_enabled:
                    busy |= bool(await asyncio.to_thread(reconcile_cancellation, engine, client))
                if client.settings.has_secure_endpoint(ApplinkService.SUBSCRIPTION_CHARGING_INFO):
                    busy |= bool(await asyncio.to_thread(reconcile_subscriptions, engine, client))
                if (
                    client.settings.sms_dispatch_enabled
                    and client.settings.has_secure_endpoint(ApplinkService.SMS_SEND)
                ):
                    # Alerts come from ordinary order activity, so keep the fast cadence.
                    busy = True
                    try:
                        await asyncio.to_thread(dispatch_alert, engine, client)
                    except Exception as exc:
                        logger.warning(
                            "applink_sms_dispatch_failed error=%s", type(exc).__name__
                        )
            except SQLAlchemyError:
                logger.warning("Applink subscription reconciliation storage unavailable")
            delay = next_delay(delay, busy=busy or time.monotonic() < active_until)
            stopped = asyncio.ensure_future(stop.wait())
            woken = asyncio.ensure_future(wake.wait())
            await asyncio.wait({stopped, woken}, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
            stopped.cancel()
            woken.cancel()
            if wake.is_set():
                wake.clear()
                active_until = time.monotonic() + ACTIVE_WINDOW_SECONDS
                delay = FAST_SECONDS

    job = asyncio.create_task(work())
    try:
        yield
    finally:
        stop.set()
        await job
        _wake = None
