"""Dispatch committed Pro alerts with one carrier attempt per event."""

import logging
import re

from sqlalchemy import Engine, text

from orderfit_mobile.applink.client import ApplinkClient
from orderfit_mobile.applink.config import ApplinkService
from orderfit_mobile.applink.models import SmsSendRequest
from orderfit_mobile.applink.status import SUCCESS, ApplinkPlatformError
from orderfit_mobile.services.pro_activation import PROVIDER_ERRORS

logger = logging.getLogger(__name__)

MESSAGES = {
    "evaluation": "OrderFit: An evaluation is ready. Sign in to OrderFit to review it.",
    "breach": "OrderFit: A reserve breach needs attention. Sign in to OrderFit to review it.",
    "approval": "OrderFit: An approval needs attention. Sign in to OrderFit to review it.",
}
STATUS_REPLY = "OrderFit: Open the app and sign in to review your status."


def is_reply_address(address: str) -> bool:
    return bool(re.fullmatch(r"tel:[^\s]{1,200}", address)) and address.lower() != "tel:all"


def dispatch_alert(engine: Engine, client: ApplinkClient) -> bool:
    if not client.settings.has_secure_endpoint(ApplinkService.SMS_SEND):
        return False
    # A crash after this commit leaves an uncertain attempt for operator review.
    with engine.begin() as db:
        db.execute(text("SELECT mobile.applink_prune_unmatched_delivery()"))
        event = db.execute(text("SELECT * FROM mobile.applink_claim_alert()")).mappings().first()
    if event is None:
        return False

    # The short subscription lock defines handoff relative to cancellation.
    # Release it before carrier I/O so STOP can persist even during a slow send.
    with engine.begin() as db:
        address = db.execute(
            text("SELECT mobile.applink_alert_destination(:business_id, :event_id, :kind)"), event
        ).scalar_one()

    request_id = None
    submission = "suppressed"
    if address and is_reply_address(address):
        submission = "uncertain"
        try:
            reply = client.send_sms(
                SmsSendRequest(
                    message=MESSAGES[event["kind"]],
                    destinationAddresses=[address],
                    deliveryStatusRequest="1",
                ),
                preserve_addresses=True,
            )
        except PROVIDER_ERRORS as error:
            if isinstance(error, ApplinkPlatformError) and _is_rejection(error.status_code):
                submission = "failed"
        else:
            if reply.requestId and 0 < len(reply.requestId.strip()) <= 200:
                request_id = reply.requestId
            if len(reply.destinationResponses) == 1:
                destination = reply.destinationResponses[0]
                if destination.address == address:
                    if _is_rejection(destination.statusCode):
                        submission = "failed"
                    elif destination.statusCode == SUCCESS and request_id:
                        submission = "submitted"

    if submission == "uncertain":
        logger.warning("Applink alert submission uncertain event=%s", event["event_id"])
    if submission == "uncertain" and request_id is None:
        return True
    with engine.begin() as db:
        db.execute(
            text("""
                SELECT mobile.applink_finish_alert(
                    :business_id, :event_id, :kind, :submission, :request_id
                )
            """),
            {**event, "submission": submission, "request_id": request_id},
        )
    return True


def _is_rejection(status_code: str | None) -> bool:
    return bool(status_code and re.fullmatch(r"E13[0-9]{2}", status_code))
