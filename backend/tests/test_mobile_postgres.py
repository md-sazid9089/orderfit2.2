import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, timedelta
from ipaddress import IPv6Address
from pathlib import Path
from secrets import token_hex
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from native_postgres import native_postgres
from pydantic import SecretStr
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import IntegrityError, OperationalError
from test_applink import mock_applink_server as mock_applink_server

from orderfit_mobile.api.main import create_app
from orderfit_mobile.config import Settings
from orderfit_mobile.engine import ENGINE_VERSION
from orderfit_mobile.services import (
    cancellations,
    identity,
    obligation_forecast,
    orders,
    settlements,
)
from orderfit_mobile.services.identity import PASSWORDS, token_digest

BACKEND = Path(__file__).resolve().parents[1]
requires_postgres = pytest.mark.skipif(
    os.environ.get("ORDERFIT_MOBILE_TEST_DOCKER") != "1"
    and os.environ.get("ORDERFIT_MOBILE_TEST_NATIVE") != "1",
    reason="Enable ORDERFIT_MOBILE_TEST_DOCKER=1 or ORDERFIT_MOBILE_TEST_NATIVE=1",
)
pytestmark = requires_postgres


def docker(*args, **kwargs):
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True, **kwargs
    ).stdout.strip()


@pytest.fixture(autouse=True)
def business_calendar(monkeypatch):
    current = date(2026, 11, 25)

    def today():
        return current

    def advance_to(value):
        nonlocal current
        current = value

    monkeypatch.setattr(obligation_forecast, "cash_reference_date", today)
    monkeypatch.setattr(orders, "cash_reference_date", today)
    monkeypatch.setattr(settlements, "cash_reference_date", today)
    monkeypatch.setattr(cancellations, "cash_reference_date", today)
    return advance_to


def upgrade_mobile_database(migration_url, revision):
    subprocess.run(
        [os.sys.executable, "-m", "alembic", "upgrade", revision],
        check=True,
        cwd=BACKEND,
        env={**os.environ, "ORDERFIT_MOBILE_MIGRATION_URL": migration_url},
    )


@contextmanager
def docker_postgres(env, init_sql):
    container = docker(
        "run",
        "--detach",
        "--rm",
        "--name",
        f"orderfit-mobile-test-{uuid4().hex[:12]}",
        "--publish",
        "127.0.0.1::5432",
        "--env",
        "POSTGRES_DB=orderfit_mobile",
        "--env",
        "POSTGRES_USER=mobile_bootstrap",
        "--env",
        "POSTGRES_PASSWORD",
        "--env",
        "ORDERFIT_MOBILE_MIGRATOR_PASSWORD",
        "--env",
        "ORDERFIT_MOBILE_RUNTIME_PASSWORD",
        "postgres:17-alpine",
        env=env,
    )
    try:
        address = docker("port", container, "5432/tcp")
        assert address.startswith("127.0.0.1:") and address.split(":")[1].isdigit()

        def url(role, password_key):
            return f"postgresql+psycopg://{role}:{env[password_key]}@{address}/orderfit_mobile"

        bootstrap = create_engine(
            url("mobile_bootstrap", "POSTGRES_PASSWORD"),
            hide_parameters=True,
        )
        try:
            # Postgres restarts once while initdb finishes. Wait until two
            # connections in a row succeed, or give up after a minute.
            deadline = time.monotonic() + 60
            stable = 0
            while True:
                try:
                    with bootstrap.connect() as db:
                        db.execute(text("SELECT 1"))
                    stable += 1
                    if stable >= 2:
                        break
                    time.sleep(1)
                except OperationalError:
                    stable = 0
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.5)
        finally:
            bootstrap.dispose()
        docker(
            "exec",
            "-i",
            container,
            "psql",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "mobile_bootstrap",
            "-d",
            "orderfit_mobile",
            input=init_sql.read_text(),
        )
        yield url
    finally:
        docker("stop", container)


@contextmanager
def mobile_database_at_revision(revision):
    env = {
        **os.environ,
        "POSTGRES_PASSWORD": token_hex(24),
        "ORDERFIT_MOBILE_MIGRATOR_PASSWORD": token_hex(24),
        "ORDERFIT_MOBILE_RUNTIME_PASSWORD": token_hex(24),
    }
    launch = (
        native_postgres if os.environ.get("ORDERFIT_MOBILE_TEST_NATIVE") == "1" else docker_postgres
    )
    with launch(env, BACKEND / "db" / "init.sql") as url:
        migration_url = url("mobile_migrator", "ORDERFIT_MOBILE_MIGRATOR_PASSWORD")
        upgrade_mobile_database(migration_url, revision)
        admin = create_engine(migration_url, hide_parameters=True)
        runtime_url = url("mobile_runtime", "ORDERFIT_MOBILE_RUNTIME_PASSWORD")
        try:
            yield admin, runtime_url
        finally:
            admin.dispose()


@pytest.fixture(scope="module")
def database():
    with mobile_database_at_revision("heads") as database:
        yield database


def test_financial_ai_forward_upgrade_preserves_existing_order_evidence():
    ids = {
        name: uuid4()
        for name in (
            "owner",
            "business",
            "other",
            "customer",
            "draft",
            "accepted",
            "snapshot",
            "evaluation",
            "incoming",
            "outgoing",
        )
    }
    with mobile_database_at_revision("0030_mobile_decision_reports") as (admin, runtime_url):
        with admin.begin() as db:
            for statement in (
                """                INSERT INTO mobile.app_user (id, email, password_hash)
                VALUES (:owner, 'owner@example.test', 'rehearsal-only')

                """,
                """                INSERT INTO mobile.business (id, name) VALUES
                    (:business, 'Historical business'), (:other, 'Other business')

                """,
                """                INSERT INTO mobile.membership VALUES (:owner, :business, 'owner')

                """,
                """                INSERT INTO mobile.customer (id, business_id, name)
                VALUES (:customer, :business, 'Historical buyer')

                """,
                """                INSERT INTO mobile.order_draft (
                    id, business_id, created_by, command_key, request_digest, customer_id,
                    public_ref, order_date, delivery_date, payment_days, order_value_minor,
                    cost_date, cost_minor
                ) VALUES
                    (:draft, :business, :owner, :draft, decode('ab', 'hex'), :customer,
                     'PO-DRAFT', '2026-11-25', '2026-12-14', 45, 360000000, '2026-12-01', 90000000),
                    (:accepted, :business, :owner, :accepted, decode('bc', 'hex'), :customer,
                     'PO-OLD', '2026-11-25', '2026-12-14', 45, 360000000, '2026-12-01', 90000000)

                """,
                """                INSERT INTO mobile.input_snapshot (
                    id, business_id, order_id, order_version, input_version, financial_revision,
                    snapshot_hash, payload, canonical_payload, confirmed_by, confirmed_at,
                    command_key, request_digest
                ) VALUES (
                    :snapshot, :business, :accepted, 1, 1, 1, decode('cd', 'hex'),
                    '{"source":"legacy"}', convert_to('{"source":"legacy"}', 'UTF8'),
                    :owner, now(), :snapshot, decode('de', 'hex')
                )

                """,
                """                INSERT INTO mobile.evaluation (
                    id, business_id, order_id, snapshot_id, snapshot_hash, input_version,
                    financial_revision, engine_version, reference_input_hash, decision, risk_level,
                    payload, series, evaluated_by
                ) VALUES (
                    :evaluation, :business, :accepted, :snapshot, decode('cd', 'hex'), 1, 1,
                    'historical', decode('ef', 'hex'), 'accept_as_is', 'safe',
                    '{"decision":"accept_as_is"}', '{}', :owner
                )

                """,
                """                UPDATE mobile.order_draft
                SET status = 'accepted', confirmed_snapshot_id = :snapshot,
                    live_evaluation_id = :evaluation
                WHERE id = :accepted

                """,
                """                INSERT INTO mobile.order_acceptance (
                    order_id, business_id, evaluation_id, accepted_by, command_key
                ) VALUES (:accepted, :business, :evaluation, :owner, :accepted)

                """,
                """                INSERT INTO mobile.obligation (
                    id, business_id, direction, amount_minor, event_date,
                    description, source, accepted_order_id
                ) VALUES
                    (:incoming, :business, 'in', 360000000, '2027-01-28',
                     'Customer payment', 'accepted_order', :accepted),
                    (:outgoing, :business, 'out', 90000000, '2026-12-01',
                     'Supplier cost', 'accepted_order', :accepted)

                """,
            ):
                db.execute(text(statement), ids)

        evidence_tables = (
            "order_draft",
            "input_snapshot",
            "evaluation",
            "order_acceptance",
            "obligation",
        )
        with admin.connect() as db:
            original = {
                table: db.execute(text(f"SELECT to_jsonb(row) FROM mobile.{table} AS row"))
                .scalars()
                .all()
                for table in evidence_tables
            }

        upgrade_mobile_database(admin.url.render_as_string(hide_password=False), "heads")

        runtime = create_engine(runtime_url, hide_parameters=True)
        try:
            with runtime.begin() as db:
                identity.set_scope(db, "user_id", ids["owner"])
                identity.set_scope(db, "business_id", ids["business"])
                legacy_draft = orders.get_order(db, ids["business"], ids["draft"])
                assert legacy_draft.payment_days == 45
                assert legacy_draft.supplier_cost is not None
                assert legacy_draft.supplier_cost.amount_minor == "90000000"

                for table, rows in original.items():
                    upgraded = (
                        db.execute(text(f"SELECT to_jsonb(row) FROM mobile.{table} AS row"))
                        .scalars()
                        .all()
                    )
                    for row in upgraded:
                        for column in ("explicit_terms", "accepted_schedule_line_id", "costing"):
                            if column in row:
                                assert row.pop(column) is None
                    assert sorted(json.dumps(row, sort_keys=True) for row in upgraded) == sorted(
                        json.dumps(row, sort_keys=True) for row in rows
                    )
                assert db.execute(
                    text("""
                    SELECT records_complete_through, records_coverage_recorded_by,
                           records_coverage_recorded_at, max_advance_bps, reserve_buffer_minor
                    FROM mobile.business WHERE id = :business
                """),
                    ids,
                ).one() == (None, None, None, None, None)
                updated_policy = db.execute(
                    text("""
                    UPDATE mobile.business
                    SET records_complete_through = DATE '2026-11-25',
                        records_coverage_recorded_by = :owner,
                        records_coverage_recorded_at = now(),
                        max_advance_bps = 5000, reserve_buffer_minor = 1000
                    WHERE id = :business
                    RETURNING records_complete_through, max_advance_bps, reserve_buffer_minor
                """),
                    ids,
                ).one()
                assert updated_policy == (date(2026, 11, 25), 5000, 1000)
                assert db.execute(
                    text("""
                    UPDATE mobile.order_draft
                    SET explicit_terms = '{"payment_terms": {}, "costs": []}',
                        payment_days = 0, cost_date = NULL, cost_minor = NULL
                    WHERE id = :draft RETURNING explicit_terms
                """),
                    ids,
                ).scalar_one() == {"payment_terms": {}, "costs": []}
                assert (
                    db.execute(
                        text("""
                    INSERT INTO mobile.obligation (
                        id, business_id, direction, amount_minor, event_date,
                        description, source, accepted_order_id, accepted_schedule_line_id
                    ) VALUES
                        (gen_random_uuid(), :business, 'in', 100, '2027-01-28',
                         'Test line', 'accepted_order', :accepted, 'test-line')
                    RETURNING accepted_schedule_line_id
                """),
                        ids,
                    ).scalar_one()
                    == "test-line"
                )
                identity.set_scope(db, "business_id", ids["other"])
                assert db.execute(text("SELECT count(*) FROM mobile.order_draft")).scalar_one() == 0
                assert db.execute(text("SELECT count(*) FROM mobile.obligation")).scalar_one() == 0
        finally:
            runtime.dispose()


@pytest.fixture
def provisioned(database):
    admin, runtime_url = database
    owner, viewer, business, other_business, customer, other_customer = [uuid4() for _ in range(6)]
    email = f"{owner.hex}@example.com"
    viewer_email = f"{viewer.hex}@example.com"
    password = token_hex(20)
    password_hash = PASSWORDS.hash(password)
    with admin.begin() as db:
        db.execute(
            text("""
            INSERT INTO mobile.app_user (id, email, password_hash)
            VALUES (:owner, :email, :password), (:viewer, :viewer_email, :password)
        """),
            {
                "owner": owner,
                "email": email,
                "viewer": viewer,
                "viewer_email": viewer_email,
                "password": password_hash,
            },
        )
        db.execute(
            text("""
            INSERT INTO mobile.business (
                id, name, records_complete_through,
                records_coverage_recorded_by, records_coverage_recorded_at
            ) VALUES
                (:business, 'Test', DATE '2099-12-31', :owner, now()),
                (:other, 'Other', NULL, NULL, NULL)
        """),
            {"business": business, "other": other_business, "owner": owner},
        )
        db.execute(
            text("""
            INSERT INTO mobile.membership VALUES
            (:owner, :business, 'owner'), (:viewer, :business, 'viewer')
        """),
            {"owner": owner, "viewer": viewer, "business": business},
        )
        db.execute(
            text("""
            INSERT INTO mobile.customer (id, business_id, name)
            VALUES (:customer, :business, 'Customer'), (:other_customer, :other, 'Other')
        """),
            {
                "customer": customer,
                "business": business,
                "other_customer": other_customer,
                "other": other_business,
            },
        )

    # Give each test its own peer while keeping admission limits enabled.
    peer = str(IPv6Address(business.int))
    settings = Settings(
        database_url=runtime_url,
        cors_origins=["http://127.0.0.1:4173"],
        web_session_csrf_key=SecretStr(token_hex(32)),
        web_session_secure=False,
    )
    with TestClient(create_app(settings), client=(peer, 50000)) as client:
        yield (
            client,
            {
                "email": email,
                "viewer_email": viewer_email,
                "viewer": viewer,
                "password": password,
                "owner": owner,
                "business": business,
                "other": other_business,
                "customer": customer,
                "other_customer": other_customer,
            },
        )


def signin(client, data, *, viewer=False):
    result = client.post(
        "/api/v1/auth/mobile/signin",
        json={
            "email": data["viewer_email" if viewer else "email"],
            "password": data["password"],
        },
    )
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    return {"Authorization": "Bearer " + result.json()["token"]}


def test_browser_session_is_http_only_and_cookie_writes_require_csrf(provisioned):
    client, data = provisioned
    origin = "http://127.0.0.1:4173"
    result = client.post(
        "/api/v1/auth/web/signin",
        headers={"Origin": origin},
        json={"email": data["email"], "password": data["password"]},
    )
    assert result.status_code == 200, result.text
    assert "token" not in result.json()
    cookie = result.headers["set-cookie"].lower()
    assert "orderfit_session=" in cookie and "httponly" in cookie
    csrf = result.json()["csrf_token"]
    assert len(csrf) == 64

    assert client.get(
        "/api/v1/auth/web/session", headers={"Origin": "https://attacker.example"}
    ).status_code == 403
    restored = client.get("/api/v1/auth/web/session", headers={"Origin": origin})
    assert restored.status_code == 200
    assert restored.json()["session"]["user_id"] == str(data["owner"])
    assert restored.json()["csrf_token"] == csrf

    path = f"/api/v1/businesses/{data['business']}/customers"
    payload = {"name": "Browser CSRF regression"}
    headers = {"Origin": origin, "Idempotency-Key": str(uuid4())}
    assert client.post(path, headers=headers, json=payload).status_code == 403
    invalid = client.post(
        path, headers=headers | {"X-CSRF-Token": "wrong"}, json=payload
    )
    assert invalid.status_code == 403
    created = client.post(path, headers=headers | {"X-CSRF-Token": csrf}, json=payload)
    assert created.status_code == 201, created.text

    assert client.post(
        "/api/v1/auth/web/signout",
        headers={"Origin": origin, "X-CSRF-Token": csrf},
    ).status_code == 204
    assert client.get(
        "/api/v1/auth/web/session", headers={"Origin": origin}
    ).status_code == 401


def draft(data):
    return {
        "public_ref": "PO-841",
        "customer_id": str(data["customer"]),
        "order_date": "2026-11-25",
        "delivery_date": "2026-12-14",
        "payment_days": 45,
        "order_value_minor": "360000000",
        "supplier_cost": {"amount_minor": "90000000", "event_date": "2026-12-01"},
    }


def post_draft(client, orders, headers, body):
    return client.post(
        orders,
        headers={"Idempotency-Key": str(uuid4())} | headers,
        json=body,
    )


def test_customer_creation_replays_and_can_be_used_in_an_order(provisioned):
    client, data = provisioned
    base = f"/api/v1/businesses/{data['business']}"
    path = f"{base}/customers"
    owner = signin(client, data)
    second_owner_session = signin(client, data)
    viewer = signin(client, data, viewer=True)
    key = {"Idempotency-Key": str(uuid4())}

    assert client.post(path, headers=key, json={"name": "Buyer"}).status_code == 401
    assert client.post(path, headers=owner | key, json={"name": " "}).status_code == 422
    assert client.post(path, headers=viewer | key, json={"name": "Buyer"}).status_code == 403
    assert (
        client.post(
            f"/api/v1/businesses/{data['other']}/customers",
            headers=owner | key,
            json={"name": "Buyer"},
        ).status_code
        == 403
    )

    barrier = Barrier(2)

    def submit(headers, name):
        barrier.wait(timeout=5)
        return client.post(path, headers=headers | key, json={"name": name})

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, replay = pool.map(
            submit, [owner, second_owner_session], ["  New buyer  ", "New buyer"]
        )
    assert first.status_code == replay.status_code == 201
    buyer = first.json()
    assert buyer == replay.json()
    assert buyer["name"] == "New buyer"
    assert client.get(path, headers=viewer).json().count(buyer) == 1

    conflict = client.post(path, headers=owner | key, json={"name": "Different buyer"})
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert (
        post_draft(
            client, f"{base}/orders", owner, draft(data) | {"customer_id": buyer["id"]}
        ).status_code
        == 201
    )


def test_order_access_and_idempotency(database, provisioned):
    admin, _runtime_url = database
    client, data = provisioned
    token = signin(client, data)
    second_token = signin(client, data)
    key = {"Idempotency-Key": str(uuid4())}
    orders = f"/api/v1/businesses/{data['business']}/orders"
    body = draft(data)
    foreign_orders = f"/api/v1/businesses/{data['other']}/orders"

    assert client.post(orders, headers=key, json=body).status_code == 401
    bad_token = {"Authorization": "Bearer " + "x" * 43}
    assert post_draft(client, orders, bad_token, body).status_code == 401
    assert client.post(foreign_orders, headers=key | token, json=body).status_code == 403
    viewer = signin(client, data, viewer=True)
    assert client.post(orders, headers=key | viewer, json=body).status_code == 403
    foreign = body | {"customer_id": str(data["other_customer"])}
    assert client.post(orders, headers=key | token, json=foreign).status_code == 404
    assert (
        client.post(
            orders,
            headers=key | token,
            json=body | {"opening_cash_minor": "1000"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            orders,
            headers=key | token,
            json=body | {"order_date": 1795564800},
        ).status_code
        == 422
    )
    for amount in (500, "0", "050", "1" * 19):
        assert (
            post_draft(client, orders, token, body | {"order_value_minor": amount}).status_code
            == 422
        )
    with admin.begin() as db:
        assert (
            db.execute(
                text("SELECT count(*) FROM mobile.order_draft WHERE business_id = :b"),
                {"b": data["business"]},
            ).scalar_one()
            == 0
        )

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(client.post, orders, headers=key | token, json=body)
        second = workers.submit(client.post, orders, headers=key | second_token, json=body)
        first, second = first.result(), second.result()

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert first.json() == second.json()
    order_id = first.json()["id"]
    assert first.json()["status"] == "draft"
    assert client.get(f"{orders}/{order_id}", headers=viewer).json() == first.json()
    assert (
        client.post(
            orders,
            headers=key | token,
            json=body | {"order_value_minor": "500"},
        ).status_code
        == 409
    )


def test_saved_drafts_are_pageable_and_business_scoped(database, provisioned, monkeypatch):
    from orderfit_mobile.services import orders as order_service

    monkeypatch.setattr(order_service, "PAGE_SIZE", 2)
    admin, _runtime_url = database
    client, data = provisioned
    owner = signin(client, data)
    viewer = signin(client, data, viewer=True)
    path = f"/api/v1/businesses/{data['business']}/orders"
    other_path = f"/api/v1/businesses/{data['other']}/orders"
    assert client.get(path, headers=viewer).json() == {"items": [], "next_cursor": None}

    body = draft(data) | {"order_value_minor": "1250"}
    drafts = []
    for order_date in ("2026-11-24", "2026-11-25", "2026-11-25"):
        saved = post_draft(client, path, owner, body | {"order_date": order_date})
        assert saved.status_code == 201
        drafts.append(saved.json())
    with admin.begin() as db:
        db.execute(
            text("INSERT INTO mobile.membership VALUES (:owner, :other, 'owner')"),
            {"owner": data["owner"], "other": data["other"]},
        )
    foreign = post_draft(
        client, other_path, owner, body | {"customer_id": str(data["other_customer"])}
    )
    assert foreign.status_code == 201
    assert client.get(other_path, headers=viewer).status_code == 403
    assert (
        client.get(path, headers=owner, params={"cursor": foreign.json()["id"]}).status_code == 404
    )

    drafts.sort(key=lambda item: (item["order_date"], item["id"]), reverse=True)
    first = client.get(path, headers=viewer)
    assert first.json() == {"items": drafts[:2], "next_cursor": drafts[1]["id"]}
    second = client.get(path, headers=viewer, params={"cursor": drafts[1]["id"]})
    assert second.json() == {"items": drafts[2:], "next_cursor": None}
    assert client.get(f"{path}/{drafts[2]['id']}", headers=viewer).json() == drafts[2]


def test_search_pages_normalize_text_and_keep_tenant_scope(database, provisioned, monkeypatch):
    from orderfit_mobile.services import customers

    monkeypatch.setattr(customers, "PAGE_SIZE", 2)
    monkeypatch.setattr(orders, "PAGE_SIZE", 2)
    admin, _ = database
    client, data = provisioned
    viewer = signin(client, data, viewer=True)
    base = f"/api/v1/businesses/{data['business']}"
    directory = f"{base}/customers/search"
    register = f"{base}/orders"
    customer_ids = sorted(uuid4() for _ in range(3))
    order_ids = sorted(uuid4() for _ in range(3))
    params = {"business": data["business"], "actor": data["owner"]}
    with admin.begin() as db:
        db.execute(text("""
            INSERT INTO mobile.customer (id, business_id, name) VALUES (:id, :business, :name)
        """), [params | {"id": customer, "name": "ঢাকার Cafe\u0301 100%_!"}
               for customer in customer_ids])
        db.execute(text("""
            INSERT INTO mobile.order_draft (
                id, business_id, created_by, command_key, request_digest, customer_id,
                public_ref, order_date, delivery_date, order_value_minor, payment_days
            ) VALUES (
                :id, :business, :actor, :id, decode('11', 'hex'), :customer,
                :ref, '2026-11-25', '2026-12-01', 1000, 14
            )
        """), [params | {"id": order, "customer": customer, "ref": f"PO-{i}-TEST"}
               for i, (order, customer) in enumerate(zip(order_ids, customer_ids, strict=True))])

    engine = client.app.state.engine
    statements = []

    def count(_conn, _cursor, statement, *_rest):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        page = client.get(register, headers=viewer, params={"q": " ঢাকার "}).json()
        assert [row["id"] for row in page["items"]] == [str(order_ids[2]), str(order_ids[1])]
        assert page["items"][0]["customer_name"] == "ঢাকার Cafe\u0301 100%_!"
        # Transaction timeout, session touch and user scope, membership and business scope, page.
        assert len(statements) == 4
        statements.clear()
        next_page = client.get(register, headers=viewer, params={
            "q": " ঢাকার ", "cursor": page["next_cursor"],
        }).json()
        assert [row["id"] for row in next_page["items"]] == [str(order_ids[0])]
        assert next_page["next_cursor"] is None
        assert len(statements) == 4
    finally:
        event.remove(engine, "before_cursor_execute", count)

    ref = client.get(register, headers=viewer, params={"q": "po-1-test"}).json()
    assert [row["id"] for row in ref["items"]] == [str(order_ids[1])]
    for search in (" Café 100%_! ", "%_!"):
        buyers = client.get(directory, headers=viewer, params={"q": search}).json()
        assert [row["id"] for row in buyers["items"]] == [str(item) for item in customer_ids[:2]]
        last = client.get(directory, headers=viewer, params={
            "q": search, "cursor": buyers["next_cursor"],
        }).json()
        assert [row["id"] for row in last["items"]] == [str(customer_ids[2])]
        assert last["next_cursor"] is None
    assert client.get(directory, headers=viewer, params={"q": "%x"}).json() == {
        "items": [], "next_cursor": None,
    }
    foreign = f"/api/v1/businesses/{data['other']}/customers/search"
    assert client.get(foreign, headers=viewer).status_code == 403
    response = client.get(directory, headers=viewer, params={"cursor": data["other_customer"]})
    assert response.status_code == 404
    for invalid in ("x" * 121, "abc\x00def"):
        assert client.get(directory, headers=viewer, params={"q": invalid}).status_code == 422


def test_sessions_expire_revoke_and_use_current_membership(database, provisioned):
    admin, runtime_url = database
    client, data = provisioned
    headers = signin(client, data)
    assert client.get("/api/v1/auth/me", headers=headers).json()["memberships"] == [
        {"business_id": str(data["business"]), "role": "owner"}
    ]
    assert (
        client.get(
            "/api/v1/auth/me",
            headers={
                "Authorization": "Bearer " + "x" * 43,
            },
        ).status_code
        == 401
    )

    digest = token_digest(headers["Authorization"].split()[1])
    orders = f"/api/v1/businesses/{data['business']}/orders"
    base = f"/api/v1/businesses/{data['business']}"
    assert client.get(f"{base}/customers", headers=headers).json() == [
        {"id": str(data["customer"]), "name": "Customer"}
    ]
    with client.app.state.engine.connect() as pooled:
        assert pooled.execute(
            text("""
            SELECT nullif(current_setting('mobile.user_id', true), ''),
                   nullif(current_setting('mobile.business_id', true), '')
        """)
        ).one() == (None, None)

    for column, interval in (("last_seen_at", "-31 minutes"), ("expires_at", "-1 second")):
        with admin.begin() as db:
            db.execute(
                text(f"""
                UPDATE mobile.session SET {column} = now() + CAST(:delta AS interval)
                WHERE token_digest = :digest
            """),
                {"digest": digest, "delta": interval},
            )
        assert client.get("/api/v1/auth/me", headers=headers).status_code == 401
        assert post_draft(client, orders, headers, draft(data)).status_code == 401
        headers = signin(client, data)
        digest = token_digest(headers["Authorization"].split()[1])

    with admin.begin() as db:
        db.execute(
            text("UPDATE mobile.membership SET role = 'viewer' WHERE user_id = :owner"),
            {"owner": data["owner"]},
        )
    assert post_draft(client, orders, headers, draft(data)).status_code == 403
    assert client.get(orders, headers=headers).status_code == 200

    with admin.begin() as db:
        db.execute(
            text("DELETE FROM mobile.membership WHERE user_id = :owner"),
            {
                "owner": data["owner"],
            },
        )
    assert client.get(f"{base}/customers", headers=headers).status_code == 403
    assert post_draft(client, orders, headers, draft(data)).status_code == 403
    assert client.get("/api/v1/auth/me", headers=headers).json()["memberships"] == []
    assert client.post("/api/v1/auth/signout", headers=headers).status_code == 204
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 401
    assert post_draft(client, orders, headers, draft(data)).status_code == 401
    assert client.post("/api/v1/auth/signout", headers=headers).status_code == 204

    runtime = create_engine(runtime_url, hide_parameters=True)
    try:
        with runtime.begin() as db:
            assert db.execute(text("SELECT count(*) FROM mobile.customer")).scalar_one() == 0
            assert db.execute(text("SELECT count(*) FROM mobile.order_draft")).scalar_one() == 0
            assert db.execute(
                text("""
                SELECT NOT rolsuper AND NOT rolbypassrls
                FROM pg_roles WHERE rolname = current_user
            """)
            ).scalar_one()
    finally:
        runtime.dispose()


def test_failed_signin_admission_and_sanitized_validation(provisioned):
    client, data = provisioned
    path = "/api/v1/auth/mobile/signin"
    unknown = client.post(path, json={"email": "missing@example.com", "password": "wrong"})
    assert unknown.status_code == 401
    assert unknown.json()["error"]["code"] == "INVALID_CREDENTIALS"
    credentials = {"email": data["email"], "password": "a-bad-demo-password"}
    for _ in range(10):
        result = client.post(path, json=credentials)
        assert result.status_code == 401
        assert result.json()["error"]["code"] == "INVALID_CREDENTIALS"
    result = client.post(path, json=credentials)
    assert result.status_code == 429
    assert result.headers["retry-after"] == "300"
    result = client.post(path, json=credentials | {"extra": "secret-extra"})
    assert result.status_code == 422
    assert "secret-extra" not in result.text


def test_order_review_and_missing_inputs(database, provisioned):
    admin, _ = database
    client, data = provisioned
    headers = signin(client, data)
    orders_path = f"/api/v1/businesses/{data['business']}/orders"
    created = post_draft(client, orders_path, headers, draft(data))
    assert created.status_code == 201
    order_id = created.json()["id"]
    review_path = f"{orders_path}/{order_id}/review"

    # Cross-business denial
    assert (
        client.get(
            f"/api/v1/businesses/{data['other']}/orders/{order_id}/review", headers=headers
        ).status_code
        == 403
    )

    # Missing opening cash & reserve policy -> blocking findings and null snapshot_hash
    missing = client.get(review_path, headers=headers)
    assert missing.status_code == 200
    missing_body = missing.json()
    assert missing_body["order_id"] == order_id
    assert missing_body["snapshot_hash"] is None
    assert missing_body["opening_cash"] is None
    assert missing_body["reserve_policy"] is None
    codes = {f["code"]: f for f in missing_body["findings"]}
    assert codes["MISSING_OPENING_CASH"]["blocking"] is True
    assert codes["MISSING_RESERVE_POLICY"]["blocking"] is True

    # Provision opening cash, reserve policy, and obligations
    policy_id, ob_in_id, ob_out_id = uuid4(), uuid4(), uuid4()
    with admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.business
            SET opening_cash_minor = 450000000,
                opening_cash_date = DATE '2026-11-25',
                opening_cash_source = 'Synthetic opening ledger'
            WHERE id = :business
        """),
            {"business": data["business"]},
        )
        db.execute(
            text("""
            INSERT INTO mobile.reserve_policy (
                id, business_id, revision, min_reserve_minor, effective_date, source
            )
            VALUES (
                :id, :business, 1, 100000000,
                DATE '2026-11-25', 'Synthetic owner reserve policy'
            )
        """),
            {"id": policy_id, "business": data["business"]},
        )
        db.execute(
            text("""
            INSERT INTO mobile.obligation (
                id, business_id, revision, direction, amount_minor,
                event_date, description, source
            )
            VALUES
                (
                    :in_id, :business, 1, 'in', 120000000,
                    DATE '2026-12-03', 'Confirmed receivable', 'Synthetic receivable'
                ),
                (
                    :out_id, :business, 1, 'out', 75000000,
                    DATE '2026-12-10', 'Scheduled supplier payment', 'Synthetic payable'
                )
        """),
            {"in_id": ob_in_id, "out_id": ob_out_id, "business": data["business"]},
        )

    ready = client.get(review_path, headers=headers)
    assert ready.status_code == 200
    body = ready.json()
    assert body["order_id"] == order_id
    assert body["version"] == 1
    assert body["input_version"] == 1
    assert body["financial_revision"] >= 1
    assert isinstance(body["snapshot_hash"], str) and len(body["snapshot_hash"]) == 64
    assert body["opening_cash"] == {
        "amount_minor": "450000000",
        "as_of_date": "2026-11-25",
        "currency": "BDT",
        "source": "Synthetic opening ledger",
    }
    assert body["reserve_policy"] == {
        "id": str(policy_id),
        "revision": 1,
        "min_reserve_minor": "100000000",
        "effective_date": "2026-11-25",
        "currency": "BDT",
        "source": "Synthetic owner reserve policy",
    }
    assert len(body["obligations"]) == 2
    assert [o["direction"] for o in body["obligations"]] == ["in", "out"]
    assert body["findings"] == []
    assert len(body["assumptions"]) >= 1
    assert body["confirmed_snapshot"] is None

    with admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.business SET opening_cash_source = NULL WHERE id = :business
        """),
            {"business": data["business"]},
        )
    missing_source = client.get(review_path, headers=headers)
    assert missing_source.status_code == 200
    assert missing_source.json()["snapshot_hash"] is None
    assert [
        finding["code"] for finding in missing_source.json()["findings"] if finding["blocking"]
    ] == ["MISSING_OPENING_CASH_SOURCE"]


def test_confirm_inputs_idempotency_staleness_and_concurrency(database, provisioned):
    admin, _ = database
    client, data = provisioned
    owner_headers = signin(client, data)
    viewer_headers = signin(client, {"email": data["viewer_email"], "password": data["password"]})
    orders_path = f"/api/v1/businesses/{data['business']}/orders"
    created = post_draft(client, orders_path, owner_headers, draft(data))
    assert created.status_code == 201
    order_id = created.json()["id"]
    review_path = f"{orders_path}/{order_id}/review"
    confirm_path = f"{orders_path}/{order_id}/confirm"

    policy_id = uuid4()
    with admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.business
            SET opening_cash_minor = 450000000,
                opening_cash_date = DATE '2026-11-24',
                opening_cash_source = 'Synthetic opening ledger'
            WHERE id = :business
        """),
            {"business": data["business"]},
        )
        db.execute(
            text("""
            INSERT INTO mobile.reserve_policy (
                id, business_id, revision, min_reserve_minor, effective_date, source
            )
            VALUES (
                :id, :business, 1, 100000000,
                DATE '2026-11-24', 'Synthetic owner reserve policy'
            )
        """),
            {"id": policy_id, "business": data["business"]},
        )

    review = client.get(review_path, headers=owner_headers).json()
    assert [f["code"] for f in review["findings"]] == ["OPENING_CASH_PRIOR_DATE"]
    confirm_body = {
        "expected_version": review["version"],
        "expected_input_version": review["input_version"],
        "expected_financial_revision": review["financial_revision"],
        "snapshot_hash": review["snapshot_hash"],
        "acknowledged_warning_codes": [],
    }
    key = str(uuid4())

    # Viewer denied (403)
    assert (
        client.post(
            confirm_path,
            headers=viewer_headers | {"Idempotency-Key": key},
            json=confirm_body | {"acknowledged_warning_codes": ["OPENING_CASH_PRIOR_DATE"]},
        ).status_code
        == 403
    )
    # Cross-business denied (403)
    assert (
        client.post(
            f"/api/v1/businesses/{data['other']}/orders/{order_id}/confirm",
            headers=owner_headers | {"Idempotency-Key": key},
            json=confirm_body | {"acknowledged_warning_codes": ["OPENING_CASH_PRIOR_DATE"]},
        ).status_code
        == 403
    )
    # Unacknowledged warning (422)
    unack = client.post(
        confirm_path,
        headers=owner_headers | {"Idempotency-Key": key},
        json=confirm_body,
    )
    assert unack.status_code == 422
    assert unack.json()["error"]["code"] == "UNACKNOWLEDGED_WARNINGS"

    # Successful confirmation
    ack_body = confirm_body | {"acknowledged_warning_codes": ["OPENING_CASH_PRIOR_DATE"]}
    def send_confirmation():
        return client.post(
            confirm_path,
            headers=owner_headers | {"Idempotency-Key": key},
            json=ack_body,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(send_confirmation)
        second = pool.submit(send_confirmation)
        confirmed, concurrent_retry = first.result(), second.result()
    assert confirmed.status_code == 200
    assert concurrent_retry.status_code == 200
    assert concurrent_retry.json() == confirmed.json()
    snap = confirmed.json()
    assert snap["order_id"] == order_id
    assert snap["snapshot_hash"] == review["snapshot_hash"]
    assert snap["order_version"] == 1
    assert snap["input_version"] == 1
    assert snap["financial_revision"] == review["financial_revision"]
    assert snap["confirmed_by"] == str(data["owner"])

    # Exact retry recovers original confirmation
    retry = client.post(
        confirm_path,
        headers=owner_headers | {"Idempotency-Key": key},
        json=ack_body,
    )
    assert retry.status_code == 200
    assert retry.json() == snap

    # Same key with different payload -> 409
    assert (
        client.post(
            confirm_path,
            headers=owner_headers | {"Idempotency-Key": key},
            json=ack_body | {"expected_version": 99},
        ).status_code
        == 409
    )

    # Persisted readback on order and review
    order_read = client.get(f"{orders_path}/{order_id}", headers=owner_headers).json()
    assert order_read["status"] == "confirmed"
    assert order_read["version"] == 2
    assert order_read["confirmed_snapshot_id"] == snap["snapshot_id"]
    review_after = client.get(review_path, headers=owner_headers).json()
    assert review_after["confirmed_snapshot"] == snap

    another = post_draft(client, orders_path, owner_headers, draft(data))
    assert another.status_code == 201
    with pytest.raises(IntegrityError), admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.order_draft SET status = 'confirmed', confirmed_snapshot_id = :snapshot
            WHERE id = :order_id
        """),
            {"snapshot": snap["snapshot_id"], "order_id": another.json()["id"]},
        )

    with admin.begin() as db:
        audit_count = db.execute(
            text("""
            SELECT count(*) FROM mobile.audit_log
            WHERE business_id = :business
              AND order_id = :order_id
              AND action = 'confirm_order_inputs'
        """),
            {"business": data["business"], "order_id": order_id},
        ).scalar_one()
        assert audit_count == 1

    # A settings edit invalidates the current order review through the restricted runtime role.
    settings_path = f"/api/v1/businesses/{data['business']}/cash-settings"
    cash = client.get(settings_path, headers=owner_headers).json()
    opening = cash["opening_cash"]
    opening["amount_minor"] = str(int(opening["amount_minor"]) + 1)
    saved = client.patch(
        settings_path,
        headers=owner_headers,
        json={"opening_cash": opening, "expected_financial_revision": cash["financial_revision"]},
    )
    assert saved.status_code == 200, saved.text

    fresh_review = client.get(review_path, headers=owner_headers).json()
    assert fresh_review["financial_revision"] == review["financial_revision"] + 1
    assert fresh_review["confirmed_snapshot"] is None
    assert fresh_review["is_stale"] is True
    assert fresh_review["order"]["status"] == "draft"
    assert fresh_review["snapshot_hash"] != review["snapshot_hash"]
    retry = send_confirmation()
    assert retry.status_code == 200
    assert retry.json() == snap

    # Confirming with stale versions -> 409
    stale = client.post(
        confirm_path,
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json=ack_body,
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "STALE_INPUT_VERSION"

    # Concurrent confirmation vs reserve edit cannot confirm mismatched evidence
    def do_confirm():
        return client.post(
            confirm_path,
            headers=owner_headers | {"Idempotency-Key": str(uuid4())},
            json={
                "expected_version": fresh_review["version"],
                "expected_input_version": fresh_review["input_version"],
                "expected_financial_revision": fresh_review["financial_revision"],
                "snapshot_hash": fresh_review["snapshot_hash"],
                "acknowledged_warning_codes": ["OPENING_CASH_PRIOR_DATE"],
            },
        )

    def do_edit():
        with admin.begin() as db:
            db.execute(
                text("""
                UPDATE mobile.reserve_policy
                SET min_reserve_minor = 200000000, revision = revision + 1
                WHERE id = :id
            """),
                {"id": policy_id},
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_confirm = pool.submit(do_confirm)
        f_edit = pool.submit(do_edit)
        r_confirm = f_confirm.result()
        f_edit.result()

    assert r_confirm.status_code in (200, 409)
    if r_confirm.status_code == 200:
        assert r_confirm.json()["snapshot_hash"] == fresh_review["snapshot_hash"]
        assert r_confirm.json()["financial_revision"] == fresh_review["financial_revision"]


def test_evaluate_confirmed_order_persists_verdict_and_handles_recovery_and_staleness(
    database, provisioned, monkeypatch
):
    admin, _runtime_url = database
    client, data = provisioned
    owner_token = client.post(
        "/api/v1/auth/mobile/signin",
        json={"email": data["email"], "password": data["password"]},
    ).json()["token"]
    viewer_token = client.post(
        "/api/v1/auth/mobile/signin",
        json={"email": data["viewer_email"], "password": data["password"]},
    ).json()["token"]
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    viewer_headers = {"Authorization": f"Bearer {viewer_token}"}

    # Set tight financial inputs so as_is breaches reserve and counter-terms are produced.
    with admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.business
            SET opening_cash_minor = 100000000,
                opening_cash_date = DATE '2026-11-25',
                opening_cash_source = 'Synthetic opening ledger'
            WHERE id = :business
        """),
            {"business": data["business"]},
        )
        db.execute(
            text("""
            INSERT INTO mobile.reserve_policy (
                id, business_id, revision, min_reserve_minor, effective_date, source
            ) VALUES (
                :id, :business, 1, 60000000, DATE '2026-11-25', 'Synthetic reserve'
            )
        """),
            {"id": uuid4(), "business": data["business"]},
        )
        db.execute(
            text("""
            INSERT INTO mobile.obligation (
                id, business_id, revision, direction, amount_minor,
                event_date, description, source
            ) VALUES (
                :id, :business, 1, 'out', 45000000,
                DATE '2026-11-30', 'Payroll', 'Synthetic payroll'
            )
        """),
            {"id": uuid4(), "business": data["business"]},
        )

    order = client.post(
        f"/api/v1/businesses/{data['business']}/orders",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "public_ref": "PO-EVAL-01",
            "customer_id": str(data["customer"]),
            "order_date": "2026-11-25",
            "delivery_date": "2026-12-10",
            "payment_days": 45,
            "order_value_minor": "200000000",
            "supplier_cost": {"amount_minor": "80000000", "event_date": "2026-12-03"},
        },
    ).json()
    order_id = order["id"]
    review_path = f"/api/v1/businesses/{data['business']}/orders/{order_id}/review"
    confirm_path = f"/api/v1/businesses/{data['business']}/orders/{order_id}/confirm"
    eval_path = f"/api/v1/businesses/{data['business']}/orders/{order_id}/evaluations"

    unsupported_draft = post_draft(
        client,
        f"/api/v1/businesses/{data['business']}/orders",
        owner_headers,
        {**draft(data), "public_ref": "PO-EVAL-LONG", "payment_days": 366},
    )
    assert unsupported_draft.status_code == 201
    unsupported_id = unsupported_draft.json()["id"]
    unsupported_review = client.get(
        f"/api/v1/businesses/{data['business']}/orders/{unsupported_id}/review",
        headers=owner_headers,
    ).json()
    assert any(
        finding["code"] == "UNSUPPORTED_PAYMENT_TERM" and finding["blocking"]
        for finding in unsupported_review["findings"]
    )
    assert unsupported_review["snapshot_hash"] is None

    # Evaluating an unconfirmed draft returns 409 ORDER_NOT_CONFIRMED
    unconfirmed = client.post(
        eval_path,
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "snapshot_id": str(uuid4()),
            "expected_version": 1,
            "expected_input_version": 1,
            "expected_financial_revision": 1,
        },
    )
    assert unconfirmed.status_code == 409
    assert unconfirmed.json()["error"]["code"] == "ORDER_NOT_CONFIRMED"

    review = client.get(review_path, headers=owner_headers).json()
    snap = client.post(
        confirm_path,
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": review["version"],
            "expected_input_version": review["input_version"],
            "expected_financial_revision": review["financial_revision"],
            "snapshot_hash": review["snapshot_hash"],
            "acknowledged_warning_codes": [],
        },
    ).json()

    # Viewer cannot trigger evaluation -> 403
    confirmed_review = client.get(review_path, headers=owner_headers).json()
    eval_body = {
        "snapshot_id": snap["snapshot_id"],
        "expected_version": confirmed_review["version"],
        "expected_input_version": confirmed_review["input_version"],
        "expected_financial_revision": confirmed_review["financial_revision"],
    }
    forbidden = client.post(
        eval_path,
        headers=viewer_headers | {"Idempotency-Key": str(uuid4())},
        json=eval_body,
    )
    assert forbidden.status_code == 403

    from orderfit_mobile.services import evaluations as eval_svc

    # Simulate a failure after admission, before the result transaction can commit.
    eval_key = str(uuid4())
    def interrupt_finalization(*args, **kwargs):
        raise RuntimeError("Interrupted finalization")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(eval_svc, "_run_and_finalize_operation", interrupt_finalization)
        with pytest.raises(RuntimeError, match="Interrupted finalization"):
            client.post(
                eval_path,
                headers=owner_headers | {"Idempotency-Key": eval_key},
                json=eval_body,
            )

    with admin.connect() as db:
        admitted = db.execute(
            text("SELECT id, status FROM mobile.evaluation_operation WHERE command_key = :key"),
            {"key": eval_key},
        ).one()
        assert admitted.status == "running"

    # Interrupted operation is discoverable from the Order.
    order_ops = client.get(
        f"/api/v1/businesses/{data['business']}/orders/{order_id}/operations",
        headers=owner_headers,
    )
    assert order_ops.status_code == 200
    assert any(
        item["operation_id"] == str(admitted.id) and item["status"] == "running"
        for item in order_ops.json()
    )

    # Active lease prevents duplicate computation; expiring the lease allows resume.
    active_resume = client.post(
        f"/api/v1/businesses/{data['business']}/operations/{admitted.id}/resume",
        headers=owner_headers,
    )
    assert active_resume.status_code == 202
    assert active_resume.json()["status"] == "running"

    with admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.evaluation_operation
            SET lease_expires_at = now() - interval '1 second'
            WHERE id = :op_id
        """),
            {"op_id": admitted.id},
        )

    op_resp = client.post(
        f"/api/v1/businesses/{data['business']}/operations/{admitted.id}/resume",
        headers=owner_headers,
    )
    assert op_resp.status_code == 202
    op = op_resp.json()
    assert op["operation_id"] == str(admitted.id)
    assert op["status"] == "succeeded"
    eval_id = op["evaluation_id"]
    assert eval_id is not None

    # Retry with same Idempotency-Key recovers the exact same operation & evaluation
    retry_op = client.post(
        eval_path,
        headers=owner_headers | {"Idempotency-Key": eval_key},
        json=eval_body,
    )
    assert retry_op.status_code == 202
    assert retry_op.json() == op

    # Same key with different payload -> 409 IDEMPOTENCY_CONFLICT
    conflict_op = client.post(
        eval_path,
        headers=owner_headers | {"Idempotency-Key": eval_key},
        json={**eval_body, "expected_version": eval_body["expected_version"] + 1},
    )
    assert conflict_op.status_code == 409

    # Operation readback & cross-business isolation
    assert (
        client.get(
            f"/api/v1/businesses/{data['business']}/operations/{op['operation_id']}",
            headers=owner_headers,
        ).json()
        == op
    )
    assert (
        client.get(
            f"/api/v1/businesses/{uuid4()}/operations/{op['operation_id']}",
            headers=owner_headers,
        ).status_code
        == 403
    )

    # Readback persisted evaluation, series, and review.latest_evaluation_id (app restart)
    ev = client.get(
        f"/api/v1/businesses/{data['business']}/evaluations/{eval_id}",
        headers=owner_headers,
    ).json()
    assert ev["engine_version"] == ENGINE_VERSION
    assert ev["snapshot_id"] == snap["snapshot_id"]
    assert ev["decision"] == "accept_with_changes"
    assert ev["risk_level"] == "unsafe"
    assert ev["is_stale"] is False
    assert len(ev["counter_terms"]) > 0
    as_is_base = next(s for s in ev["as_is"]["scenarios"] if s["scenario"] == "base")
    assert int(as_is_base["shortfall_minor"]) > 0
    # Payroll breaches the absolute reserve before the order adds a new shortfall.
    assert as_is_base["first_breach_date"] == "2026-11-30"

    series = client.get(
        f"/api/v1/businesses/{data['business']}/evaluations/{eval_id}/series",
        params={"option_key": "accept_as_is", "scenario": "base"},
        headers=owner_headers,
    ).json()
    assert series["evaluation_id"] == eval_id
    assert len(series["points"]) > 0

    restarted_review = client.get(review_path, headers=owner_headers).json()
    assert restarted_review["latest_evaluation_id"] == eval_id

    # Non-verdict engine outcome (analysis_limit) -> failed operation, never a decline verdict
    from orderfit_mobile.services.evaluations import EvaluationNonVerdictError

    def fail_limit(_payload):
        raise EvaluationNonVerdictError("analysis_limit", "ANALYSIS_LIMIT", "Budget exceeded")

    with monkeypatch.context() as limited:
        limited.setattr(
            "orderfit_mobile.services.evaluations.compute_order_evaluation", fail_limit
        )
        limit_op = client.post(
            eval_path,
            headers=owner_headers | {"Idempotency-Key": str(uuid4())},
            json=eval_body,
        ).json()
    assert limit_op["status"] == "failed"
    assert limit_op["evaluation_id"] is None
    assert limit_op["error_code"] == "ANALYSIS_LIMIT"
    restarted = client.get(review_path, headers=owner_headers).json()
    assert restarted["latest_evaluation_id"] == eval_id

    # Input change DURING work prevents superseded result from becoming current
    orig_compute = eval_svc.compute_order_evaluation

    def mutate_during_compute(payload):
        with admin.begin() as db:
            db.execute(
                text("""
                UPDATE mobile.business
                SET opening_cash_minor = opening_cash_minor + 5000000
                WHERE id = :business
            """),
                {"business": data["business"]},
            )
        return orig_compute(payload)

    monkeypatch.setattr(
        "orderfit_mobile.services.evaluations.compute_order_evaluation", mutate_during_compute
    )
    superseded_op = client.post(
        eval_path,
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json=eval_body,
    ).json()
    assert superseded_op["status"] == "failed"
    assert superseded_op["error_code"] == "STALE_INPUT_VERSION"
    assert superseded_op["evaluation_id"] is None

    # Prior evaluation is now marked stale on readback
    stale_ev = client.get(
        f"/api/v1/businesses/{data['business']}/evaluations/{eval_id}",
        headers=owner_headers,
    ).json()
    assert stale_ev["is_stale"] is True

    stale_retry = client.post(
        eval_path,
        headers=owner_headers | {"Idempotency-Key": eval_key},
        json=eval_body,
    )
    assert stale_retry.status_code == 202
    assert stale_retry.json() == op


@pytest.mark.parametrize("coverage", ["2027-01-27", "2027-01-26", None])
def test_evaluate_order_matches_of01_reference_case_over_public_api(
    database, provisioned, business_calendar, coverage
):
    admin, _runtime_url = database
    client, data = provisioned
    owner_headers = signin(client, data)

    fixtures = BACKEND.parent / "docs" / "architecture" / "orderfit" / "fixtures"
    case = json.loads((fixtures / "cases" / "OF-01.json").read_text(encoding="utf-8"))
    expected = json.loads((fixtures / "expected" / "OF-01.json").read_text(encoding="utf-8"))
    business_calendar(date.fromisoformat(case["order"]["anchor_dates"]["order"]))

    first_cost = case["order"]["costs"][0]
    extra_costs = case["order"]["costs"][1:]
    with admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.business
            SET opening_cash_minor = :opening,
                opening_cash_date = :as_of,
                opening_cash_source = 'OF-01 fixture'
            WHERE id = :business
        """),
            {
                "opening": case["opening_balance"],
                "as_of": date.fromisoformat(case["as_of"]),
                "business": data["business"],
            },
        )
        db.execute(
            text("""
            INSERT INTO mobile.reserve_policy (
                id, business_id, revision, min_reserve_minor, effective_date, source
            ) VALUES (
                :id, :business, 1, :reserve, :as_of, 'OF-01 fixture'
            )
        """),
            {
                "id": uuid4(),
                "business": data["business"],
                "reserve": case["reserve"],
                "as_of": date.fromisoformat(case["as_of"]),
            },
        )
        for ev in case["baseline_events"]:
            db.execute(
                text("""
                INSERT INTO mobile.obligation (
                    id, business_id, revision, direction, amount_minor,
                    event_date, description, source
                ) VALUES (
                    :id, :business, 1, :direction, :amount,
                    :event_date, :description, 'OF-01 baseline'
                )
            """),
                {
                    "id": uuid4(),
                    "business": data["business"],
                    "direction": ev["direction"],
                    "amount": ev["amount"],
                    "event_date": date.fromisoformat(ev["date"]),
                    "description": ev["id"],
                },
            )
        for cost in extra_costs:
            db.execute(
                text("""
                INSERT INTO mobile.obligation (
                    id, business_id, revision, direction, amount_minor,
                    event_date, description, source
                ) VALUES (
                    :id, :business, 1, 'out', :amount,
                    :event_date, :description, 'OF-01 extra cost'
                )
            """),
                {
                    "id": uuid4(),
                    "business": data["business"],
                    "amount": cost["amount"],
                    "event_date": date.fromisoformat(cost["date"]),
                    "description": cost["id"],
                },
            )

    remaining_date = date.fromisoformat(case["order"]["anchor_dates"]["delivery"]) + timedelta(
        days=case["order"]["terms"]["days"]
    )
    order = client.post(
        f"/api/v1/businesses/{data['business']}/orders",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "public_ref": "PO-OF01-API",
            "customer_id": str(data["customer"]),
            "order_date": case["order"]["anchor_dates"]["order"],
            "delivery_date": case["order"]["anchor_dates"]["delivery"],
            "payment_terms": {"remaining_date": remaining_date.isoformat()},
            "order_value_minor": str(case["order"]["revenue"]),
            "costs": [{
                "id": "supplier_cost",
                "kind": "supplier_payment",
                "amount_minor": str(first_cost["amount"]),
                "date": first_cost["date"],
            }],
        },
    ).json()
    order_id = order["id"]
    case_base = f"/api/v1/businesses/{data['business']}"
    settings_path = f"{case_base}/cash-settings"
    settings = client.get(settings_path, headers=owner_headers).json()
    updated = client.patch(settings_path, headers=owner_headers, json={
        "expected_financial_revision": settings["financial_revision"],
        "records_coverage": {"complete_through": coverage},
    })
    assert updated.status_code == 200, updated.text
    requirement = client.get(
        f"{case_base}/orders/{order_id}/coverage-requirement", headers=owner_headers,
    )
    assert requirement.status_code == 200, requirement.text
    assert requirement.json()["input_version"] == order["input_version"]
    assert requirement.json()["financial_revision"] == updated.json()["financial_revision"]
    assert requirement.json()["requirement"]["required_through"] == "2027-01-27"
    assert requirement.json()["requirement"]["required_by"]
    assert requirement.json()["requirement"]["blocking"] == (coverage != "2027-01-27")

    review = client.get(
        f"/api/v1/businesses/{data['business']}/orders/{order_id}/review",
        headers=owner_headers,
    ).json()
    snap = client.post(
        f"/api/v1/businesses/{data['business']}/orders/{order_id}/confirm",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": review["version"],
            "expected_input_version": review["input_version"],
            "expected_financial_revision": review["financial_revision"],
            "snapshot_hash": review["snapshot_hash"],
            "acknowledged_warning_codes": [
                f["code"] for f in review["findings"] if not f["blocking"]
            ],
        },
    ).json()
    confirmed_review = client.get(
        f"/api/v1/businesses/{data['business']}/orders/{order_id}/review",
        headers=owner_headers,
    ).json()

    op_resp = client.post(
        f"/api/v1/businesses/{data['business']}/orders/{order_id}/evaluations",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "snapshot_id": snap["snapshot_id"],
            "expected_version": confirmed_review["version"],
            "expected_input_version": confirmed_review["input_version"],
            "expected_financial_revision": confirmed_review["financial_revision"],
        },
    )
    assert op_resp.status_code == 202
    op = op_resp.json()
    assert op["status"] == "succeeded"

    ev = client.get(
        f"/api/v1/businesses/{data['business']}/evaluations/{op['evaluation_id']}",
        headers=owner_headers,
    ).json()
    if coverage == "2027-01-27":
        assert ev["summary"]["verdict"] == "final"
        assert ev["decision"] == expected["decision"]
        assert ev["recommended_option_key"] == expected["recommended"]
    else:
        assert ev["summary"]["verdict"] == "withheld"
        assert ev["summary"]["status"] == "review"
        assert ev["summary"]["coverage"]["covered_through"] == coverage
        assert ev["decision"] == "needs_input"
        assert ev["risk_level"] == "review"
        assert not ev["as_is"]["meets_target"]
        assert ev["recommended_option_key"] is None
        assert ev["summary"]["current_plan"] is not None
        accept = client.post(
            f"{case_base}/orders/{order_id}/accept",
            headers=owner_headers | {"Idempotency-Key": str(uuid4())},
            json={"evaluation_id": ev["id"]},
        )
        assert accept.status_code == 409
        assert accept.json()["error"]["code"] == "ORDER_TERMS_INELIGIBLE"
    assert ev["target_resilience_level"] == 2
    assert ev["minimum_change"] is None

    as_is_base = next(s for s in ev["as_is"]["scenarios"] if s["scenario"] == "base")
    exp_base = expected["accept_as_is"]["base"]
    assert as_is_base["lowest_balance_minor"] == str(exp_base["lowest_balance"])
    assert as_is_base["lowest_headroom_minor"] == str(exp_base["headroom"])
    assert as_is_base["lowest_balance_date"] == exp_base["lowest_date"]
    assert as_is_base["max_funding_gap_minor"] == "0"
    assert as_is_base["shortage_days"] == 0
    assert as_is_base["final_balance_minor"] == str(exp_base["final_balance"])
    if coverage == "2027-01-27":
        assert ev["as_is"]["resilience_level"] == 3
    assert len(ev["as_is"]["cash_terms"]) > 0

    series = client.get(
        f"/api/v1/businesses/{data['business']}/evaluations/{op['evaluation_id']}/series",
        params={"option_key": "accept_as_is", "scenario": "base"},
        headers=owner_headers,
    ).json()
    assert len(series["points"]) > 0
    polled = client.get(f"{case_base}/operations/{op['operation_id']}", headers=owner_headers)
    assert polled.status_code == 200
    assert polled.json()["evaluation_id"] == op["evaluation_id"]
    if coverage == "2027-01-27":
        cleared = client.patch(settings_path, headers=owner_headers, json={
            "expected_financial_revision": updated.json()["financial_revision"],
            "records_coverage": {"complete_through": None},
        })
        assert cleared.status_code == 200, cleared.text
        stale = client.get(
            f"{case_base}/evaluations/{op['evaluation_id']}", headers=owner_headers,
        ).json()
        assert stale["is_stale"]
        assert stale["summary"]["coverage"]["covered_through"] == "2027-01-27"


def _setup_evaluated_order(admin, provisioned, *, opening_cash=100000000, explicit_terms=None):
    client, data = provisioned
    owner_headers = signin(client, data)
    viewer_headers = signin(client, data, viewer=True)

    with admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.business
            SET opening_cash_minor = :opening_cash,
                opening_cash_date = DATE '2026-11-25',
                opening_cash_source = 'Synthetic opening ledger'
            WHERE id = :business
        """),
            {"business": data["business"], "opening_cash": opening_cash},
        )
        db.execute(
            text("""
            INSERT INTO mobile.reserve_policy (
                id, business_id, revision, min_reserve_minor, effective_date, source
            ) VALUES (
                :id, :business, 1, 60000000, DATE '2026-11-25', 'Synthetic reserve'
            )
        """),
            {"id": uuid4(), "business": data["business"]},
        )
        db.execute(
            text("""
            INSERT INTO mobile.obligation (
                id, business_id, revision, direction, amount_minor,
                event_date, description, source
            ) VALUES (
                :id, :business, 1, 'out', 45000000,
                DATE '2026-11-30', 'Payroll', 'Synthetic payroll'
            )
        """),
            {"id": uuid4(), "business": data["business"]},
        )

    legacy_terms = {
        "payment_days": 45,
        "supplier_cost": {"amount_minor": "80000000", "event_date": "2026-12-03"},
    }
    order = client.post(
        f"/api/v1/businesses/{data['business']}/orders",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "public_ref": "PO-BUNDLE-01",
            "customer_id": str(data["customer"]),
            "order_date": "2026-11-25",
            "delivery_date": "2026-12-10",
            "order_value_minor": "200000000",
            **(explicit_terms or legacy_terms),
        },
    ).json()
    order_id = order["id"]
    review = client.get(
        f"/api/v1/businesses/{data['business']}/orders/{order_id}/review",
        headers=owner_headers,
    ).json()
    snap_resp = client.post(
        f"/api/v1/businesses/{data['business']}/orders/{order_id}/confirm",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": review["version"],
            "expected_input_version": review["input_version"],
            "expected_financial_revision": review["financial_revision"],
            "snapshot_hash": review["snapshot_hash"],
            "acknowledged_warning_codes": [
                f["code"] for f in review["findings"] if not f["blocking"]
            ],
        },
    )
    assert snap_resp.status_code == 200, snap_resp.text
    snap = snap_resp.json()
    confirmed_review = client.get(
        f"/api/v1/businesses/{data['business']}/orders/{order_id}/review",
        headers=owner_headers,
    ).json()
    op_resp = client.post(
        f"/api/v1/businesses/{data['business']}/orders/{order_id}/evaluations",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "snapshot_id": snap["snapshot_id"],
            "expected_version": confirmed_review["version"],
            "expected_input_version": confirmed_review["input_version"],
            "expected_financial_revision": confirmed_review["financial_revision"],
        },
    )
    assert op_resp.status_code == 202, op_resp.text
    op = op_resp.json()
    assert op.get("evaluation_id") is not None, op
    ev = client.get(
        f"/api/v1/businesses/{data['business']}/evaluations/{op['evaluation_id']}",
        headers=owner_headers,
    ).json()
    return {
        "client": client,
        "data": data,
        "owner_headers": owner_headers,
        "viewer_headers": viewer_headers,
        "business": data["business"],
        "order": confirmed_review["order"],
        "review": confirmed_review,
        "snapshot": snap,
        "evaluation": ev,
    }


def test_prepare_sandbox_email_bundle(database, provisioned):
    from datetime import UTC, datetime, timedelta

    admin, _runtime_url = database
    data = _setup_evaluated_order(admin, provisioned)
    client: TestClient = data["client"]
    owner_headers = data["owner_headers"]
    viewer_headers = data["viewer_headers"]
    business = data["business"]
    order_id = data["order"]["id"]
    eval_id = data["evaluation"]["id"]

    # Pick a feasible accept option (counter_terms has feasible options when as_is is unsafe)
    feasible = next(
        o
        for o in data["evaluation"]["counter_terms"]
        if o["kind"] == "accept" and o["hard_feasible"]
    )
    bundle_path = f"/api/v1/businesses/{business}/orders/{order_id}/bundles"
    req_body = {
        "evaluation_id": eval_id,
        "option_key": feasible["option_key"],
        "recipient": "buyer@example.com",
        "expected_version": data["review"]["version"],
        "expected_input_version": data["review"]["input_version"],
        "expected_financial_revision": data["review"]["financial_revision"],
    }

    # Viewer cannot prepare bundle -> 403
    assert (
        client.post(
            bundle_path,
            headers=viewer_headers | {"Idempotency-Key": str(uuid4())},
            json=req_body,
        ).status_code
        == 403
    )

    # Non-feasible option -> 409
    assert (
        client.post(
            bundle_path,
            headers=owner_headers | {"Idempotency-Key": str(uuid4())},
            json={**req_body, "option_key": "accept_as_is"},
        ).status_code
        == 409
    )

    # Stale version -> 409
    assert (
        client.post(
            bundle_path,
            headers=owner_headers | {"Idempotency-Key": str(uuid4())},
            json={**req_body, "expected_financial_revision": 99},
        ).status_code
        == 409
    )

    # Prepare bundle -> 201 with deterministic email preview and <= 24h expiry
    key = str(uuid4())
    resp = client.post(
        bundle_path,
        headers=owner_headers | {"Idempotency-Key": key},
        json=req_body,
    )
    assert resp.status_code == 201
    bundle = resp.json()
    assert bundle["purpose"] == "send_message"
    assert bundle["channel"] == "email"
    assert bundle["sandbox_mode"] is True
    assert bundle["recipient"] == "buyer@example.com"
    assert data["order"]["public_ref"] in bundle["subject"]
    assert data["order"]["public_ref"] in bundle["body"]
    assert bundle["option_key"] == feasible["option_key"]
    assert bundle["evaluation_id"] == eval_id
    assert len(bundle["bundle_hash"]) == 64

    created_at = datetime.fromisoformat(bundle["created_at"])
    expires_at = datetime.fromisoformat(bundle["expires_at"])
    assert timedelta(hours=23, minutes=59) <= (expires_at - created_at) <= timedelta(hours=24)

    # Exact retry returns identical BundleView
    retry = client.post(
        bundle_path,
        headers=owner_headers | {"Idempotency-Key": key},
        json=req_body,
    )
    assert retry.status_code == 201
    assert retry.json() == bundle

    # Different payload with same key -> 409
    assert (
        client.post(
            bundle_path,
            headers=owner_headers | {"Idempotency-Key": key},
            json={**req_body, "recipient": "other@example.com"},
        ).status_code
        == 409
    )

    # Readback by bundle_id and cross-business isolation
    read_resp = client.get(
        f"/api/v1/businesses/{business}/bundles/{bundle['id']}",
        headers=owner_headers,
    )
    assert read_resp.status_code == 200
    assert read_resp.json() == bundle
    assert (
        client.get(
            f"/api/v1/businesses/{uuid4()}/bundles/{bundle['id']}",
            headers=owner_headers,
        ).status_code
        == 403
    )

    # Earlier source_expires_at is enforced over 24h max
    earlier = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    earlier_resp = client.post(
        bundle_path,
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={**req_body, "source_expires_at": earlier},
    )
    assert earlier_resp.status_code == 201
    earlier_bundle = earlier_resp.json()
    assert datetime.fromisoformat(earlier_bundle["expires_at"]) <= datetime.fromisoformat(earlier)
    assert earlier_bundle["bundle_hash"] != bundle["bundle_hash"]


def test_password_step_up_grant(database, provisioned, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from orderfit_mobile.services import identity

    admin, _runtime_url = database
    data = _setup_evaluated_order(admin, provisioned)
    client: TestClient = data["client"]
    owner_headers = data["owner_headers"]
    viewer_headers = data["viewer_headers"]
    business = data["business"]
    order_id = data["order"]["id"]
    eval_id = data["evaluation"]["id"]

    feasible = next(
        o
        for o in data["evaluation"]["counter_terms"]
        if o["kind"] == "accept" and o["hard_feasible"]
    )
    bundle = client.post(
        f"/api/v1/businesses/{business}/orders/{order_id}/bundles",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "evaluation_id": eval_id,
            "option_key": feasible["option_key"],
            "recipient": "buyer@example.com",
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
        },
    ).json()

    step_up_body = {
        "business_id": str(business),
        "bundle_id": bundle["id"],
        "bundle_hash": bundle["bundle_hash"],
        "purpose": "send_message",
        "password": data["data"]["password"],
    }

    # Wrong password -> 401
    assert (
        client.post(
            "/api/v1/auth/step-up",
            headers=owner_headers,
            json={**step_up_body, "password": "wrong-password-123"},
        ).status_code
        == 401
    )

    # Wrong role (viewer) -> 403
    assert (
        client.post(
            "/api/v1/auth/step-up",
            headers=viewer_headers,
            json=step_up_body,
        ).status_code
        == 403
    )

    # Altered bundle_hash -> 409
    assert (
        client.post(
            "/api/v1/auth/step-up",
            headers=owner_headers,
            json={**step_up_body, "bundle_hash": "0" * 64},
        ).status_code
        == 409
    )

    # Valid step-up -> 201 with <= 5-minute grant
    before = datetime.now(UTC)
    resp = client.post(
        "/api/v1/auth/step-up",
        headers=owner_headers,
        json=step_up_body,
    )
    assert resp.status_code == 201, resp.text
    grant = resp.json()
    assert grant["bundle_hash"] == bundle["bundle_hash"]
    exp = datetime.fromisoformat(grant["expires_at"])
    assert timedelta(minutes=4, seconds=50) <= (exp - before) <= timedelta(minutes=5, seconds=5)

    # Grant expiry is capped by earlier bundle expiry
    short_exp = (datetime.now(UTC) + timedelta(seconds=90)).isoformat()
    short_bundle = client.post(
        f"/api/v1/businesses/{business}/orders/{order_id}/bundles",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "evaluation_id": eval_id,
            "option_key": feasible["option_key"],
            "recipient": "buyer@example.com",
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
            "source_expires_at": short_exp,
        },
    ).json()
    short_grant = client.post(
        "/api/v1/auth/step-up",
        headers=owner_headers,
        json={
            "business_id": str(business),
            "bundle_id": short_bundle["id"],
            "bundle_hash": short_bundle["bundle_hash"],
            "purpose": "send_message",
            "password": data["data"]["password"],
        },
    ).json()
    assert datetime.fromisoformat(short_grant["expires_at"]) <= datetime.fromisoformat(
        short_bundle["expires_at"]
    )

    expiring_bundle = client.post(
        f"/api/v1/businesses/{business}/orders/{order_id}/bundles",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "evaluation_id": eval_id,
            "option_key": feasible["option_key"],
            "recipient": "buyer@example.com",
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
            "source_expires_at": (datetime.now(UTC) + timedelta(seconds=3)).isoformat(),
        },
    ).json()
    password_hasher = identity.PASSWORDS

    class VerifyAcrossExpiry:
        def verify(self, encoded, password):
            assert password_hasher.verify(encoded, password)
            with admin.connect() as db:
                db.execute(
                    text("SELECT pg_sleep_until(:expires_at)"),
                    {"expires_at": datetime.fromisoformat(expiring_bundle["expires_at"])},
                )
            return True

    with monkeypatch.context() as patch:
        patch.setattr(identity, "PASSWORDS", VerifyAcrossExpiry())
        expired = client.post(
            "/api/v1/auth/step-up",
            headers=owner_headers,
            json={
                **step_up_body,
                "bundle_id": expiring_bundle["id"],
                "bundle_hash": expiring_bundle["bundle_hash"],
            },
        )
    assert expired.status_code == 409, expired.text
    assert expired.json()["error"]["code"] == "BUNDLE_UNAVAILABLE"

    # Stale bundle (financial_revision changed) -> 409
    with admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.business
            SET opening_cash_minor = opening_cash_minor + 1000
            WHERE id = :business
        """),
            {"business": business},
        )
    assert (
        client.post(
            "/api/v1/auth/step-up",
            headers=owner_headers,
            json=step_up_body,
        ).status_code
        == 409
    )

    # Revoked session -> 401
    assert client.post("/api/v1/auth/signout", headers=owner_headers).status_code == 204
    assert (
        client.post(
            "/api/v1/auth/step-up",
            headers=owner_headers,
            json=step_up_body,
        ).status_code
        == 401
    )


def test_approve_bundle_consumes_grant_writes_audit_and_replays(database, provisioned):
    admin, _runtime_url = database
    data = _setup_evaluated_order(admin, provisioned)
    client: TestClient = data["client"]
    owner_headers = data["owner_headers"]
    viewer_headers = data["viewer_headers"]
    business = data["business"]
    order_id = data["order"]["id"]
    eval_id = data["evaluation"]["id"]

    feasible = next(
        o
        for o in data["evaluation"]["counter_terms"]
        if o["kind"] == "accept" and o["hard_feasible"]
    )
    bundle = client.post(
        f"/api/v1/businesses/{business}/orders/{order_id}/bundles",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "evaluation_id": eval_id,
            "option_key": feasible["option_key"],
            "recipient": "buyer@example.com",
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
        },
    ).json()
    grant = client.post(
        "/api/v1/auth/step-up",
        headers=owner_headers,
        json={
            "business_id": str(business),
            "bundle_id": bundle["id"],
            "bundle_hash": bundle["bundle_hash"],
            "purpose": "send_message",
            "password": data["data"]["password"],
        },
    ).json()

    approve_path = f"/api/v1/businesses/{business}/bundles/{bundle['id']}/approvals"
    approve_body = {
        "bundle_id": bundle["id"],
        "bundle_hash": bundle["bundle_hash"],
        "step_up_grant_id": grant["grant_id"],
        "expected_version": data["review"]["version"],
        "expected_input_version": data["review"]["input_version"],
        "expected_financial_revision": data["review"]["financial_revision"],
    }

    # Wrong role (viewer) -> 403
    assert (
        client.post(
            approve_path,
            headers=viewer_headers | {"Idempotency-Key": str(uuid4())},
            json=approve_body,
        ).status_code
        == 403
    )

    # Different Bearer session for same owner cannot use grant -> 403
    other_owner_headers = signin(client, data["data"])
    assert (
        client.post(
            approve_path,
            headers=other_owner_headers | {"Idempotency-Key": str(uuid4())},
            json=approve_body,
        ).status_code
        == 403
    )

    # Altered bundle_hash -> 409
    assert (
        client.post(
            approve_path,
            headers=owner_headers | {"Idempotency-Key": str(uuid4())},
            json={**approve_body, "bundle_hash": "0" * 64},
        ).status_code
        == 409
    )

    # Approve -> 201, consumes grant, writes approval + audit_log
    approve_key = str(uuid4())
    resp = client.post(
        approve_path,
        headers=owner_headers | {"Idempotency-Key": approve_key},
        json=approve_body,
    )
    assert resp.status_code == 201, resp.text
    approval = resp.json()
    assert approval["bundle_id"] == bundle["id"]
    assert approval["bundle_hash"] == bundle["bundle_hash"]
    assert approval["decision"] == "approved"
    assert approval["step_up_grant_id"] == grant["grant_id"]

    # Bundle readback includes persisted approval
    bundle_read = client.get(
        f"/api/v1/businesses/{business}/bundles/{bundle['id']}",
        headers=owner_headers,
    ).json()
    assert bundle_read["approval"] == approval

    with admin.connect() as db:
        consumed_at = db.execute(
            text("SELECT consumed_at FROM mobile.step_up_grant WHERE id = :id"),
            {"id": grant["grant_id"]},
        ).scalar_one()
        assert consumed_at is not None
        audit_count = db.execute(
            text("""
            SELECT count(*) FROM mobile.audit_log
            WHERE business_id = :b AND order_id = :o AND action = 'approve_action_bundle'
        """),
            {"b": business, "o": order_id},
        ).scalar_one()
        assert audit_count == 1

    # Exact retry returns original ApprovalView even though grant is consumed
    retry = client.post(
        approve_path,
        headers=owner_headers | {"Idempotency-Key": approve_key},
        json=approve_body,
    )
    assert retry.status_code == 201
    assert retry.json() == approval

    # Same key with different payload -> 409
    assert (
        client.post(
            approve_path,
            headers=owner_headers | {"Idempotency-Key": approve_key},
            json={**approve_body, "step_up_grant_id": str(uuid4())},
        ).status_code
        == 409
    )

    # Reusing consumed grant on a new bundle -> 403
    second_bundle = client.post(
        f"/api/v1/businesses/{business}/orders/{order_id}/bundles",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "evaluation_id": eval_id,
            "option_key": feasible["option_key"],
            "recipient": "buyer2@example.com",
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
        },
    ).json()
    assert (
        client.post(
            f"/api/v1/businesses/{business}/bundles/{second_bundle['id']}/approvals",
            headers=owner_headers | {"Idempotency-Key": str(uuid4())},
            json={
                "bundle_id": second_bundle["id"],
                "bundle_hash": second_bundle["bundle_hash"],
                "step_up_grant_id": grant["grant_id"],
                "expected_version": data["review"]["version"],
                "expected_input_version": data["review"]["input_version"],
                "expected_financial_revision": data["review"]["financial_revision"],
            },
        ).status_code
        == 403
    )

    # Expired grant -> 403
    expired_grant = client.post(
        "/api/v1/auth/step-up",
        headers=owner_headers,
        json={
            "business_id": str(business),
            "bundle_id": second_bundle["id"],
            "bundle_hash": second_bundle["bundle_hash"],
            "purpose": "send_message",
            "password": data["data"]["password"],
        },
    ).json()
    with admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.step_up_grant
            SET expires_at = created_at + interval '1 second'
            WHERE id = :id
        """),
            {"id": expired_grant["grant_id"]},
        )
        # Backdate created_at and expires_at together to satisfy CHECK (expires_at > created_at)
        db.execute(
            text("""
            UPDATE mobile.step_up_grant
            SET created_at = now() - interval '10 minutes',
                expires_at = now() - interval '5 minutes'
            WHERE id = :id
        """),
            {"id": expired_grant["grant_id"]},
        )
    assert (
        client.post(
            f"/api/v1/businesses/{business}/bundles/{second_bundle['id']}/approvals",
            headers=owner_headers | {"Idempotency-Key": str(uuid4())},
            json={
                "bundle_id": second_bundle["id"],
                "bundle_hash": second_bundle["bundle_hash"],
                "step_up_grant_id": expired_grant["grant_id"],
                "expected_version": data["review"]["version"],
                "expected_input_version": data["review"]["input_version"],
                "expected_financial_revision": data["review"]["financial_revision"],
            },
        ).status_code
        == 403
    )


def test_approve_bundle_stale_and_concurrent_races(database, provisioned):
    admin, runtime_url = database
    data = _setup_evaluated_order(admin, provisioned)
    client: TestClient = data["client"]
    owner_headers = data["owner_headers"]
    business = data["business"]
    order_id = data["order"]["id"]
    eval_id = data["evaluation"]["id"]

    feasible = next(
        o
        for o in data["evaluation"]["counter_terms"]
        if o["kind"] == "accept" and o["hard_feasible"]
    )
    bundle = client.post(
        f"/api/v1/businesses/{business}/orders/{order_id}/bundles",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "evaluation_id": eval_id,
            "option_key": feasible["option_key"],
            "recipient": "buyer@example.com",
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
        },
    ).json()

    grant1 = client.post(
        "/api/v1/auth/step-up",
        headers=owner_headers,
        json={
            "business_id": str(business),
            "bundle_id": bundle["id"],
            "bundle_hash": bundle["bundle_hash"],
            "purpose": "send_message",
            "password": data["data"]["password"],
        },
    ).json()
    grant2 = client.post(
        "/api/v1/auth/step-up",
        headers=owner_headers,
        json={
            "business_id": str(business),
            "bundle_id": bundle["id"],
            "bundle_hash": bundle["bundle_hash"],
            "purpose": "send_message",
            "password": data["data"]["password"],
        },
    ).json()

    # Concurrent approval attempts with two valid grants: only one wins (201), other gets 409
    barrier = Barrier(2)
    app_concurrent = create_app(Settings(database_url=runtime_url))

    def attempt(grant_id):
        with TestClient(app_concurrent) as c:
            barrier.wait()
            return c.post(
                f"/api/v1/businesses/{business}/bundles/{bundle['id']}/approvals",
                headers=owner_headers | {"Idempotency-Key": str(uuid4())},
                json={
                    "bundle_id": bundle["id"],
                    "bundle_hash": bundle["bundle_hash"],
                    "step_up_grant_id": grant_id,
                    "expected_version": data["review"]["version"],
                    "expected_input_version": data["review"]["input_version"],
                    "expected_financial_revision": data["review"]["financial_revision"],
                },
            ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(attempt, [grant1["grant_id"], grant2["grant_id"]]))
    assert sorted(statuses) == [201, 409]

    # Stale bundle approval after financial_revision bump -> 409
    bundle2 = client.post(
        f"/api/v1/businesses/{business}/orders/{order_id}/bundles",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "evaluation_id": eval_id,
            "option_key": feasible["option_key"],
            "recipient": "buyer2@example.com",
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
        },
    ).json()
    grant3 = client.post(
        "/api/v1/auth/step-up",
        headers=owner_headers,
        json={
            "business_id": str(business),
            "bundle_id": bundle2["id"],
            "bundle_hash": bundle2["bundle_hash"],
            "purpose": "send_message",
            "password": data["data"]["password"],
        },
    ).json()
    with admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.business
            SET opening_cash_minor = opening_cash_minor + 1000
            WHERE id = :business
        """),
            {"business": business},
        )
    assert (
        client.post(
            f"/api/v1/businesses/{business}/bundles/{bundle2['id']}/approvals",
            headers=owner_headers | {"Idempotency-Key": str(uuid4())},
            json={
                "bundle_id": bundle2["id"],
                "bundle_hash": bundle2["bundle_hash"],
                "step_up_grant_id": grant3["grant_id"],
                "expected_version": data["review"]["version"],
                "expected_input_version": data["review"]["input_version"],
                "expected_financial_revision": data["review"]["financial_revision"],
            },
        ).status_code
        == 409
    )


def _setup_approved_bundle(admin, provisioned, *, recipient="buyer@example.com"):
    data = _setup_evaluated_order(admin, provisioned)
    client: TestClient = data["client"]
    owner_headers = data["owner_headers"]
    business = data["business"]
    order_id = data["order"]["id"]
    eval_id = data["evaluation"]["id"]

    feasible = next(
        o
        for o in data["evaluation"]["counter_terms"]
        if o["kind"] == "accept" and o["hard_feasible"]
    )
    bundle = client.post(
        f"/api/v1/businesses/{business}/orders/{order_id}/bundles",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "evaluation_id": eval_id,
            "option_key": feasible["option_key"],
            "recipient": recipient,
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
        },
    ).json()
    grant = client.post(
        "/api/v1/auth/step-up",
        headers=owner_headers,
        json={
            "business_id": str(business),
            "bundle_id": bundle["id"],
            "bundle_hash": bundle["bundle_hash"],
            "purpose": "send_message",
            "password": data["data"]["password"],
        },
    ).json()
    approval = client.post(
        f"/api/v1/businesses/{business}/bundles/{bundle['id']}/approvals",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "bundle_id": bundle["id"],
            "bundle_hash": bundle["bundle_hash"],
            "step_up_grant_id": grant["grant_id"],
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
        },
    ).json()
    return {**data, "bundle": bundle, "approval": approval}


def test_execute_sandbox_dispatch_and_recover_receipt(database, provisioned):
    admin, _runtime_url = database
    data = _setup_approved_bundle(admin, provisioned)
    client: TestClient = data["client"]
    owner_headers = data["owner_headers"]
    business = data["business"]
    bundle = data["bundle"]
    approval = data["approval"]

    execute_path = f"/api/v1/businesses/{business}/bundles/{bundle['id']}/execute"
    execute_body = {
        "approval_id": approval["id"],
        "bundle_hash": bundle["bundle_hash"],
        "expected_version": data["review"]["version"],
        "expected_input_version": data["review"]["input_version"],
        "expected_financial_revision": data["review"]["financial_revision"],
    }
    exec_key = str(uuid4())
    with admin.begin() as db:
        db.execute(text("""
            ALTER TABLE mobile.audit_log ADD CONSTRAINT test_dispatch_audit_failure
            CHECK (action <> 'execute_action_bundle') NOT VALID
        """))
    try:
        failed = client.post(
            execute_path,
            headers=owner_headers | {"Idempotency-Key": exec_key},
            json=execute_body,
        )
        assert failed.status_code == 503, failed.text
        saved_bundle = client.get(
            f"/api/v1/businesses/{business}/bundles/{bundle['id']}", headers=owner_headers
        )
        assert saved_bundle.status_code == 200, saved_bundle.text
        assert saved_bundle.json()["execution"] is None
    finally:
        with admin.begin() as db:
            db.execute(text("""
                ALTER TABLE mobile.audit_log DROP CONSTRAINT test_dispatch_audit_failure
            """))

    resp = client.post(
        execute_path,
        headers=owner_headers | {"Idempotency-Key": exec_key},
        json=execute_body,
    )
    assert resp.status_code == 201, resp.text
    run = resp.json()
    assert run["bundle_id"] == bundle["id"]
    assert run["approval_id"] == approval["id"]
    assert run["order_id"] == data["order"]["id"]
    assert run["bundle_hash"] == bundle["bundle_hash"]
    assert run["purpose"] == "send_message"
    assert run["channel"] == "email"
    assert run["sandbox_mode"] is True
    assert run["status"] == "recorded"
    assert run["recipient"] == bundle["recipient"]
    assert run["subject"] == bundle["subject"]
    assert run["body"] == bundle["body"]
    assert run["receipt"]["mode"] == "sandbox"
    assert run["receipt"]["simulated_transport"] == "none"

    # Recover via execution-runs GET and bundle GET
    read_run = client.get(
        f"/api/v1/businesses/{business}/execution-runs/{run['id']}",
        headers=owner_headers,
    )
    assert read_run.status_code == 200
    assert read_run.json() == run

    read_bundle = client.get(
        f"/api/v1/businesses/{business}/bundles/{bundle['id']}",
        headers=owner_headers,
    )
    assert read_bundle.status_code == 200
    assert read_bundle.json()["execution"] == run

    # Audit log recorded exactly once
    with admin.connect() as db:
        audit_count = db.execute(
            text("""
            SELECT count(*) FROM mobile.audit_log
            WHERE business_id = :b AND order_id = :o AND action = 'execute_action_bundle'
        """),
            {"b": business, "o": data["order"]["id"]},
        ).scalar_one()
        assert audit_count == 1

    # Exact retry returns the original run
    retry = client.post(
        execute_path,
        headers=owner_headers | {"Idempotency-Key": exec_key},
        json=execute_body,
    )
    assert retry.status_code == 201
    assert retry.json() == run

    # Reusing key with different payload -> 409
    assert (
        client.post(
            execute_path,
            headers=owner_headers | {"Idempotency-Key": exec_key},
            json={**execute_body, "bundle_hash": "0" * 64},
        ).status_code
        == 409
    )

    # Even after financial_revision changes, saved receipt & exact retry remain recoverable
    with admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.business
            SET opening_cash_minor = opening_cash_minor + 1000
            WHERE id = :business
        """),
            {"business": business},
        )
    assert (
        client.get(
            f"/api/v1/businesses/{business}/execution-runs/{run['id']}",
            headers=owner_headers,
        ).json()
        == run
    )
    assert (
        client.post(
            execute_path,
            headers=owner_headers | {"Idempotency-Key": exec_key},
            json=execute_body,
        ).json()
        == run
    )


def test_execute_authority_staleness_expiry_and_concurrency(database, provisioned):
    admin, runtime_url = database
    data = _setup_approved_bundle(admin, provisioned)
    client: TestClient = data["client"]
    owner_headers = data["owner_headers"]
    viewer_headers = data["viewer_headers"]
    other_business = data["data"]["other"]
    business = data["business"]
    order_id = data["order"]["id"]
    eval_id = data["evaluation"]["id"]
    bundle = data["bundle"]
    approval = data["approval"]

    execute_path = f"/api/v1/businesses/{business}/bundles/{bundle['id']}/execute"
    execute_body = {
        "approval_id": approval["id"],
        "bundle_hash": bundle["bundle_hash"],
        "expected_version": data["review"]["version"],
        "expected_input_version": data["review"]["input_version"],
        "expected_financial_revision": data["review"]["financial_revision"],
    }

    # Wrong role (viewer) -> 403
    assert (
        client.post(
            execute_path,
            headers=viewer_headers | {"Idempotency-Key": str(uuid4())},
            json=execute_body,
        ).status_code
        == 403
    )

    # Cross-business access -> 403
    assert (
        client.post(
            f"/api/v1/businesses/{other_business}/bundles/{bundle['id']}/execute",
            headers=owner_headers | {"Idempotency-Key": str(uuid4())},
            json=execute_body,
        ).status_code
        == 403
    )

    # Altered bundle_hash or approval_id -> 409
    assert (
        client.post(
            execute_path,
            headers=owner_headers | {"Idempotency-Key": str(uuid4())},
            json={**execute_body, "bundle_hash": "0" * 64},
        ).status_code
        == 409
    )
    assert (
        client.post(
            execute_path,
            headers=owner_headers | {"Idempotency-Key": str(uuid4())},
            json={**execute_body, "approval_id": str(uuid4())},
        ).status_code
        == 409
    )

    # Distinct command keys for the same approved dispatch recover one receipt.
    barrier = Barrier(2)
    app_concurrent = create_app(Settings(database_url=runtime_url))

    def attempt_distinct(_idx):
        with TestClient(app_concurrent) as c:
            barrier.wait()
            return c.post(
                execute_path,
                headers=owner_headers | {"Idempotency-Key": str(uuid4())},
                json=execute_body,
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(attempt_distinct, [0, 1])
    assert first.status_code == second.status_code == 201, (first.text, second.text)
    assert first.json() == second.json()

    with admin.connect() as db:
        run_count = db.execute(
            text("SELECT count(*) FROM mobile.execution_run WHERE bundle_id = :b"),
            {"b": bundle["id"]},
        ).scalar_one()
        assert run_count == 1
        audit_count = db.execute(
            text("""
            SELECT count(*) FROM mobile.audit_log
            WHERE business_id = :b AND order_id = :o AND action = 'execute_action_bundle'
        """),
            {"b": business, "o": order_id},
        ).scalar_one()
        assert audit_count == 1

    # Preparing this bundle supersedes the first bundle, so do it after the concurrent dispatch.
    changed_bundle = client.post(
        f"/api/v1/businesses/{business}/orders/{order_id}/bundles",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "evaluation_id": eval_id,
            "option_key": bundle["option_key"],
            "recipient": "changed@example.com",
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
        },
    )
    assert changed_bundle.status_code == 201, changed_bundle.text
    changed = changed_bundle.json()
    unapproved = client.post(
        f"/api/v1/businesses/{business}/bundles/{changed['id']}/execute",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={**execute_body, "bundle_hash": changed["bundle_hash"]},
    )
    assert unapproved.status_code == 409, unapproved.text
    assert unapproved.json()["error"]["code"] == "BUNDLE_NOT_APPROVED"

    # Expired approved bundle -> 409
    exp_bundle = client.post(
        f"/api/v1/businesses/{business}/orders/{order_id}/bundles",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "evaluation_id": eval_id,
            "option_key": bundle["option_key"],
            "recipient": "exp@example.com",
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
        },
    ).json()
    exp_grant = client.post(
        "/api/v1/auth/step-up",
        headers=owner_headers,
        json={
            "business_id": str(business),
            "bundle_id": exp_bundle["id"],
            "bundle_hash": exp_bundle["bundle_hash"],
            "purpose": "send_message",
            "password": data["data"]["password"],
        },
    ).json()
    exp_approval = client.post(
        f"/api/v1/businesses/{business}/bundles/{exp_bundle['id']}/approvals",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "bundle_id": exp_bundle["id"],
            "bundle_hash": exp_bundle["bundle_hash"],
            "step_up_grant_id": exp_grant["grant_id"],
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
        },
    ).json()
    with admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.action_bundle
            SET expires_at = clock_timestamp()
            WHERE id = :id
        """),
            {"id": exp_bundle["id"]},
        )
    expired = client.post(
        f"/api/v1/businesses/{business}/bundles/{exp_bundle['id']}/execute",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            **execute_body,
            "approval_id": exp_approval["id"],
            "bundle_hash": exp_bundle["bundle_hash"],
        },
    )
    assert expired.status_code == 409, expired.text
    assert expired.json()["error"]["code"] == "BUNDLE_EXPIRED"

    # Stale approved bundle after financial_revision bump -> 409
    stale_bundle = client.post(
        f"/api/v1/businesses/{business}/orders/{order_id}/bundles",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "evaluation_id": eval_id,
            "option_key": bundle["option_key"],
            "recipient": "stale@example.com",
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
        },
    ).json()
    stale_grant = client.post(
        "/api/v1/auth/step-up",
        headers=owner_headers,
        json={
            "business_id": str(business),
            "bundle_id": stale_bundle["id"],
            "bundle_hash": stale_bundle["bundle_hash"],
            "purpose": "send_message",
            "password": data["data"]["password"],
        },
    ).json()
    stale_approval = client.post(
        f"/api/v1/businesses/{business}/bundles/{stale_bundle['id']}/approvals",
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "bundle_id": stale_bundle["id"],
            "bundle_hash": stale_bundle["bundle_hash"],
            "step_up_grant_id": stale_grant["grant_id"],
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
        },
    ).json()
    with admin.begin() as db:
        with pytest.raises(IntegrityError) as rejected, db.begin_nested():
            db.execute(
                text("""
                    UPDATE mobile.execution_run SET approval_id = :approval
                    WHERE id = :run
                """),
                {"approval": stale_approval["id"], "run": first.json()["id"]},
            )
        assert rejected.value.orig.diag.constraint_name == "execution_run_approval_evidence_fk"
    with admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.business
            SET opening_cash_minor = opening_cash_minor + 1000
            WHERE id = :business
        """),
            {"business": business},
        )
    assert (
        client.post(
            f"/api/v1/businesses/{business}/bundles/{stale_bundle['id']}/execute",
            headers=owner_headers | {"Idempotency-Key": str(uuid4())},
            json={
                "approval_id": stale_approval["id"],
                "bundle_hash": stale_bundle["bundle_hash"],
                "expected_version": data["review"]["version"],
                "expected_input_version": data["review"]["input_version"],
                "expected_financial_revision": data["review"]["financial_revision"],
            },
        ).status_code
        == 409
    )


def test_mobile_signup_creates_owner_and_rejects_duplicates(database):
    _admin, runtime_url = database
    email = f"Signup-{uuid4().hex}@example.com"
    password = token_hex(16)
    payload = {
        "email": email,
        "password": password,
        "full_name": "Nadia Rahman",
        "business_name": "Rahman Knitwear",
        "currency": "BDT",
        "timezone": "Asia/Dhaka",
    }
    with TestClient(create_app(Settings(database_url=runtime_url))) as client:
        created = client.post("/api/v1/auth/mobile/signup", json=payload)
        assert created.status_code == 201
        session = created.json()
        assert session["email"] == email.lower()
        assert len(session["memberships"]) == 1
        assert session["memberships"][0]["role"] == "owner"

        duplicate = client.post(
            "/api/v1/auth/mobile/signup",
            json=payload | {"email": email.upper()},
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["error"]["code"] == "EMAIL_IN_USE"

        signed_in = client.post(
            "/api/v1/auth/mobile/signin",
            json={"email": email.lower(), "password": password},
        )
        assert signed_in.status_code == 200
        assert signed_in.json()["session"]["user_id"] == session["user_id"]


def test_mobile_signup_limits_and_invalid_names(database, monkeypatch):
    _admin, runtime_url = database
    monkeypatch.setattr(identity, "SIGNUP_PEER_LIMIT", 2)
    email = f"limits-{uuid4().hex}@example.com"
    password = token_hex(16)
    minimal_payload = {
        "email": email,
        "password": password,
        "business_name": "Minimal Knitwear",
        "currency": "BDT",
    }
    peer = str(IPv6Address(uuid4().int))
    with TestClient(create_app(Settings(database_url=runtime_url)), client=(peer, 50000)) as client:
        bad_name = client.post(
            "/api/v1/auth/mobile/signup",
            json=minimal_payload | {"business_name": "Bad\x00Name"},
        )
        assert bad_name.status_code == 422
        assert bad_name.json()["error"]["code"] == "INVALID_INPUT"

        created = client.post("/api/v1/auth/mobile/signup", json=minimal_payload)
        assert created.status_code == 201

        # Failed duplicate attempt counts toward the signup window.
        duplicate = client.post("/api/v1/auth/mobile/signup", json=minimal_payload)
        assert duplicate.status_code == 409
        assert duplicate.json()["error"]["code"] == "EMAIL_IN_USE"

        # 3rd attempt from the same peer hits the per-source signup limit before hashing.
        limited = client.post(
            "/api/v1/auth/mobile/signup",
            json=minimal_payload | {"email": f"limits-2-{uuid4().hex}@example.com"},
        )
        assert limited.status_code == 429
        assert limited.json()["error"]["code"] == "SIGNUP_LIMIT"
        assert limited.headers.get("Retry-After") == "300"

        # Sign-in counter remains independent of signup exhaustion.
        signed_in = client.post(
            "/api/v1/auth/mobile/signin",
            json={"email": email.lower(), "password": password},
        )
        assert signed_in.status_code == 200

def test_cash_settings_signup_and_versioned_updates(database):
    admin, runtime_url = database
    email = f"cash-{uuid4().hex}@example.com"
    password = token_hex(16)
    opening = {"amount_minor": "1250000", "as_of_date": "2026-11-25", "source": "Ledger"}
    reserve = {"min_reserve_minor": "500000", "effective_date": "2026-11-25", "source": "Owner"}
    signup = {
        "email": email,
        "password": password,
        "full_name": "Cash Owner",
        "business_name": "Cash Test",
        "cash_settings": {"opening_cash": opening, "reserve_policy": reserve},
    }
    with TestClient(create_app(Settings(database_url=runtime_url))) as client:
        invalid = signup | {
            "cash_settings": {"opening_cash": opening | {"as_of_date": "2026-02-30"}}
        }
        assert client.post("/api/v1/auth/mobile/signup", json=invalid).status_code == 422
        created = client.post("/api/v1/auth/mobile/signup", json=signup)
        assert created.status_code == 201, created.text
        business = created.json()["memberships"][0]["business_id"]
        path = f"/api/v1/businesses/{business}/cash-settings"
        credentials = {"email": email, "password": password}
        token = client.post("/api/v1/auth/mobile/signin", json=credentials).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        assert client.get(path).status_code == 401
        current = client.get(path, headers=headers).json()
        assert current["opening_cash"] == opening
        assert current["reserve_policy"] == reserve
        revision = current["financial_revision"]
        assert current["records_coverage"]["complete_through"] is None
        forecast_path = path.replace("cash-settings", "cash-forecast")
        assert client.get(forecast_path).status_code == 401
        assert client.get(forecast_path, headers=headers, params={"days": 0}).status_code == 422
        assert client.get(forecast_path, headers=headers, params={"days": 367}).status_code == 422
        forecast_response = client.get(forecast_path, headers=headers)
        assert forecast_response.status_code == 200, forecast_response.text
        forecast = forecast_response.json()
        assert forecast["financial_revision"] == revision
        assert forecast["status"] == "calculated"
        assert forecast["outlook"] == "no_breach_in_recorded_data"
        assert forecast["as_of"] == "2026-11-25"
        assert [s["label"] for s in forecast["scenarios"]] == ["Normal", "Downside", "Severe"]
        assert len(forecast["scenarios"][0]["days"]) == 30
        assert forecast["scenarios"][0]["days"][0]["closing_minor"] == "1250000"
        for days in (1, 366):
            response = client.get(forecast_path, headers=headers, params={"days": days})
            assert response.status_code == 200, response.text
            assert len(response.json()["scenarios"][0]["days"]) == days
        coverage = {"records_coverage": {"complete_through": "2027-01-27"}}
        saved_coverage = client.patch(path, headers=headers, json={
            "expected_financial_revision": revision, **coverage,
        })
        assert saved_coverage.status_code == 200, saved_coverage.text
        current = saved_coverage.json()
        assert current["records_coverage"]["complete_through"] == "2027-01-27"
        assert current["records_coverage"]["recorded_by"]
        assert current["records_coverage"]["recorded_at"]
        assert current["financial_revision"] == revision + 1
        revision = current["financial_revision"]
        identical = client.patch(path, headers=headers, json={
            "expected_financial_revision": revision, **coverage,
        })
        assert identical.json() == current

        unchanged = {"expected_financial_revision": revision, "opening_cash": opening}
        repeated = client.patch(path, headers=headers, json=unchanged)
        assert repeated.status_code == 200, repeated.text
        assert repeated.json() == current

        for invalid_reserve in (
            reserve | {"min_reserve_minor": 0},
            reserve | {"min_reserve_minor": "-1"},
            reserve | {"source": " "},
            reserve | {"effective_date": "20261125"},
        ):
            assert client.patch(path, headers=headers, json={
                "expected_financial_revision": revision, "reserve_policy": invalid_reserve,
            }).status_code == 422
        updated_reserve = reserve | {"min_reserve_minor": "0", "source": "Revised policy"}
        updated_opening = opening | {"amount_minor": "1500000"}
        update = unchanged | {"opening_cash": updated_opening, "reserve_policy": updated_reserve}
        saved = client.patch(path, headers=headers, json=update)
        assert saved.status_code == 200, saved.text
        assert saved.json()["opening_cash"] == updated_opening
        assert saved.json()["reserve_policy"] == updated_reserve
        assert saved.json()["financial_revision"] > revision
        assert client.patch(path, headers=headers, json=update).status_code == 409
        assert client.get(path, headers=headers).json() == saved.json()
        assert saved.json()["records_coverage"] == current["records_coverage"]
        clear_coverage = {
            "expected_financial_revision": saved.json()["financial_revision"],
            "records_coverage": {"complete_through": None},
        }
        with admin.begin() as db:
            db.execute(text("""
                UPDATE mobile.membership SET role = 'risk_officer' WHERE business_id = :business
            """), {"business": business})
        unauthorized = client.patch(path, headers=headers, json=clear_coverage | {
            "reserve_policy": reserve,
        })
        assert unauthorized.status_code == 403
        assert client.get(path, headers=headers).json() == saved.json()
        with admin.begin() as db:
            db.execute(text("""
                UPDATE mobile.membership SET role = 'owner' WHERE business_id = :business
            """), {"business": business})
        cleared = client.patch(path, headers=headers, json=clear_coverage)
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["records_coverage"]["complete_through"] is None
        assert cleared.json()["financial_revision"] == saved.json()["financial_revision"] + 1
        assert cleared.json()["records_coverage"]["recorded_by"] == current["records_coverage"][
            "recorded_by"
        ]
        assert client.get(
            f"/api/v1/businesses/{uuid4()}/cash-settings", headers=headers,
        ).status_code == 403

        with admin.begin() as db:
            policies = db.execute(text("""
                SELECT revision, min_reserve_minor, is_active
                FROM mobile.reserve_policy WHERE business_id = :business ORDER BY revision
            """), {"business": business}).all()
            assert policies == [(1, 500000, False), (2, 0, True)]
            coverage_audit = db.execute(text("""
                SELECT actor_id, payload FROM mobile.audit_log
                WHERE business_id = :business AND action = 'records_coverage_changed'
                ORDER BY created_at
            """), {"business": business}).all()
            actor = UUID(current["records_coverage"]["recorded_by"])
            assert coverage_audit == [
                (actor, {"old_complete_through": None, "new_complete_through": "2027-01-27"}),
                (actor, {"old_complete_through": "2027-01-27", "new_complete_through": None}),
            ]
            db.execute(text("""
                UPDATE mobile.membership SET role = 'viewer' WHERE business_id = :business
            """), {"business": business})
        assert client.get(path, headers=headers).status_code == 200
        assert client.patch(path, headers=headers, json=update).status_code == 403


def _acceptance_terms(*, multi_flow=False):
    costs = [
        {
            "id": "supplier",
            "kind": "supplier_payment",
            "amount_minor": "80000000",
            "date": "2026-12-03",
        }
    ]
    payment = {"remaining_date": "2027-01-09"}
    if multi_flow:
        costs.extend(
            [
                {
                    "id": "freight",
                    "kind": "freight",
                    "amount_minor": "1000000",
                    "date": "2026-12-03",
                },
                {"id": "labour", "kind": "labour", "amount_minor": "0", "date": "2026-12-04"},
            ]
        )
        payment.update(advance_bps=1000, advance_date="2026-11-27")
    return {"payment_terms": payment, "costs": costs}


def test_accept_order_records_flows_once_and_invalidates_competing_review(database, provisioned):
    admin, _ = database
    setup = _setup_evaluated_order(
        admin,
        provisioned,
        opening_cash=400_000_000,
        explicit_terms=_acceptance_terms(multi_flow=True),
    )
    client = setup["client"]
    headers = setup["owner_headers"]
    evaluation = setup["evaluation"]
    assert evaluation["summary"]["current_plan"]["eligible_to_accept"], evaluation["summary"]
    assert evaluation["decision"] == "accept_as_is"
    assert evaluation["risk_level"] == "safe"
    orders = f"/api/v1/businesses/{setup['business']}/orders"
    order_path = f"{orders}/{setup['order']['id']}"
    next_order = post_draft(
        client,
        orders,
        headers,
        {
            "public_ref": "PO-NEXT",
            "customer_id": str(setup["data"]["customer"]),
            "order_date": "2026-11-26",
            "delivery_date": "2026-12-11",
            "payment_days": 50,
            "order_value_minor": "1000000",
        },
    )
    assert next_order.status_code == 201, next_order.text
    next_order = next_order.json()
    review_path = f"{orders}/{next_order['id']}/review"
    base = orders.removesuffix("/orders")
    _, _, previous_id = _confirm_and_evaluate_order(client, headers, base, next_order["id"])
    before = client.get(review_path, headers=headers).json()
    body = {"evaluation_id": evaluation["id"]}
    command = {"Idempotency-Key": str(uuid4())}
    assert (
        client.post(
            f"{order_path}/accept", headers=setup["viewer_headers"] | command, json=body
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"{order_path}/accept", headers=headers | command, json={"evaluation_id": str(uuid4())}
        ).status_code
        == 409
    )

    def accept(key):
        return client.post(f"{order_path}/accept", headers=headers | key, json=body)

    def fail_acceptance_audit(_conn, _cursor, statement, *_args):
        if "INSERT INTO mobile.audit_log" in statement and "'accept_order'" in statement:
            raise RuntimeError("Injected acceptance audit failure")

    event.listen(Engine, "before_cursor_execute", fail_acceptance_audit)
    try:
        with pytest.raises(RuntimeError, match="Injected acceptance audit failure"):
            accept(command)
    finally:
        event.remove(Engine, "before_cursor_execute", fail_acceptance_audit)
    assert client.get(order_path, headers=headers).json()["status"] == "confirmed"
    assert client.get(review_path, headers=headers).json() == before
    with admin.connect() as db:
        assert (
            db.execute(
                text("SELECT count(*) FROM mobile.order_acceptance WHERE order_id = :order"),
                {"order": setup["order"]["id"]},
            ).scalar_one()
            == 0
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(accept, [command, {"Idempotency-Key": str(uuid4())}])
    assert first.status_code == second.status_code == 200, (first.text, second.text)
    assert first.json() == second.json() == accept(command).json()
    assert client.get(order_path, headers=headers).json()["status"] == "accepted"
    with admin.connect() as db:
        assert (
            db.execute(
                text("""
            SELECT count(*) FROM mobile.audit_log
            WHERE order_id = :order_id AND action = 'accept_order'
            """),
                {"order_id": setup["order"]["id"]},
            ).scalar_one()
            == 1
        )
    after = client.get(review_path, headers=headers).json()
    assert after["financial_revision"] > before["financial_revision"]
    previous = client.get(f"{base}/evaluations/{previous_id}", headers=headers)
    assert previous.status_code == 200, previous.text
    assert previous.json()["is_stale"] is True
    flows = [ob for ob in after["obligations"] if ob["source"] == "Accepted order"]
    assert sorted((ob["direction"], ob["amount_minor"], ob["event_date"]) for ob in flows) == [
        ("in", "180000000", "2027-01-09"),
        ("in", "20000000", "2026-11-27"),
        ("out", "1000000", "2026-12-03"),
        ("out", "80000000", "2026-12-03"),
    ]
    snap = client.post(
        f"{review_path.removesuffix('/review')}/confirm",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": after["version"],
            "expected_input_version": after["input_version"],
            "expected_financial_revision": after["financial_revision"],
            "snapshot_hash": after["snapshot_hash"],
            "acknowledged_warning_codes": [
                f["code"] for f in after["findings"] if not f["blocking"]
            ],
        },
    )
    assert snap.status_code == 200, snap.text
    next_path = review_path.removesuffix("/review")
    review = client.get(review_path, headers=headers).json()
    response = client.post(
        f"{next_path}/evaluations",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={
            "snapshot_id": snap.json()["snapshot_id"],
            "expected_version": review["version"],
            "expected_input_version": review["input_version"],
            "expected_financial_revision": review["financial_revision"],
        },
    )
    assert response.status_code == 202, response.text
    result_id = response.json()["evaluation_id"]
    assert result_id is not None, response.text
    series = client.get(
        f"/api/v1/businesses/{setup['business']}/evaluations/{result_id}/series",
        params={"option_key": "accept_as_is", "scenario": "base"},
        headers=headers,
    )
    assert series.status_code == 200, series.text
    baseline = {point["date"]: point["baseline_close_minor"] for point in series.json()["points"]}
    assert baseline["2026-12-03"] == "294000000"
    assert baseline["2027-01-09"] == "474000000"

    def post(path, payload):
        return client.post(path, headers=headers | {"Idempotency-Key": str(uuid4())}, json=payload)

    def accepted_obligations():
        response = client.get(f"{base}/obligations", headers=headers)
        assert response.status_code == 200, response.text
        return [row for row in response.json() if row["accepted_order_id"] == setup["order"]["id"]]

    original = {row["original_amount_minor"]: row for row in accepted_obligations()}
    advance = original["20000000"]
    settled = post(
        f"{base}/obligations/{advance['id']}/settlements",
        {"amount_minor": "5000000", "effective_date": "2026-11-25", "reference": "Deposit"},
    )
    assert settled.status_code == 201, settled.text
    freight = original["1000000"]
    corrected = post(
        f"{base}/cash-obligations/{freight['id']}/corrections",
        {
            "direction": "out",
            "amount_minor": "900000",
            "due_date": "2026-12-03",
            "description": "Freight",
            "source": "Signed amendment",
            "reason": "Amended freight",
        },
    )
    assert corrected.status_code == 201, corrected.text
    replacement_id = corrected.json()["id"]
    freight_line_id = next(
        row["id"]
        for row in evaluation["summary"]["current_plan"]["cash_schedule"]
        if row["source_id"] == "freight"
    )
    with admin.connect() as db:
        assert db.execute(
            text("""
                SELECT original.accepted_schedule_line_id, replacement.accepted_schedule_line_id
                FROM mobile.obligation AS original
                JOIN mobile.obligation AS replacement
                  ON replacement.corrects_obligation_id = original.id
                WHERE replacement.id = :replacement
            """),
            {"replacement": replacement_id},
        ).one() == (freight_line_id, freight_line_id)

    review = client.get(f"{order_path}/review", headers=headers).json()
    cancelled = post(
        f"{order_path}/cancellations",
        {
            "expected_version": review["version"],
            "expected_financial_revision": review["financial_revision"],
            "cancellation_date": "2026-11-25",
            "evidence": "Customer cancelled before delivery",
            "cost_statuses": [
                {"obligation_id": replacement_id, "status": "avoided"},
                {"obligation_id": original["80000000"]["id"], "status": "committed"},
            ],
        },
    )
    assert cancelled.status_code == 201, cancelled.text
    remaining = {row["id"]: row for row in accepted_obligations()}
    assert remaining[advance["id"]]["settled_minor"] == "5000000"
    assert remaining[advance["id"]]["remaining_minor"] == "0"
    assert remaining[original["180000000"]["id"]]["remaining_minor"] == "0"
    assert remaining[replacement_id]["status"] == "avoided"
    assert remaining[original["80000000"]["id"]]["remaining_minor"] == "80000000"
    assert accept(command).json() == first.json()


def test_settlement_partial_full_concurrency_and_isolation(
    database, provisioned, business_calendar
):
    admin, _ = database
    setup = _setup_evaluated_order(
        admin,
        provisioned,
        opening_cash=400_000_000,
        explicit_terms=_acceptance_terms(),
    )
    client = setup["client"]
    headers = setup["owner_headers"]
    business = setup["business"]
    order_id = setup["order"]["id"]
    evaluation = setup["evaluation"]

    # Accept the order to create scheduled receivable (200_000_000 on 2027-01-09)
    # and supplier payable (80_000_000 on 2026-12-03).
    accepted = client.post(
        f"/api/v1/businesses/{business}/orders/{order_id}/accept",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": evaluation["id"]},
    )
    assert accepted.status_code == 200, accepted.text

    obligations_path = f"/api/v1/businesses/{business}/obligations"
    postings_path = f"/api/v1/businesses/{business}/cash-postings"
    ob_resp = client.get(obligations_path, headers=headers)
    assert ob_resp.status_code == 200, ob_resp.text
    accepted_obs = [ob for ob in ob_resp.json() if ob["accepted_order_id"] == order_id]
    assert len(accepted_obs) == 2
    receivable = next(ob for ob in accepted_obs if ob["direction"] == "in")
    assert receivable["original_amount_minor"] == "200000000"
    assert receivable["settled_minor"] == "0"
    assert receivable["remaining_minor"] == "200000000"
    assert receivable["due_date"] == "2027-01-09"
    assert receivable["status"] == "open"

    settle_path = f"{obligations_path}/{receivable['id']}/settlements"
    business_calendar(date(2026, 11, 29))
    partial_body = {
        "amount_minor": "50000000",
        "effective_date": "2026-11-28",
        "reference": "BKASH-001",
    }

    # Unauthorized roles cannot record settlements
    assert (
        client.post(
            settle_path,
            headers=setup["viewer_headers"] | {"Idempotency-Key": str(uuid4())},
            json=partial_body,
        ).status_code
        == 403
    )
    with admin.begin() as db:
        db.execute(
            text(
                "UPDATE mobile.membership SET role = 'commercial_lead' "
                "WHERE business_id = :business AND role = 'viewer'"
            ),
            {"business": business},
        )
    assert (
        client.post(
            settle_path,
            headers=setup["viewer_headers"] | {"Idempotency-Key": str(uuid4())},
            json=partial_body,
        ).status_code
        == 403
    )

    # Cross-business isolation via a second signed-up owner
    other_email = f"other-{uuid4().hex}@example.com"
    other_password = "other-password-123"
    other_signup = client.post(
        "/api/v1/auth/mobile/signup",
        json={
            "email": other_email,
            "password": other_password,
            "full_name": "Other Owner",
            "business_name": "Other Biz",
            "currency": "BDT",
            "timezone": "Asia/Dhaka",
        },
    )
    assert other_signup.status_code == 201, other_signup.text
    other_signin = client.post(
        "/api/v1/auth/mobile/signin",
        json={"email": other_email, "password": other_password},
    )
    assert other_signin.status_code == 200, other_signin.text
    other_data = other_signin.json()
    other_biz = other_data["session"]["memberships"][0]["business_id"]
    other_headers = {"Authorization": f"Bearer {other_data['token']}"}
    assert (
        client.post(
            settle_path,
            headers=other_headers | {"Idempotency-Key": str(uuid4())},
            json=partial_body,
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/businesses/{other_biz}/obligations/{receivable['id']}/settlements",
            headers=other_headers | {"Idempotency-Key": str(uuid4())},
            json=partial_body,
        ).status_code
        == 404
    )

    # Partial settlement + exact idempotent retry + conflict
    key1 = str(uuid4())
    first = client.post(settle_path, headers=headers | {"Idempotency-Key": key1}, json=partial_body)
    assert first.status_code == 201, first.text
    first_json = first.json()
    assert first_json["obligation"]["settled_minor"] == "50000000"
    assert first_json["obligation"]["remaining_minor"] == "150000000"
    assert first_json["obligation"]["due_date"] == "2027-01-09"
    assert first_json["obligation"]["status"] == "partial"
    assert first_json["cash_posting"]["kind"] == "settlement"
    assert first_json["cash_posting"]["direction"] == "in"
    assert first_json["cash_posting"]["amount_minor"] == "50000000"

    retry = client.post(settle_path, headers=headers | {"Idempotency-Key": key1}, json=partial_body)
    assert retry.status_code == 201, retry.text
    assert retry.json() == first_json

    conflict = client.post(
        settle_path,
        headers=headers | {"Idempotency-Key": key1},
        json=partial_body | {"amount_minor": "50000001"},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    # Over-allocation rejected
    over = client.post(
        settle_path,
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={"amount_minor": "160000000", "effective_date": "2026-11-29"},
    )
    assert over.status_code == 409
    assert over.json()["error"]["code"] == "OVER_ALLOCATION"

    # Concurrent allocations: 100M + 100M against 150M remaining -> one 201, one 409
    def do_settle(amt):
        return client.post(
            settle_path,
            headers=headers | {"Idempotency-Key": str(uuid4())},
            json={"amount_minor": amt, "effective_date": "2026-11-29"},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        r1, r2 = pool.map(do_settle, ["100000000", "100000000"])
    statuses = sorted([r1.status_code, r2.status_code])
    assert statuses == [201, 409], (r1.text, r2.text)

    # Final 50M settles the obligation completely
    final = do_settle("50000000")
    assert final.status_code == 201, final.text
    assert final.json()["obligation"]["remaining_minor"] == "0"
    assert final.json()["obligation"]["status"] == "settled"

    # Readback via GET /obligations and GET /cash-postings
    all_obs = client.get(obligations_path, headers=headers).json()
    reloaded = next(ob for ob in all_obs if ob["id"] == receivable["id"])
    assert reloaded["remaining_minor"] == "0"
    assert reloaded["due_date"] == "2027-01-09"
    assert len(reloaded["settlements"]) == 3

    postings = client.get(postings_path, headers=headers).json()
    assert len(postings) == 3


def test_settlement_correction_unallocated_and_forecast_revision(
    database, provisioned, business_calendar
):
    admin, _ = database
    setup = _setup_evaluated_order(
        admin,
        provisioned,
        opening_cash=400_000_000,
        explicit_terms=_acceptance_terms(),
    )
    client = setup["client"]
    headers = setup["owner_headers"]
    business = setup["business"]
    order_id = setup["order"]["id"]
    evaluation = setup["evaluation"]

    # Accept the order -> receivable 200M on 2027-01-09, payable 80M on 2026-12-03
    accepted = client.post(
        f"/api/v1/businesses/{business}/orders/{order_id}/accept",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": evaluation["id"]},
    )
    assert accepted.status_code == 200, accepted.text

    # Create a second draft order, confirm it, and evaluate it so we can verify
    # that settlements / postings invalidate prior reviews and evaluations.
    orders_path = f"/api/v1/businesses/{business}/orders"
    second_order = post_draft(
        client,
        orders_path,
        headers,
        {
            "public_ref": "PO-FORECAST",
            "customer_id": str(setup["data"]["customer"]),
            "order_date": "2026-11-26",
            "delivery_date": "2026-12-11",
            "payment_days": 50,
            "order_value_minor": "1000000",
        },
    ).json()
    review_before = client.get(f"{orders_path}/{second_order['id']}/review", headers=headers).json()
    rev_before = review_before["financial_revision"]
    snap_before = client.post(
        f"{orders_path}/{second_order['id']}/confirm",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": review_before["version"],
            "expected_input_version": review_before["input_version"],
            "expected_financial_revision": rev_before,
            "snapshot_hash": review_before["snapshot_hash"],
            "acknowledged_warning_codes": [
                f["code"] for f in review_before["findings"] if not f["blocking"]
            ],
        },
    )
    assert snap_before.status_code == 200, snap_before.text

    business_calendar(date(2026, 11, 30))
    # Record partial settlement of 50M on 2026-11-28 against the 200M receivable
    obligations = client.get(f"/api/v1/businesses/{business}/obligations", headers=headers).json()
    receivable = next(
        ob for ob in obligations if ob["accepted_order_id"] == order_id and ob["direction"] == "in"
    )
    settled = client.post(
        f"/api/v1/businesses/{business}/obligations/{receivable['id']}/settlements",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={"amount_minor": "50000000", "effective_date": "2026-11-28", "reference": "CHQ-10"},
    )
    assert settled.status_code == 201, settled.text
    s1 = settled.json()["settlement"]
    p1 = settled.json()["cash_posting"]

    # Prior confirmed order draft was invalidated by financial_revision bump
    review_after_settle = client.get(
        f"{orders_path}/{second_order['id']}/review", headers=headers
    ).json()
    assert review_after_settle["financial_revision"] > rev_before
    assert review_after_settle["confirmed_snapshot"] is None
    assert review_after_settle["order"]["status"] == "draft"
    # Only the 150M remaining principal stays on 2027-01-09
    rec_in_review = next(
        ob for ob in review_after_settle["obligations"] if ob["id"] == receivable["id"]
    )
    assert rec_in_review["amount_minor"] == "150000000"
    assert rec_in_review["event_date"] == "2027-01-09"

    # Correct the settlement from 50M down to 30M with a reason
    corr_path = f"/api/v1/businesses/{business}/settlements/{s1['id']}/corrections"
    corr_body = {
        "corrected_amount_minor": "30000000",
        "effective_date": "2026-11-29",
        "reason": "Short payment after bank reconciliation",
    }
    corr_key = str(uuid4())
    corr = client.post(corr_path, headers=headers | {"Idempotency-Key": corr_key}, json=corr_body)
    assert corr.status_code == 201, corr.text
    corr_json = corr.json()
    assert corr_json["settlement"]["corrects_settlement_id"] == s1["id"]
    assert corr_json["settlement"]["delta_minor"] == "-20000000"
    assert corr_json["settlement"]["reason"] == "Short payment after bank reconciliation"
    assert corr_json["cash_posting"]["corrects_posting_id"] == p1["id"]
    assert corr_json["cash_posting"]["direction"] == "out"
    assert corr_json["cash_posting"]["amount_minor"] == "20000000"
    assert corr_json["obligation"]["settled_minor"] == "30000000"
    assert corr_json["obligation"]["remaining_minor"] == "170000000"
    assert corr_json["obligation"]["status"] == "partial"

    # Exact retry recovers the same correction
    assert (
        client.post(
            corr_path, headers=headers | {"Idempotency-Key": corr_key}, json=corr_body
        ).json()
        == corr_json
    )

    # Original posting is preserved in history
    postings = client.get(f"/api/v1/businesses/{business}/cash-postings", headers=headers).json()
    assert {p["id"] for p in postings} >= {p1["id"], corr_json["cash_posting"]["id"]}

    # Record unallocated excess cash entry (e.g. customer overpaid by 5M)
    unalloc_path = f"/api/v1/businesses/{business}/cash-postings/unallocated"
    unalloc_body = {
        "direction": "in",
        "amount_minor": "5000000",
        "effective_date": "2026-11-30",
        "reference": "EXCESS-01",
        "note": "Unallocated customer excess",
    }
    unalloc_key = str(uuid4())
    unalloc = client.post(
        unalloc_path, headers=headers | {"Idempotency-Key": unalloc_key}, json=unalloc_body
    )
    assert unalloc.status_code == 201, unalloc.text
    assert unalloc.json()["kind"] == "unallocated"
    assert unalloc.json()["amount_minor"] == "5000000"
    assert (
        client.post(
            unalloc_path, headers=headers | {"Idempotency-Key": unalloc_key}, json=unalloc_body
        ).json()
        == unalloc.json()
    )

    # Confirm and evaluate second_order:
    # Opening cash on 2026-11-25 = 400M
    # +50M (2026-11-28) -20M (2026-11-29) +5M (2026-11-30) = 435M by 2026-11-30
    # -80M payable (2026-12-03) = 355M
    # +170M remaining receivable (2027-01-09) = 525M
    review_final = client.get(f"{orders_path}/{second_order['id']}/review", headers=headers).json()
    snap_final = client.post(
        f"{orders_path}/{second_order['id']}/confirm",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": review_final["version"],
            "expected_input_version": review_final["input_version"],
            "expected_financial_revision": review_final["financial_revision"],
            "snapshot_hash": review_final["snapshot_hash"],
            "acknowledged_warning_codes": [
                f["code"] for f in review_final["findings"] if not f["blocking"]
            ],
        },
    )
    assert snap_final.status_code == 200, snap_final.text
    review_confirmed = client.get(
        f"{orders_path}/{second_order['id']}/review", headers=headers
    ).json()
    eval_resp = client.post(
        f"{orders_path}/{second_order['id']}/evaluations",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={
            "snapshot_id": snap_final.json()["snapshot_id"],
            "expected_version": review_confirmed["version"],
            "expected_input_version": review_confirmed["input_version"],
            "expected_financial_revision": review_confirmed["financial_revision"],
        },
    )
    assert eval_resp.status_code == 202, eval_resp.text
    eval_id = eval_resp.json()["evaluation_id"]
    series = client.get(
        f"/api/v1/businesses/{business}/evaluations/{eval_id}/series",
        params={"option_key": "accept_as_is", "scenario": "base"},
        headers=headers,
    )
    assert series.status_code == 200, series.text
    _assert_business_forecast_parity(
        client, headers, f"/api/v1/businesses/{business}", series.json()
    )
    baseline = {pt["date"]: pt["baseline_close_minor"] for pt in series.json()["points"]}
    # Opening cash on 2026-11-25 = 400M (minus 45M seeded baseline obligation)
    # +50M (2026-11-28) -20M (2026-11-29) +5M (2026-11-30) = 390M by 2026-11-30
    # -80M payable (2026-12-03) = 310M
    # +170M remaining receivable (2027-01-09) = 480M
    assert baseline["2026-11-30"] == "390000000"
    assert baseline["2026-12-03"] == "310000000"
    assert baseline["2027-01-09"] == "480000000"


def test_correct_and_reopen_order_preserves_history_and_blocks_stale_actions(
    database, provisioned
):
    admin, _ = database
    setup = _setup_approved_bundle(admin, provisioned)
    client = setup["client"]
    headers = setup["owner_headers"]
    business = setup["business"]
    order = setup["order"]
    order_path = f"/api/v1/businesses/{business}/orders/{order['id']}"

    # Viewer cannot reopen or correct an order.
    assert (
        client.post(
            f"{order_path}/reopen-for-review",
            headers=setup["viewer_headers"] | {"Idempotency-Key": str(uuid4())},
            json={"expected_version": setup["review"]["version"]},
        ).status_code
        == 403
    )

    # Stale expected_version fails with 409.
    assert (
        client.post(
            f"{order_path}/reopen-for-review",
            headers=headers | {"Idempotency-Key": str(uuid4())},
            json={"expected_version": setup["review"]["version"] + 99},
        ).status_code
        == 409
    )

    # Reopening an unaccepted confirmed order returns it to draft, increments version/input_version,
    # clears active snapshot/evaluation pointers, and preserves prior evidence.
    reopened = client.post(
        f"{order_path}/reopen-for-review",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={"expected_version": setup["review"]["version"]},
    )
    assert reopened.status_code == 200, reopened.text
    reopened_data = reopened.json()
    assert reopened_data["status"] == "draft"
    assert reopened_data["version"] == setup["review"]["version"] + 1
    assert reopened_data["input_version"] == setup["review"]["input_version"] + 1
    assert reopened_data["confirmed_snapshot_id"] is None
    assert reopened_data["live_evaluation_id"] is None

    # Stale evaluation cannot authorize acceptance; stale bundle/approval cannot authorize dispatch.
    assert (
        client.post(
            f"{order_path}/accept",
            headers=headers | {"Idempotency-Key": str(uuid4())},
            json={"evaluation_id": setup["evaluation"]["id"]},
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/v1/businesses/{business}/bundles/{setup['bundle']['id']}/execute",
            headers=headers | {"Idempotency-Key": str(uuid4())},
            json={
                "approval_id": setup["approval"]["id"],
                "bundle_hash": setup["bundle"]["bundle_hash"],
                "expected_version": setup["review"]["version"],
                "expected_input_version": setup["review"]["input_version"],
                "expected_financial_revision": setup["review"]["financial_revision"],
            },
        ).status_code
        == 409
    )

    # Viewer cannot PATCH an order.
    patch_body = {
        "public_ref": order["public_ref"],
        "customer_id": order["customer_id"],
        "order_date": order["order_date"],
        "delivery_date": order["delivery_date"],
        "payment_days": 30,
        "order_value_minor": "150000000",
        "supplier_cost": order["supplier_cost"],
        "expected_version": reopened_data["version"],
    }
    assert (
        client.patch(
            order_path,
            headers=setup["viewer_headers"] | {"Idempotency-Key": str(uuid4())},
            json=patch_body,
        ).status_code
        == 403
    )

    # Authorized preparer corrects the draft order.
    patched = client.patch(
        order_path,
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json=patch_body,
    )
    assert patched.status_code == 200, patched.text
    patched_data = patched.json()
    assert patched_data["status"] == "draft"
    assert patched_data["payment_days"] == 30
    assert patched_data["order_value_minor"] == "150000000"
    assert patched_data["version"] == reopened_data["version"] + 1
    assert patched_data["input_version"] == reopened_data["input_version"] + 1

    # Prior confirmation, evaluation, bundle, and approval remain in DB as historical evidence.
    with admin.connect() as db:
        assert (
            db.execute(
                text("SELECT count(*) FROM mobile.input_snapshot WHERE order_id = :id"),
                {"id": order["id"]},
            ).scalar_one()
            == 1
        )
        assert (
            db.execute(
                text("SELECT count(*) FROM mobile.evaluation WHERE order_id = :id"),
                {"id": order["id"]},
            ).scalar_one()
            == 1
        )
        assert (
            db.execute(
                text("SELECT count(*) FROM mobile.bundle_approval WHERE order_id = :id"),
                {"id": order["id"]},
            ).scalar_one()
            == 1
        )

    # Fresh review shows is_stale=True until re-confirmed, then can be confirmed & evaluated.
    review = client.get(f"{order_path}/review", headers=headers).json()
    assert review["is_stale"] is True
    assert review["confirmed_snapshot"] is None
    snap = client.post(
        f"{order_path}/confirm",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": review["version"],
            "expected_input_version": review["input_version"],
            "expected_financial_revision": review["financial_revision"],
            "snapshot_hash": review["snapshot_hash"],
            "acknowledged_warning_codes": [
                f["code"] for f in review["findings"] if not f["blocking"]
            ],
        },
    )
    assert snap.status_code == 200, snap.text

    # Direct PATCH on an unaccepted confirmed order also returns it to draft.
    confirmed_order = client.get(order_path, headers=headers).json()
    patched2 = client.patch(
        order_path,
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={**patch_body, "payment_days": 20, "expected_version": confirmed_order["version"]},
    )
    assert patched2.status_code == 200, patched2.text
    assert patched2.json()["status"] == "draft"
    assert patched2.json()["payment_days"] == 20
    assert patched2.json()["confirmed_snapshot_id"] is None

    # Update opening cash to 400_000_000 so the corrected order is safe, confirm, evaluate, accept.
    settings = client.get(f"/api/v1/businesses/{business}/cash-settings", headers=headers).json()
    assert (
        client.patch(
            f"/api/v1/businesses/{business}/cash-settings",
            headers=headers,
            json={
                "expected_financial_revision": settings["financial_revision"],
                "opening_cash": {
                    "amount_minor": "400000000",
                    "as_of_date": settings["opening_cash"]["as_of_date"],
                    "source": settings["opening_cash"]["source"],
                },
            },
        ).status_code
        == 200
    )
    review2 = client.get(f"{order_path}/review", headers=headers).json()
    snap2 = client.post(
        f"{order_path}/confirm",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": review2["version"],
            "expected_input_version": review2["input_version"],
            "expected_financial_revision": review2["financial_revision"],
            "snapshot_hash": review2["snapshot_hash"],
            "acknowledged_warning_codes": [
                f["code"] for f in review2["findings"] if not f["blocking"]
            ],
        },
    ).json()
    op = client.post(
        f"{order_path}/evaluations",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={
            "snapshot_id": snap2["snapshot_id"],
            "expected_version": snap2["order_version"] + 1,
            "expected_input_version": snap2["input_version"],
            "expected_financial_revision": snap2["financial_revision"],
        },
    ).json()
    legacy_accept = client.post(
        f"{order_path}/accept",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": op["evaluation_id"]},
    )
    assert legacy_accept.status_code == 409, legacy_accept.text
    assert legacy_accept.json()["error"]["code"] == "STALE_EVALUATION"
    updated_order = client.get(order_path, headers=headers).json()
    explicit_patch = {
        key: value for key, value in patch_body.items()
        if key not in ("payment_days", "supplier_cost")
    }
    updated = client.patch(
        order_path,
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json=explicit_patch | _acceptance_terms() | {"expected_version": updated_order["version"]},
    )
    assert updated.status_code == 200, updated.text
    base = f"/api/v1/businesses/{business}"
    _, _, explicit_id = _confirm_and_evaluate_order(client, headers, base, order["id"])
    accepted = client.post(
        f"{order_path}/accept",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": explicit_id},
    )
    assert accepted.status_code == 200, accepted.text

    # Accepted order cannot be corrected or reopened.
    accepted_order = client.get(order_path, headers=headers).json()
    assert (
        client.patch(
            order_path,
            headers=headers | {"Idempotency-Key": str(uuid4())},
            json={**patch_body, "expected_version": accepted_order["version"]},
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"{order_path}/reopen-for-review",
            headers=headers | {"Idempotency-Key": str(uuid4())},
            json={"expected_version": accepted_order["version"]},
        ).status_code
        == 409
    )


def test_cheque_pending_clear_reversal_and_retries(database, provisioned, business_calendar):
    admin, _ = database
    setup = _setup_evaluated_order(
        admin,
        provisioned,
        opening_cash=400_000_000,
        explicit_terms=_acceptance_terms(),
    )
    client = setup["client"]
    headers = setup["owner_headers"]
    root = f"/api/v1/businesses/{setup['business']}"
    order_id = setup["order"]["id"]

    def post(path, body, key=None):
        return client.post(
            root + path, headers=headers | {"Idempotency-Key": str(key or uuid4())}, json=body
        )

    assert (
        post(f"/orders/{order_id}/accept", {"evaluation_id": setup["evaluation"]["id"]}).status_code
        == 200
    )
    business_calendar(date(2026, 12, 3))
    obligations = client.get(root + "/obligations", headers=headers).json()
    receivable = next(
        o for o in obligations if o["accepted_order_id"] == order_id and o["direction"] == "in"
    )
    received = {"amount_minor": "200000000", "effective_date": "2026-11-28", "reference": "C1"}
    cheque = post(f"/obligations/{receivable['id']}/cheques", received)
    assert cheque.status_code == 201, cheque.text
    path = f"/cheques/{cheque.json()['id']}/transitions"
    assert post(path, {"status": "cleared", "effective_date": "2026-11-29"}).status_code == 409
    assert post(path, {"status": "deposited", "effective_date": "2026-11-29"}).status_code == 201
    assert client.get(root + "/cash-postings", headers=headers).json() == []

    # Replacement allocates first. Cheque clearance preserves the excess as actual cash.
    replacement = post(
        f"/obligations/{receivable['id']}/settlements",
        {
            "amount_minor": "150000000",
            "effective_date": "2026-11-30",
        },
    )
    assert replacement.status_code == 201, replacement.text
    clear = {"status": "cleared", "effective_date": "2026-12-01"}
    barrier = Barrier(2)

    def clear_concurrently():
        barrier.wait(timeout=10)
        key = uuid4()
        return key, post(path, clear, key)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: clear_concurrently(), range(2)))
    assert sorted(response.status_code for _, response in results) == [201, 409]
    key, confirmed = next((k, r) for k, r in results if r.status_code == 201)
    transition = confirmed.json()["history"][-1]
    assert transition["allocated_minor"] == "50000000"
    assert transition["reconciliation_minor"] == "150000000"
    assert post(path, clear, key).json() == confirmed.json()

    replacement_path = f"/cheques/{cheque.json()['id']}/replacement-payments"
    replacement_body = {"amount_minor": "6000000", "effective_date": "2026-12-01"}
    replacement_key = uuid4()
    extra = post(replacement_path, replacement_body, replacement_key)
    assert extra.status_code == 201, extra.text
    assert extra.json()["settlement"] is None
    assert extra.json()["reconciliation_minor"] == "6000000"
    assert post(replacement_path, replacement_body, replacement_key).json() == extra.json()

    returned = {
        "status": "dishonoured",
        "effective_date": "2026-12-02",
        "reference": "bank debit",
        "fee": {
            "amount_minor": "50000",
            "effective_date": "2026-12-03",
            "reference": "bank fee",
        },
    }
    reverse_key = uuid4()
    reversed_cheque = post(path, returned, reverse_key)
    assert reversed_cheque.status_code == 201, reversed_cheque.text
    assert post(path, returned, reverse_key).json() == reversed_cheque.json()
    assert client.get(root + "/cheques", headers=headers).json() == [reversed_cheque.json()]
    postings = client.get(root + "/cash-postings", headers=headers).json()
    assert [(p["direction"], p["amount_minor"]) for p in postings] == [
        ("out", "50000"),
        ("out", "200000000"),
        ("in", "6000000"),
        ("in", "200000000"),
        ("in", "150000000"),
    ]
    obligations = client.get(root + "/obligations", headers=headers).json()
    assert (
        next(o for o in obligations if o["id"] == receivable["id"])["remaining_minor"] == "50000000"
    )


def test_preclear_dishonour_matches_en07_d1_baseline(database, provisioned, business_calendar):
    business_calendar(date(2026, 12, 9))
    admin, _ = database
    client, data = provisioned
    headers = signin(client, data)
    root = f"/api/v1/businesses/{data['business']}"
    receivable = uuid4()
    with admin.begin() as db:
        db.execute(
            text("""
                UPDATE mobile.business SET opening_cash_minor = 80000000,
                    opening_cash_date = DATE '2026-12-01', opening_cash_source = 'D1 ledger'
                WHERE id = :business
            """),
            {"business": data["business"]},
        )
        db.execute(
            text("""
                INSERT INTO mobile.reserve_policy
                    (id, business_id, revision, min_reserve_minor, effective_date, source)
                VALUES (:id, :business, 1, 10000000, DATE '2026-12-01', 'D1 reserve')
            """),
            {"business": data["business"], "id": uuid4()},
        )
        db.execute(
            text("""
                INSERT INTO mobile.obligation
                    (id, business_id, revision, direction, amount_minor,
                     event_date, description, source)
                VALUES (:payroll, :business, 1, 'out', 20000000, DATE '2026-12-10',
                        'Payroll', 'D1 payroll'),
                       (:receivable, :business, 1, 'in', 15000000, DATE '2026-12-20',
                        'Expected cheque', 'D1 receivable')
            """),
            {"business": data["business"], "payroll": uuid4(), "receivable": receivable},
        )

    def post(path, body, request_headers=headers):
        return client.post(
            root + path,
            headers=request_headers | {"Idempotency-Key": str(uuid4())},
            json=body,
        )

    received = {
        "amount_minor": "15000000", "effective_date": "2026-12-09", "reference": "D1",
    }
    record_path = f"/obligations/{receivable}/cheques"
    assert post(record_path, received, signin(client, data, viewer=True)).status_code == 403
    cheque = post(record_path, received)
    assert cheque.status_code == 201, cheque.text
    order = post("/orders", {
        "public_ref": "D1-APP",
        "customer_id": str(data["customer"]),
        "order_date": "2026-12-01",
        "delivery_date": "2026-12-15",
        "payment_days": 45,
        "order_value_minor": "60000000",
        "supplier_cost": {"amount_minor": "40000000", "event_date": "2026-12-12"},
    })
    assert order.status_code == 201, order.text
    order_path = f"/orders/{order.json()['id']}"
    review_before = client.get(root + order_path + "/review", headers=headers).json()

    business_calendar(date(2026, 12, 20))
    returned = post(f"/cheques/{cheque.json()['id']}/transitions", {
        "status": "dishonoured",
        "effective_date": "2026-12-20",
        "fee": {
            "amount_minor": "50000", "effective_date": "2026-12-20", "reference": "D1 statement",
        },
    })
    assert returned.status_code == 201, returned.text
    obligations = client.get(root + "/obligations", headers=headers).json()
    unpaid = next(ob for ob in obligations if ob["id"] == str(receivable))
    assert unpaid["remaining_minor"] == "15000000"
    history = client.get(root + "/cash-postings", headers=headers).json()
    assert [(p["direction"], p["amount_minor"]) for p in history] == [("out", "50000")]

    review = client.get(root + order_path + "/review", headers=headers).json()
    assert review["financial_revision"] > review_before["financial_revision"]
    confirmed = post(order_path + "/confirm", {
        "expected_version": review["version"],
        "expected_input_version": review["input_version"],
        "expected_financial_revision": review["financial_revision"],
        "snapshot_hash": review["snapshot_hash"],
        "acknowledged_warning_codes": [f["code"] for f in review["findings"] if not f["blocking"]],
    })
    assert confirmed.status_code == 200, confirmed.text
    confirmed_review = client.get(root + order_path + "/review", headers=headers).json()
    evaluated = post(order_path + "/evaluations", {
        "snapshot_id": confirmed.json()["snapshot_id"],
        "expected_version": confirmed_review["version"],
        "expected_input_version": review["input_version"],
        "expected_financial_revision": review["financial_revision"],
    })
    assert evaluated.status_code == 202, evaluated.text
    payload = evaluated.json()
    assert payload["evaluation_id"] is not None, payload
    result = client.get(root + f"/evaluations/{payload['evaluation_id']}", headers=headers).json()
    assert result["baseline"][0]["lowest_balance_minor"] == "59950000"


def test_standalone_cash_expected_revision_and_history(database, provisioned, business_calendar):
    admin, _ = database
    setup = _setup_evaluated_order(admin, provisioned, opening_cash=400_000_000)
    client, data = provisioned
    owner = setup["owner_headers"]
    viewer = signin(client, data, viewer=True)
    base = f"/api/v1/businesses/{data['business']}"
    path = f"{base}/cash-obligations"
    review_path = f"{base}/orders/{setup['order']['id']}/review"
    before = client.get(review_path, headers=owner).json()
    original = {
        "direction": "in",
        "amount_minor": "525000",
        "due_date": "2026-12-07",
        "description": "Rent reimbursement",
        "source": "Lease addendum",
    }
    key = {"Idempotency-Key": str(uuid4())}
    assert client.post(path, headers=viewer | key, json=original).status_code == 403
    assert (
        client.post(
            f"/api/v1/businesses/{data['other']}/cash-obligations",
            headers=owner | key,
            json=original,
        ).status_code
        == 403
    )

    assert (
        client.post(path, headers=owner | key, json=original | {"due_date": "9999-12-31"})
        .status_code
        == 422
    )
    start = Barrier(2)

    def create_obligation():
        start.wait(timeout=5)
        return client.post(path, headers=owner | key, json=original)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = [pool.submit(create_obligation) for _ in range(2)]
        created, replay = first.result(), second.result()
    assert created.status_code == replay.status_code == 201
    entry = created.json()
    assert replay.json() == entry
    assert client.post(path, headers=owner | key, json=original).json() == entry
    assert (
        client.post(
            path, headers=owner | key, json=original | {"amount_minor": "525001"}
        ).status_code
        == 409
    )
    review = client.get(review_path, headers=owner).json()
    assert review["financial_revision"] == before["financial_revision"] + 1
    assert review["confirmed_snapshot"] is None
    assert (
        next(ob for ob in review["obligations"] if ob["id"] == entry["id"])["certainty"]
        == "expected"
    )

    replacement = original | {
        "amount_minor": "425000",
        "due_date": "2026-12-09",
        "reason": "Amended lease",
    }
    correction_path = f"{path}/{entry['id']}/corrections"
    with admin.begin() as db:
        db.execute(
            text("""
                UPDATE mobile.membership SET role = 'risk_officer'
                WHERE business_id = :business AND role = 'viewer'
            """),
            {"business": data["business"]},
        )
    correction_key = {"Idempotency-Key": str(uuid4())}
    corrected = client.post(correction_path, headers=viewer | correction_key, json=replacement)
    assert corrected.status_code == 201, corrected.text
    newer = corrected.json()
    assert newer["corrects_obligation_id"] == entry["id"]
    assert newer["correction_reason"] == replacement["reason"]
    assert (
        client.post(correction_path, headers=viewer | correction_key, json=replacement).json()
        == newer
    )
    assert (
        client.post(
            correction_path,
            headers=owner | {"Idempotency-Key": str(uuid4())},
            json=replacement,
        ).status_code
        == 409
    )
    history = {item["id"]: item for item in client.get(path, headers=viewer).json()}
    assert history[entry["id"]]["superseded_by_id"] == newer["id"]
    assert history[entry["id"]]["amount_minor"] == original["amount_minor"]
    assert history[newer["id"]]["superseded_by_id"] is None
    review = client.get(review_path, headers=owner).json()
    obligations = {ob["id"]: ob for ob in review["obligations"]}
    assert entry["id"] not in obligations
    assert obligations[newer["id"]]["amount_minor"] == "425000"
    assert obligations[newer["id"]]["event_date"] == "2026-12-09"
    assert review["financial_revision"] == before["financial_revision"] + 2

    business_calendar(date(2026, 12, 10))
    settle = {"amount_minor": "1", "effective_date": "2026-12-10"}
    assert client.post(
        f"{base}/obligations/{entry['id']}/settlements",
        headers=owner | {"Idempotency-Key": str(uuid4())}, json=settle,
    ).status_code == 404
    assert client.post(
        f"{base}/obligations/{newer['id']}/settlements",
        headers=owner | {"Idempotency-Key": str(uuid4())}, json=settle,
    ).status_code == 201
    assert client.post(
        f"{path}/{newer['id']}/corrections",
        headers=owner | {"Idempotency-Key": str(uuid4())}, json=replacement,
    ).json()["error"]["code"] == "OBLIGATION_CORRECTION_CONFLICT"


def test_cash_obligation_registers_are_cursor_paged(database, provisioned, business_calendar):
    admin, _ = database
    business_calendar(date(2026, 12, 5))
    setup = _setup_evaluated_order(admin, provisioned, opening_cash=400_000_000)
    client, data = provisioned
    headers = setup["owner_headers"]
    root = f"/api/v1/businesses/{data['business']}"
    created_ids = []
    for index in range(27):
        response = client.post(
            root + "/cash-obligations",
            headers=headers | {"Idempotency-Key": str(uuid4())},
            json={
                "direction": "out",
                "amount_minor": str(10_000 + index),
                "due_date": "2026-12-12",
                "description": f"Test payable {index:02}",
                "source": "Pagination test",
            },
        )
        assert response.status_code == 201, response.text
        created_ids.append(response.json()["id"])

    correction = client.post(
        f"{root}/cash-obligations/{created_ids[0]}/corrections",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={
            "direction": "out",
            "amount_minor": "10000",
            "due_date": "2027-01-16",
            "description": "Corrected test payable",
            "source": "Pagination test correction",
            "reason": "Supplier confirmed the revised due date",
        },
    )
    assert correction.status_code == 201, correction.text

    history_path = root + "/cash-obligations/history"
    history_pages = []
    cursor = None
    while True:
        response = client.get(
            history_path, headers=headers, params={"cursor": cursor} if cursor else {}
        )
        assert response.status_code == 200, response.text
        page = response.json()
        assert len(page["items"]) <= 25
        history_pages.extend(page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    history_items = {entry["id"]: entry for entry in history_pages}
    assert set(created_ids) <= set(history_items)
    assert history_items[created_ids[0]]["superseded_by_reason"] == (
        "Supplier confirmed the revised due date"
    )
    assert correction.json()["id"] in history_items
    assert len(history_pages) == len(history_items)
    assert all(
        entry["superseded_by_reason"] is None
        for entry in history_pages
        if entry["id"] != created_ids[0]
    )

    obligations_path = root + "/obligations/search"
    obligation_pages = []
    cursor = None
    while True:
        response = client.get(
            obligations_path, headers=headers, params={"cursor": cursor} if cursor else {}
        )
        assert response.status_code == 200, response.text
        page = response.json()
        assert len(page["items"]) <= 25
        obligation_pages.extend(page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    obligation_items = {entry["id"]: entry for entry in obligation_pages}
    assert set(created_ids) - {created_ids[0]} <= set(obligation_items)
    assert correction.json()["id"] in obligation_items
    assert len(obligation_pages) == len(obligation_items)
    assert obligation_pages == client.get(root + "/obligations", headers=headers).json()
    filtered = client.get(
        obligations_path, headers=headers, params={"order_id": str(uuid4())}
    ).json()
    assert filtered["items"] == []
    assert client.get(
        obligations_path, headers=headers, params={"cursor": str(uuid4())}
    ).status_code == 404


def test_standalone_cash_posting_is_replayed_and_reversed_on_its_own_date(
    database, provisioned, business_calendar
):
    admin, _ = database
    setup = _setup_evaluated_order(admin, provisioned, opening_cash=400_000_000)
    business_calendar(date(2026, 12, 5))
    client, data = provisioned
    owner = setup["owner_headers"]
    viewer = signin(client, data, viewer=True)
    base = f"/api/v1/businesses/{data['business']}"
    path = f"{base}/cash-postings"
    body = {
        "direction": "out",
        "amount_minor": "325000",
        "effective_date": "2026-12-02",
        "reference": "Bank statement line 19",
    }
    key = {"Idempotency-Key": str(uuid4())}
    assert client.post(path, headers=viewer | key, json=body).status_code == 403
    assert client.post(path, headers=owner | key, json=body | {"reference": ""}).status_code == 422
    receipt = client.post(path, headers=owner | key, json=body)
    assert receipt.status_code == 201, receipt.text
    posting = receipt.json()
    assert posting["kind"] == "cash_entry"
    assert client.post(path, headers=owner | key, json=body).json() == posting
    assert client.post(f"{path}/unallocated", headers=owner | key, json=body).status_code == 409

    reversal_path = f"{path}/{posting['id']}/reversals"
    reversed_body = {
        "effective_date": "2026-12-05",
        "reason": "Bank returned the debit",
        "reference": "Bank statement line 23",
    }
    assert client.post(reversal_path, headers=owner | key, json=reversed_body).status_code == 409
    reversal_key = {"Idempotency-Key": str(uuid4())}
    assert (
        client.post(
            reversal_path,
            headers=owner | reversal_key,
            json=reversed_body | {"effective_date": "2026-12-01"},
        ).status_code
        == 422
    )
    reversal = client.post(reversal_path, headers=owner | reversal_key, json=reversed_body)
    assert reversal.status_code == 201, reversal.text
    reversed_posting = reversal.json()
    assert reversed_posting["direction"] == "in"
    assert reversed_posting["amount_minor"] == posting["amount_minor"]
    assert reversed_posting["effective_date"] == "2026-12-05"
    assert reversed_posting["corrects_posting_id"] == posting["id"]
    assert reversed_posting["correction_reason"] == "Bank returned the debit"
    assert (
        client.post(reversal_path, headers=owner | reversal_key, json=reversed_body).json()
        == reversed_posting
    )
    assert (
        client.post(
            reversal_path,
            headers=owner | {"Idempotency-Key": str(uuid4())},
            json=reversed_body,
        ).status_code
        == 409
    )
    assert client.get(path, headers=viewer).json() == [reversed_posting, posting]
    search = client.get(f"{path}/search", headers=viewer, params={"q": "LINE 19"})
    assert search.json() == {"items": [posting | {"reversed": True}], "next_cursor": None}
    search = client.get(f"{path}/search", headers=viewer, params={"q": "line 23"})
    assert search.json() == {"items": [reversed_posting | {"reversed": False}], "next_cursor": None}
    review = client.get(f"{base}/orders/{setup['order']['id']}/review", headers=owner).json()
    assert review["order"]["customer_name"] == "Customer"
    assert review["confirmed_snapshot"] is None
    order_path = f"{base}/orders/{setup['order']['id']}"
    confirmation = client.post(
        f"{order_path}/confirm",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": review["version"],
            "expected_input_version": review["input_version"],
            "expected_financial_revision": review["financial_revision"],
            "snapshot_hash": review["snapshot_hash"],
            "acknowledged_warning_codes": [
                f["code"] for f in review["findings"] if not f["blocking"]
            ],
        },
    )
    assert confirmation.status_code == 200, confirmation.text
    confirmed = client.get(f"{order_path}/review", headers=owner).json()
    evaluation = client.post(
        f"{order_path}/evaluations",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "snapshot_id": confirmation.json()["snapshot_id"],
            "expected_version": confirmed["version"],
            "expected_input_version": confirmed["input_version"],
            "expected_financial_revision": confirmed["financial_revision"],
        },
    )
    assert evaluation.status_code == 202, evaluation.text
    series = client.get(
        f"{base}/evaluations/{evaluation.json()['evaluation_id']}/series",
        params={"option_key": "accept_as_is", "scenario": "base"},
        headers=owner,
    )
    assert series.status_code == 200, series.text
    baseline = {p["date"]: p["baseline_close_minor"] for p in series.json()["points"]}
    # The overdue 45M expected obligation is forecast at business today, Dec 5.
    # The 325K actual posting still belongs to Dec 2 and its reversal to Dec 5.
    assert baseline["2026-12-01"] == "400000000"
    assert baseline["2026-12-02"] == "399675000"
    assert baseline["2026-12-05"] == "355000000"


def test_pending_cheque_and_obligation_correction_share_the_same_receivable(
    provisioned, business_calendar
):
    business_calendar(date(2026, 12, 4))
    client, data = provisioned
    owner = signin(client, data)
    base = f"/api/v1/businesses/{data['business']}"

    def post(route, payload):
        return client.post(
            f"{base}/{route}", headers=owner | {"Idempotency-Key": str(uuid4())}, json=payload
        )

    expected = {
        "direction": "in",
        "amount_minor": "100000",
        "due_date": "2026-12-07",
        "description": "Inventory reimbursement",
        "source": "Signed agreement",
    }
    created = post("cash-obligations", expected)
    assert created.status_code == 201, created.text
    entry_id = created.json()["id"]
    cheque = {"amount_minor": "75000", "effective_date": "2026-12-01", "reference": "CHQ-190"}
    received = post(f"obligations/{entry_id}/cheques", cheque)
    assert received.status_code == 201, received.text

    path = f"cash-obligations/{entry_id}/corrections"
    revised = expected | {"due_date": "2026-12-10", "reason": "Amended agreement"}
    conflict = post(path, revised)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "OBLIGATION_CORRECTION_CONFLICT"

    returned = post(
        f"cheques/{received.json()['id']}/transitions",
        {"status": "dishonoured", "effective_date": "2026-12-04", "reference": "Bank return"},
    )
    assert returned.status_code == 201, returned.text
    corrected = post(path, revised)
    assert corrected.status_code == 201, corrected.text
    assert post(
        f"obligations/{entry_id}/cheques", cheque | {"reference": "CHQ-200"}
    ).status_code == 404
    assert post(
        f"obligations/{corrected.json()['id']}/cheques", cheque | {"reference": "CHQ-200"}
    ).status_code == 201


def test_replacement_opening_reconciles_cutoff_and_preserves_receivable(
    database, provisioned, business_calendar
):
    admin, _ = database
    setup = _setup_evaluated_order(
        admin,
        provisioned,
        opening_cash=400_000_000,
        explicit_terms=_acceptance_terms(),
    )
    client = setup["client"]
    owner = setup["owner_headers"]
    viewer = setup["viewer_headers"]
    base = f"/api/v1/businesses/{setup['business']}"
    accepted_order = setup["order"]["id"]

    def post(path, body):
        return client.post(
            base + path,
            headers=owner | {"Idempotency-Key": str(uuid4())},
            json=body,
        )

    accepted = post(
        f"/orders/{accepted_order}/accept", {"evaluation_id": setup["evaluation"]["id"]}
    )
    assert accepted.status_code == 200, accepted.text
    obligations = client.get(base + "/obligations", headers=owner).json()
    receivable = next(
        ob
        for ob in obligations
        if ob["accepted_order_id"] == accepted_order and ob["direction"] == "in"
    )
    business_calendar(date(2026, 11, 28))
    for day, amount in [
        ("2026-11-26", "50000000"),
        ("2026-11-27", "10000000"),
        ("2026-11-28", "20000000"),
    ]:
        partial = post(
            f"/obligations/{receivable['id']}/settlements",
            {
                "amount_minor": amount,
                "effective_date": day,
                "reference": f"Receipt {day}",
            },
        )
        assert partial.status_code == 201, partial.text

    order = post(
        "/orders",
        {
            "public_ref": "PO-OPENING-REVIEW",
            "customer_id": str(setup["data"]["customer"]),
            "order_date": "2026-11-27",
            "delivery_date": "2026-12-10",
            "payment_days": 45,
            "order_value_minor": "200000000",
            "supplier_cost": {"amount_minor": "80000000", "event_date": "2026-12-03"},
        },
    )
    assert order.status_code == 201, order.text
    order_path = base + f"/orders/{order.json()['id']}"
    old_review = client.get(order_path + "/review", headers=owner).json()
    settings_path = base + "/cash-settings"
    preview_path = settings_path + "/opening-reconciliation?cutoff=2026-11-27"
    preview = client.get(preview_path, headers=owner)
    assert preview.status_code == 200, preview.text
    assert [p["effective_date"] for p in preview.json()["postings"]] == ["2026-11-26"]
    posting_id = preview.json()["postings"][0]["id"]
    replacement = {
        "expected_financial_revision": preview.json()["financial_revision"],
        "opening_cash": {
            "amount_minor": "450000000",
            "as_of_date": "2026-11-27",
            "source": "Bank statement",
        },
    }
    bypass = client.patch(settings_path, headers=owner, json=replacement)
    assert (bypass.status_code, bypass.json()["error"]["code"]) == (
        409,
        "OPENING_RECONCILIATION_REQUIRED",
    )
    replacement["opening_reconciliation"] = [{"posting_id": posting_id, "disposition": "included"}]
    assert client.patch(settings_path, headers=viewer, json=replacement).status_code == 403
    saved = client.patch(settings_path, headers=owner, json=replacement)
    assert saved.status_code == 200, saved.text
    assert client.patch(settings_path, headers=owner, json=replacement).status_code == 409

    def review_order():
        return client.get(order_path + "/review", headers=owner).json()

    review = review_order()
    assert review["snapshot_hash"] != old_review["snapshot_hash"]
    assert review["financial_revision"] > old_review["financial_revision"]
    assert (
        next(ob for ob in review["obligations"] if ob["id"] == receivable["id"])["amount_minor"]
        == "120000000"
    )
    assert len(client.get(base + "/cash-postings", headers=owner).json()) == 3
    confirmed = client.post(
        order_path + "/confirm",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": review["version"],
            "expected_input_version": review["input_version"],
            "expected_financial_revision": review["financial_revision"],
            "snapshot_hash": review["snapshot_hash"],
            "acknowledged_warning_codes": [
                f["code"] for f in review["findings"] if not f["blocking"]
            ],
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    review = review_order()
    operation = client.post(
        order_path + "/evaluations",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "snapshot_id": confirmed.json()["snapshot_id"],
            "expected_version": review["version"],
            "expected_input_version": review["input_version"],
            "expected_financial_revision": review["financial_revision"],
        },
    )
    assert operation.status_code == 202, operation.text
    series = client.get(
        base + f"/evaluations/{operation.json()['evaluation_id']}/series", headers=owner
    )
    assert series.status_code == 200, series.text
    balances = {point["date"]: point["baseline_close_minor"] for point in series.json()["points"]}
    assert balances["2026-11-27"] == "460000000"
    assert balances["2026-11-28"] == "480000000"
    assert balances["2027-01-09"] == "475000000"

    late = post(
        f"/obligations/{receivable['id']}/settlements",
        {
            "amount_minor": "5000000",
            "effective_date": "2026-11-26",
            "reference": "Late entry",
        },
    )
    assert late.status_code == 201, late.text
    review = review_order()
    assert review["snapshot_hash"] is None
    assert any(
        f["code"] == "OPENING_RECONCILIATION_REQUIRED" and f["blocking"] for f in review["findings"]
    )
    refreshed = client.get(preview_path, headers=owner).json()
    assert [p["disposition"] for p in refreshed["postings"]] == ["included", None]
    replacement["expected_financial_revision"] = refreshed["financial_revision"]
    assert client.patch(settings_path, headers=owner, json=replacement).status_code == 409
    replacement["opening_reconciliation"].append(
        {
            "posting_id": refreshed["postings"][1]["id"],
            "disposition": "apply",
        }
    )
    assert client.patch(settings_path, headers=owner, json=replacement).status_code == 200
    review = review_order()
    assert review["opening_cash"]["amount_minor"] == "450000000"
    assert review["opening_balance_reconciliation"]["engine_amount_minor"] == "455000000"
    assert review["snapshot_hash"] is not None


def test_overdue_forecast_retains_open_balance_and_revision_evidence(
    database, provisioned, business_calendar
):
    admin, _ = database
    setup = _setup_evaluated_order(
        admin,
        provisioned,
        opening_cash=400_000_000,
        explicit_terms=_acceptance_terms(),
    )
    client, data = provisioned
    owner = setup["owner_headers"]
    viewer = signin(client, data, viewer=True)
    base = f"/api/v1/businesses/{data['business']}"
    review_path = f"{base}/orders/{setup['order']['id']}/review"
    due = setup["order"]["order_date"]
    today = date.fromisoformat(due) + timedelta(days=1)
    business_calendar(today)
    reference = today.isoformat()
    later = (today + timedelta(days=2)).isoformat()

    def post(path, payload, headers=owner, key=None):
        return client.post(
            f"{base}/{path}",
            json=payload,
            headers=headers | {"Idempotency-Key": key or str(uuid4())},
        )

    def record(direction, due_date):
        response = post(
            "cash-obligations",
            {
                "direction": direction,
                "amount_minor": "10000",
                "due_date": due_date,
                "description": direction,
                "source": "Invoice",
            },
        )
        assert response.status_code == 201, response.text
        return response.json()["id"]

    ar, ap, same_day = record("in", due), record("out", due), record("in", reference)
    fallback_due = (today + timedelta(days=14)).isoformat()
    fallback = record("out", fallback_due)
    # A historical revision can predate a still-future contractual date.
    with admin.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO mobile.obligation_date_revision
                (business_id, obligation_id, revision, expected_date, reason, created_by,
                 command_key, request_digest)
                VALUES (:business, :obligation, 1, :expected, 'Historical date', :actor,
                        :key, :digest)
            """),
            {
                "business": data["business"], "obligation": fallback, "expected": due,
                "actor": data["owner"], "key": uuid4(), "digest": bytes(32),
            },
        )
    assert (
        post(
            f"obligations/{ar}/settlements",
            {
                "amount_minor": "2000",
                "effective_date": reference,
            },
        ).status_code
        == 201
    )

    before = client.get(review_path, headers=owner).json()
    assert before["forecast_reference_date"] == reference
    items = {item["id"]: item for item in before["obligations"]}
    assert items[ar]["event_date"] == due
    assert items[ar]["amount_minor"] == "8000"
    assert items[ar]["forecast_date"] is None
    assert items[ap]["forecast_date"] == reference
    assert items[ap]["forecast_status"] == "immediate"
    assert items[same_day]["forecast_status"] == "original"
    assert items[fallback]["forecast_date"] == fallback_due
    assert items[fallback]["forecast_status"] == "original"

    path = f"obligations/{ar}/date-revisions"
    first = {"expected_revision": 0, "expected_date": later, "reason": "Customer confirmed"}
    assert post(path, first, viewer).status_code == 403
    key = str(uuid4())
    revised = post(path, first, key=key)
    assert revised.status_code == 201, revised.text
    assert post(path, first, key=key).json() == revised.json()
    assert post(path, first).status_code == 409

    after = client.get(review_path, headers=owner).json()
    items = {item["id"]: item for item in after["obligations"]}
    assert after["financial_revision"] == before["financial_revision"] + 1
    assert items[ar]["event_date"] == due
    assert items[ar]["forecast_date"] == later
    assert items[ar]["amount_minor"] == "8000"

    assert post(f"obligations/{ap}/date-revisions", first).status_code == 201
    second_date = (date.fromisoformat(later) + timedelta(days=1)).isoformat()
    assert (
        post(path, first | {"expected_revision": 1, "expected_date": second_date}).status_code
        == 201
    )
    evidence = client.get(f"{base}/{path}", headers=owner).json()
    assert [(row["revision"], row["expected_date"]) for row in evidence] == [
        (1, later),
        (2, second_date),
    ]
    cash = client.get(f"{base}/obligations", headers=owner).json()
    summary = next(row for row in cash if row["id"] == ar)
    assert (summary["due_date"], summary["remaining_minor"], summary["expected_date"]) == (
        due,
        "8000",
        second_date,
    )
    same_day_revision = first | {"expected_date": (today + timedelta(days=4)).isoformat()}
    assert post(f"obligations/{same_day}/date-revisions", same_day_revision).status_code == 201
    review = client.get(review_path, headers=owner).json()
    order_path = f"orders/{setup['order']['id']}"
    confirm_body = {
        "expected_version": review["version"],
        "expected_input_version": review["input_version"],
        "expected_financial_revision": review["financial_revision"],
        "snapshot_hash": review["snapshot_hash"],
        "acknowledged_warning_codes": [
            finding["code"] for finding in review["findings"] if not finding["blocking"]
        ],
    }
    business_calendar(today + timedelta(days=1))
    assert post(f"{order_path}/confirm", confirm_body).status_code == 409
    business_calendar(today)
    confirm_key = str(uuid4())
    confirmed = post(f"{order_path}/confirm", confirm_body, key=confirm_key)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["forecast_reference_date"] == reference
    new_review = client.get(review_path, headers=owner).json()
    evaluation_body = {
        "snapshot_id": confirmed.json()["snapshot_id"],
        "expected_version": new_review["version"],
        "expected_input_version": new_review["input_version"],
        "expected_financial_revision": new_review["financial_revision"],
    }
    evaluated = post(f"{order_path}/evaluations", evaluation_body)
    assert evaluated.status_code == 202, evaluated.text
    evaluation_id = evaluated.json()["evaluation_id"]
    assert evaluation_id != setup["evaluation"]["id"]
    series = client.get(f"{base}/evaluations/{evaluation_id}/series", headers=owner)
    assert series.status_code == 200, series.text
    balances = {
        point["date"]: int(point["baseline_close_minor"]) for point in series.json()["points"]
    }
    assert balances[later] == balances[reference] - 10_000
    assert balances[second_date] == balances[later] + 8_000
    before_fallback = (date.fromisoformat(fallback_due) - timedelta(days=1)).isoformat()
    assert balances[fallback_due] == balances[before_fallback] - 10_000
    _assert_business_forecast_parity(client, owner, base, series.json())

    evaluation_path = f"{base}/evaluations/{evaluation_id}"
    evaluation = client.get(evaluation_path, headers=owner).json()
    feasible = next(
        ob for ob in evaluation["counter_terms"] if ob["kind"] == "accept" and ob["hard_feasible"]
    )
    bundle_body = {
        "evaluation_id": evaluation_id,
        "option_key": feasible["option_key"],
        "recipient": "buyer@example.com",
        "expected_version": new_review["version"],
        "expected_input_version": new_review["input_version"],
        "expected_financial_revision": new_review["financial_revision"],
    }
    bundle = post(f"{order_path}/bundles", bundle_body)
    assert bundle.status_code == 201, bundle.text
    business_calendar(today + timedelta(days=1))
    current = client.get(evaluation_path, headers=owner).json()
    assert current["is_stale"] is False  # Inclusive revised dates are still current.

    business_calendar(date.fromisoformat(later) + timedelta(days=1))
    rollover = client.get(review_path, headers=owner).json()
    assert rollover["confirmed_snapshot"] is None
    assert rollover["is_stale"] is True
    forecast = {item["id"]: item for item in rollover["obligations"]}
    assert forecast[ap]["forecast_date"] == rollover["forecast_reference_date"]
    assert forecast[ap]["forecast_status"] == "immediate"
    assert client.get(evaluation_path, headers=owner).json()["is_stale"] is True
    stale = post(f"{order_path}/evaluations", evaluation_body)
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "STALE_INPUT_VERSION"
    stale_bundle = client.get(f"{base}/bundles/{bundle.json()['id']}", headers=owner)
    assert stale_bundle.status_code == 200, stale_bundle.text
    assert stale_bundle.json()["is_stale"] is True
    assert post(f"{order_path}/bundles", bundle_body).json()["error"]["code"] == "STALE_EVALUATION"
    acceptance = post(f"{order_path}/accept", {"evaluation_id": evaluation_id})
    assert acceptance.status_code == 409, acceptance.text
    assert acceptance.json()["error"]["code"] == "STALE_EVALUATION"
    assert post(f"{order_path}/confirm", confirm_body, key=confirm_key).json() == confirmed.json()


def test_order_command_recovery_and_non_utc_confirmation_receipt(database, provisioned):
    admin, runtime_url = database
    client, data = provisioned
    owner_headers = signin(client, data)
    orders_path = f"/api/v1/businesses/{data['business']}/orders"
    created = post_draft(client, orders_path, owner_headers, draft(data)).json()
    order_id = created["id"]
    order_path = f"{orders_path}/{order_id}"

    # 1. Versioned edit idempotency: exact replay returns original receipt before version checks
    edit_key = str(uuid4())
    edit_body = {
        "public_ref": "PO-RECOVER-1",
        "customer_id": str(data["customer"]),
        "order_date": "2026-11-25",
        "delivery_date": "2026-12-05",
        "payment_days": 30,
        "order_value_minor": "250000",
        "supplier_cost": None,
        "expected_version": created["version"],
    }
    first_edit = client.patch(
        order_path, headers=owner_headers | {"Idempotency-Key": edit_key}, json=edit_body
    )
    assert first_edit.status_code == 200, first_edit.text
    assert first_edit.json()["version"] == created["version"] + 1

    # Advance version with another edit
    second_edit = client.patch(
        order_path,
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json={
            **edit_body,
            "public_ref": "PO-RECOVER-2",
            "expected_version": first_edit.json()["version"],
        },
    )
    assert second_edit.status_code == 200

    # Exact replay with edit_key still returns first_edit receipt
    replay_edit = client.patch(
        order_path, headers=owner_headers | {"Idempotency-Key": edit_key}, json=edit_body
    )
    assert replay_edit.status_code == 200
    assert replay_edit.json() == first_edit.json()

    # Changed payload with edit_key -> 409 IDEMPOTENCY_CONFLICT
    changed_edit = client.patch(
        order_path,
        headers=owner_headers | {"Idempotency-Key": edit_key},
        json={**edit_body, "order_value_minor": "300000"},
    )
    assert changed_edit.status_code == 409
    assert changed_edit.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    # New key with stale expected_version -> 409 STALE_ORDER_VERSION
    stale_edit = client.patch(
        order_path,
        headers=owner_headers | {"Idempotency-Key": str(uuid4())},
        json=edit_body,
    )
    assert stale_edit.status_code == 409
    assert stale_edit.json()["error"]["code"] == "STALE_ORDER_VERSION"

    # 2. Non-UTC database session timezone produces identical UTC confirmation receipts
    with admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.business
            SET opening_cash_minor = 450000000,
                opening_cash_date = DATE '2026-11-24',
                opening_cash_source = 'Synthetic opening ledger'
            WHERE id = :business
        """),
            {"business": data["business"]},
        )
        db.execute(
            text("""
            INSERT INTO mobile.reserve_policy (
                id, business_id, revision, min_reserve_minor, effective_date, source
            ) VALUES (
                :id, :business, 1, 100000000, DATE '2026-11-24', 'Synthetic reserve'
            )
        """),
            {"id": uuid4(), "business": data["business"]},
        )
    zoned_url = make_url(runtime_url).update_query_dict({"options": "-c TimeZone=Asia/Dhaka"})
    zoned_app = create_app(Settings(database_url=zoned_url.render_as_string(hide_password=False)))
    with TestClient(zoned_app) as zoned_client:
        with zoned_app.state.engine.connect() as db:
            assert db.execute(text("SHOW TimeZone")).scalar_one() == "Asia/Dhaka"
        response = zoned_client.get(f"{order_path}/review", headers=owner_headers)
        assert response.status_code == 200, response.text
        review = response.json()
        confirm_key = str(uuid4())
        confirm_body = {
            "expected_version": review["version"],
            "expected_input_version": review["input_version"],
            "expected_financial_revision": review["financial_revision"],
            "snapshot_hash": review["snapshot_hash"],
            "acknowledged_warning_codes": [
                f["code"] for f in review["findings"] if not f["blocking"]
            ],
        }
        confirmed = zoned_client.post(
            f"{order_path}/confirm",
            headers=owner_headers | {"Idempotency-Key": confirm_key},
            json=confirm_body,
        )
        assert confirmed.status_code == 200, confirmed.text
        replayed_confirm = zoned_client.post(
            f"{order_path}/confirm",
            headers=owner_headers | {"Idempotency-Key": confirm_key},
            json=confirm_body,
        )
        assert replayed_confirm.status_code == 200, replayed_confirm.text
        assert replayed_confirm.json() == confirmed.json()
        assert confirmed.json()["confirmed_at"].endswith("Z")


def test_actual_cash_dates_settlement_chronology_and_future_review(
    database, provisioned, business_calendar
):
    today = date(2026, 11, 27)
    tomorrow = (today + timedelta(days=1)).isoformat()
    yesterday = (today - timedelta(days=1)).isoformat()
    business_calendar(today)
    admin, _ = database
    setup = _setup_evaluated_order(admin, provisioned, opening_cash=400_000_000)
    client = setup["client"]
    owner = setup["owner_headers"]
    base = f"/api/v1/businesses/{setup['business']}"
    order_id = setup["order"]["id"]

    def post(path: str, body: dict):
        return client.post(path, json=body, headers=owner | {"Idempotency-Key": str(uuid4())})

    # Expected cash remains forecastable into the future
    ob = post(
        f"{base}/cash-obligations",
        {
            "direction": "in",
            "amount_minor": "100000",
            "due_date": tomorrow,
            "description": "Forecasted invoice",
            "source": "INV-FUT-1",
        },
    )
    assert ob.status_code == 201, ob.text
    ob_id = ob.json()["id"]

    # Future actuals rejected across settlement, unallocated, standalone cash, and cheques
    assert (
        post(
            f"{base}/obligations/{ob_id}/settlements",
            {"amount_minor": "50000", "effective_date": tomorrow},
        ).json()["error"]["code"]
        == "FUTURE_CASH_DATE"
    )
    assert (
        post(
            f"{base}/cash-postings/unallocated",
            {"direction": "in", "amount_minor": "10000", "effective_date": tomorrow},
        ).json()["error"]["code"]
        == "FUTURE_CASH_DATE"
    )
    assert (
        post(
            f"{base}/cash-postings",
            {
                "direction": "in",
                "amount_minor": "10000",
                "effective_date": tomorrow,
                "reference": "CASH-FUT",
            },
        ).json()["error"]["code"]
        == "FUTURE_CASH_DATE"
    )
    assert (
        post(
            f"{base}/obligations/{ob_id}/cheques",
            {"amount_minor": "25000", "effective_date": tomorrow, "reference": "CHQ-FUT"},
        ).json()["error"]["code"]
        == "FUTURE_CASH_DATE"
    )

    # Record settlement yesterday, then verify chronology on correction
    settled = post(
        f"{base}/obligations/{ob_id}/settlements",
        {"amount_minor": "50000", "effective_date": yesterday, "reference": "SET-1"},
    )
    assert settled.status_code == 201, settled.text
    settlement_id = settled.json()["settlement"]["id"]

    too_early = post(
        f"{base}/settlements/{settlement_id}/corrections",
        {
            "corrected_amount_minor": "30000",
            "effective_date": (today - timedelta(days=2)).isoformat(),
            "reason": "Too early",
        },
    )
    assert too_early.status_code == 422
    assert too_early.json()["error"]["code"] == "INVALID_CORRECTION_DATE"

    too_late = post(
        f"{base}/settlements/{settlement_id}/corrections",
        {
            "corrected_amount_minor": "30000",
            "effective_date": tomorrow,
            "reason": "Too late",
        },
    )
    assert too_late.status_code == 422
    assert too_late.json()["error"]["code"] == "FUTURE_CASH_DATE"

    corrected = post(
        f"{base}/settlements/{settlement_id}/corrections",
        {
            "corrected_amount_minor": "30000",
            "effective_date": today.isoformat(),
            "reason": "Bank fee deduction",
        },
    )
    assert corrected.status_code == 201, corrected.text
    assert corrected.json()["obligation"]["settled_minor"] == "30000"
    assert corrected.json()["obligation"]["remaining_minor"] == "70000"
    postings = [
        p
        for p in client.get(f"{base}/cash-postings", headers=owner).json()
        if p["kind"] == "settlement"
    ]
    net_cash = sum(int(p["amount_minor"]) * (1 if p["direction"] == "in" else -1) for p in postings)
    assert net_cash == 30000

    # Existing future actual (e.g. recorded before business clock moved back) is surfaced for review
    business_calendar(today - timedelta(days=2))
    review = client.get(f"{base}/orders/{order_id}/review", headers=owner)
    assert review.status_code == 200, review.text
    assert any(f["code"] == "FUTURE_ACTUAL_CASH_POSTING" for f in review.json()["findings"])
    assert len(client.get(f"{base}/cash-postings", headers=owner).json()) >= 2


def test_order_bundle_discovery_handoff_superseded_and_receipt_rediscovery(database, provisioned):
    admin, _runtime_url = database
    data = _setup_evaluated_order(admin, provisioned)
    client: TestClient = data["client"]
    approver_headers = data["owner_headers"]
    lead_headers = data["viewer_headers"]
    business = data["business"]
    order_id = data["order"]["id"]
    eval_id = data["evaluation"]["id"]

    with admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.membership
            SET role = 'commercial_lead'
            WHERE business_id = :business AND role = 'viewer'
        """),
            {"business": business},
        )

    feasible = next(
        o
        for o in data["evaluation"]["counter_terms"]
        if o["kind"] == "accept" and o["hard_feasible"]
    )
    list_path = f"/api/v1/businesses/{business}/orders/{order_id}/bundles"
    assert client.get(list_path, headers=approver_headers).json() == []

    # Commercial lead prepares bundle_1, then supersedes it with bundle_2
    bundle_1 = client.post(
        list_path,
        headers=lead_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "evaluation_id": eval_id,
            "option_key": feasible["option_key"],
            "recipient": "first@example.com",
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
        },
    )
    assert bundle_1.status_code == 201, bundle_1.text
    b1 = bundle_1.json()

    bundle_2 = client.post(
        list_path,
        headers=lead_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "evaluation_id": eval_id,
            "option_key": feasible["option_key"],
            "recipient": "second@example.com",
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
        },
    )
    assert bundle_2.status_code == 201, bundle_2.text
    b2 = bundle_2.json()

    # Separate authorized approver discovers both bundles from the Order; b1 is stale
    discovered = client.get(list_path, headers=approver_headers)
    assert discovered.status_code == 200, discovered.text
    items = discovered.json()
    assert [item["id"] for item in items] == [b2["id"], b1["id"]]
    assert items[0]["is_stale"] is False
    assert items[1]["is_stale"] is True

    # Other business is denied
    assert (
        client.get(
            f"/api/v1/businesses/{uuid4()}/orders/{order_id}/bundles",
            headers=approver_headers,
        ).status_code
        == 403
    )

    # Commercial lead cannot approve
    lead_grant = client.post(
        "/api/v1/auth/step-up",
        headers=lead_headers,
        json={
            "business_id": str(business),
            "bundle_id": b2["id"],
            "bundle_hash": b2["bundle_hash"],
            "purpose": "send_message",
            "password": data["data"]["password"],
        },
    )
    assert lead_grant.status_code == 403, lead_grant.text
    assert lead_grant.json()["error"]["code"] == "STEP_UP_FORBIDDEN"

    # Superseded bundle_1 cannot be approved even by an authorized approver with valid step-up
    b1_grant = client.post(
        "/api/v1/auth/step-up",
        headers=approver_headers,
        json={
            "business_id": str(business),
            "bundle_id": b1["id"],
            "bundle_hash": b1["bundle_hash"],
            "purpose": "send_message",
            "password": data["data"]["password"],
        },
    )
    assert b1_grant.status_code == 201, b1_grant.text
    superseded_approval = client.post(
        f"/api/v1/businesses/{business}/bundles/{b1['id']}/approvals",
        headers=approver_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "bundle_id": b1["id"],
            "bundle_hash": b1["bundle_hash"],
            "step_up_grant_id": b1_grant.json()["grant_id"],
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
        },
    )
    assert superseded_approval.status_code == 409, superseded_approval.text
    assert superseded_approval.json()["error"]["code"] == "BUNDLE_SUPERSEDED"

    # Approver approves bundle_2 with session-bound step-up and records sandbox receipt
    b2_grant = client.post(
        "/api/v1/auth/step-up",
        headers=approver_headers,
        json={
            "business_id": str(business),
            "bundle_id": b2["id"],
            "bundle_hash": b2["bundle_hash"],
            "purpose": "send_message",
            "password": data["data"]["password"],
        },
    )
    assert b2_grant.status_code == 201, b2_grant.text
    approval_path = f"/api/v1/businesses/{business}/bundles/{b2['id']}/approvals"
    approval_body = {
        "bundle_id": b2["id"],
        "bundle_hash": b2["bundle_hash"],
        "step_up_grant_id": b2_grant.json()["grant_id"],
        "expected_version": data["review"]["version"],
        "expected_input_version": data["review"]["input_version"],
        "expected_financial_revision": data["review"]["financial_revision"],
    }
    denied = client.post(
        approval_path,
        headers=lead_headers | {"Idempotency-Key": str(uuid4())},
        json=approval_body,
    )
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "APPROVAL_FORBIDDEN"

    approval = client.post(
        approval_path,
        headers=approver_headers | {"Idempotency-Key": str(uuid4())},
        json=approval_body,
    )
    assert approval.status_code == 201, approval.text

    run = client.post(
        f"/api/v1/businesses/{business}/bundles/{b2['id']}/execute",
        headers=approver_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "approval_id": approval.json()["id"],
            "bundle_hash": b2["bundle_hash"],
            "expected_version": data["review"]["version"],
            "expected_input_version": data["review"]["input_version"],
            "expected_financial_revision": data["review"]["financial_revision"],
        },
    )
    assert run.status_code == 201, run.text

    # Both approver and commercial lead can rediscover the sandbox receipt from the Order
    for hdrs in (approver_headers, lead_headers):
        refetched = client.get(list_path, headers=hdrs).json()
        assert refetched[0]["id"] == b2["id"]
        assert refetched[0]["approval"]["id"] == approval.json()["id"]
        assert refetched[0]["execution"]["id"] == run.json()["id"]
        assert refetched[0]["execution"]["receipt"]["mode"] == "sandbox"
        assert refetched[0]["execution"]["receipt"]["recipient"] == "second@example.com"


def test_order_what_if_preview_with_fake_provider_and_staleness(database, provisioned, caplog):
    from orderfit_mobile.agent.provider import ProviderFailure, ProviderReply
    from orderfit_mobile.agent.settings import AgentSettings

    class FakeProvider:
        provenance = "live"

        def __init__(self):
            self.calls = []
            self.handler = None

        def complete_json(self, system: str, user: str):
            self.calls.append((system, user))
            assert self.handler is not None
            return self.handler(system, user)

    admin, _ = database
    setup = _setup_evaluated_order(admin, provisioned)
    client = setup["client"]
    data = setup["data"]
    business = data["business"]
    order_id = setup["order"]["id"]
    owner_headers = setup["owner_headers"]
    viewer_headers = setup["viewer_headers"]
    review = setup["review"]
    snapshot_id = setup["snapshot"]["snapshot_id"]
    input_version = review["input_version"]
    fin_rev = review["financial_revision"]
    whatif_path = f"/api/v1/businesses/{business}/orders/{order_id}/whatifs"

    fake = FakeProvider()
    client.app.state.agent_settings = AgentSettings(mode="live")
    client.app.state.agent_provider = fake

    try:
        # 1. Unauthenticated -> 401
        assert (
            client.post(
                whatif_path,
                json={
                    "question": "What if customer pays 30% advance?",
                    "snapshot_id": snapshot_id,
                    "expected_input_version": input_version,
                    "expected_financial_revision": fin_rev,
                },
            ).status_code
            == 401
        )

        # 2. Unauthorized role (viewer) -> 403
        denied = client.post(
            whatif_path,
            headers=viewer_headers,
            json={
                "question": "What if customer pays 30% advance?",
                "snapshot_id": snapshot_id,
                "expected_input_version": input_version,
                "expected_financial_revision": fin_rev,
            },
        )
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "ORDER_WRITE_FORBIDDEN"

        # 3. Cross-tenant -> 403
        cross = client.post(
            f"/api/v1/businesses/{uuid4()}/orders/{order_id}/whatifs",
            headers=owner_headers,
            json={
                "question": "What if customer pays 30% advance?",
                "snapshot_id": snapshot_id,
                "expected_input_version": input_version,
                "expected_financial_revision": fin_rev,
            },
        )
        assert cross.status_code == 403

        # 4. Unknown order -> 404
        missing_order = client.post(
            f"/api/v1/businesses/{business}/orders/{uuid4()}/whatifs",
            headers=owner_headers,
            json={
                "question": "What if customer pays 30% advance?",
                "snapshot_id": snapshot_id,
                "expected_input_version": input_version,
                "expected_financial_revision": fin_rev,
            },
        )
        assert missing_order.status_code == 404

        # 5. Unconfirmed order -> 409 ORDER_NOT_CONFIRMED
        draft = client.post(
            f"/api/v1/businesses/{business}/orders",
            headers=owner_headers | {"Idempotency-Key": str(uuid4())},
            json={
                "public_ref": "PO-UNCONFIRMED-WIF",
                "customer_id": str(data["customer"]),
                "order_date": "2026-11-25",
                "delivery_date": "2026-12-10",
                "payment_days": 30,
                "order_value_minor": "100000000",
            },
        ).json()
        unconfirmed = client.post(
            f"/api/v1/businesses/{business}/orders/{draft['id']}/whatifs",
            headers=owner_headers,
            json={
                "question": "What if customer pays 30% advance?",
                "snapshot_id": snapshot_id,
                "expected_input_version": 1,
                "expected_financial_revision": fin_rev,
            },
        )
        assert unconfirmed.status_code == 409
        assert unconfirmed.json()["error"]["code"] == "ORDER_NOT_CONFIRMED"

        # 6. Stale inputs at admission -> 409 STALE_EVALUATION
        for bad_body in (
            {
                "question": "What if customer pays 30% advance?",
                "snapshot_id": str(uuid4()),
                "expected_input_version": input_version,
                "expected_financial_revision": fin_rev,
            },
            {
                "question": "What if customer pays 30% advance?",
                "snapshot_id": snapshot_id,
                "expected_input_version": input_version + 1,
                "expected_financial_revision": fin_rev,
            },
            {
                "question": "What if customer pays 30% advance?",
                "snapshot_id": snapshot_id,
                "expected_input_version": input_version,
                "expected_financial_revision": fin_rev + 1,
            },
        ):
            stale_res = client.post(whatif_path, headers=owner_headers, json=bad_body)
            assert stale_res.status_code == 409
            assert stale_res.json()["error"]["code"] == "STALE_EVALUATION"
        assert fake.calls == []

        # 7. Valid live preview with fake provider
        secret_question = "What if customer pays 30% advance? SECRET_PHRASE_XYZ"
        fake.handler = lambda _sys, _usr: ProviderReply(
            data={
                "status": "changes",
                "changes": [{"kind": "deposit_pct", "percent": "30"}],
            },
            raw_text="{}",
            model="fake-gpt",
            response_id="resp-live-1",
        )
        with caplog.at_level("INFO"):
            live_res = client.post(
                whatif_path,
                headers=owner_headers,
                json={
                    "question": secret_question,
                    "snapshot_id": snapshot_id,
                    "expected_input_version": input_version,
                    "expected_financial_revision": fin_rev,
                },
            )
        assert live_res.status_code == 200, live_res.text
        body = live_res.json()
        assert body["status"] == "completed"
        assert body["provenance"] == "live"
        assert body["language"]["model"] == "fake-gpt"
        assert body["language"]["response_id"] == "resp-live-1"
        assert len(body["applied_changes"]) == 1
        assert body["comparison"] is not None
        assert len(body["updated"]["focus_series"]["base"]) > 0
        # Provider received ONLY the question and interpretation instructions
        assert len(fake.calls) == 1
        sent_system, sent_user = fake.calls[0]
        assert json.loads(sent_user) == {"question": secret_question}
        assert "PO-BUNDLE-01" not in sent_system
        assert "Synthetic payroll" not in sent_system
        assert "200000000" not in sent_system
        # Routine logs omit raw question
        assert "SECRET_PHRASE_XYZ" not in caplog.text

        # Order, confirmed snapshot, and live evaluation remain unchanged
        after_review = client.get(
            f"/api/v1/businesses/{business}/orders/{order_id}/review",
            headers=owner_headers,
        ).json()
        assert after_review["version"] == review["version"]
        assert after_review["input_version"] == input_version
        assert after_review["financial_revision"] == fin_rev
        assert after_review["confirmed_snapshot"]["snapshot_id"] == snapshot_id
        assert after_review["latest_evaluation_id"] == setup["evaluation"]["id"]

        # 8. Template fallback on provider timeout -> HTTP 200 (provenance=template)
        fake.handler = lambda _sys, _usr: ProviderFailure("TIMEOUT", "Timed out")
        fallback_res = client.post(
            whatif_path,
            headers=owner_headers,
            json={
                "question": "What if customer pays 30% advance?",
                "snapshot_id": snapshot_id,
                "expected_input_version": input_version,
                "expected_financial_revision": fin_rev,
            },
        )
        assert fallback_res.status_code == 200, fallback_res.text
        fb = fallback_res.json()
        assert fb["status"] == "completed"
        assert fb["provenance"] == "template"
        assert fb["language"]["fallback_code"] == "TIMEOUT"
        assert any(w["code"] == "AI_FALLBACK" for w in fb["warnings"])

        # 9. Clarification & unsupported -> HTTP 200
        fake.handler = lambda _sys, _usr: ProviderReply(
            data={"status": "clarify", "clarification": "How many days later would they pay?"},
            raw_text="{}",
            model="fake-gpt",
            response_id="resp-clarify",
        )
        clarify_res = client.post(
            whatif_path,
            headers=owner_headers,
            json={
                "question": "What if they pay later?",
                "snapshot_id": snapshot_id,
                "expected_input_version": input_version,
                "expected_financial_revision": fin_rev,
            },
        )
        assert clarify_res.status_code == 200
        assert clarify_res.json()["status"] == "needs_clarification"
        assert clarify_res.json()["clarification"] == "How many days later would they pay?"

        fake.handler = lambda _sys, _usr: ProviderReply(
            data={"status": "unsupported", "unsupported_reason": "installments"},
            raw_text="{}",
            model="fake-gpt",
            response_id="resp-unsupported",
        )
        unsupported_res = client.post(
            whatif_path,
            headers=owner_headers,
            json={
                "question": "What if customer pays in 3 installments?",
                "snapshot_id": snapshot_id,
                "expected_input_version": input_version,
                "expected_financial_revision": fin_rev,
            },
        )
        assert unsupported_res.status_code == 200
        assert unsupported_res.json()["status"] == "unsupported"
        assert unsupported_res.json()["unsupported_reason"] == "installments"

        # 10. Financial revision changes WHILE provider is running -> 409 STALE_EVALUATION
        def bump_fin_rev_during_provider(_sys, _usr):
            with admin.begin() as db:
                db.execute(
                    text(
                        "UPDATE mobile.business SET financial_revision = financial_revision + 1 "
                        "WHERE id = :business"
                    ),
                    {"business": business},
                )
            return ProviderReply(
                data={
                    "status": "changes",
                    "changes": [{"kind": "deposit_pct", "percent": "30"}],
                },
                raw_text="{}",
                model="fake-gpt",
                response_id="resp-race",
            )

        fake.handler = bump_fin_rev_during_provider
        race_res = client.post(
            whatif_path,
            headers=owner_headers,
            json={
                "question": "What if customer pays 30% advance?",
                "snapshot_id": snapshot_id,
                "expected_input_version": input_version,
                "expected_financial_revision": fin_rev,
            },
        )
        assert race_res.status_code == 409, race_res.text
        assert race_res.json()["error"]["code"] == "STALE_EVALUATION"
    finally:
        client.app.state.agent_settings = None
        client.app.state.agent_provider = None


def test_record_full_cancellation_updates_cash_forecast_and_blocks_settlement(
    database, provisioned
):
    admin, _runtime_url = database
    data = _setup_evaluated_order(
        admin,
        provisioned,
        opening_cash=400_000_000,
        explicit_terms=_acceptance_terms(),
    )
    client: TestClient = data["client"]
    approver_headers = data["owner_headers"]
    lead_headers = data["viewer_headers"]
    business = data["business"]
    order1_id = data["order"]["id"]

    # Accept order1
    acc1 = client.post(
        f"/api/v1/businesses/{business}/orders/{order1_id}/accept",
        headers=approver_headers | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": data["evaluation"]["id"]},
    )
    assert acc1.status_code == 200, acc1.text

    obs_before = client.get(
        f"/api/v1/businesses/{business}/obligations", headers=approver_headers
    ).json()
    ob_in = next(
        o for o in obs_before if o["accepted_order_id"] == order1_id and o["direction"] == "in"
    )
    ob_out = next(
        o for o in obs_before if o["accepted_order_id"] == order1_id and o["direction"] == "out"
    )

    # Partial settlement of 200,000 minor on customer receivable
    partial = client.post(
        f"/api/v1/businesses/{business}/obligations/{ob_in['id']}/settlements",
        headers=approver_headers | {"Idempotency-Key": str(uuid4())},
        json={"amount_minor": "200000", "effective_date": "2026-11-25", "reference": "ADV-1"},
    )
    assert partial.status_code == 201, partial.text

    # Create, confirm, and evaluate order2 BEFORE cancellation
    order2 = post_draft(
        client,
        f"/api/v1/businesses/{business}/orders",
        approver_headers,
        draft(data["data"]) | {"public_ref": "ORD-CANCEL-2"},
    ).json()
    rev2 = client.get(
        f"/api/v1/businesses/{business}/orders/{order2['id']}/review", headers=approver_headers
    ).json()
    conf2_resp = client.post(
        f"/api/v1/businesses/{business}/orders/{order2['id']}/confirm",
        headers=approver_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": rev2["version"],
            "expected_input_version": rev2["input_version"],
            "expected_financial_revision": rev2["financial_revision"],
            "snapshot_hash": rev2["snapshot_hash"],
            "acknowledged_warning_codes": [
                f["code"] for f in rev2["findings"] if not f["blocking"]
            ],
        },
    )
    assert conf2_resp.status_code == 200, conf2_resp.text
    conf2 = conf2_resp.json()
    conf2_rev = client.get(
        f"/api/v1/businesses/{business}/orders/{order2['id']}/review", headers=approver_headers
    ).json()
    ev2_op = client.post(
        f"/api/v1/businesses/{business}/orders/{order2['id']}/evaluations",
        headers=approver_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "snapshot_id": conf2["snapshot_id"],
            "expected_version": conf2_rev["version"],
            "expected_input_version": conf2_rev["input_version"],
            "expected_financial_revision": conf2_rev["financial_revision"],
        },
    )
    assert ev2_op.status_code == 202, ev2_op.text
    ev2_id = ev2_op.json()["evaluation_id"]

    # Unauthorized role cannot cancel
    o1_detail = client.get(
        f"/api/v1/businesses/{business}/orders/{order1_id}", headers=approver_headers
    ).json()
    cancel_path = f"/api/v1/businesses/{business}/orders/{order1_id}/cancellations"
    cancel_body = {
        "expected_version": o1_detail["version"],
        "expected_financial_revision": rev2["financial_revision"],
        "cancellation_date": "2026-11-25",
        "evidence": "Buyer cancelled order via signed email",
        "cost_statuses": [{"obligation_id": ob_out["id"], "status": "committed"}],
    }
    forbidden = client.post(
        cancel_path,
        headers=lead_headers | {"Idempotency-Key": str(uuid4())},
        json=cancel_body,
    )
    assert forbidden.status_code == 403, forbidden.text
    assert forbidden.json()["error"]["code"] == "ORDER_CANCEL_FORBIDDEN"

    # Stale financial_revision rejected
    stale = client.post(
        cancel_path,
        headers=approver_headers | {"Idempotency-Key": str(uuid4())},
        json=cancel_body | {"expected_financial_revision": rev2["financial_revision"] - 1},
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "STALE_ORDER"

    # Record cancellation with idempotent retry
    cancel_key = str(uuid4())
    cancelled = client.post(
        cancel_path,
        headers=approver_headers | {"Idempotency-Key": cancel_key},
        json=cancel_body,
    )
    assert cancelled.status_code == 201, cancelled.text
    c_view = cancelled.json()
    assert c_view["revision"] == 1
    assert c_view["evidence"] == "Buyer cancelled order via signed email"
    assert c_view["financial_revision"] == rev2["financial_revision"] + 1

    replayed = client.post(
        cancel_path,
        headers=approver_headers | {"Idempotency-Key": cancel_key},
        json=cancel_body,
    )
    assert replayed.status_code == 201, replayed.text
    assert replayed.json()["id"] == c_view["id"]

    conflict = client.post(
        cancel_path,
        headers=approver_headers | {"Idempotency-Key": cancel_key},
        json=cancel_body | {"evidence": "Different evidence"},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    # Affected order2 evaluation is invalidated (cannot accept old evaluation)
    stale_accept = client.post(
        f"/api/v1/businesses/{business}/orders/{order2['id']}/accept",
        headers=approver_headers | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": ev2_id},
    )
    assert stale_accept.status_code == 409, stale_accept.text
    assert stale_accept.json()["error"]["code"] == "STALE_EVALUATION"

    # Cash reflects extinguished receivable & surviving committed supplier payable
    obs_after = client.get(
        f"/api/v1/businesses/{business}/obligations", headers=approver_headers
    ).json()
    ob_in_after = next(o for o in obs_after if o["id"] == ob_in["id"])
    ob_out_after = next(o for o in obs_after if o["id"] == ob_out["id"])
    assert ob_in_after["status"] == "cancelled"
    assert ob_in_after["settled_minor"] == "200000"
    assert ob_in_after["remaining_minor"] == "0"
    assert ob_in_after["cancelled_minor"] == str(int(ob_in["original_amount_minor"]) - 200000)
    assert ob_in_after["forecast_date"] is None

    assert ob_out_after["status"] == "open"
    assert ob_out_after["remaining_minor"] == ob_out["original_amount_minor"]
    assert ob_out_after["cancellation_status"] == "committed"
    assert ob_out_after["forecast_date"] is not None

    # Normal settlement cannot allocate against extinguished receivable
    blocked_settle = client.post(
        f"/api/v1/businesses/{business}/obligations/{ob_in['id']}/settlements",
        headers=approver_headers | {"Idempotency-Key": str(uuid4())},
        json={"amount_minor": "10000", "effective_date": "2026-11-25"},
    )
    assert blocked_settle.status_code == 409, blocked_settle.text
    assert blocked_settle.json()["error"]["code"] == "OBLIGATION_CANCELLED"

    # Re-confirm and evaluate order2: known_cancellations flows into the engine
    rev2_new = client.get(
        f"/api/v1/businesses/{business}/orders/{order2['id']}/review", headers=approver_headers
    ).json()
    conf2_new_resp = client.post(
        f"/api/v1/businesses/{business}/orders/{order2['id']}/confirm",
        headers=approver_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": rev2_new["version"],
            "expected_input_version": rev2_new["input_version"],
            "expected_financial_revision": rev2_new["financial_revision"],
            "snapshot_hash": rev2_new["snapshot_hash"],
            "acknowledged_warning_codes": [
                f["code"] for f in rev2_new["findings"] if not f["blocking"]
            ],
        },
    )
    assert conf2_new_resp.status_code == 200, conf2_new_resp.text
    conf2_new = conf2_new_resp.json()
    conf2_new_rev = client.get(
        f"/api/v1/businesses/{business}/orders/{order2['id']}/review", headers=approver_headers
    ).json()
    ev2_new_op = client.post(
        f"/api/v1/businesses/{business}/orders/{order2['id']}/evaluations",
        headers=approver_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "snapshot_id": conf2_new["snapshot_id"],
            "expected_version": conf2_new_rev["version"],
            "expected_input_version": conf2_new_rev["input_version"],
            "expected_financial_revision": conf2_new_rev["financial_revision"],
        },
    )
    assert ev2_new_op.status_code == 202, ev2_new_op.text
    ev2_new = client.get(
        f"/api/v1/businesses/{business}/evaluations/{ev2_new_op.json()['evaluation_id']}",
        headers=approver_headers,
    )
    assert ev2_new.status_code == 200, ev2_new.text
    base_scenario = ev2_new.json()["as_is"]["scenarios"][0]
    assert base_scenario["cancellations"] is not None
    ef = base_scenario["cancellations"][0]
    assert ef["receipts_removed_minor"] == str(int(ob_in["original_amount_minor"]) - 200000)
    assert ef["costs_committed_minor"] == ob_out["original_amount_minor"]
    assert ef["costs_avoided_minor"] == "0"


def test_cancellation_of_overdue_unpaid_receivable_does_not_infer_receipt(
    database, provisioned, business_calendar
):
    admin, _runtime_url = database
    data = _setup_evaluated_order(
        admin,
        provisioned,
        opening_cash=400_000_000,
        explicit_terms=_acceptance_terms(),
    )
    client: TestClient = data["client"]
    approver_headers = data["owner_headers"]
    business = data["business"]
    order1_id = data["order"]["id"]

    acc1 = client.post(
        f"/api/v1/businesses/{business}/orders/{order1_id}/accept",
        headers=approver_headers | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": data["evaluation"]["id"]},
    )
    assert acc1.status_code == 200, acc1.text

    obs = client.get(f"/api/v1/businesses/{business}/obligations", headers=approver_headers).json()
    ob_in = next(o for o in obs if o["accepted_order_id"] == order1_id and o["direction"] == "in")
    ob_out = next(o for o in obs if o["accepted_order_id"] == order1_id and o["direction"] == "out")

    # Advance calendar past the customer receivable due date without any settlement
    overdue_day = date.fromisoformat(ob_in["due_date"]) + timedelta(days=5)
    business_calendar(overdue_day)

    o1_detail = client.get(
        f"/api/v1/businesses/{business}/orders/{order1_id}", headers=approver_headers
    ).json()
    rev_now = client.get(
        f"/api/v1/businesses/{business}/orders/{order1_id}/review", headers=approver_headers
    ).json()["financial_revision"]

    cancelled = client.post(
        f"/api/v1/businesses/{business}/orders/{order1_id}/cancellations",
        headers=approver_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": o1_detail["version"],
            "expected_financial_revision": rev_now,
            "cancellation_date": overdue_day.isoformat(),
            "evidence": "Customer defaulted after due date",
            "cost_statuses": [{"obligation_id": ob_out["id"], "status": "avoided"}],
        },
    )
    assert cancelled.status_code == 201, cancelled.text

    # Cash shows extinguished receivable (0 settled) and avoided payable (0 remaining)
    obs_after = client.get(
        f"/api/v1/businesses/{business}/obligations", headers=approver_headers
    ).json()
    ob_in_after = next(o for o in obs_after if o["id"] == ob_in["id"])
    ob_out_after = next(o for o in obs_after if o["id"] == ob_out["id"])
    assert ob_in_after["status"] == "cancelled"
    assert ob_in_after["settled_minor"] == "0"
    assert ob_in_after["remaining_minor"] == "0"
    assert ob_out_after["status"] == "avoided"
    assert ob_out_after["remaining_minor"] == "0"

    # Evaluate a new order after cancellation: no receipt inferred from passed due date
    order2 = post_draft(
        client,
        f"/api/v1/businesses/{business}/orders",
        approver_headers,
        draft(data["data"])
        | {
            "public_ref": "ORD-POST-OVERDUE",
            "order_date": overdue_day.isoformat(),
            "delivery_date": (overdue_day + timedelta(days=5)).isoformat(),
            "supplier_cost": {
                "event_date": (overdue_day + timedelta(days=2)).isoformat(),
                "amount_minor": "200000",
            },
        },
    ).json()
    rev2 = client.get(
        f"/api/v1/businesses/{business}/orders/{order2['id']}/review", headers=approver_headers
    ).json()
    conf2_resp = client.post(
        f"/api/v1/businesses/{business}/orders/{order2['id']}/confirm",
        headers=approver_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": rev2["version"],
            "expected_input_version": rev2["input_version"],
            "expected_financial_revision": rev2["financial_revision"],
            "snapshot_hash": rev2["snapshot_hash"],
            "acknowledged_warning_codes": [
                f["code"] for f in rev2["findings"] if not f["blocking"]
            ],
        },
    )
    assert conf2_resp.status_code == 200, conf2_resp.text
    conf2 = conf2_resp.json()
    conf2_rev = client.get(
        f"/api/v1/businesses/{business}/orders/{order2['id']}/review", headers=approver_headers
    ).json()
    ev2_op = client.post(
        f"/api/v1/businesses/{business}/orders/{order2['id']}/evaluations",
        headers=approver_headers | {"Idempotency-Key": str(uuid4())},
        json={
            "snapshot_id": conf2["snapshot_id"],
            "expected_version": conf2_rev["version"],
            "expected_input_version": conf2_rev["input_version"],
            "expected_financial_revision": conf2_rev["financial_revision"],
        },
    )
    assert ev2_op.status_code == 202, ev2_op.text
    ev2 = client.get(
        f"/api/v1/businesses/{business}/evaluations/{ev2_op.json()['evaluation_id']}",
        headers=approver_headers,
    )
    assert ev2.status_code == 200, ev2.text
    ef = ev2.json()["as_is"]["scenarios"][0]["cancellations"][0]
    assert ef["received_minor"] == "0"
    assert ef["refundable_received_minor"] == "0"
    assert ef["costs_avoided_minor"] == ob_out["original_amount_minor"]


def _assert_business_forecast_parity(client, headers, base, series, scenario="base"):
    response = client.get(f"{base}/cash-forecast", headers=headers, params={"days": 90})
    assert response.status_code == 200, response.text
    forecast = response.json()
    assert forecast["status"] == "calculated", forecast
    days = next(s["days"] for s in forecast["scenarios"] if s["scenario"] == scenario)
    evaluated = {p["date"]: p for p in series["points"]}
    assert days[0]["date"] in evaluated
    for day in days:
        point = evaluated.get(day["date"])
        if point is not None:
            assert day["closing_minor"] == point["baseline_close_minor"], day
            assert day["trough_minor"] == point["baseline_trough_minor"], day


def _confirm_and_evaluate_order(client, headers, base, order_id):
    review = client.get(f"{base}/orders/{order_id}/review", headers=headers).json()
    confirmed = client.post(
        f"{base}/orders/{order_id}/confirm",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": review["version"],
            "expected_input_version": review["input_version"],
            "expected_financial_revision": review["financial_revision"],
            "snapshot_hash": review["snapshot_hash"],
            "acknowledged_warning_codes": [
                f["code"] for f in review["findings"] if not f["blocking"]
            ],
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    review = client.get(f"{base}/orders/{order_id}/review", headers=headers).json()
    evaluated = client.post(
        f"{base}/orders/{order_id}/evaluations",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={
            "snapshot_id": confirmed.json()["snapshot_id"],
            "expected_version": review["version"],
            "expected_input_version": review["input_version"],
            "expected_financial_revision": review["financial_revision"],
        },
    )
    assert evaluated.status_code == 202, evaluated.text
    return review, confirmed.json(), evaluated.json()["evaluation_id"]


def test_accepted_order_receivable_certainty_partial_settlement_and_date_rules(
    database, provisioned, business_calendar
):
    business_calendar(date(2026, 11, 25))
    admin, _ = database
    setup = _setup_evaluated_order(
        admin,
        provisioned,
        opening_cash=400_000_000,
        explicit_terms=_acceptance_terms(),
    )
    client = setup["client"]
    owner = setup["owner_headers"]
    business = setup["business"]
    base = f"/api/v1/businesses/{business}"

    accepted = client.post(
        f"{base}/orders/{setup['order']['id']}/accept",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": setup["evaluation"]["id"]},
    )
    assert accepted.status_code == 200, accepted.text

    obligations = client.get(f"{base}/obligations", headers=owner).json()
    receivable = next(
        ob
        for ob in obligations
        if ob["accepted_order_id"] == setup["order"]["id"] and ob["direction"] == "in"
    )
    partial = client.post(
        f"{base}/obligations/{receivable['id']}/settlements",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "amount_minor": "50000000",
            "effective_date": "2026-11-25",
            "reference": "PART-1",
        },
    )
    assert partial.status_code == 201, partial.text

    order2 = client.post(
        f"{base}/orders",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "public_ref": "PO-AR-STRESS-2",
            "customer_id": str(setup["data"]["customer"]),
            "order_date": "2026-11-25",
            "delivery_date": "2026-12-10",
            "payment_days": 45,
            "order_value_minor": "200000000",
            "supplier_cost": None,
        },
    )
    assert order2.status_code == 201, order2.text
    order2_id = order2.json()["id"]

    review, _snap, eval2_id = _confirm_and_evaluate_order(client, owner, base, order2_id)
    reviewed_ar = next(ob for ob in review["obligations"] if ob["id"] == receivable["id"])
    assert reviewed_ar["certainty"] == "expected"
    assert reviewed_ar["event_date"] == "2027-01-09"
    assert reviewed_ar["amount_minor"] == "150000000"
    assert reviewed_ar["forecast_date"] == "2027-01-09"
    assert reviewed_ar["forecast_status"] == "original"

    def baseline_by_scenario(eval_id, scenario):
        resp = client.get(
            f"{base}/evaluations/{eval_id}/series",
            params={"option_key": "accept_as_is", "scenario": scenario},
            headers=owner,
        )
        assert resp.status_code == 200, resp.text
        _assert_business_forecast_parity(client, owner, base, resp.json(), scenario)
        return {p["date"]: p["baseline_close_minor"] for p in resp.json()["points"]}

    base_series = baseline_by_scenario(eval2_id, "base")
    downside_series = baseline_by_scenario(eval2_id, "downside")
    severe_series = baseline_by_scenario(eval2_id, "severe")

    # Actual settlement appears once on its actual date in all scenarios.
    for series in (base_series, downside_series, severe_series):
        assert series["2026-11-25"] == "450000000"
        assert series["2026-12-03"] == "325000000"

    # Forecastable remainder (150_000_000) moves by 0, 5, and 15 days.
    assert base_series["2027-01-08"] == "325000000"
    assert base_series["2027-01-09"] == "475000000"
    assert downside_series["2027-01-09"] == "325000000"
    assert downside_series["2027-01-13"] == "325000000"
    assert downside_series["2027-01-14"] == "475000000"
    assert severe_series["2027-01-14"] == "325000000"
    assert severe_series["2027-01-23"] == "325000000"
    assert severe_series["2027-01-24"] == "475000000"

    # Revise expected date to 2027-01-12 while keeping original due date 2027-01-09.
    revised = client.post(
        f"{base}/obligations/{receivable['id']}/date-revisions",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_revision": 0,
            "expected_date": "2027-01-12",
            "reason": "Customer requested 3-day extension",
        },
    )
    assert revised.status_code == 201, revised.text
    obs_after_rev = client.get(f"{base}/obligations", headers=owner).json()
    rev_ar = next(ob for ob in obs_after_rev if ob["id"] == receivable["id"])
    assert rev_ar["due_date"] == "2027-01-09"
    assert rev_ar["forecast_date"] == "2027-01-12"
    assert rev_ar["forecast_status"] == "revised"

    _rev2, _snap2, eval2_rev_id = _confirm_and_evaluate_order(client, owner, base, order2_id)
    assert baseline_by_scenario(eval2_rev_id, "base")["2027-01-12"] == "475000000"
    assert baseline_by_scenario(eval2_rev_id, "downside")["2027-01-16"] == "325000000"
    assert baseline_by_scenario(eval2_rev_id, "downside")["2027-01-17"] == "475000000"
    assert baseline_by_scenario(eval2_rev_id, "severe")["2027-01-26"] == "325000000"
    assert baseline_by_scenario(eval2_rev_id, "severe")["2027-01-27"] == "475000000"

    # Advance past both original due date and revised expected date -> overdue without revised date.
    business_calendar(date(2027, 1, 13))
    obs_overdue = client.get(f"{base}/obligations", headers=owner).json()
    overdue_ar = next(ob for ob in obs_overdue if ob["id"] == receivable["id"])
    assert overdue_ar["remaining_minor"] == "150000000"
    assert overdue_ar["due_date"] == "2027-01-09"
    assert overdue_ar["forecast_status"] == "unscheduled"
    assert overdue_ar["forecast_date"] is None

    order3 = client.post(
        f"{base}/orders",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "public_ref": "PO-AR-OVERDUE-3",
            "customer_id": str(setup["data"]["customer"]),
            "order_date": "2027-01-13",
            "delivery_date": "2027-01-20",
            "payment_days": 30,
            "order_value_minor": "200000000",
            "supplier_cost": None,
        },
    )
    assert order3.status_code == 201, order3.text
    order3_id = order3.json()["id"]
    review3, _snap3, eval3_id = _confirm_and_evaluate_order(client, owner, base, order3_id)
    review3_ar = next(ob for ob in review3["obligations"] if ob["id"] == receivable["id"])
    assert review3_ar["forecast_status"] == "unscheduled"
    assert review3_ar["forecast_date"] is None
    assert review3_ar["forecast_amount_minor"] == "0"

    for sc in ("base", "downside", "severe"):
        pts = baseline_by_scenario(eval3_id, sc)
        assert all(val == "325000000" for dt, val in pts.items() if dt >= "2027-01-13")


def test_pre_rollout_affected_forecast_preserved_but_blocked_at_action_boundary(
    database, provisioned, business_calendar
):
    business_calendar(date(2026, 11, 25))
    admin, _ = database
    setup = _setup_evaluated_order(
        admin,
        provisioned,
        opening_cash=400_000_000,
        explicit_terms=_acceptance_terms(),
    )
    client = setup["client"]
    owner = setup["owner_headers"]
    business = setup["business"]
    base = f"/api/v1/businesses/{business}"

    accepted = client.post(
        f"{base}/orders/{setup['order']['id']}/accept",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": setup["evaluation"]["id"]},
    )
    assert accepted.status_code == 200, accepted.text

    order2 = client.post(
        f"{base}/orders",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "public_ref": "PO-PREROLLOUT-2",
            "customer_id": str(setup["data"]["customer"]),
            "order_date": "2026-11-25",
            "delivery_date": "2026-12-10",
            "payment_terms": {"remaining_date": "2027-01-09"},
            "order_value_minor": "200000000",
            "costs": [
                {
                    "id": "supplier", "kind": "supplier_payment", "amount_minor": "0",
                    "date": "2026-12-03",
                }
            ],
        },
    )
    assert order2.status_code == 201, order2.text
    order2_id = order2.json()["id"]
    _rev, snap, eval2_id = _confirm_and_evaluate_order(client, owner, base, order2_id)

    bundle_body = {
        "evaluation_id": eval2_id,
        "option_key": "accept_as_is",
        "recipient": "customer@example.com",
        "expected_version": _rev["version"],
        "expected_input_version": _rev["input_version"],
        "expected_financial_revision": _rev["financial_revision"],
    }
    bundle_resp = client.post(
        f"{base}/orders/{order2_id}/bundles",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json=bundle_body,
    )
    assert bundle_resp.status_code == 201, bundle_resp.text
    bundle = bundle_resp.json()

    # Simulate pre-rollout snapshot where Accepted order receivable omitted certainty (confirmed).
    with admin.begin() as db:
        db.execute(
            text("""
            UPDATE mobile.input_snapshot
            SET payload = jsonb_set(
                payload,
                '{obligations}',
                (
                    SELECT jsonb_agg(
                        CASE
                            WHEN ob->>'source' = 'Accepted order' AND ob->>'direction' = 'in'
                            THEN ob - 'certainty'
                            ELSE ob
                        END
                    )
                    FROM jsonb_array_elements(payload->'obligations') AS ob
                )
            )
            WHERE business_id = :business AND id = :snap_id
            """),
            {"business": business, "snap_id": snap["snapshot_id"]},
        )

    # Affected older evaluation and series remain readable as history, marked stale.
    old_eval = client.get(f"{base}/evaluations/{eval2_id}", headers=owner)
    assert old_eval.status_code == 200, old_eval.text
    assert old_eval.json()["is_stale"] is True
    old_series = client.get(
        f"{base}/evaluations/{eval2_id}/series",
        params={"option_key": "accept_as_is", "scenario": "base"},
        headers=owner,
    )
    assert old_series.status_code == 200, old_series.text
    old_review = client.get(f"{base}/orders/{order2_id}/review", headers=owner).json()
    assert old_review["is_stale"] is True
    assert old_review["confirmed_snapshot"] is None

    # Action boundaries reject the affected forecast until refreshed.
    accept_stale = client.post(
        f"{base}/orders/{order2_id}/accept",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": eval2_id},
    )
    assert accept_stale.status_code == 409
    assert accept_stale.json()["error"]["code"] == "STALE_EVALUATION"

    prepare_stale = client.post(
        f"{base}/orders/{order2_id}/bundles",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json=bundle_body,
    )
    assert prepare_stale.status_code == 409
    assert prepare_stale.json()["error"]["code"] == "STALE_EVALUATION"

    step_up_stale = client.post(
        "/api/v1/auth/step-up",
        headers=owner,
        json={
            "business_id": str(business),
            "bundle_id": bundle["id"],
            "bundle_hash": bundle["bundle_hash"],
            "purpose": "send_message",
            "password": setup["data"]["password"],
        },
    )
    assert step_up_stale.status_code == 409
    assert step_up_stale.json()["error"]["code"] == "STALE_BUNDLE"

    # Fresh confirmation and evaluation unblock acceptance.
    _new_rev, _new_snap, new_eval_id = _confirm_and_evaluate_order(client, owner, base, order2_id)
    new_eval = client.get(f"{base}/evaluations/{new_eval_id}", headers=owner)
    assert new_eval.status_code == 200
    assert new_eval.json()["is_stale"] is False

    accept_fresh = client.post(
        f"{base}/orders/{order2_id}/accept",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": new_eval_id},
    )
    assert accept_fresh.status_code == 200, accept_fresh.text


def test_cancellation_flows_in_forecast_and_distinct_profit(
    database, provisioned, business_calendar
):
    admin, _runtime_url = database
    data = _setup_evaluated_order(
        admin,
        provisioned,
        opening_cash=400_000_000,
        explicit_terms=_acceptance_terms(),
    )
    client: TestClient = data["client"]
    owner = data["owner_headers"]
    business = data["business"]
    base = f"/api/v1/businesses/{business}"
    order1_id = data["order"]["id"]

    acc1 = client.post(
        f"{base}/orders/{order1_id}/accept",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": data["evaluation"]["id"]},
    )
    assert acc1.status_code == 200, acc1.text

    # Record a 300,000 minor customer receipt on order1 as receipt evidence
    obligations = client.get(f"{base}/obligations", headers=owner).json()
    ob_in = next(
        o for o in obligations if o["accepted_order_id"] == order1_id and o["direction"] == "in"
    )
    ob_out = next(
        o for o in obligations if o["accepted_order_id"] == order1_id and o["direction"] == "out"
    )
    settle_in = client.post(
        f"{base}/obligations/{ob_in['id']}/settlements",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "amount_minor": "300000",
            "effective_date": "2026-11-25",
            "reference": "ADV-1",
        },
    )
    assert settle_in.status_code == 201, settle_in.text

    # Create a second order to evaluate after cancellation
    order2 = post_draft(
        client,
        f"{base}/orders",
        owner,
        draft(data["data"]) | {"public_ref": "ORD-FLOW-2"},
    ).json()
    rev1 = client.get(f"{base}/orders/{order1_id}/review", headers=owner).json()
    cancel_resp = client.post(
        f"{base}/orders/{order1_id}/cancellations",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": rev1["version"],
            "expected_financial_revision": rev1["financial_revision"],
            "cancellation_date": "2026-11-25",
            "evidence": "Buyer cancelled via signed letter",
            "cost_statuses": [{"obligation_id": ob_out["id"], "status": "committed"}],
            "unrecovered_spend": "partly_written_off",
            "written_off_amount_minor": "100000",
            "flows": [
                {
                    "kind": "advance_refund",
                    "amount_minor": "200000",
                    "effective_date": "2026-12-05",
                    "certainty": "confirmed",
                    "note": "Agreed partial refund",
                },
                {
                    "kind": "supplier_cancellation_charge",
                    "amount_minor": "50000",
                    "effective_date": "2026-12-06",
                    "certainty": "confirmed",
                },
                {
                    "kind": "customer_compensation",
                    "amount_minor": "30000",
                    "effective_date": "2026-12-07",
                    "certainty": "expected",
                },
                {
                    "kind": "salvage_proceeds",
                    "amount_minor": "40000",
                    "effective_date": "2026-12-08",
                    "certainty": "expected",
                },
            ],
        },
    )
    assert cancel_resp.status_code == 201, cancel_resp.text
    c_view = cancel_resp.json()
    assert c_view["advance_outcome"] == "refunded"
    assert len(c_view["flows"]) == 4
    assert {f["kind"]: f["remaining_minor"] for f in c_view["flows"]} == {
        "advance_refund": "200000",
        "supplier_cancellation_charge": "50000",
        "customer_compensation": "30000",
        "salvage_proceeds": "40000",
    }

    # Confirm and evaluate order2: agreed flows appear in cancellation effect & series
    _rev2, _snap2, eval2_id = _confirm_and_evaluate_order(client, owner, base, order2["id"])
    ev2 = client.get(f"{base}/evaluations/{eval2_id}", headers=owner).json()
    base_sc = ev2["as_is"]["scenarios"][0]
    ef = base_sc["cancellations"][0]
    assert ef["received_minor"] == "300000"
    assert ef["refunded_minor"] == "200000"
    assert ef["retained_minor"] == "100000"
    assert ef["supplier_charges_minor"] == "50000"
    assert ef["compensation_received_minor"] == "30000"
    assert ef["salvage_proceeds_minor"] == "40000"
    assert ef["confirmed_loss_minor"] == "100000"
    # Projected profit of order2 remains distinct from cancellation cash effects
    assert int(ev2["as_is"]["base_incremental_profit_minor"]) > 0
    assert ef["cash_effect_minor"] != ev2["as_is"]["base_incremental_profit_minor"]

    series = client.get(
        f"{base}/evaluations/{eval2_id}/series",
        params={"option_key": "accept_as_is", "scenario": "base"},
        headers=owner,
    ).json()
    by_date = {pt["date"]: pt for pt in series["points"]}
    assert any(d == "2026-12-05" for d in by_date)
    assert any(d == "2026-12-06" for d in by_date)
    assert any(d == "2026-12-07" for d in by_date)
    assert any(d == "2026-12-08" for d in by_date)


def test_unsupported_refund_produces_reviewable_conflict_and_blocks_posting(
    database, provisioned, business_calendar
):
    admin, _runtime_url = database
    data = _setup_evaluated_order(
        admin,
        provisioned,
        opening_cash=400_000_000,
        explicit_terms=_acceptance_terms(),
    )
    client: TestClient = data["client"]
    owner = data["owner_headers"]
    business = data["business"]
    base = f"/api/v1/businesses/{business}"
    order1_id = data["order"]["id"]

    acc1 = client.post(
        f"{base}/orders/{order1_id}/accept",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": data["evaluation"]["id"]},
    )
    assert acc1.status_code == 200, acc1.text

    obligations = client.get(f"{base}/obligations", headers=owner).json()
    ob_in = next(
        o for o in obligations if o["accepted_order_id"] == order1_id and o["direction"] == "in"
    )
    ob_out = next(
        o for o in obligations if o["accepted_order_id"] == order1_id and o["direction"] == "out"
    )
    # Only 200,000 receipt evidence recorded
    settle_in = client.post(
        f"{base}/obligations/{ob_in['id']}/settlements",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"amount_minor": "200000", "effective_date": "2026-11-25"},
    )
    assert settle_in.status_code == 201, settle_in.text

    order2 = post_draft(
        client,
        f"{base}/orders",
        owner,
        draft(data["data"]) | {"public_ref": "ORD-UNSUP-2"},
    ).json()
    rev1 = client.get(f"{base}/orders/{order1_id}/review", headers=owner).json()
    # Record cancellation with 500,000 refund (exceeds 200,000 receipt evidence)
    cancel_resp = client.post(
        f"{base}/orders/{order1_id}/cancellations",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": rev1["version"],
            "expected_financial_revision": rev1["financial_revision"],
            "cancellation_date": "2026-11-25",
            "evidence": "Buyer requested 500k refund",
            "cost_statuses": [{"obligation_id": ob_out["id"], "status": "committed"}],
            "flows": [
                {
                    "kind": "advance_refund",
                    "amount_minor": "500000",
                    "effective_date": "2026-12-05",
                    "certainty": "confirmed",
                }
            ],
        },
    )
    assert cancel_resp.status_code == 201, cancel_resp.text
    flow_id = cancel_resp.json()["flows"][0]["id"]

    # Review flags the unsupported refund as a blocking conflict
    rev2 = client.get(f"{base}/orders/{order2['id']}/review", headers=owner).json()
    assert rev2["snapshot_hash"] is None
    assert any(
        f["code"] == "CANCELLATION_REFUND_EXCEEDS_RECEIPTS" and f["blocking"]
        for f in rev2["findings"]
    )

    response = client.get(f"{base}/cash-forecast", headers=owner)
    assert response.status_code == 200, response.text
    forecast = response.json()
    assert forecast["status"] == "blocked_data_conflict"
    assert "CANCELLATION_REFUND_EXCEEDS_RECEIPTS" in forecast["reason_codes"]
    assert "scenarios" not in forecast

    # Actual posting exceeding receipt evidence is rejected (no actual posting created)
    bad_post = client.post(
        f"{base}/cancellation-flows/{flow_id}/postings",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"amount_minor": "300000", "effective_date": "2026-11-25"},
    )
    assert bad_post.status_code == 409, bad_post.text
    assert bad_post.json()["error"]["code"] == "REFUND_EXCEEDS_RECEIPT_EVIDENCE"


def test_partial_actual_refund_counts_once_and_forecasts_remainder(
    database, provisioned, business_calendar
):
    admin, _runtime_url = database
    data = _setup_evaluated_order(
        admin,
        provisioned,
        opening_cash=400_000_000,
        explicit_terms=_acceptance_terms(),
    )
    client: TestClient = data["client"]
    owner = data["owner_headers"]
    business = data["business"]
    base = f"/api/v1/businesses/{business}"
    order1_id = data["order"]["id"]

    acc1 = client.post(
        f"{base}/orders/{order1_id}/accept",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": data["evaluation"]["id"]},
    )
    assert acc1.status_code == 200, acc1.text

    obligations = client.get(f"{base}/obligations", headers=owner).json()
    ob_in = next(
        o for o in obligations if o["accepted_order_id"] == order1_id and o["direction"] == "in"
    )
    ob_out = next(
        o for o in obligations if o["accepted_order_id"] == order1_id and o["direction"] == "out"
    )
    settle_in = client.post(
        f"{base}/obligations/{ob_in['id']}/settlements",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"amount_minor": "500000", "effective_date": "2026-11-25"},
    )
    assert settle_in.status_code == 201, settle_in.text

    order2 = post_draft(
        client,
        f"{base}/orders",
        owner,
        draft(data["data"]) | {"public_ref": "ORD-PARTIAL-2"},
    ).json()
    rev1 = client.get(f"{base}/orders/{order1_id}/review", headers=owner).json()
    cancel_resp = client.post(
        f"{base}/orders/{order1_id}/cancellations",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": rev1["version"],
            "expected_financial_revision": rev1["financial_revision"],
            "cancellation_date": "2026-11-25",
            "evidence": "Buyer agreed to 300k refund",
            "cost_statuses": [{"obligation_id": ob_out["id"], "status": "avoided"}],
            "flows": [
                {
                    "kind": "advance_refund",
                    "amount_minor": "300000",
                    "effective_date": "2026-12-05",
                    "certainty": "confirmed",
                }
            ],
        },
    )
    assert cancel_resp.status_code == 201, cancel_resp.text
    flow_id = cancel_resp.json()["flows"][0]["id"]

    # Record partial actual refund of 120,000 on 2026-11-25 with idempotent retry
    post_key = str(uuid4())
    post_body = {
        "amount_minor": "120000",
        "effective_date": "2026-11-25",
        "reference": "REF-PART-1",
    }
    p1 = client.post(
        f"{base}/cancellation-flows/{flow_id}/postings",
        headers=owner | {"Idempotency-Key": post_key},
        json=post_body,
    )
    assert p1.status_code == 201, p1.text
    assert p1.json()["flow"]["settled_minor"] == "120000"
    assert p1.json()["flow"]["remaining_minor"] == "180000"
    assert p1.json()["cash_posting"]["cancellation_flow_id"] == flow_id

    # Idempotent retry returns same receipt without duplicating cash posting
    p1_retry = client.post(
        f"{base}/cancellation-flows/{flow_id}/postings",
        headers=owner | {"Idempotency-Key": post_key},
        json=post_body,
    )
    assert p1_retry.status_code == 201, p1_retry.text
    assert p1_retry.json()["cash_posting"]["id"] == p1.json()["cash_posting"]["id"]

    # Idempotency conflict with different payload
    p1_conflict = client.post(
        f"{base}/cancellation-flows/{flow_id}/postings",
        headers=owner | {"Idempotency-Key": post_key},
        json=post_body | {"amount_minor": "100000"},
    )
    assert p1_conflict.status_code == 409
    assert p1_conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    # Over-allocation check: cannot post 200,000 when only 180,000 remains
    over_post = client.post(
        f"{base}/cancellation-flows/{flow_id}/postings",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"amount_minor": "200000", "effective_date": "2026-11-25"},
    )
    assert over_post.status_code == 409
    assert over_post.json()["error"]["code"] == "OVER_ALLOCATION"

    # Verify cash-postings and cancellation-flows list
    flows_list = client.get(f"{base}/cancellation-flows", headers=owner).json()
    assert len(flows_list) == 1
    assert flows_list[0]["remaining_minor"] == "180000"
    postings = client.get(f"{base}/cash-postings", headers=owner).json()
    flow_postings = [p for p in postings if p["cancellation_flow_id"] == flow_id]
    assert len(flow_postings) == 1
    assert flow_postings[0]["amount_minor"] == "120000"

    # Evaluate order2: only remaining 180,000 stays in forecast; 120,000 is actual on 2026-11-25
    _rev2, _snap2, eval2_id = _confirm_and_evaluate_order(client, owner, base, order2["id"])
    ev2 = client.get(f"{base}/evaluations/{eval2_id}", headers=owner).json()
    series = client.get(
        f"{base}/evaluations/{eval2_id}/series",
        headers=owner,
        params={"option_key": "accept_as_is", "scenario": "base"},
    )
    assert series.status_code == 200, series.text
    _assert_business_forecast_parity(client, owner, base, series.json())
    ef = ev2["as_is"]["scenarios"][0]["cancellations"][0]
    assert ef["refunded_minor"] == "180000"

    # Settle remaining 180,000: next evaluation has 0 forecasted refund
    p2 = client.post(
        f"{base}/cancellation-flows/{flow_id}/postings",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"amount_minor": "180000", "effective_date": "2026-11-25", "reference": "REF-PART-2"},
    )
    assert p2.status_code == 201, p2.text
    assert p2.json()["flow"]["remaining_minor"] == "0"
    _rev3, _snap3, eval3_id = _confirm_and_evaluate_order(client, owner, base, order2["id"])
    ev3 = client.get(f"{base}/evaluations/{eval3_id}", headers=owner).json()
    ef3 = ev3["as_is"]["scenarios"][0]["cancellations"][0]
    assert ef3["refunded_minor"] == "0"


def test_cancellation_pending_cheque_late_clearance_dishonour_and_reconciliation(
    database, provisioned, business_calendar
):
    admin, _runtime_url = database
    data = _setup_evaluated_order(
        admin,
        provisioned,
        opening_cash=400_000_000,
        explicit_terms=_acceptance_terms(),
    )
    client: TestClient = data["client"]
    owner = data["owner_headers"]
    viewer = data["viewer_headers"]
    business = data["business"]
    base = f"/api/v1/businesses/{business}"
    order1_id = data["order"]["id"]
    today = date.fromisoformat(data["order"]["order_date"])

    acc1 = client.post(
        f"{base}/orders/{order1_id}/accept",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": data["evaluation"]["id"]},
    )
    assert acc1.status_code == 200, acc1.text

    obs = client.get(f"{base}/obligations", headers=owner).json()
    ob_in = next(o for o in obs if o["accepted_order_id"] == order1_id and o["direction"] == "in")
    ob_out = next(o for o in obs if o["accepted_order_id"] == order1_id and o["direction"] == "out")

    # Record a pending cheque and deposit it before cancellation.
    cheque_resp = client.post(
        f"{base}/obligations/{ob_in['id']}/cheques",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "amount_minor": "500000",
            "effective_date": today.isoformat(),
            "reference": "CHQ-POST-CANCEL-1",
        },
    )
    assert cheque_resp.status_code == 201, cheque_resp.text
    cheque = cheque_resp.json()

    dep_date = today + timedelta(days=1)
    business_calendar(dep_date)
    dep_resp = client.post(
        f"{base}/cheques/{cheque['id']}/transitions",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"status": "deposited", "effective_date": dep_date.isoformat()},
    )
    assert dep_resp.status_code == 201, dep_resp.text

    # Record full cancellation while cheque is pending (deposited).
    cancel_date = today + timedelta(days=2)
    business_calendar(cancel_date)
    o1_detail = client.get(f"{base}/orders/{order1_id}", headers=owner).json()
    rev_before_cancel = client.get(f"{base}/orders/{order1_id}/review", headers=owner).json()[
        "financial_revision"
    ]
    cancelled = client.post(
        f"{base}/orders/{order1_id}/cancellations",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": o1_detail["version"],
            "expected_financial_revision": rev_before_cancel,
            "cancellation_date": cancel_date.isoformat(),
            "evidence": "Buyer cancelled after handing over cheque",
            "cost_statuses": [{"obligation_id": ob_out["id"], "status": "avoided"}],
        },
    )
    assert cancelled.status_code == 201, cancelled.text
    cancel_body = cancelled.json()
    assert len(cancel_body["pending_cheques"]) == 1
    assert cancel_body["pending_cheques"][0]["cheque_id"] == cheque["id"]
    assert cancel_body["pending_cheques"][0]["status"] == "deposited"
    assert cancel_body["pending_cheques"][0]["amount_minor"] == "500000"

    listed_cancels = client.get(f"{base}/orders/{order1_id}/cancellations", headers=owner).json()
    assert len(listed_cancels[0]["pending_cheques"]) == 1

    # Extinguished receivable remains non-collectible.
    assert (
        client.post(
            f"{base}/obligations/{ob_in['id']}/settlements",
            headers=owner | {"Idempotency-Key": str(uuid4())},
            json={"amount_minor": "100000", "effective_date": cancel_date.isoformat()},
        ).status_code
        == 409
    )
    new_chq_blocked = client.post(
        f"{base}/obligations/{ob_in['id']}/cheques",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "amount_minor": "100000",
            "effective_date": cancel_date.isoformat(),
            "reference": "CHQ-AFTER-CANCEL",
        },
    )
    assert new_chq_blocked.status_code == 409
    assert new_chq_blocked.json()["error"]["code"] == "OBLIGATION_CANCELLED"

    # Evaluate a second order while cheque is still pending: pending cheque must not forecast cash.
    order2 = post_draft(
        client,
        f"{base}/orders",
        owner,
        draft(data["data"])
        | {
            "public_ref": "ORD-CHQ-CANCEL-2",
            "order_date": cancel_date.isoformat(),
            "delivery_date": (cancel_date + timedelta(days=10)).isoformat(),
            "supplier_cost": {
                "event_date": (cancel_date + timedelta(days=3)).isoformat(),
                "amount_minor": "200000",
            },
        },
    ).json()
    _r2, _s2, eval_pending_id = _confirm_and_evaluate_order(client, owner, base, order2["id"])
    series_pending = client.get(
        f"{base}/evaluations/{eval_pending_id}/series",
        params={"option_key": "accept_as_is", "scenario": "base"},
        headers=owner,
    ).json()
    _assert_business_forecast_parity(client, owner, base, series_pending)
    baseline_pending = {
        pt["date"]: int(pt["baseline_close_minor"]) for pt in series_pending["points"]
    }

    # Cheque clears AFTER cancellation: recorded once as actual cash, unallocated, flagged.
    clear_date = today + timedelta(days=4)
    business_calendar(clear_date)
    clear_key = str(uuid4())
    clear_payload = {
        "status": "cleared",
        "effective_date": clear_date.isoformat(),
        "reference": "CLR-POST-CANCEL",
    }
    cleared = client.post(
        f"{base}/cheques/{cheque['id']}/transitions",
        headers=owner | {"Idempotency-Key": clear_key},
        json=clear_payload,
    )
    assert cleared.status_code == 201, cleared.text
    cleared_body = cleared.json()
    assert cleared_body["status"] == "cleared"
    assert cleared_body["reconciliation_required"] is True
    cleared_entry = next(h for h in cleared_body["history"] if h["status"] == "cleared")
    assert cleared_entry["allocated_minor"] == "0"
    assert cleared_entry["reconciliation_minor"] == "500000"
    assert cleared_entry["post_cancellation_reconciliation_required"] is True

    # Exact idempotent retry returns the same ChequeView without duplicating cash_posting.
    cleared_retry = client.post(
        f"{base}/cheques/{cheque['id']}/transitions",
        headers=owner | {"Idempotency-Key": clear_key},
        json=clear_payload,
    )
    assert cleared_retry.status_code == 201
    assert cleared_retry.json() == cleared_body

    postings = client.get(f"{base}/cash-postings", headers=owner).json()
    clearance_postings = [
        p
        for p in postings
        if p["kind"] == "cheque_clearance" and p["reference"] == "CLR-POST-CANCEL"
    ]
    assert len(clearance_postings) == 1
    assert clearance_postings[0]["direction"] == "in"
    assert clearance_postings[0]["amount_minor"] == "500000"
    assert clearance_postings[0]["effective_date"] == clear_date.isoformat()

    # Cancelled receivable stays extinguished and unsettled.
    obs_after_clear = client.get(f"{base}/obligations", headers=owner).json()
    ob_in_after = next(o for o in obs_after_clear if o["id"] == ob_in["id"])
    assert ob_in_after["status"] == "cancelled"
    assert ob_in_after["settled_minor"] == "0"
    assert ob_in_after["remaining_minor"] == "0"

    # Later evaluation reflects the actual bank credit once without reopening ob_in.
    _r2c, _s2c, eval_cleared_id = _confirm_and_evaluate_order(client, owner, base, order2["id"])
    series_cleared = client.get(
        f"{base}/evaluations/{eval_cleared_id}/series",
        params={"option_key": "accept_as_is", "scenario": "base"},
        headers=owner,
    ).json()
    baseline_cleared = {
        pt["date"]: int(pt["baseline_close_minor"]) for pt in series_cleared["points"]
    }
    assert (
        baseline_cleared[clear_date.isoformat()] - baseline_pending[clear_date.isoformat()]
        == 500000
    )

    # Reconcile action: viewer forbidden, owner reconciles idempotently, duplicate rejected.
    reconcile_key = str(uuid4())
    reconcile_body = {"note": "Confirmed bank credit held pending customer refund decision"}
    assert (
        client.post(
            f"{base}/cheques/{cheque['id']}/reconcile",
            headers=viewer | {"Idempotency-Key": str(uuid4())},
            json=reconcile_body,
        ).status_code
        == 403
    )
    reconciled = client.post(
        f"{base}/cheques/{cheque['id']}/reconcile",
        headers=owner | {"Idempotency-Key": reconcile_key},
        json=reconcile_body,
    )
    assert reconciled.status_code == 201, reconciled.text
    rec_body = reconciled.json()
    assert rec_body["reconciliation_required"] is False
    assert rec_body["reconciled_at"] is not None
    assert rec_body["reconciliation_note"] == reconcile_body["note"]

    rec_retry = client.post(
        f"{base}/cheques/{cheque['id']}/reconcile",
        headers=owner | {"Idempotency-Key": reconcile_key},
        json=reconcile_body,
    )
    assert rec_retry.status_code == 201
    assert rec_retry.json() == rec_body

    rec_dup = client.post(
        f"{base}/cheques/{cheque['id']}/reconcile",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json=reconcile_body,
    )
    assert rec_dup.status_code == 409
    assert rec_dup.json()["error"]["code"] == "CHEQUE_ALREADY_RECONCILED"

    # Subsequent dishonour return preserves dated actual debit (+ fee) without reopening ob_in.
    return_date = today + timedelta(days=6)
    business_calendar(return_date)
    dishonoured = client.post(
        f"{base}/cheques/{cheque['id']}/transitions",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "status": "dishonoured",
            "effective_date": return_date.isoformat(),
            "reference": "RET-POST-CANCEL",
            "fee": {
                "amount_minor": "2500",
                "effective_date": return_date.isoformat(),
                "reference": "FEE-POST-CANCEL",
            },
        },
    )
    assert dishonoured.status_code == 201, dishonoured.text

    _r2d, _s2d, eval_ret_id = _confirm_and_evaluate_order(client, owner, base, order2["id"])
    series_ret = client.get(
        f"{base}/evaluations/{eval_ret_id}/series",
        params={"option_key": "accept_as_is", "scenario": "base"},
        headers=owner,
    ).json()
    _assert_business_forecast_parity(client, owner, base, series_ret)
    baseline_ret = {pt["date"]: int(pt["baseline_close_minor"]) for pt in series_ret["points"]}
    assert baseline_ret[clear_date.isoformat()] == baseline_cleared[clear_date.isoformat()]
    assert (
        baseline_ret[return_date.isoformat()] - baseline_cleared[return_date.isoformat()] == -502500
    )


def test_competing_cheque_clearance_and_cancellation(database, provisioned, business_calendar):
    admin, _runtime_url = database
    data = _setup_evaluated_order(
        admin,
        provisioned,
        opening_cash=400_000_000,
        explicit_terms=_acceptance_terms(),
    )
    client: TestClient = data["client"]
    owner = data["owner_headers"]
    business = data["business"]
    base = f"/api/v1/businesses/{business}"
    order1_id = data["order"]["id"]
    today = date.fromisoformat(data["order"]["order_date"])

    acc1 = client.post(
        f"{base}/orders/{order1_id}/accept",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": data["evaluation"]["id"]},
    )
    assert acc1.status_code == 200, acc1.text

    obs = client.get(f"{base}/obligations", headers=owner).json()
    ob_in = next(o for o in obs if o["accepted_order_id"] == order1_id and o["direction"] == "in")
    ob_out = next(o for o in obs if o["accepted_order_id"] == order1_id and o["direction"] == "out")

    cheque = client.post(
        f"{base}/obligations/{ob_in['id']}/cheques",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "amount_minor": "300000",
            "effective_date": today.isoformat(),
            "reference": "CHQ-COMPETE-1",
        },
    ).json()

    o1_detail = client.get(f"{base}/orders/{order1_id}", headers=owner).json()
    stale_fin_rev = client.get(f"{base}/orders/{order1_id}/review", headers=owner).json()[
        "financial_revision"
    ]

    # Competing cheque clearance wins first.
    clear_date = today + timedelta(days=1)
    business_calendar(clear_date)
    client.post(
        f"{base}/cheques/{cheque['id']}/transitions",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"status": "deposited", "effective_date": clear_date.isoformat()},
    )
    cleared = client.post(
        f"{base}/cheques/{cheque['id']}/transitions",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "status": "cleared",
            "effective_date": clear_date.isoformat(),
            "reference": "CLR-COMPETE",
        },
    )
    assert cleared.status_code == 201, cleared.text
    assert cleared.json()["reconciliation_required"] is False
    assert (
        next(h for h in cleared.json()["history"] if h["status"] == "cleared")["allocated_minor"]
        == "300000"
    )

    # Stale cancellation attempt is rejected.
    stale_cancel = client.post(
        f"{base}/orders/{order1_id}/cancellations",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": o1_detail["version"],
            "expected_financial_revision": stale_fin_rev,
            "cancellation_date": clear_date.isoformat(),
            "evidence": "Stale cancel attempt",
            "cost_statuses": [{"obligation_id": ob_out["id"], "status": "avoided"}],
        },
    )
    assert stale_cancel.status_code == 409
    assert stale_cancel.json()["error"]["code"] == "STALE_ORDER"

    # Refreshed cancellation sees the 300_000 settled and extinguishes only the remainder.
    fresh_fin_rev = client.get(f"{base}/orders/{order1_id}/review", headers=owner).json()[
        "financial_revision"
    ]
    fresh_cancel = client.post(
        f"{base}/orders/{order1_id}/cancellations",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": o1_detail["version"],
            "expected_financial_revision": fresh_fin_rev,
            "cancellation_date": clear_date.isoformat(),
            "evidence": "Refreshed cancel after cheque clearance",
            "cost_statuses": [{"obligation_id": ob_out["id"], "status": "avoided"}],
        },
    )
    assert fresh_cancel.status_code == 201, fresh_cancel.text
    body = fresh_cancel.json()
    assert body["pending_cheques"] == []
    in_st = next(s for s in body["statuses"] if s["obligation_id"] == ob_in["id"])
    assert in_st["settled_minor"] == "300000"
    assert in_st["cancelled_minor"] == str(int(ob_in["original_amount_minor"]) - 300000)


def test_late_cancellation_before_opening_cutoff_and_reconciliation(
    database, provisioned, business_calendar
):
    admin, _runtime_url = database
    data = _setup_evaluated_order(
        admin,
        provisioned,
        opening_cash=400_000_000,
        explicit_terms=_acceptance_terms(),
    )
    client: TestClient = data["client"]
    owner = data["owner_headers"]
    business = data["business"]
    base = f"/api/v1/businesses/{business}"
    order1_id = data["order"]["id"]

    acc1 = client.post(
        f"{base}/orders/{order1_id}/accept",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": data["evaluation"]["id"]},
    )
    assert acc1.status_code == 200, acc1.text

    obligations = client.get(f"{base}/obligations", headers=owner).json()
    ob_in = next(
        o for o in obligations if o["accepted_order_id"] == order1_id and o["direction"] == "in"
    )
    ob_out = next(
        o for o in obligations if o["accepted_order_id"] == order1_id and o["direction"] == "out"
    )

    # Advance business calendar to 2026-11-28 and opening cash cutoff to 2026-11-27
    business_calendar(date(2026, 11, 28))
    settings = client.get(f"{base}/cash-settings", headers=owner).json()
    upd = client.patch(
        f"{base}/cash-settings",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_financial_revision": settings["financial_revision"],
            "opening_cash": {
                "amount_minor": "400000000",
                "as_of_date": "2026-11-27",
                "source": "Updated bank cutoff",
            },
        },
    )
    assert upd.status_code == 200, upd.text

    # Record a late pre-cutoff settlement of 300,000 minor on 2026-11-25 (< 2026-11-27 cutoff)
    settle_in = client.post(
        f"{base}/obligations/{ob_in['id']}/settlements",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "amount_minor": "300000",
            "effective_date": "2026-11-25",
            "reference": "PRE-CUTOFF-1",
        },
    )
    assert settle_in.status_code == 201, settle_in.text
    cp_id = settle_in.json()["cash_posting"]["id"]

    # Record a late cancellation with effective date 2026-11-26 (< 2026-11-27 cutoff)
    rev1 = client.get(f"{base}/orders/{order1_id}/review", headers=owner).json()
    cancel_resp = client.post(
        f"{base}/orders/{order1_id}/cancellations",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": rev1["version"],
            "expected_financial_revision": rev1["financial_revision"],
            "cancellation_date": "2026-11-26",
            "evidence": "Late-recorded customer cancellation notice",
            "cost_statuses": [{"obligation_id": ob_out["id"], "status": "committed"}],
            "flows": [
                {
                    "kind": "advance_refund",
                    "amount_minor": "100000",
                    "effective_date": "2026-12-05",
                    "certainty": "confirmed",
                }
            ],
        },
    )
    assert cancel_resp.status_code == 201, cancel_resp.text
    c_view = cancel_resp.json()
    assert c_view["cancellation_date"] == "2026-11-26"
    assert c_view["recorded_at"][:10] >= "2026-11-27"

    # Second order review must block on unresolved pre-cutoff cash evidence
    order2 = post_draft(
        client,
        f"{base}/orders",
        owner,
        draft(data["data"]) | {"public_ref": "ORD-LATE-2", "order_date": "2026-11-28"},
    ).json()
    rev2 = client.get(f"{base}/orders/{order2['id']}/review", headers=owner).json()
    assert any(
        f["code"] == "OPENING_RECONCILIATION_REQUIRED" and f["blocking"] for f in rev2["findings"]
    )
    blocked_confirm = client.post(
        f"{base}/orders/{order2['id']}/confirm",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": rev2["version"],
            "expected_financial_revision": rev2["financial_revision"],
            "acknowledgements": [],
        },
    )
    assert blocked_confirm.status_code == 422

    # Reconcile the pre-cutoff settlement as "apply"
    settings2 = client.get(f"{base}/cash-settings", headers=owner).json()
    rec_upd = client.patch(
        f"{base}/cash-settings",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_financial_revision": settings2["financial_revision"],
            "opening_cash": {
                "amount_minor": "400000000",
                "as_of_date": "2026-11-27",
                "source": "Updated bank cutoff",
            },
            "opening_reconciliation": [{"posting_id": cp_id, "disposition": "apply"}],
        },
    )
    assert rec_upd.status_code == 200, rec_upd.text

    # Now order2 can be reviewed, confirmed, and evaluated; reconciled cash counted once
    rev2_ready = client.get(f"{base}/orders/{order2['id']}/review", headers=owner).json()
    assert not any(f["blocking"] for f in rev2_ready["findings"])
    assert rev2_ready["opening_balance_reconciliation"]["engine_amount_minor"] == "400300000"
    _r2, _s2, eval2_id = _confirm_and_evaluate_order(client, owner, base, order2["id"])
    ev2 = client.get(f"{base}/evaluations/{eval2_id}", headers=owner).json()
    ef = ev2["as_is"]["scenarios"][0]["cancellations"][0]
    assert ef["received_minor"] == "300000"
    assert ef["refunded_minor"] == "100000"
    assert ef["retained_minor"] == "200000"
    assert ef["costs_committed_minor"] == ob_out["original_amount_minor"]
    series = client.get(
        f"{base}/evaluations/{eval2_id}/series",
        params={"option_key": "accept_as_is", "scenario": "base"},
        headers=owner,
    ).json()
    assert series["points"][0]["baseline_close_minor"] == "400300000"


def test_cancellation_correction_preserves_history_and_rejects_cash_conflicts(
    database, provisioned, business_calendar
):
    admin, _runtime_url = database
    data = _setup_evaluated_order(
        admin,
        provisioned,
        opening_cash=400_000_000,
        explicit_terms=_acceptance_terms(),
    )
    client: TestClient = data["client"]
    owner = data["owner_headers"]
    business = data["business"]
    base = f"/api/v1/businesses/{business}"
    order1_id = data["order"]["id"]

    acc1 = client.post(
        f"{base}/orders/{order1_id}/accept",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": data["evaluation"]["id"]},
    )
    assert acc1.status_code == 200, acc1.text

    obligations = client.get(f"{base}/obligations", headers=owner).json()
    ob_in = next(
        o for o in obligations if o["accepted_order_id"] == order1_id and o["direction"] == "in"
    )
    ob_out = next(
        o for o in obligations if o["accepted_order_id"] == order1_id and o["direction"] == "out"
    )
    assert (
        client.post(
            f"{base}/obligations/{ob_in['id']}/settlements",
            headers=owner | {"Idempotency-Key": str(uuid4())},
            json={"amount_minor": "300000", "effective_date": "2026-11-25", "reference": "ADV-1"},
        ).status_code
        == 201
    )

    rev1 = client.get(f"{base}/orders/{order1_id}/review", headers=owner).json()
    c1_resp = client.post(
        f"{base}/orders/{order1_id}/cancellations",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": rev1["version"],
            "expected_financial_revision": rev1["financial_revision"],
            "cancellation_date": "2026-11-25",
            "evidence": "Initial cancellation",
            "cost_statuses": [{"obligation_id": ob_out["id"], "status": "committed"}],
            "flows": [
                {
                    "kind": "advance_refund",
                    "amount_minor": "200000",
                    "effective_date": "2026-12-05",
                    "certainty": "confirmed",
                },
                {
                    "kind": "advance_refund",
                    "amount_minor": "100000",
                    "effective_date": "2026-12-01",
                    "certainty": "confirmed",
                },
            ],
        },
    )
    assert c1_resp.status_code == 201, c1_resp.text
    c1 = c1_resp.json()
    flow1_id = c1["flows"][1]["id"]

    # Post partial refund of 120,000 on 2026-11-25
    post_resp = client.post(
        f"{base}/cancellation-flows/{flow1_id}/postings",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"amount_minor": "120000", "effective_date": "2026-11-25", "reference": "REF-1"},
    )
    assert post_resp.status_code == 201, post_resp.text

    flows = client.get(f"{base}/cancellation-flows", headers=owner).json()
    assert {flow["id"]: flow["settled_minor"] for flow in flows} == {
        c1["flows"][0]["id"]: "0",
        flow1_id: "120000",
    }
    excess = client.post(
        f"{base}/cancellation-flows/{flow1_id}/postings",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"amount_minor": "80001", "effective_date": "2026-11-25", "reference": "REF-2"},
    )
    assert excess.status_code == 409
    assert excess.json()["error"]["code"] == "OVER_ALLOCATION"

    # Confirm & evaluate a second order before the correction
    order2 = post_draft(
        client,
        f"{base}/orders",
        owner,
        draft(data["data"]) | {"public_ref": "ORD-CORR-2"},
    ).json()
    _r2, _s2, eval2_id = _confirm_and_evaluate_order(client, owner, base, order2["id"])

    rev_after_post = client.get(f"{base}/orders/{order1_id}/review", headers=owner).json()

    # Reject correction lowering refund below 120,000 already paid
    bad_lower = client.post(
        f"{base}/orders/{order1_id}/cancellations/{c1['id']}/corrections",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": rev_after_post["version"],
            "expected_financial_revision": rev_after_post["financial_revision"],
            "cancellation_date": "2026-11-25",
            "evidence": "Initial cancellation",
            "reason": "Try lowering below paid",
            "cost_statuses": [{"obligation_id": ob_out["id"], "status": "committed"}],
            "flows": [
                {
                    "kind": "advance_refund",
                    "amount_minor": "100000",
                    "effective_date": "2026-12-05",
                    "certainty": "confirmed",
                }
            ],
        },
    )
    assert bad_lower.status_code == 409
    assert bad_lower.json()["error"]["code"] == "CANCELLATION_CONFLICTS_WITH_CASH"

    # Reject stale expected_financial_revision
    stale_corr = client.post(
        f"{base}/orders/{order1_id}/cancellations/{c1['id']}/corrections",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={
            "expected_version": rev_after_post["version"],
            "expected_financial_revision": c1["financial_revision"],
            "cancellation_date": "2026-11-25",
            "evidence": "Initial cancellation",
            "reason": "Stale revision",
            "cost_statuses": [{"obligation_id": ob_out["id"], "status": "avoided"}],
            "flows": [],
        },
    )
    assert stale_corr.status_code == 409
    assert stale_corr.json()["error"]["code"] == "STALE_ORDER"

    # Valid correction: lower refund to 150,000 (>= 120,000 paid) and mark cost avoided
    corr_key = str(uuid4())
    corr_body = {
        "expected_version": rev_after_post["version"],
        "expected_financial_revision": rev_after_post["financial_revision"],
        "cancellation_date": "2026-11-25",
        "evidence": "Updated signed settlement",
        "reason": "Negotiated lower refund and avoided supplier bill",
        "cost_statuses": [{"obligation_id": ob_out["id"], "status": "avoided"}],
        "flows": [
            {
                "kind": "advance_refund",
                "amount_minor": "150000",
                "effective_date": "2026-12-05",
                "certainty": "confirmed",
            }
        ],
    }
    c2_resp = client.post(
        f"{base}/orders/{order1_id}/cancellations/{c1['id']}/corrections",
        headers=owner | {"Idempotency-Key": corr_key},
        json=corr_body,
    )
    assert c2_resp.status_code == 201, c2_resp.text
    c2 = c2_resp.json()
    assert c2["revision"] == 2
    assert c2["corrects_cancellation_id"] == c1["id"]
    assert c2["correction_reason"] == "Negotiated lower refund and avoided supplier bill"
    assert c2["flows"][0]["amount_minor"] == "150000"
    assert c2["flows"][0]["settled_minor"] == "120000"
    assert c2["flows"][0]["remaining_minor"] == "30000"

    # Idempotent retry returns same revision 2
    c2_retry = client.post(
        f"{base}/orders/{order1_id}/cancellations/{c1['id']}/corrections",
        headers=owner | {"Idempotency-Key": corr_key},
        json=corr_body,
    )
    assert c2_retry.status_code == 201
    assert c2_retry.json()["id"] == c2["id"]

    # History preserves both revisions and the 120,000 cash posting
    history = client.get(f"{base}/orders/{order1_id}/cancellations", headers=owner).json()
    assert [item["revision"] for item in history] == [2, 1]
    postings = client.get(f"{base}/cash-postings", headers=owner).json()
    assert any(
        p["cancellation_flow_id"] == flow1_id and p["amount_minor"] == "120000" for p in postings
    )

    # Prior evaluation of order2 is now stale and cannot be accepted without fresh confirmation
    stale_accept = client.post(
        f"{base}/orders/{order2['id']}/accept",
        headers=owner | {"Idempotency-Key": str(uuid4())},
        json={"evaluation_id": eval2_id},
    )
    assert stale_accept.status_code == 409

    # Fresh confirmation & evaluation reflects remaining 30,000 refund and avoided supplier bill
    _r2_new, _s2_new, eval2_new_id = _confirm_and_evaluate_order(client, owner, base, order2["id"])
    ev2_new = client.get(f"{base}/evaluations/{eval2_new_id}", headers=owner).json()
    ef_new = ev2_new["as_is"]["scenarios"][0]["cancellations"][0]
    assert ef_new["refunded_minor"] == "30000"
    assert ef_new["costs_avoided_minor"] == ob_out["original_amount_minor"]


def test_decision_report_purchase_recovery(database, provisioned, mock_applink_server, monkeypatch):
    import urllib.request

    from test_applink import _settings_for_prefix

    from orderfit_mobile.applink.client import ApplinkClient
    from orderfit_mobile.services import decision_reports

    def keyed(headers):
        return headers | {"Idempotency-Key": str(uuid4())}

    admin, runtime_url = database
    setup = _setup_evaluated_order(admin, provisioned)
    data = setup["data"]
    business = setup["business"]
    evaluation = setup["evaluation"]["id"]
    activation, another_revision = uuid4(), uuid4()
    with admin.begin() as db:
        db.execute(
            text("""
            INSERT INTO mobile.applink_otp_attempt (
                attempt_id, business_id, user_id, command_key, request_digest, subscriber_id,
                msisdn_display, consent_text, expires_at, verified_at, phase
            ) VALUES (
                :activation, :business, :owner, :activation, decode('01', 'hex'),
                'tel:8801912345678', 'Synthetic number', 'Mock plan consent',
                now(), now(), 'SUBMITTED'
            )
        """),
            {"activation": activation, "business": business, "owner": data["owner"]},
        )
        db.execute(
            text("""
            INSERT INTO mobile.applink_subscription (
                business_id, state, subscriber_id, billing_address, msisdn_display,
                activation_id, confirmed_at
            ) VALUES (
                :business, 'REGISTERED', 'tel:8801912345678', 'tel:8801912345678',
                'Synthetic number', :activation, now()
            )
        """),
            {"business": business, "activation": activation},
        )
        db.execute(
            text("""
            INSERT INTO mobile.evaluation (
                id, business_id, order_id, snapshot_id, snapshot_hash, input_version,
                financial_revision, engine_version, reference_input_hash, currency,
                decision, risk_level, recommended_option_key, payload, series, evaluated_by
            )
            SELECT :another, business_id, order_id, snapshot_id, snapshot_hash, input_version,
                   financial_revision, engine_version, reference_input_hash, currency,
                   decision, risk_level, recommended_option_key, payload, series, evaluated_by
              FROM mobile.evaluation WHERE id = :evaluation
        """),
            {"another": another_revision, "evaluation": evaluation},
        )

    settings = _settings_for_prefix(mock_applink_server).model_copy(
        update={
            "caas_report_amount_bdt": "25.00",
            "allowed_source_ips": ["127.0.0.1"],
        }
    )
    base = "/api/v1/applink"
    report = f"{base}/reports/{evaluation}"
    pdf = f"{report}/pdf"
    app = create_app(Settings(database_url=runtime_url), applink_settings=settings)
    with TestClient(app, client=("127.0.0.1", 50000), raise_server_exceptions=False) as client:
        headers = signin(client, data) | {"X-Business-Id": str(business)}
        viewer = signin(client, data, viewer=True) | {"X-Business-Id": str(business)}
        assert client.get(report, headers=viewer).json() == {"charge": None, "quote": None}
        assert client.get(pdf, headers=headers).status_code == 409
        quote = client.get(report, headers=headers).json()["quote"]
        assert (quote["amount_bdt"], quote["currency"]) == ("25.00", "BDT")
        body = {
            "evaluation_id": evaluation,
            "purpose": "decision_report_export",
            "consent_version": quote["consent_version"],
        }
        assert client.post(f"{base}/charges", headers=keyed(viewer), json=body).status_code == 403
        stale = client.post(
            f"{base}/charges", headers=keyed(headers), json=body | {"consent_version": "0" * 64}
        )
        assert stale.status_code == 409
        started = client.post(f"{base}/charges", headers=keyed(headers), json=body)
        assert started.status_code == 201, started.text
        charge = started.json()
        assert charge["state"] == "PENDING_OTP"
        recovery_headers = keyed(headers)
        duplicate = client.post(f"{base}/charges", headers=recovery_headers, json=body)
        assert duplicate.json() == charge
        changed = client.post(
            f"{base}/charges",
            headers=recovery_headers,
            json=body | {"evaluation_id": str(another_revision)},
        )
        assert changed.status_code == 409
        assert changed.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
        reopened = client.get(report, headers=headers).json()["charge"]
        assert reopened == charge
        otp_path = f"{base}/charges/{charge['charge_id']}/otp"
        for plan_state in ("CANCEL_PENDING", "REGISTERED"):
            with admin.begin() as db:
                db.execute(
                    text("""
                    UPDATE mobile.applink_subscription SET state = :state WHERE business_id = :biz
                """),
                    {"state": plan_state, "biz": business},
                )
            if plan_state == "CANCEL_PENDING":
                rejected = client.post(otp_path, headers=keyed(headers), json={"otp": "123456"})
                assert rejected.status_code == 409
                assert rejected.json()["error"]["code"] == "REPORT_BILLING_CHANGED"
        otp_headers = keyed(headers)
        submitted = client.post(otp_path, headers=otp_headers, json={"otp": "123456"})
        assert submitted.status_code == 200, submitted.text
        assert submitted.json()["state"] == "SUBMITTED"
        assert client.post(otp_path, headers=otp_headers, json={"otp": "000000"}).status_code == 409
        assert (
            client.post(otp_path, headers=keyed(headers), json={"otp": "123456"}).json()
            == submitted.json()
        )
        with admin.begin() as db:
            carrier = db.execute(
                text("""
                SELECT external_trx_id, internal_trx_id FROM mobile.applink_charge
                 WHERE charge_id = :charge
            """),
                {"charge": charge["charge_id"]},
            ).one()
        event = {
            "externalTrxId": carrier.external_trx_id,
            "internalTrxId": carrier.internal_trx_id,
            "currency": "BDT",
            "TotalAmount": "25.00",
            "paidAmount": "25.00",
            "balanceDue": "0",
            "statusCode": "S1000",
        }
        callback = "/applink/callbacks/caas/notification"
        for wrong in (
            {"paidAmount": "24.00", "TotalAmount": "24.00"},
            {"externalTrxId": uuid4().hex},
            {"internalTrxId": "other"},
            {"currency": "USD"},
        ):
            assert client.post(callback, json=event | wrong).status_code == 200
            assert client.get(pdf, headers=headers).status_code == 409
        assert client.post(callback, json=event).status_code == 200
        assert client.post(callback, json=event).status_code == 200
        assert client.post(callback, json=event | {"statusCode": "E1851"}).status_code == 200
        assert client.get(report, headers=headers).json()["charge"]["state"] == "SUBMITTED"
        with admin.begin() as db:
            db.execute(
                text("""
                UPDATE mobile.applink_charge SET state = 'PAID' WHERE charge_id = :charge
            """),
                {"charge": charge["charge_id"]},
            )
        assert client.get(report, headers=headers).json()["charge"]["state"] == "PAID"

        with monkeypatch.context() as patch:

            def cannot_render(row):
                raise RuntimeError("Synthetic renderer failure")

            patch.setattr(decision_reports, "_render_pdf", cannot_render)
            assert client.get(pdf, headers=headers).status_code == 500
            assert client.get(report, headers=headers).json()["charge"]["state"] == "PAID"

        second_quote = client.get(f"{base}/reports/{another_revision}", headers=headers).json()[
            "quote"
        ]
        second_body = body | {
            "evaluation_id": str(another_revision),
            "consent_version": second_quote["consent_version"],
        }
        timeout_settings = settings.model_copy(
            update={
                "caas_debit_url": f"{mock_applink_server}/timeout/caas/direct/debit",
                "timeout_seconds": 0.5,
            }
        )
        with monkeypatch.context() as patch:
            patch.setattr(app.state, "applink_client", ApplinkClient(timeout_settings))
            second = client.post(f"{base}/charges", headers=keyed(headers), json=second_body).json()
            assert second["state"] == "UNKNOWN"
            assert second["charge_id"] != charge["charge_id"]
            assert (
                client.post(f"{base}/charges", headers=keyed(headers), json=second_body).json()
                == second
            )

        with admin.begin() as db:
            db.execute(
                text("""
                UPDATE mobile.applink_subscription SET state = 'UNREGISTERED'
                 WHERE business_id = :business
            """),
                {"business": business},
            )
            db.execute(
                text("INSERT INTO mobile.membership VALUES (:owner, :other, 'owner')"),
                {"owner": data["owner"], "other": data["other"]},
            )

    restarted = create_app(Settings(database_url=runtime_url), applink_settings=settings)
    with TestClient(restarted, client=("127.0.0.1", 50000)) as client:
        assert (
            client.get(f"{base}/reports/{another_revision}", headers=headers).json()["charge"]
            == second
        )
        with admin.begin() as db:
            unresolved = db.execute(
                text("""
                SELECT external_trx_id, request_correlator FROM mobile.applink_charge
                 WHERE charge_id = :charge
            """),
                {"charge": second["charge_id"]},
            ).one()
        assert unresolved.request_correlator is None
        resolved_notice = event | {
            "externalTrxId": unresolved.external_trx_id,
            "internalTrxId": "synthetic-settlement-after-lost-response",
        }
        assert client.post(callback, json=resolved_notice).status_code == 200
        with admin.begin() as db:
            untouched = db.execute(
                text("SELECT state FROM mobile.applink_charge WHERE charge_id = :charge"),
                {"charge": second["charge_id"]},
            ).scalar_one()
            assert untouched == "UNKNOWN"
            db.execute(
                text("UPDATE mobile.applink_charge SET state = 'PAID' WHERE charge_id = :charge"),
                {"charge": second["charge_id"]},
            )
        second_pdf = client.get(f"{base}/reports/{another_revision}/pdf", headers=headers)
        assert second_pdf.status_code == 200
        assert str(another_revision).encode() in second_pdf.content
        first_pdf = client.get(pdf, headers=headers)
        assert first_pdf.headers["content-type"] == "application/pdf"
        assert first_pdf.content.startswith(b"%PDF-1.4")
        assert evaluation.encode() in first_pdf.content
        assert client.get(pdf, headers=viewer).content == first_pdf.content
        assert (
            client.get(pdf, headers=headers | {"X-Business-Id": str(data["other"])}).status_code
            == 404
        )

    with urllib.request.urlopen(f"{mock_applink_server}/__report", timeout=2) as response:
        calls = json.load(response)
    assert [(item["verdict"], item["scenario"]) for item in calls] == [
        ("OK", "sample"),
        ("OK", "sample"),
        ("OK", "timeout"),
    ]


def test_explicit_payment_terms_survive_a_legacy_draft_edit_and_evaluation(database, provisioned):
    client, data = provisioned
    headers = signin(client, data)
    base = f"/api/v1/businesses/{data['business']}"
    settings = client.get(f"{base}/cash-settings", headers=headers).json()
    result = client.patch(
        f"{base}/cash-settings",
        headers=headers,
        json={
            "expected_financial_revision": settings["financial_revision"],
            "records_coverage": {"complete_through": "2027-03-31"},
            "opening_cash": {
                "amount_minor": "400000000",
                "as_of_date": "2026-11-25",
                "source": "Test ledger",
            },
            "reserve_policy": {
                "min_reserve_minor": "1000000",
                "effective_date": "2026-11-25",
                "source": "Owner",
            },
        },
    )
    assert result.status_code == 200, result.text
    legacy = draft(data)
    original = post_draft(client, f"{base}/orders", headers, legacy).json()
    path = f"{base}/orders/{original['id']}"
    previous = client.get(f"{path}/review", headers=headers).json()
    invalid = post_draft(
        client,
        f"{base}/orders",
        headers,
        legacy
        | {
            "payment_terms": {"advance_amount_minor": "0", "advance_bps": 0},
        },
    )
    assert invalid.status_code == 422
    assert "advance_amount_minor" in invalid.json()["error"]["message"]

    def revise(expected_version, amount):
        body = {
            key: value
            for key, value in legacy.items()
            if key not in ["payment_days", "supplier_cost"]
        }
        body.update(
            {
                "expected_version": expected_version,
                "payment_terms": {
                    "advance_bps": 1250,
                    "advance_date": "2026-11-27",
                    "remaining_date": "2026-12-23",
                },
                "costs": [
                    {
                        "id": "supplier",
                        "kind": "supplier_payment",
                        "date": "2026-12-04",
                        "amount_minor": amount,
                    },
                    {
                        "id": "delivery",
                        "kind": "freight",
                        "date": "2026-12-14",
                        "amount_minor": "0",
                    },
                ],
            }
        )
        key = {"Idempotency-Key": str(uuid4())}
        saved = client.patch(path, headers=headers | key, json=body)
        assert saved.status_code == 200, saved.text
        assert client.patch(path, headers=headers | key, json=body).json() == saved.json()
        return saved.json()

    def evaluate(review):
        receipt = client.post(
            f"{path}/confirm",
            headers=headers | {"Idempotency-Key": str(uuid4())},
            json={
                "expected_version": review["version"],
                "expected_input_version": review["input_version"],
                "expected_financial_revision": review["financial_revision"],
                "snapshot_hash": review["snapshot_hash"],
                "acknowledged_warning_codes": [
                    f["code"] for f in review["findings"] if not f["blocking"]
                ],
            },
        )
        assert receipt.status_code == 200, receipt.text
        snapshot = receipt.json()
        confirmed = client.get(f"{path}/review", headers=headers).json()
        op = client.post(
            f"{path}/evaluations",
            headers=headers | {"Idempotency-Key": str(uuid4())},
            json={
                "snapshot_id": snapshot["snapshot_id"],
                "expected_version": confirmed["version"],
                "expected_input_version": confirmed["input_version"],
                "expected_financial_revision": confirmed["financial_revision"],
            },
        )
        assert op.status_code == 202, op.text
        assert op.json()["status"] == "succeeded", op.text
        return client.get(
            f"{base}/evaluations/{op.json()['evaluation_id']}", headers=headers
        ).json()

    saved = revise(original["version"], None)
    assert saved["input_version"] == original["input_version"] + 1
    assert "payment_days" not in saved
    review = client.get(f"{path}/review", headers=headers).json()
    assert review["snapshot_hash"] != previous["snapshot_hash"]
    assert "MISSING_ORDER_COST" in [f["code"] for f in review["findings"] if not f["blocking"]]
    withheld = evaluate(review)
    assert withheld["summary"]["verdict"] == "withheld"
    assert "cost:supplier" in withheld["summary"]["missing_inputs"]
    listing = client.get(f"{base}/orders", headers=headers).json()["items"]
    assert (
        next(item for item in listing if item["id"] == original["id"])["assessment_status"]
        == "review"
    )

    confirmed = client.get(f"{path}/review", headers=headers).json()
    revise(confirmed["version"], "90000000")
    ready = evaluate(client.get(f"{path}/review", headers=headers).json())
    assert ready["summary"]["verdict"] == "final"
    normal = ready["summary"]["current_plan"]
    assert normal["target_scenario"] == "downside"
    assert normal["discount_minor"] == "0"
    assert normal["advance_minor"] == "45000000"
    assert normal["advance_date"] == "2026-11-27"
    assert normal["remaining_minor"] == "315000000"
    assert normal["remaining_date"] == "2026-12-23"
    assert sorted(event["amount_minor"] for event in ready["as_is"]["cash_terms"]) == [
        "315000000",
        "45000000",
        "90000000",
    ]
    stored = client.get(f"{base}/evaluations/{withheld['id']}", headers=headers).json()
    assert stored["summary"]["verdict"] == "withheld"

    confirmed = client.get(f"{path}/review", headers=headers).json()
    snapshot = confirmed["confirmed_snapshot"]
    preview = client.post(
        f"{path}/whatifs",
        headers=headers,
        json={
            "question": "What if the customer pays 15 days late?",
            "snapshot_id": snapshot["snapshot_id"],
            "expected_input_version": snapshot["input_version"],
            "expected_financial_revision": snapshot["financial_revision"],
        },
    )
    assert preview.status_code == 200, preview.text
    scenario = preview.json()
    assert scenario["schema_version"] == "agent.whatif.v1"
    assert scenario["status"] == "completed", scenario
    original_receipt = next(
        row
        for row in scenario["original"]["as_is"]["cash_terms"]
        if row["kind"] == "order_final_receipt"
    )
    updated_receipt = next(
        row
        for row in scenario["updated"]["as_is"]["cash_terms"]
        if row["kind"] == "order_final_receipt"
    )
    assert original_receipt["event_date"] == "2026-12-23"
    assert updated_receipt["event_date"] == "2027-01-07"
    assert (
        client.get(path, headers=headers).json()["payment_terms"]["remaining_date"] == "2026-12-23"
    )

    policy_update = {
        "expected_financial_revision": snapshot["financial_revision"],
        "max_advance_bps": 1000,
        "reserve_buffer_minor": "100",
        "records_coverage": {"complete_through": "2027-04-01"},
    }
    viewer = signin(client, data, viewer=True)
    denied = client.patch(f"{base}/cash-settings", headers=viewer, json=policy_update)
    assert denied.status_code == 403
    saved_policy = client.patch(f"{base}/cash-settings", headers=headers, json=policy_update)
    assert saved_policy.status_code == 200, saved_policy.text
    saved_settings = saved_policy.json()
    assert saved_settings["financial_revision"] == snapshot["financial_revision"] + 2
    assert saved_settings["max_advance_bps"] == 1000
    assert saved_settings["reserve_buffer_minor"] == "100"
    assert saved_settings["records_coverage"]["complete_through"] == "2027-04-01"
    admin, _ = database
    with admin.connect() as db:
        policy_audit = db.execute(
            text("""
                SELECT actor_id, payload FROM mobile.audit_log
                WHERE business_id = :business AND action = 'business_policy_changed'
            """),
            {"business": data["business"]},
        ).one()
    assert policy_audit.actor_id is not None
    assert policy_audit.payload == {
        "previous": {"max_advance_bps": None, "reserve_buffer_minor": None},
        "current": {"max_advance_bps": 1000, "reserve_buffer_minor": "100"},
    }
    stale = client.patch(f"{base}/cash-settings", headers=headers, json=policy_update)
    assert stale.status_code == 409
    old_evaluation = client.get(f"{base}/evaluations/{ready['id']}", headers=headers).json()
    assert old_evaluation["is_stale"]
    assert old_evaluation["summary"]["current_plan"]["policy_violations"] == []
    current_review = client.get(f"{path}/review", headers=headers).json()
    assert current_review["confirmed_snapshot"] is None

    updated = evaluate(current_review)
    assert [item["rule"] for item in updated["summary"]["current_plan"]["policy_violations"]] == [
        "MAX_ADVANCE"
    ]
    assert not updated["summary"]["current_plan"]["eligible_to_accept"]

    clear_policy = client.patch(
        f"{base}/cash-settings",
        headers=headers,
        json={
            "expected_financial_revision": saved_settings["financial_revision"],
            "max_advance_bps": None,
        },
    )
    assert clear_policy.status_code == 200, clear_policy.text
    assert clear_policy.json()["max_advance_bps"] is None
    assert clear_policy.json()["reserve_buffer_minor"] == "100"


def test_apparel_profile_and_fx_order_preview(database, provisioned):
    admin, _ = database
    setup = _setup_evaluated_order(admin, provisioned)
    client, data = provisioned
    headers = setup["owner_headers"]
    base = f"/api/v1/businesses/{data['business']}"
    sector_path = base + "/sector"
    assert client.get(sector_path, headers=headers).json() == {"sector": "apparel"}
    assert client.patch(sector_path, headers=headers, json={"sector": "other"}).status_code == 422
    viewer = setup["viewer_headers"]
    assert client.patch(sector_path, headers=viewer, json={"sector": "apparel"}).status_code == 403
    assert client.patch(sector_path, headers=headers, json={"sector": "apparel"}).status_code == 200
    assert (
        client.get(f"/api/v1/businesses/{data['other']}/sector", headers=headers).status_code == 403
    )

    body = draft(data) | {
        "public_ref": "Apparel FX sample",
        "costing": {
            "quantity": 100,
            "fabric_minor": "10000",
            "revenue_fx": {
                "currency": "USD",
                "original_minor": "3600000",
                "units_per_bdt": "0.01",
                "updated_at": "2026-11-25T00:00:00Z",
            },
        },
    }
    response = post_draft(client, base + "/orders", headers, body)
    assert response.status_code == 201, response.text
    order_id = response.json()["id"]
    order_path = base + "/orders/" + order_id
    legacy = {k: v for k, v in body.items() if k != "costing"}
    legacy.update(public_ref="Updated ref", expected_version=1)
    legacy_update = client.patch(order_path, headers=headers | {"Idempotency-Key": str(uuid4())},
                                 json=legacy)
    assert legacy_update.status_code == 200, legacy_update.text
    assert legacy_update.json()["costing"]["quantity"] == 100
    legacy["expected_version"] = legacy_update.json()["version"]
    changed = client.patch(order_path, headers=headers | {"Idempotency-Key": str(uuid4())},
                           json=legacy | {"order_value_minor": "120000"})
    assert changed.status_code == 409

    # A risk officer can edit cash, but cannot use that RLS policy to write the sector.
    with admin.begin() as db:
        db.execute(text("UPDATE mobile.membership SET role='risk_officer' WHERE user_id=:id"),
                   {"id": data["viewer"]})
    from sqlalchemy.exc import ProgrammingError
    runtime = create_engine(database[1], hide_parameters=True)
    try:
        with pytest.raises(ProgrammingError) as forbidden, runtime.begin() as db:
            identity.set_scope(db, "user_id", data["viewer"])
            identity.set_scope(db, "business_id", data["business"])
            db.execute(text("UPDATE mobile.business SET sector='apparel' WHERE id=:id"),
                       {"id": data["business"]})
        assert forbidden.value.orig.sqlstate == "42501"
    finally:
        runtime.dispose()
    review, confirmation, _ = _confirm_and_evaluate_order(client, headers, base, order_id)
    assert review["order"]["costing"]["revenue_fx"]["original_minor"] == "3600000"
    assert any("fabric" in assumption for assumption in review["assumptions"])
    question = {
        "question": "Exchange rate up 5%",
        "snapshot_id": confirmation["snapshot_id"],
        "expected_input_version": review["input_version"],
        "expected_financial_revision": review["financial_revision"],
    }
    preview = client.post(f"{base}/orders/{order_id}/whatifs", headers=headers, json=question)
    assert preview.status_code == 200, preview.text
    result = preview.json()
    assert result["status"] == "completed", result
    comparison = result["comparison"]
    assert (
        int(comparison["updated_profit_minor"]) - int(comparison["original_profit_minor"])
        == 18000000
    )
    saved = client.get(f"{base}/orders/{order_id}", headers=headers)
    assert saved.json()["order_value_minor"] == body["order_value_minor"]


def test_cash_write_lost_response_replay_and_intentional_duplicates(
    database, provisioned, business_calendar
):
    """A committed cash write whose response was lost is recovered by replaying its key;
    an intentionally repeated, identical transaction with a new key is recorded separately."""
    admin, _ = database
    setup = _setup_evaluated_order(admin, provisioned, opening_cash=400_000_000)
    business_calendar(date(2026, 12, 5))
    client, data = provisioned
    owner = setup["owner_headers"]
    base = f"/api/v1/businesses/{data['business']}"
    cases = [
        (
            f"{base}/cash-postings",
            f"{base}/cash-postings",
            {"direction": "in", "amount_minor": "150000", "effective_date": "2026-12-03",
             "reference": "TRX-LOST-1"},
        ),
        (
            f"{base}/cash-postings/unallocated",
            f"{base}/cash-postings",
            {"direction": "in", "amount_minor": "70000", "effective_date": "2026-12-04",
             "reference": "TRX-LOST-2"},
        ),
        (
            f"{base}/cash-obligations",
            f"{base}/cash-obligations",
            {"direction": "out", "amount_minor": "90000", "due_date": "2026-12-20",
             "description": "Utility bill", "source": "Invoice 7"},
        ),
    ]
    for path, list_path, body in cases:
        before = len(client.get(list_path, headers=owner).json())
        key = {"Idempotency-Key": str(uuid4())}
        committed = client.post(path, headers=owner | key, json=body)
        assert committed.status_code == 201, committed.text
        # The response is lost; the browser reloads and replays the persisted command.
        for _ in range(2):
            replay = client.post(path, headers=owner | key, json=body)
            assert replay.status_code in (200, 201), replay.text
            assert replay.json()["id"] == committed.json()["id"]
        assert len(client.get(list_path, headers=owner).json()) == before + 1
        # The same key cannot be reused for different money.
        changed = body | {"amount_minor": "1"}
        assert client.post(path, headers=owner | key, json=changed).status_code == 409
        # An intentional second transaction with identical values uses a fresh key.
        again = client.post(path, headers=owner | {"Idempotency-Key": str(uuid4())}, json=body)
        assert again.status_code == 201, again.text
        assert again.json()["id"] != committed.json()["id"]
        assert len(client.get(list_path, headers=owner).json()) == before + 2


def test_parallel_requests_from_one_session_do_not_wait_on_the_session_row(provisioned):
    """A slow in-flight request must not make the same session's other requests time out.

    Every request runs in one transaction that starts with session authentication. When
    authentication wrote the session row on every request, that row lock was held until the
    slow request committed, so parallel page-load requests queued behind it and hit the 2 s
    statement timeout (HTTP 503 DATABASE_UNAVAILABLE).
    """
    from orderfit_mobile.services.identity import authenticate

    client, data = provisioned
    headers = signin(client, data)
    digest = token_digest(headers["Authorization"].split()[1])
    engine = client.app.state.engine
    customers = f"/api/v1/businesses/{data['business']}/customers"

    # Fresh and stale last_seen_at both exercise the write path the slow request may take.
    for age in ("0 seconds", "5 minutes"):
        with engine.begin() as db:
            db.execute(
                text("UPDATE mobile.session SET last_seen_at = now() - CAST(:age AS interval)"
                     " WHERE token_digest = :digest"),
                {"digest": digest, "age": age},
            )
        started = Barrier(2)

        def slow_request(started=started):
            with engine.begin() as db:
                authenticate(db, digest)
                started.wait()
                time.sleep(3.0)

        with ThreadPoolExecutor(max_workers=1) as pool:
            slow = pool.submit(slow_request)
            started.wait()
            began = time.monotonic()
            result = client.get(customers, headers=headers)
            waited = time.monotonic() - began
            slow.result()
        assert result.status_code == 200, (age, result.status_code, result.text)
        assert waited < 1.5, (age, waited)

    # The idle window still slides forward and still expires.
    with engine.begin() as db:
        db.execute(
            text("UPDATE mobile.session SET last_seen_at = now() - interval '29 minutes'"
                 " WHERE token_digest = :digest"),
            {"digest": digest},
        )
    assert client.get(customers, headers=headers).status_code == 200
    with engine.connect() as db:
        age = db.execute(
            text("SELECT now() - last_seen_at FROM mobile.session WHERE token_digest = :digest"),
            {"digest": digest},
        ).scalar_one()
    assert age < timedelta(minutes=1)
