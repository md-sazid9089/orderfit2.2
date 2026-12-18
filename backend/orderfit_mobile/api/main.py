import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from orderfit_mobile.api.routes import (
    applink,
    bundles,
    cancellations,
    cash_entries,
    cash_forecast,
    cash_settings,
    cheques,
    evaluations,
    identity,
    orders,
    rates,
    recovery,
    sector,
    settlements,
    whatifs,
)
from orderfit_mobile.applink.callbacks import router as applink_callbacks_router
from orderfit_mobile.applink.client import ApplinkClient
from orderfit_mobile.applink.config import ApplinkService, ApplinkSettings
from orderfit_mobile.config import Settings
from orderfit_mobile.errors import ApiError, ErrorEnvelope
from orderfit_mobile.services.account_mail import (
    AccountMailSettings,
    MailSender,
    account_mail_worker,
    resend_sender,
)
from orderfit_mobile.services.pro_reconciliation import nudge_reconciler, subscription_reconciler

database_logger = logging.getLogger("orderfit_mobile.database")


class Liveness(BaseModel):
    status: Literal["ok"] = "ok"


class Readiness(BaseModel):
    status: Literal["ready", "unavailable"]


def create_app(
    settings: Settings | None = None,
    applink_settings: ApplinkSettings | None = None,
    account_mail_settings: AccountMailSettings | None = None,
    account_mail_sender: MailSender | None = None,
) -> FastAPI:
    from orderfit_mobile.applink.callback_auth import install_log_redaction

    install_log_redaction()
    config = settings if settings is not None else Settings()
    telco_config = applink_settings if applink_settings is not None else ApplinkSettings()
    mail_config = account_mail_settings or AccountMailSettings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = None
        if config.database_url is not None:
            engine = create_engine(
                config.database_url.get_secret_value(),
                # A suspended Neon compute needs a few seconds to resume; statements
                # stay capped at 2 s.
                connect_args={"connect_timeout": 5},
                pool_timeout=2,
                # Replace pooled connections before a serverless database can suspend
                # and drop them, so the first request after an idle period gets a
                # live connection instead of a 503.
                pool_recycle=240,
                hide_parameters=True,
            )

            @event.listens_for(engine, "begin")
            def limit_statements(connection: Connection) -> None:
                # Neon transaction pooling rejects statement_timeout in startup options.
                connection.exec_driver_sql("SET LOCAL statement_timeout = 2000")

        app.state.engine = engine
        app.state.applink_settings = telco_config
        app.state.applink_client = ApplinkClient(telco_config)
        try:
            async with AsyncExitStack() as jobs:
                if engine is not None and any(
                    telco_config.has_secure_endpoint(service)
                    for service in (
                        ApplinkService.SUBSCRIPTION_CHARGING_INFO,
                        ApplinkService.SUBSCRIPTION_SEND,
                        ApplinkService.SMS_SEND,
                        ApplinkService.CAAS_DEBIT,
                    )
                ):
                    await jobs.enter_async_context(
                        subscription_reconciler(engine, app.state.applink_client)
                    )
                if engine is not None and mail_config.enabled:
                    await jobs.enter_async_context(account_mail_worker(
                        engine, mail_config, account_mail_sender or resend_sender(mail_config),
                    ))
                yield
        finally:
            if engine is not None:
                engine.dispose()

    app = FastAPI(
        title="OrderFit Mobile API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None if config.on_render else "/docs",
        redoc_url=None if config.on_render else "/redoc",
        openapi_url=None if config.on_render else "/openapi.json",
    )
    app.state.applink_settings = telco_config
    app.state.applink_client = ApplinkClient(telco_config)
    app.state.account_mail_settings = mail_config
    app.state.settings = config

    errors = {status: {"model": ErrorEnvelope} for status in (401, 403, 404, 409, 422, 429, 503)}
    app.include_router(sector.router, prefix="/api/v1", responses=errors)
    app.include_router(rates.router, prefix="/api/v1", responses=errors)
    app.include_router(identity.router, prefix="/api/v1", responses=errors)
    app.include_router(recovery.router, prefix="/api/v1", responses=errors)
    app.include_router(cash_entries.router, prefix="/api/v1", responses=errors)
    app.include_router(cash_forecast.router, prefix="/api/v1", responses=errors)
    app.include_router(cash_settings.router, prefix="/api/v1", responses=errors)
    app.include_router(orders.router, prefix="/api/v1", responses=errors)
    app.include_router(cancellations.router, prefix="/api/v1", responses=errors)
    app.include_router(evaluations.router, prefix="/api/v1", responses=errors)
    app.include_router(whatifs.router, prefix="/api/v1", responses=errors)
    app.include_router(bundles.router, prefix="/api/v1", responses=errors)
    app.include_router(settlements.router, prefix="/api/v1", responses=errors)
    app.include_router(cheques.router, prefix="/api/v1", responses=errors)
    app.include_router(applink.router, prefix="/api/v1", responses=errors)
    app.include_router(applink_callbacks_router)

    native_openapi = app.openapi

    def openapi_with_web_session() -> dict:
        schema = native_openapi()
        security_schemes = schema.setdefault("components", {}).setdefault("securitySchemes", {})
        security_schemes["webSessionCookie"] = {
            "type": "apiKey",
            "in": "cookie",
            "name": "__Host-orderfit_session",
        }
        schema["paths"]["/api/v1/auth/web/session"]["get"]["security"] = [
            {"webSessionCookie": []}
        ]
        schema["paths"]["/api/v1/auth/web/signout"]["post"]["security"] = [
            {"webSessionCookie": []}
        ]
        return schema

    app.openapi = openapi_with_web_session

    @app.middleware("http")
    async def private_api(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/v1/"):
            response.headers["Cache-Control"] = "no-store"
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            # Writes create background work (Applink subscription, cancellation and
            # callback rows, order alerts); poll quickly for a while instead of every 5 s
            # forever. Each worker runs its own reconciler and the work is claimed in the
            # database, so waking the worker that took the write is enough.
            nudge_reconciler()
        return response

    if config.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=config.cors_origins,
            allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
            allow_headers=[
                "Authorization", "Content-Type", "Idempotency-Key", "X-Business-Id",
                "X-CSRF-Token",
            ],
            expose_headers=["Retry-After"],
            allow_credentials=True,
        )

    @app.exception_handler(ApiError)
    async def api_error(_request: Request, error: ApiError) -> JSONResponse:
        body = ErrorEnvelope(error=error.detail)
        return JSONResponse(
            status_code=error.status, content=body.model_dump(), headers=error.headers
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
        message = "Invalid request fields."
        if request.scope.get("endpoint") in (orders.save_draft, orders.correct_draft):
            first = error.errors()[0]
            location = first["loc"]
            # Keep client-controlled field names and submitted input out of the error envelope.
            if location[:1] == ("body",) and first["type"] != "extra_forbidden":
                field = ".".join(str(part) for part in location[1:])
                reason = first["msg"].removeprefix("Value error, ")
                message = f"{field}: {reason}" if field else reason
        if request.scope.get("endpoint") is whatifs.preview_order_fit:
            first = error.errors()[0]
            # A dynamic cost ID can appear in loc. Display the enclosing Fit field only.
            fields = first["loc"][1:3] if first["loc"][:1] == ("body",) else ()
            field = ".".join(str(part) for part in fields)
            if first["type"] == "extra_forbidden":
                field = ""
            if field:
                reason = first["msg"].removeprefix("Value error, ")
                message = f"{field}: {reason}"
            else:
                message = "Check the Fit request fields. Use preview or minimum_advance."
            return await api_error(request, ApiError(422, "FIT_INVALID_INPUT", message))
        return await api_error(request, ApiError(422, "INVALID_INPUT", message))

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request: Request, _error: SQLAlchemyError) -> JSONResponse:
        # Log the class and SQLSTATE only: no statement, parameters or connection details.
        cause = getattr(_error, "orig", None)
        database_logger.warning(
            "database_unavailable error=%s sqlstate=%s",
            type(cause or _error).__name__,
            getattr(cause, "sqlstate", None),
        )
        return await api_error(
            request,
            ApiError(503, "DATABASE_UNAVAILABLE", "The service is temporarily unavailable."),
        )

    @app.get("/health", response_model=Liveness)
    def health() -> Liveness:
        return Liveness()

    @app.get("/ready", response_model=Readiness, responses={503: {"model": Readiness}})
    def ready(request: Request) -> Readiness | JSONResponse:
        engine = request.app.state.engine
        if engine is not None:
            try:
                with engine.connect() as connection:
                    usable = connection.scalar(
                        text("""
                            SELECT to_regclass('mobile.account_mail') IS NOT NULL
                                AND to_regclass('mobile.cash_posting_business_register_order')
                                    IS NOT NULL
                                AND to_regprocedure(
                                    'mobile.applink_status_reply_allowed(text)'
                                ) IS NOT NULL
                                AND NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb)
                                AND NOT pg_has_role(current_user, datdba, 'MEMBER')
                            FROM pg_catalog.pg_roles, pg_catalog.pg_database
                            WHERE rolname = current_user AND datname = current_database()
                        """)
                    )
                if usable:
                    return Readiness(status="ready")
            except SQLAlchemyError:
                pass
        body = Readiness(status="unavailable")
        return JSONResponse(status_code=503, content=body.model_dump())

    return app


app = create_app()
