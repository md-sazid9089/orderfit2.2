"""Owner-requested carrier subscription lookup.

Charging-info reports carrier status. It does not prove the signed-in owner controls the
handset. The only possession record OrderFit already stores is a completed subscription OTP
for that billing address (``verified_at`` or phase ``SUBMITTED``). Without that record this
service stores the observation and leaves the business unlinked.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError

from orderfit_mobile.applink.client import ApplinkClient
from orderfit_mobile.applink.config import ApplinkService, ApplinkSettings
from orderfit_mobile.applink.models import mask_display_msisdn, to_tel_address
from orderfit_mobile.applink.status import (
    ApplinkNotProvisioned,
    ApplinkPlatformError,
    ApplinkTimeoutError,
    ApplinkTransportError,
)
from orderfit_mobile.contracts.applink import SubscriptionVerifyRequest, SubscriptionView
from orderfit_mobile.errors import ApiError
from orderfit_mobile.services.identity import set_scope
from orderfit_mobile.services.pro_activation import get_subscription

logger = logging.getLogger(__name__)

ACTIVE = frozenset({"REGISTERED", "TRIAL"})
# AppLink answers charging-info for a number with no subscription on this app with
# E1951 "Format of the address is invalid Or User Already UnRegistered". The address
# is built by OrderFit, so the reachable meaning is "not subscribed", not a rejection.
NOT_SUBSCRIBED = frozenset({"E1951"})
BILLING_ADDRESS = re.compile(r"^tel:8801[0-9]{9}$")
RETURNED_ID = re.compile(r"^tel:[^\s]{1,200}$")
# Handset-confirmed price of an already active carrier plan, tax included.
# This is not the OTP signup price. APPLINK_SUBSCRIPTION_AMOUNT_BDT stays unchanged.
# Approved commercial price, tax included. lastChargedAmount is an observation only.
HANDSET_DAILY_BDT = "1.39"
ERRORS = {
    "APPLINK_UNAVAILABLE": (503, "Carrier lookup is unavailable."),
    "APPLINK_UNKNOWN": (
        503,
        "The carrier outcome is unknown. This request will not be sent again.",
    ),
    "APPLINK_REJECTED": (422, "The carrier rejected the subscription lookup."),
    "APPLINK_NOT_ACTIVE": (409, "The carrier subscription is not active."),
    "APPLINK_MALFORMED": (422, "The carrier response could not be verified."),
    "APPLINK_IDENTITY_MISMATCH": (422, "The carrier returned a different mobile number."),
    "APPLINK_POSSESSION_REQUIRED": (
        409,
        "A handset PIN for this number is required before OrderFit can attach it.",
    ),
    "APPLINK_NUMBER_RESERVED": (409, "This billing number is unavailable."),
    "APPLINK_SIGNUP_PENDING": (
        409,
        "This business has a subscription or an activation in progress.",
    ),
    "APPLINK_VERIFICATION_IN_PROGRESS": (
        409,
        "This verification is still in progress and will not be sent again.",
    ),
    "APPLINK_CHECK_RATE_LIMITED": (429, "Wait before verifying another number."),
    "APPLINK_CHECK_COOLDOWN": (429, "Wait before repeating a rejected number lookup."),
    "IDEMPOTENCY_CONFLICT": (409, "This request key already belongs to a different request."),
    "APPLINK_FORBIDDEN": (403, "Only a business owner may activate Pro."),
}
LINK_ERRORS = {
    "UNPROVEN": "APPLINK_POSSESSION_REQUIRED",
    "RESERVED": "APPLINK_NUMBER_RESERVED",
    "PENDING": "APPLINK_SIGNUP_PENDING",
    "FORBIDDEN": "APPLINK_FORBIDDEN",
    "REJECTED": "APPLINK_MALFORMED",
}


def _error(code: str, headers: dict[str, str] | None = None) -> ApiError:
    status, message = ERRORS[code]
    return ApiError(status, code, message, headers)


def _hash(payload: object) -> bytes:
    return sha256(json.dumps(payload, separators=(",", ":")).encode()).digest()


@contextmanager
def _owner_transaction(engine: Engine, business: UUID, user: UUID) -> Iterator[Connection]:
    with engine.begin() as db:
        set_scope(db, "user_id", user)
        set_scope(db, "business_id", business)
        role = db.execute(
            text("""
            SELECT role FROM mobile.membership WHERE business_id = :business AND user_id = :user
        """),
            {"business": business, "user": user},
        ).scalar_one_or_none()
        if role != "owner":
            raise _error("APPLINK_FORBIDDEN")
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
            {"scope": f"applink-verify:{business}"},
        )
        yield db


def _limits(db: Connection, user: UUID, business: UUID, peer: str) -> None:
    for scope, limit in (
        (f"actor:{user}", 5),
        (f"business:{business}", 10),
        (f"peer:{peer}", 20),
    ):
        admitted = db.execute(
            text("""
            INSERT INTO mobile.applink_check_window (scope, starts_at, attempts)
            VALUES (:scope, date_bin('5 minutes', now(), '2000-01-01'::timestamptz), 1)
            ON CONFLICT (scope, starts_at) DO UPDATE
               SET attempts = applink_check_window.attempts + 1
             WHERE applink_check_window.attempts < :limit
            RETURNING attempts
        """),
            {"scope": _hash(scope), "limit": limit},
        ).scalar_one_or_none()
        if admitted is None:
            raise _error("APPLINK_CHECK_RATE_LIMITED", {"Retry-After": "300"})


def _recent_rejection(db: Connection, business: UUID) -> None:
    cooled = db.execute(
        text("""
        SELECT 1 FROM mobile.applink_subscription_check
         WHERE business_id = :business
           AND entry_status_code IN ('E1317', 'E1325')
           AND completed_at > clock_timestamp() - interval '60 seconds'
         LIMIT 1
    """),
        {"business": business},
    ).scalar_one_or_none()
    if cooled is not None:
        raise _error("APPLINK_CHECK_COOLDOWN", {"Retry-After": "60"})


def _stored(row, settings: ApplinkSettings, db: Connection, business: UUID):
    if row["state"] == "PENDING":
        age = db.execute(
            text("""
            SELECT created_at <= clock_timestamp() - interval '60 seconds'
              FROM mobile.applink_subscription_check WHERE check_id = :id
        """),
            {"id": row["check_id"]},
        ).scalar_one()
        if not age:
            raise _error("APPLINK_VERIFICATION_IN_PROGRESS")
        db.execute(
            text("""
            UPDATE mobile.applink_subscription_check
               SET state = 'UNKNOWN', result_code = 'APPLINK_UNKNOWN',
                   completed_at = clock_timestamp()
             WHERE check_id = :id AND state = 'PENDING'
        """),
            {"id": row["check_id"]},
        )
        raise _error("APPLINK_UNKNOWN")
    if row["result_code"]:
        raise _error(row["result_code"])
    if row["response"]:
        return SubscriptionView.model_validate(row["response"])
    return get_subscription(db, business, settings, owner_id=row["user_id"])


def _finish(db: Connection, check_id: UUID, **values) -> None:
    current = db.execute(
        text("""
        SELECT state FROM mobile.applink_subscription_check
         WHERE check_id = :id FOR UPDATE
    """),
        {"id": check_id},
    ).scalar_one()
    if current != "PENDING":
        return
    db.execute(
        text("""
        UPDATE mobile.applink_subscription_check
           SET state = :state,
               carrier_status = :carrier_status,
               entry_status_code = :entry_status_code,
               observed_amount = :observed_amount,
               observed_charged_at = :observed_charged_at,
               number_type = :number_type,
               returned_subscriber_id = :returned_subscriber_id,
               result_code = :result_code,
               response = CAST(:response AS jsonb),
               completed_at = clock_timestamp()
         WHERE check_id = :id AND state = 'PENDING'
    """),
        {"id": check_id, "response": None, **values},
    )


def _carrier_status(value: str | None) -> str:
    return (value or "").strip().rstrip(".").upper()


def verify_subscription(
    engine: Engine,
    *,
    business_id: UUID,
    user_id: UUID,
    command_key: UUID,
    body: SubscriptionVerifyRequest,
    peer: str,
    settings: ApplinkSettings,
    client: ApplinkClient,
) -> SubscriptionView:
    address = to_tel_address(body.msisdn)
    if not BILLING_ADDRESS.fullmatch(address):
        raise _error("APPLINK_MALFORMED")
    digest = _hash([address])
    check_id = uuid4()
    with _owner_transaction(engine, business_id, user_id) as db:
        existing = (
            db.execute(
                text("""
            SELECT check_id, user_id, request_digest, state, result_code, response
              FROM mobile.applink_subscription_check
             WHERE business_id = :business AND user_id = :user AND command_key = :key
             FOR UPDATE
        """),
                {"business": business_id, "user": user_id, "key": command_key},
            )
            .mappings()
            .one_or_none()
        )
        if existing:
            if bytes(existing["request_digest"]) != digest:
                raise _error("IDEMPOTENCY_CONFLICT")
            return _stored(existing, settings, db, business_id)
        _recent_rejection(db, business_id)
        _limits(db, user_id, business_id, peer)
        if not settings.has_secure_endpoint(ApplinkService.SUBSCRIPTION_CHARGING_INFO):
            raise _error("APPLINK_UNAVAILABLE")
        try:
            db.execute(
                text("""
                INSERT INTO mobile.applink_subscription_check (
                    check_id, business_id, user_id, command_key, request_digest,
                    address_digest, masked_address, state
                ) VALUES (
                    :id, :business, :user, :key, :digest, :address_digest, :masked, 'PENDING'
                )
            """),
                {
                    "id": check_id,
                    "business": business_id,
                    "user": user_id,
                    "key": command_key,
                    "digest": digest,
                    "address_digest": _hash(address),
                    "masked": mask_display_msisdn(address),
                },
            )
        except IntegrityError as exc:
            raise _error("APPLINK_VERIFICATION_IN_PROGRESS") from exc

    outcome = "APPLINK_UNKNOWN"
    audit_state = "UNKNOWN"
    carrier = entry_code = amount = charged_at = number_type = returned = None
    try:
        result = client.charging_info([address])
        entries = result.subscriberChargingInfo
        if len(entries) != 1:
            outcome, audit_state = "APPLINK_MALFORMED", "REJECTED"
        else:
            entry = entries[0]
            carrier = _carrier_status(entry.subscriptionStatus) or None
            entry_code = (entry.statusCode or "").strip() or None
            amount = (entry.lastChargedAmount or "").strip() or None
            charged_at = (entry.lastChargedDate or entry.lastChargedTimeStamp or "").strip() or None
            number_type = (entry.numberType or "").strip() or None
            candidate = (entry.subscriberId or "").strip()
            returned = candidate if RETURNED_ID.fullmatch(candidate) else None
            if entry_code in NOT_SUBSCRIBED:
                outcome, audit_state = "APPLINK_NOT_ACTIVE", "REJECTED"
            elif entry_code and entry_code != "S1000":
                outcome, audit_state = "APPLINK_REJECTED", "REJECTED"
            elif entry_code != "S1000" or carrier is None or returned is None:
                outcome, audit_state = "APPLINK_MALFORMED", "REJECTED"
            elif BILLING_ADDRESS.fullmatch(returned) and returned != address:
                outcome, audit_state = "APPLINK_IDENTITY_MISMATCH", "REJECTED"
            elif carrier not in ACTIVE:
                outcome, audit_state = "APPLINK_NOT_ACTIVE", "REJECTED"
            else:
                outcome, audit_state = None, "VERIFIED"
    except ApplinkPlatformError as exc:
        outcome, audit_state = "APPLINK_REJECTED", "REJECTED"
        entry_code = exc.status_code
        if exc.status_code in {"E1312", "E1325", "E1313", "E1303"} or exc.is_configuration:
            outcome = "APPLINK_UNAVAILABLE" if exc.is_configuration else "APPLINK_REJECTED"
        elif exc.status_code in NOT_SUBSCRIBED:
            outcome = "APPLINK_NOT_ACTIVE"
    except ApplinkTimeoutError:
        outcome, audit_state = "APPLINK_UNKNOWN", "UNKNOWN"
    except ApplinkTransportError:
        outcome, audit_state = "APPLINK_UNKNOWN", "UNKNOWN"
    except ApplinkNotProvisioned:
        outcome, audit_state = "APPLINK_UNAVAILABLE", "REJECTED"
    except Exception:
        logger.warning("applink_subscription_check_unreadable business=%s", business_id)
        outcome, audit_state = "APPLINK_MALFORMED", "REJECTED"

    view = None
    with _owner_transaction(engine, business_id, user_id) as db:
        current = db.execute(
            text("""
            SELECT state FROM mobile.applink_subscription_check
             WHERE check_id = :id FOR UPDATE
        """),
            {"id": check_id},
        ).scalar_one()
        if current != "PENDING":
            stored = (
                db.execute(
                    text("""
                SELECT check_id, user_id, request_digest, state, result_code, response
                  FROM mobile.applink_subscription_check WHERE check_id = :id
            """),
                    {"id": check_id},
                )
                .mappings()
                .one()
            )
            return _stored(stored, settings, db, business_id)
        if outcome is None and returned is not None and carrier in ACTIVE:
            display = mask_display_msisdn(address)
            linked = db.execute(
                text("""
                SELECT mobile.applink_link_verified_subscription(
                    :business, :user, :billing, :subscriber, :state, :display
                )
            """),
                {
                    "business": business_id,
                    "user": user_id,
                    "billing": address,
                    "subscriber": returned,
                    "state": carrier,
                    "display": display,
                },
            ).scalar_one()
            if linked != "LINKED":
                outcome = LINK_ERRORS.get(linked, "APPLINK_MALFORMED")
                audit_state = "UNPROVEN" if outcome == "APPLINK_POSSESSION_REQUIRED" else "REJECTED"
            else:
                db.execute(
                    text("""
                    UPDATE mobile.applink_subscription
                       SET amount_bdt = :amount, frequency = 'daily',
                           updated_at = clock_timestamp()
                     WHERE business_id = :business
                """),
                    {"amount": HANDSET_DAILY_BDT, "business": business_id},
                )
                view = get_subscription(db, business_id, settings, owner_id=user_id)
        _finish(
            db,
            check_id,
            state=audit_state,
            carrier_status=carrier,
            entry_status_code=entry_code,
            observed_amount=amount,
            observed_charged_at=charged_at,
            number_type=number_type,
            returned_subscriber_id=returned,
            result_code=outcome,
            response=view.model_dump_json() if view else None,
        )
    logger.info(
        "applink_subscription_check business=%s result=%s carrier=%s entry=%s masked=%s",
        business_id,
        outcome or "VERIFIED",
        carrier,
        entry_code,
        mask_display_msisdn(address),
    )
    if outcome:
        raise _error(outcome)
    assert view is not None
    return view
