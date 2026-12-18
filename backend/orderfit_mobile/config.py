import os
import re

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class Settings(BaseSettings):
    """Runtime settings for the standalone mobile backend.

    Keeps the mobile runtime target strictly isolated from legacy web DB URLs while
    allowing standard Render/Neon `DATABASE_URL` when it explicitly targets `database_name`.
    """

    model_config = SettingsConfigDict(
        env_prefix="ORDERFIT_MOBILE_",
        populate_by_name=True,
        hide_input_in_errors=True,
    )

    database_name: str = "orderfit_mobile"
    database_url: SecretStr | None = None
    cors_origins: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices(
            "ORDERFIT_MOBILE_CORS_ORIGINS",
            "ORDERFIT_MOBILE_ALLOWED_ORIGINS",
            "ALLOWED_ORIGINS",
        ),
    )
    web_session_csrf_key: SecretStr | None = Field(default=None, min_length=64, max_length=64)
    web_session_secure: bool = True
    on_render: bool = Field(default=False, validation_alias="RENDER")

    @field_validator("web_session_csrf_key", mode="before")
    @classmethod
    def blank_web_csrf_key_is_unset(cls, value: object) -> object:
        # Compose forwards an unset variable as "", which means web sessions are off.
        return None if value == "" else value

    @field_validator("web_session_csrf_key")
    @classmethod
    def validate_web_csrf_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not re.fullmatch(r"[0-9a-fA-F]{64}", value.get_secret_value()):
            raise ValueError("Web session CSRF key must be 32 random bytes encoded as hex")
        return value

    @model_validator(mode="after")
    def validate_and_resolve_database_url(self) -> "Settings":
        if self.on_render and not self.web_session_secure:
            raise ValueError("Browser session cookies must use Secure on hosted deployments")
        candidate = self.database_url
        from_fallback = False
        if candidate is None:
            fallback = (os.environ.get("DATABASE_URL") or "").strip()
            if fallback:
                candidate = SecretStr(fallback)
                from_fallback = True
        if candidate is None:
            return self

        try:
            url = make_url(candidate.get_secret_value())
        except (ArgumentError, ValueError):
            if from_fallback:
                return self
            raise ValueError("Invalid database URL") from None

        # Ignore unrelated platform URLs (e.g. legacy web `orderfit`) before opening a pool.
        if url.database != self.database_name or {"dbname", "service"} & url.query.keys():
            self.database_url = None
            return self

        if (url.host or "").lower().endswith(".neon.tech"):
            if not self.web_session_secure:
                raise ValueError(
                    "Browser session cookies must use Secure with hosted Neon databases"
                )
            if url.query.get("sslmode") != "verify-full":
                raise ValueError("Neon connections require sslmode=verify-full")

        self.database_url = candidate
        return self
