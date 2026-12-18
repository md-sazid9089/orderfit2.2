import hmac
from hashlib import sha256
from secrets import token_urlsafe
from uuid import UUID, uuid4

from argon2 import PasswordHasher, Type, exceptions
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DataError, IntegrityError

from orderfit_mobile.contracts.cash_settings import CashSettingsUpdate
from orderfit_mobile.contracts.identity import (
    MembershipView,
    MobileSession,
    SessionView,
    SignIn,
    SignUp,
    StepUpRequest,
    StepUpView,
)
from orderfit_mobile.errors import ApiError
from orderfit_mobile.services.cash_settings import save_cash_settings
from orderfit_mobile.services.obligation_forecast import snapshot_forecast_is_current

PASSWORDS = PasswordHasher(
    type=Type.ID, memory_cost=65536, time_cost=3, parallelism=4, hash_len=32, salt_len=16
)
DUMMY_HASH = PASSWORDS.hash("timing-padding-for-a-missing-account")


SIGNUP_PEER_LIMIT = 10
SIGNUP_GLOBAL_LIMIT = 60


def _admit_windows(
    engine: Engine, scopes: list[tuple[bytes, int]], code: str, message: str
) -> None:
    # Commit admission before password work so failed attempts count as well.
    with engine.begin() as db:
        db.execute(
            text("""
            DELETE FROM mobile.signin_window WHERE starts_at < now() - interval '20 minutes'
        """)
        )
        for scope, limit in scopes:
            admitted = db.execute(
                text("""
                INSERT INTO mobile.signin_window (scope, starts_at, attempts)
                VALUES (:scope, date_bin('5 minutes', now(), '2000-01-01'::timestamptz), 1)
                ON CONFLICT (scope, starts_at) DO UPDATE
                    SET attempts = signin_window.attempts + 1
                    WHERE signin_window.attempts < :limit
                RETURNING attempts
            """),
                {"scope": scope, "limit": limit},
            ).scalar_one_or_none()
            if admitted is None:
                raise ApiError(429, code, message, {"Retry-After": "300"})


def admit_sign_in(engine: Engine, email: str, peer: str) -> None:
    scopes = [
        (sha256(f"email:{email}".encode()).digest(), 10),
        (sha256(f"peer:{peer}".encode()).digest(), 60),
    ]
    _admit_windows(engine, scopes, "SIGNIN_LIMIT", "Too many sign-in attempts.")


def admit_sign_up(engine: Engine, peer: str) -> None:
    scopes = [
        (sha256(f"signup:peer:{peer}".encode()).digest(), SIGNUP_PEER_LIMIT),
        (sha256(b"signup:global").digest(), SIGNUP_GLOBAL_LIMIT),
    ]
    _admit_windows(engine, scopes, "SIGNUP_LIMIT", "Too many sign-up attempts.")


def signup(engine: Engine, body: SignUp, peer: str = "unknown") -> SessionView:
    admit_sign_up(engine, peer)
    email = body.email.strip().lower()
    password_hash = PASSWORDS.hash(body.password.get_secret_value())
    user_id = uuid4()
    business_id = uuid4()
    try:
        with engine.begin() as db:
            set_scope(db, "user_id", user_id)
            set_scope(db, "business_id", business_id)
            db.execute(
                text("""
                INSERT INTO mobile.app_user (id, email, password_hash)
                VALUES (:id, :email, :password_hash)
            """),
                {"id": user_id, "email": email, "password_hash": password_hash},
            )
            db.execute(
                text("""
                INSERT INTO mobile.business (id, name, currency, sector)
                VALUES (:id, :name, :currency, :sector)
            """),
                {
                    "id": business_id,
                    "name": body.business_name,
                    "currency": body.currency,
                    "sector": body.sector,
                },
            )
            db.execute(
                text("""
                INSERT INTO mobile.membership (user_id, business_id, role)
                VALUES (:user, :business, 'owner')
            """),
                {"user": user_id, "business": business_id},
            )
            cash = body.cash_settings
            has_cash = cash is not None and (
                cash.opening_cash is not None or cash.reserve_policy is not None
            )
            if has_cash:
                save_cash_settings(
                    db,
                    business_id,
                    CashSettingsUpdate(**cash.model_dump(), expected_financial_revision=1),
                    actor=user_id,
                )
            return session_view(db, user_id)
    except DataError as exc:
        raise ApiError(422, "INVALID_INPUT", "Invalid request fields.") from exc
    except IntegrityError as exc:
        if (
            getattr(exc.orig, "sqlstate", None) != "23505"
            or getattr(exc.orig.diag, "constraint_name", None) != "app_user_email_key"
        ):
            raise
        raise ApiError(409, "EMAIL_IN_USE", "An account with this email already exists.") from exc


def signin(engine: Engine, body: SignIn, peer: str) -> MobileSession:
    email = body.email.lower()
    admit_sign_in(engine, email, peer)
    with engine.connect() as db:
        user = (
            db.execute(
                text("""
            SELECT id, password_hash FROM mobile.app_user WHERE email = :email
        """),
                {"email": email},
            )
            .mappings()
            .one_or_none()
        )
    encoded = DUMMY_HASH if user is None else user["password_hash"]
    try:
        verified = PASSWORDS.verify(encoded, body.password.get_secret_value())
    except (exceptions.VerificationError, exceptions.InvalidHashError):
        verified = False
    if user is None or not verified:
        raise ApiError(401, "INVALID_CREDENTIALS", "Email or password is incorrect.")

    token = token_urlsafe(32)
    with engine.begin() as db:
        lock_account_credentials(db, user["id"])
        created = db.execute(
            text("""
            INSERT INTO mobile.session (token_digest, user_id, expires_at, last_seen_at)
            SELECT :digest, id, now() + interval '8 hours', now()
            FROM mobile.app_user
            WHERE id = :user AND password_hash = :verified_hash
            RETURNING user_id
        """),
            {
                "digest": token_digest(token),
                "user": user["id"],
                "verified_hash": encoded,
            },
        ).scalar_one_or_none()
        if created is None:
            raise ApiError(401, "INVALID_CREDENTIALS", "Email or password is incorrect.")
        set_scope(db, "user_id", created)
        return MobileSession(token=token, session=session_view(db, created))


def token_digest(token: str) -> bytes:
    return sha256(token.encode("utf-8")).digest()


def lock_account_credentials(db: Connection, user_id: UUID) -> None:
    """Serialize session issuance with password reset without a table UPDATE grant."""
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"mobile.account-credentials:{user_id}"},
    )


def set_scope(db: Connection, field: str, value: UUID) -> None:
    db.execute(
        text("SELECT set_config(:setting, :value, true)"),
        {
            "setting": f"mobile.{field}",
            "value": str(value),
        },
    )


def authenticate(db: Connection, digest: bytes) -> UUID:
    # Each request authenticates inside its own request-long transaction. Writing the
    # session row on every request held that row lock until the request committed, so a
    # page's parallel requests queued behind each other and hit the statement timeout.
    # Validate with a plain read and slide the idle window at most once a minute, skipping
    # the touch when a parallel request of the same session already holds it.
    user = db.execute(
        text("""
        WITH active_session AS (
            SELECT user_id FROM mobile.session
            WHERE token_digest = :digest AND expires_at > clock_timestamp()
                AND last_seen_at > clock_timestamp() - interval '30 minutes'
        ), touched AS (
            UPDATE mobile.session AS s SET last_seen_at = clock_timestamp()
            FROM (
                SELECT token_digest FROM mobile.session
                WHERE token_digest = :digest AND expires_at > clock_timestamp()
                    AND last_seen_at > clock_timestamp() - interval '30 minutes'
                    AND last_seen_at <= clock_timestamp() - interval '1 minute'
                FOR UPDATE SKIP LOCKED
            ) AS due
            WHERE s.token_digest = due.token_digest
            RETURNING s.user_id
        )
        SELECT user_id, set_config('mobile.user_id', user_id::text, true)
        FROM active_session
    """),
        {"digest": digest},
    ).scalar_one_or_none()
    if user is None:
        raise ApiError(
            401, "SESSION_INVALID", "Sign in to continue.", {"WWW-Authenticate": "Bearer"}
        )
    return user


def session_view(db: Connection, user_id: UUID) -> SessionView:
    email = db.execute(
        text("SELECT email FROM mobile.app_user WHERE id = :user"), {"user": user_id}
    ).scalar_one()
    memberships = db.execute(
        text("""
        SELECT business_id, role FROM mobile.membership WHERE user_id = :user ORDER BY business_id
    """),
        {"user": user_id},
    ).mappings()
    return SessionView(
        user_id=user_id,
        email=email,
        memberships=[MembershipView.model_validate(row) for row in memberships],
    )


def admit_step_up(engine: Engine, user_id: UUID, session_digest: bytes) -> None:
    scopes = [
        sha256(f"user:{user_id}".encode()).digest(),
        sha256(b"session:" + session_digest).digest(),
    ]
    with engine.begin() as db:
        db.execute(
            text("""
            DELETE FROM mobile.step_up_window WHERE starts_at < now() - interval '20 minutes'
        """)
        )
        for scope in scopes:
            admitted = db.execute(
                text("""
                INSERT INTO mobile.step_up_window (scope, starts_at, attempts)
                VALUES (:scope, date_bin('5 minutes', now(), '2000-01-01'::timestamptz), 1)
                ON CONFLICT (scope, starts_at) DO UPDATE
                    SET attempts = step_up_window.attempts + 1
                    WHERE step_up_window.attempts < 10
                RETURNING attempts
            """),
                {"scope": scope},
            ).scalar_one_or_none()
            if admitted is None:
                raise ApiError(
                    429, "STEP_UP_LIMIT", "Too many verification attempts.", {"Retry-After": "300"}
                )


def step_up(engine: Engine, digest: bytes, body: StepUpRequest) -> StepUpView:
    with engine.begin() as db:
        user_id = authenticate(db, digest)
    admit_step_up(engine, user_id, digest)

    with engine.begin() as db:
        user_id = authenticate(db, digest)
        role = db.execute(
            text("""
            SELECT role FROM mobile.membership
            WHERE user_id = :user AND business_id = :business
        """),
            {"user": user_id, "business": body.business_id},
        ).scalar_one_or_none()
        if role not in {"owner", "risk_officer"}:
            raise ApiError(403, "STEP_UP_FORBIDDEN", "This role cannot approve action bundles.")
        set_scope(db, "business_id", body.business_id)

        bundle = (
            db.execute(
                text("""
                SELECT ab.purpose, ab.bundle_hash, ab.expires_at,
                       ab.order_version, ab.input_version, ab.financial_revision,
                       ab.snapshot_id, ab.evaluation_id,
                       o.version AS current_order_version,
                       o.input_version AS current_input_version,
                       o.confirmed_snapshot_id, o.live_evaluation_id,
                       b.financial_revision AS current_financial_revision,
                       s.payload AS snapshot_payload
                FROM mobile.action_bundle AS ab
                JOIN mobile.order_draft AS o
                  ON o.business_id = ab.business_id AND o.id = ab.order_id
                JOIN mobile.input_snapshot AS s
                  ON (s.business_id, s.order_id, s.id) =
                     (ab.business_id, ab.order_id, ab.snapshot_id)
                JOIN mobile.business AS b ON b.id = ab.business_id
                WHERE ab.business_id = :business AND ab.id = :bundle_id
                  AND ab.expires_at > clock_timestamp()
            """),
                {"business": body.business_id, "bundle_id": body.bundle_id},
            )
            .mappings()
            .one_or_none()
        )
        if bundle is None or bundle["purpose"] != body.purpose:
            raise ApiError(409, "BUNDLE_UNAVAILABLE", "Bundle is unavailable or expired.")
        if (
            bundle["order_version"] != bundle["current_order_version"]
            or bundle["input_version"] != bundle["current_input_version"]
            or bundle["financial_revision"] != bundle["current_financial_revision"]
            or bundle["snapshot_id"] != bundle["confirmed_snapshot_id"]
            or bundle["evaluation_id"] != bundle["live_evaluation_id"]
            or not snapshot_forecast_is_current(bundle["snapshot_payload"])
        ):
            raise ApiError(409, "STALE_BUNDLE", "Order or business inputs changed.")
        if not hmac.compare_digest(bytes(bundle["bundle_hash"]).hex(), body.bundle_hash):
            raise ApiError(409, "BUNDLE_HASH_MISMATCH", "Bundle hash does not match.")

        password_hash = db.execute(
            text("SELECT password_hash FROM mobile.app_user WHERE id = :user"),
            {"user": user_id},
        ).scalar_one_or_none()
        encoded = DUMMY_HASH if password_hash is None else password_hash
        try:
            verified = PASSWORDS.verify(encoded, body.password.get_secret_value())
        except (exceptions.VerificationError, exceptions.InvalidHashError):
            verified = False
        if password_hash is None or not verified:
            raise ApiError(401, "INVALID_CREDENTIALS", "Password is incorrect.")

        grant = (
            db.execute(
                text("""
                INSERT INTO mobile.step_up_grant (
                    id, business_id, user_id, session_token_digest,
                    bundle_id, purpose, bundle_hash, created_at, expires_at
                )
                SELECT :id, :business, :user, :session_digest,
                       :bundle_id, :purpose, :bundle_hash,
                       t.now, LEAST(t.now + interval '5 minutes', :bundle_expiry)
                FROM (SELECT clock_timestamp() AS now) AS t
                WHERE t.now < :bundle_expiry
                RETURNING id, expires_at
            """),
                {
                    "id": uuid4(),
                    "business": body.business_id,
                    "user": user_id,
                    "session_digest": digest,
                    "bundle_id": body.bundle_id,
                    "purpose": body.purpose,
                    "bundle_hash": bytes.fromhex(body.bundle_hash),
                    "bundle_expiry": bundle["expires_at"],
                },
            )
            .mappings()
            .one_or_none()
        )
        if grant is None:
            raise ApiError(409, "BUNDLE_UNAVAILABLE", "Bundle is unavailable or expired.")
        return StepUpView(
            grant_id=grant["id"],
            expires_at=grant["expires_at"],
            bundle_hash=body.bundle_hash,
        )
