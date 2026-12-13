"""Owner charging-info verification against the Applink mock and disposable PostgreSQL."""

from __future__ import annotations

import json
import logging
import os
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from test_applink import _settings_for_prefix
from test_applink import mock_applink_server as mock_applink_server
from test_mobile_postgres import database as database
from test_mobile_postgres import provisioned as provisioned
from test_mobile_postgres import signin

from orderfit_mobile.api.main import create_app
from orderfit_mobile.applink.client import ApplinkClient
from orderfit_mobile.applink.status import ApplinkTimeoutError
from orderfit_mobile.config import Settings
from orderfit_mobile.services.pro_reconciliation import reconcile_subscriptions

pytestmark = pytest.mark.skipif(
    os.environ.get("ORDERFIT_MOBILE_TEST_DOCKER") != "1",
    reason="Set ORDERFIT_MOBILE_TEST_DOCKER=1 for disposable PostgreSQL",
)
VERIFY = "/api/v1/applink/subscription/verify"
SUB = "/api/v1/applink/subscription"
CALLBACK = "/applink/callbacks/subscription/notification"
NUMBER = "01912345678"
ADDRESS = "tel:8801912345678"


def _key(headers, key=None):
    return {**headers, "Idempotency-Key": str(key or uuid4())}


def _hits(base: str) -> int:
    with urllib.request.urlopen(f"{base}/__report", timeout=2) as response:
        records = json.load(response)
    return sum(entry.get("service") == "subscription-charging-info" for entry in records)


def _possess(admin, business, user, address=ADDRESS):
    admin.execute(
        text("""
        INSERT INTO mobile.applink_otp_attempt (
            attempt_id, business_id, user_id, command_key, request_digest, subscriber_id,
            msisdn_display, consent_text, expires_at, verified_at, phase
        ) VALUES (
            :id, :business, :user, :id, decode('ab', 'hex'), :address,
            'masked', 'Existing handset PIN proof', now(), now(), 'CLOSED'
        )
    """),
        {"id": uuid4(), "business": business, "user": user, "address": address},
    )


def _patch(monkeypatch, responses):
    upstream = ApplinkClient._http_post
    seen: list[dict] = []

    def exchange(self, service, url, payload):
        result = upstream(self, service, url, payload)
        if service == "subscription_charging_info":
            body = json.loads(payload)
            seen.append({key: value for key, value in body.items() if key != "password"})
            entry = {
                "subscriberId": responses["subscriber"],
                "subscriptionStatus": responses["state"],
                "lastChargedDate": "2026-12-07 10:00:00",
                "lastChargedAmount": responses.get("amount", "1.39 BDT"),
                "numberType": "prepaid",
                "statusCode": responses["entry"],
                "statusDetail": "Request was successfully processed",
            }
            if responses.get("drop"):
                for field in responses["drop"]:
                    entry.pop(field, None)
            result = {
                "statusCode": responses["top"],
                "statusDetail": "Success." if responses["top"] == "S1000" else "Rejected",
                "destinationResponses": [] if responses.get("empty") else [entry],
            }
        return result

    monkeypatch.setattr(ApplinkClient, "_http_post", exchange)
    return seen


def _client(runtime, carrier):
    return TestClient(create_app(Settings(database_url=runtime), carrier))


def _owner(client, data):
    return {**signin(client, data), "X-Business-Id": str(data["business"])}


def _post(client, headers, number=NUMBER, key=None):
    return client.post(VERIFY, headers=_key(headers, key), json={"msisdn": number})


def test_registered_and_trial_link_only_after_possession(
    database, provisioned, mock_applink_server, monkeypatch, caplog
):
    admin, runtime = database
    _, data = provisioned
    caplog.set_level(logging.INFO)
    responses = {
        "subscriber": ADDRESS,
        "state": "REGISTERED",
        "entry": "S1000",
        "top": "S1000",
    }
    seen = _patch(monkeypatch, responses)
    carrier = _settings_for_prefix(mock_applink_server).model_copy(
        update={"subscription_amount_bdt": "TBD", "allowed_source_ips": []}
    )
    secret = carrier.password.get_secret_value()
    with _client(runtime, carrier) as client:
        owner = _owner(client, data)
        viewer = signin(client, data, viewer=True)
        missing_key = client.post(VERIFY, headers=owner, json={"msisdn": NUMBER})
        assert missing_key.status_code == 422
        before = _hits(mock_applink_server)
        denied = _post(client, {**viewer, "X-Business-Id": str(data["business"])})
        assert denied.status_code == 403
        replay_key = uuid4()
        first = _post(client, owner, key=replay_key)
        assert first.status_code == 409, first.text
        assert first.json()["error"]["code"] == "APPLINK_POSSESSION_REQUIRED"
        assert secret not in first.text
        assert NUMBER not in first.text
        assert ADDRESS not in first.text
        again = _post(client, owner, "+8801912345678", replay_key)
        assert again.status_code == 409
        assert again.json() == first.json()
        conflict = _post(client, owner, "01912345679", replay_key)
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
        assert _hits(mock_applink_server) == before + 1
        assert seen[0]["subscriberIds"] == [ADDRESS]
        assert "sourceAddress" not in seen[0]
        assert len(seen[0]["subscriberIds"]) == 1

        with admin.begin() as db:
            _possess(db, data["business"], data["owner"])
            count = db.execute(
                text("SELECT count(*) FROM mobile.applink_subscription WHERE business_id = :b"),
                {"b": data["business"]},
            ).scalar_one()
        assert count == 0
        linked = _post(client, owner)
        assert linked.status_code == 200, linked.text
        body = linked.json()
        assert body["state"] == "REGISTERED"
        assert body["confirmed_at"]
        assert body["plan"]["amount_bdt"] == "1.39"
        assert body["plan"]["frequency"] == "daily"
        assert NUMBER not in linked.text
        responses["state"] = "TRIAL"
        with admin.begin() as db:
            db.execute(
                text("""
                UPDATE mobile.applink_subscription
                   SET state = 'NOT_LINKED', subscriber_id = NULL, billing_address = NULL,
                       confirmed_at = NULL
                 WHERE business_id = :b
            """),
                {"b": data["business"]},
            )
        trial = _post(client, owner)
        assert trial.status_code == 200, trial.text
        assert trial.json()["state"] == "TRIAL"
        assert trial.json()["plan"]["amount_bdt"] == "1.39"
        assert trial.json()["plan"]["frequency"] == "daily"
        otp = client.post(
            SUB + "/otp",
            headers=_key(owner),
            json={"msisdn": NUMBER, "terms_version": "a" * 64},
        )
        assert otp.status_code == 409
        assert otp.json()["error"]["code"] == "APPLINK_PRICE_TBD"
        callback = client.post(
            CALLBACK,
            json={
                "applicationId": carrier.app_id,
                "password": secret,
                "subscriberId": ADDRESS,
                "status": "UNREGISTERED",
                "timeStamp": "20261207120000",
            },
        )
        assert callback.status_code == 200
        assert callback.json()["statusCode"] == "S1000"
        assert client.get(SUB, headers=owner).json()["state"] == "TRIAL"
        assert secret not in caplog.text
        assert ADDRESS not in caplog.text

    with admin.connect() as db:
        row = (
            db.execute(
                text("""
            SELECT amount_bdt, frequency, state FROM mobile.applink_subscription
             WHERE business_id = :b
        """),
                {"b": data["business"]},
            )
            .mappings()
            .one()
        )
        audit = db.execute(
            text("""
            SELECT column_name FROM information_schema.columns
             WHERE table_schema = 'mobile' AND table_name = 'applink_subscription_check'
               AND column_name = 'password'
        """)
        ).scalar_one_or_none()
        assert (row["amount_bdt"], row["frequency"], row["state"]) == ("1.39", "daily", "TRIAL")
    assert audit is None


def test_unregistered_number_e1951_reports_not_active(
    database, provisioned, mock_applink_server, monkeypatch
):
    """Live AppLink answers an unsubscribed number with top-level E1951."""
    admin, runtime = database
    _, data = provisioned
    responses = {
        "subscriber": ADDRESS,
        "state": "REGISTERED",
        "entry": "S1000",
        "top": "E1951",
    }
    _patch(monkeypatch, responses)
    carrier = _settings_for_prefix(mock_applink_server)
    with admin.begin() as db:
        _possess(db, data["business"], data["owner"])
    with _client(runtime, carrier) as client:
        owner = _owner(client, data)
        top = _post(client, owner)
        assert top.status_code == 409
        assert top.json()["error"]["code"] == "APPLINK_NOT_ACTIVE"
        responses["top"] = "S1000"
        responses["entry"] = "E1951"
        entry = _post(client, owner)
        assert entry.status_code == 409
        assert entry.json()["error"]["code"] == "APPLINK_NOT_ACTIVE"
    with admin.connect() as db:
        linked = db.execute(
            text("SELECT count(*) FROM mobile.applink_subscription WHERE business_id = :b"
                 " AND state = 'REGISTERED'"),
            {"b": data["business"]},
        ).scalar_one()
    assert linked == 0


def test_inactive_malformed_and_rejected_statuses_do_not_link(
    database, provisioned, mock_applink_server, monkeypatch
):
    admin, runtime = database
    _, data = provisioned
    responses = {
        "subscriber": ADDRESS,
        "state": "UNREGISTERED",
        "entry": "S1000",
        "top": "S1000",
    }
    _patch(monkeypatch, responses)
    carrier = _settings_for_prefix(mock_applink_server)
    with admin.begin() as db:
        _possess(db, data["business"], data["owner"])
    with _client(runtime, carrier) as client:
        owner = _owner(client, data)
        unregistered = _post(client, owner)
        assert unregistered.status_code == 409
        assert unregistered.json()["error"]["code"] == "APPLINK_NOT_ACTIVE"
        responses["state"] = "REG_PENDING"
        pending = _post(client, owner)
        assert pending.json()["error"]["code"] == "APPLINK_NOT_ACTIVE"
        responses["state"] = "TEMPORARY_BLOCKED"
        blocked = _post(client, owner)
        assert blocked.json()["error"]["code"] == "APPLINK_NOT_ACTIVE"
        responses["state"] = "REGISTERED"
        responses["top"] = "E1317"
        rejected = _post(client, owner)
        assert rejected.status_code == 422
        assert rejected.json()["error"]["code"] == "APPLINK_REJECTED"
        cooled = _post(client, owner)
        assert cooled.status_code == 429
        assert cooled.json()["error"]["code"] == "APPLINK_CHECK_COOLDOWN"
        with admin.begin() as db:
            db.execute(text("DELETE FROM mobile.applink_check_window"))
            db.execute(
                text("""
                UPDATE mobile.applink_subscription_check
                   SET completed_at = clock_timestamp() - interval '2 minutes'
                 WHERE business_id = :business AND entry_status_code IN ('E1317', 'E1325')
            """),
                {"business": data["business"]},
            )
            _possess(db, data["business"], data["owner"], "tel:8801912345673")
        responses["top"] = "S1000"
        responses["entry"] = "E1601"
        entry = _post(client, owner, "01912345670")
        assert entry.status_code == 422
        assert entry.json()["error"]["code"] == "APPLINK_REJECTED"
        responses["entry"] = "S1000"
        responses["drop"] = ["statusCode", "subscriberId"]
        missing = _post(client, owner, "01912345671")
        assert missing.status_code == 422
        assert missing.json()["error"]["code"] == "APPLINK_MALFORMED"
        responses["drop"] = []
        responses["subscriber"] = "tel:8801911111111"
        mismatch = _post(client, owner, "01912345672")
        assert mismatch.status_code == 422
        assert mismatch.json()["error"]["code"] == "APPLINK_IDENTITY_MISMATCH"
        responses["subscriber"] = "tel:masked-AbC-23_"
        opaque = _post(client, owner, "01912345673")
        assert opaque.status_code == 200, opaque.text
        assert opaque.json()["state"] == "REGISTERED"
    with admin.connect() as db:
        stored = (
            db.execute(
                text("""
            SELECT state, subscriber_id, billing_address, amount_bdt, frequency
              FROM mobile.applink_subscription WHERE business_id = :b
        """),
                {"b": data["business"]},
            )
            .mappings()
            .one()
        )
    assert stored["subscriber_id"] == "tel:masked-AbC-23_"
    assert stored["billing_address"] == "tel:8801912345673"
    assert stored["amount_bdt"] == "1.39"
    assert stored["frequency"] == "daily"


def test_timeout_is_unknown_and_does_not_downgrade(
    database, provisioned, mock_applink_server
):
    admin, runtime = database
    _, data = provisioned
    carrier = _settings_for_prefix(mock_applink_server, "timeout")
    held = "tel:8801912345690"
    with admin.begin() as db:
        db.execute(
            text("""
            INSERT INTO mobile.applink_subscription (
                business_id, state, subscriber_id, billing_address, msisdn_display,
                confirmed_at, amount_bdt, frequency
            ) VALUES (
                :business, 'REGISTERED', :address, :address, 'masked', now(), 'TBD', 'monthly'
            )
        """),
            {"business": data["business"], "address": held},
        )
    before = _hits(mock_applink_server)
    with _client(runtime, carrier) as client:
        owner = _owner(client, data)
        key = uuid4()
        timed = _post(client, owner, "01912345690", key)
        assert timed.status_code == 503
        assert timed.json()["error"]["code"] == "APPLINK_UNKNOWN"
        replay = _post(client, owner, "01912345690", key)
        assert replay.status_code == 503
        assert replay.json() == timed.json()
        assert client.get(SUB, headers=owner).json()["state"] == "REGISTERED"
    assert _hits(mock_applink_server) == before + 1
    with admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.applink_subscription
               SET reconcile_after = clock_timestamp() - interval '1 minute'
             WHERE business_id = :b
        """),
            {"b": data["business"]},
        )
    failing = ApplinkClient(carrier)

    def explode(_ids):
        raise ApplinkTimeoutError("subscription_charging_info")

    failing.charging_info = explode
    reconcile_subscriptions(admin, failing)
    with admin.connect() as db:
        state = db.execute(
            text("SELECT state FROM mobile.applink_subscription WHERE business_id = :b"),
            {"b": data["business"]},
        ).scalar_one()
        db.execute(
            text("""
            INSERT INTO mobile.applink_subscription (
                business_id, state, subscriber_id, reconcile_after
            ) VALUES (:business, 'REGISTERED', NULL, clock_timestamp() - interval '1 minute')
        """),
            {"business": data["other"]},
        )
        claimed = db.execute(
            text("SELECT business_id FROM mobile.applink_claim_reconciliation()")
        ).scalars().all()
    assert state == "REGISTERED"
    assert data["other"] not in claimed


def test_concurrent_replay_and_reserved_subscriber(
    database, provisioned, mock_applink_server, monkeypatch
):
    admin, runtime = database
    _, data = provisioned
    shared = "tel:8801912345691"
    responses = {
        "subscriber": shared,
        "state": "REGISTERED",
        "entry": "S1000",
        "top": "S1000",
    }
    _patch(monkeypatch, responses)
    carrier = _settings_for_prefix(mock_applink_server)
    with admin.begin() as db:
        db.execute(
            text("INSERT INTO mobile.membership VALUES (:user, :business, 'owner')"),
            {"user": data["owner"], "business": data["other"]},
        )
        _possess(db, data["business"], data["owner"], shared)
        _possess(db, data["other"], data["owner"], shared)
    before = _hits(mock_applink_server)
    with _client(runtime, carrier) as client:
        first = _owner(client, data)
        second = {**first, "X-Business-Id": str(data["other"])}
        barrier = Barrier(2)
        key = uuid4()

        def once(headers):
            barrier.wait(timeout=5)
            return _post(client, headers, "01912345691", key)

        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = [pool.submit(once, first), pool.submit(once, first)]
            outcomes = [item.result(timeout=15) for item in pending]
        codes = sorted(response.status_code for response in outcomes)
        assert codes[0] == 200
        assert codes[1] in {200, 409}
        assert _hits(mock_applink_server) == before + 1
        follow = _post(client, first, "01912345691", key)
        assert follow.status_code == 200
        assert _hits(mock_applink_server) == before + 1
        reserved = _post(client, second, "01912345691")
        assert reserved.status_code == 409
        assert reserved.json()["error"]["code"] == "APPLINK_NUMBER_RESERVED"
    with admin.connect() as db:
        owners = db.execute(
            text("""
            SELECT business_id FROM mobile.applink_subscription
             WHERE subscriber_id = :subscriber AND state = 'REGISTERED'
        """),
            {"subscriber": shared},
        ).scalars().all()
    assert owners == [data["business"]]
