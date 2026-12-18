"""Durable owner/SMS cancellation and subscriber-specific carrier recovery."""

from __future__ import annotations

import logging
import re
from socket import gaierror
from urllib.error import URLError
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text

from orderfit_mobile.applink.client import ApplinkClient
from orderfit_mobile.applink.config import ApplinkService, ApplinkSettings
from orderfit_mobile.applink.models import SmsSendRequest
from orderfit_mobile.applink.status import (
    ApplinkNotProvisioned,
    ApplinkPlatformError,
    ApplinkTransportError,
)
from orderfit_mobile.contracts.applink import SubscriptionView
from orderfit_mobile.services.pro_activation import PROVIDER_ERRORS, get_subscription

logger = logging.getLogger(__name__)


def cancel_subscription(
    db: Connection,
    *,
    business_id: UUID,
    owner_id: UUID,
    command_key: UUID,
    settings: ApplinkSettings,
) -> SubscriptionView:
    params = {"business": business_id, "user": owner_id, "key": command_key}
    claimed = db.execute(
        text("""
            INSERT INTO mobile.applink_cancel_command (business_id, user_id, command_key)
            VALUES (:business, :user, :key) ON CONFLICT DO NOTHING RETURNING command_key
        """),
        params,
    ).scalar_one_or_none()
    if claimed is None:
        receipt = db.execute(
            text("""
                SELECT response FROM mobile.applink_cancel_command
                 WHERE business_id = :business AND user_id = :user AND command_key = :key
            """),
            params,
        ).scalar_one()
        return SubscriptionView.model_validate(receipt)

    db.execute(
        text("""
            UPDATE mobile.applink_subscription
               SET state = 'CANCEL_PENDING', confirmed_at = NULL,
                   reconcile_after = clock_timestamp(), updated_at = clock_timestamp()
             WHERE business_id = :business AND subscriber_id IS NOT NULL
               AND state IN ('REG_PENDING', 'REGISTERED', 'TRIAL', 'TEMPORARY_BLOCKED')
        """),
        params,
    )
    view = get_subscription(db, business_id, settings, owner_id=owner_id)
    db.execute(
        text("""
            UPDATE mobile.applink_cancel_command SET response = CAST(:response AS jsonb)
             WHERE business_id = :business AND user_id = :user AND command_key = :key
        """),
        {**params, "response": view.model_dump_json()},
    )
    return view


def request_opt_out(db: Connection, source: str) -> None:
    if not re.fullmatch(r"tel:[^\s]{1,200}", source):
        return
    db.execute(text("SELECT mobile.applink_request_opt_out(:source)"), {"source": source})


def _is_unregistered(status: str | None) -> bool:
    return (status or "").strip().rstrip(".").upper() == "UNREGISTERED"


def _safe_to_retry_unregister(error: Exception) -> bool:
    if isinstance(error, ApplinkNotProvisioned):
        return True
    if isinstance(error, ApplinkPlatformError):
        # Applink rejected the application, egress IP, or service before handling unregister.
        return error.status_code in {"E1301", "E1303", "E1309"}
    if not isinstance(error, ApplinkTransportError):
        return False
    cause = error.__cause__
    reason = cause.reason if isinstance(cause, URLError) else cause
    return isinstance(reason, (ConnectionRefusedError, gaierror))


def reconcile_cancellation(engine: Engine, client: ApplinkClient) -> bool:
    """Return True when a cancellation was claimed, so the caller keeps polling quickly."""
    if not client.settings.cancellation_dispatch_enabled:
        return False
    claim = uuid4()
    enabled = {
        "send": client.settings.has_secure_endpoint(ApplinkService.SUBSCRIPTION_SEND),
        "lookup": client.settings.has_secure_endpoint(ApplinkService.SUBSCRIPTION_CHARGING_INFO),
    }
    # Commit the attempt before contacting Applink. A crash after this point recovers
    # through a read-only lookup, since delivery to the carrier may have occurred.
    with engine.begin() as db:
        row = (
            db.execute(
                text("SELECT * FROM mobile.applink_claim_cancellation(:send, :lookup, :claim)"),
                {**enabled, "claim": claim},
            )
            .mappings()
            .one_or_none()
        )
    if row is None:
        return False

    subscriber = row["subscriber_id"]
    params = {"business": row["business_id"], "subscriber": subscriber, "claim": claim}
    with engine.begin() as db:
        # Prevent reservation release or a competing call while this worker owns the claim.
        locked = db.execute(
            text("SELECT * FROM mobile.applink_lock_cancellation(:business, :subscriber, :claim)"),
            params,
        ).one_or_none()
        if locked is None:
            return True
        confirmed = retry = False
        try:
            if not row["cancel_attempted"]:
                confirmed = _is_unregistered(client.unregister(subscriber).subscriptionStatus)
            else:
                result = client.charging_info([subscriber])
                matches = [x for x in result.subscriberChargingInfo if x.subscriberId == subscriber]
                confirmed = (
                    len(matches) == 1
                    and matches[0].statusCode == "S1000"
                    and _is_unregistered(matches[0].subscriptionStatus)
                )
        except PROVIDER_ERRORS as error:
            retry = not row["cancel_attempted"] and _safe_to_retry_unregister(error)
            logger.warning("Applink cancellation outcome unavailable")
        db.execute(
            text("""
                SELECT mobile.applink_record_cancellation(
                    :business, :subscriber, :claim, :confirmed, :retry
                )
            """),
            {**params, "confirmed": confirmed, "retry": retry},
        )

    destination = locked.cancel_sms_address
    charge_approved = client.settings.approved_sms_part_charge()
    if (
        confirmed
        and destination
        and charge_approved
        and client.settings.has_secure_endpoint(ApplinkService.SMS_SEND)
    ):
        try:
            client.send_sms(
                SmsSendRequest(
                    message="OrderFit Pro: You have been unsubscribed.",
                    destinationAddresses=[destination],
                )
            )
        except PROVIDER_ERRORS:
            logger.warning("Applink cancellation text unavailable")
    return True
