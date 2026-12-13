"""Runtime configuration shared by the web app and Alembic.

Values come from process environment variables first, then a local ``.env`` file.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any, Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SANDBOX_KEY_PREFIXES = ("sk_test_", "rk_test_")
LIVE_KEY_PREFIXES = ("sk_live_", "rk_live_")
MIN_SESSION_SECRET_LENGTH = 32
DEFAULT_OPENAI_MODEL = "gpt-5.4-mini"
DEFAULT_GEMINI_MODEL = "gemini-flash-lite-latest"
AI_PROVIDER_LABELS = {"openai": "OpenAI", "gemini": "Gemini"}


def normalize_database_url(url: str) -> str:
    """Point postgres:// and postgresql:// URLs (as Render provides them) at psycopg 3."""
    url = url.strip()
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = ""
    stripe_secret_key: str = ""
    stripe_customer_id: str = ""
    stripe_webhook_secret: str = ""
    # AI suggestions: "auto" uses OpenAI when OPENAI_API_KEY is set, otherwise Gemini.
    ai_provider: Literal["auto", "openai", "gemini"] = "auto"
    openai_api_key: str = ""
    openai_model: str = DEFAULT_OPENAI_MODEL
    gemini_api_key: str = ""
    gemini_model: str = DEFAULT_GEMINI_MODEL
    demo_access_code: str = ""
    # Opt-in: print the passcode on the sign-in page (prefilled) so judges can open the demo directly.
    show_demo_passcode: bool = False
    session_secret: str = ""
    cookie_secure: bool = False
    # Optional, local only: CA bundle for a TLS-inspecting corporate proxy.
    ssl_cert_file: str = ""

    @field_validator("*", mode="before")
    @classmethod
    def _strip_strings(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value

    @field_validator("cookie_secure", "show_demo_passcode", mode="before")
    @classmethod
    def _blank_means_false(cls, value: Any) -> Any:
        return False if value == "" else value

    @field_validator("ai_provider", mode="before")
    @classmethod
    def _blank_means_auto(cls, value: Any) -> Any:
        return (value or "auto").lower() if isinstance(value, str) else value

    @field_validator("openai_model")
    @classmethod
    def _default_openai_model(cls, value: str) -> str:
        return value or DEFAULT_OPENAI_MODEL

    @field_validator("gemini_model")
    @classmethod
    def _default_gemini_model(cls, value: str) -> str:
        return value or DEFAULT_GEMINI_MODEL

    @property
    def sqlalchemy_url(self) -> str:
        return normalize_database_url(self.database_url)

    @property
    def payments_disabled_reason(self) -> str | None:
        """Why payment actions are off, or None when the sandbox is fully configured."""
        key = self.stripe_secret_key
        if not key:
            return "STRIPE_SECRET_KEY is not set."
        if key.startswith(LIVE_KEY_PREFIXES):
            return "Live Stripe keys are rejected. Use a sandbox key (sk_test_…)."
        if not key.startswith(SANDBOX_KEY_PREFIXES):
            return "STRIPE_SECRET_KEY must be a sandbox key (sk_test_…)."
        if not self.stripe_customer_id.startswith("cus_"):
            return "STRIPE_CUSTOMER_ID must be the sandbox customer ID (cus_…)."
        if not self.stripe_webhook_secret.startswith("whsec_"):
            return "STRIPE_WEBHOOK_SECRET is not set, so payments stay off until the signing secret is configured."
        return None

    @property
    def payments_enabled(self) -> bool:
        return self.payments_disabled_reason is None

    @property
    def active_ai_provider(self) -> str | None:
        """The provider used for AI suggestions, or None when no usable key is configured."""
        keys = {"openai": self.openai_api_key, "gemini": self.gemini_api_key}
        if self.ai_provider != "auto":
            return self.ai_provider if keys[self.ai_provider] else None
        return next((name for name in ("openai", "gemini") if keys[name]), None)

    @property
    def ai_model(self) -> str:
        return self.gemini_model if self.active_ai_provider == "gemini" else self.openai_model

    @property
    def ai_provider_label(self) -> str:
        return AI_PROVIDER_LABELS.get(self.active_ai_provider or "", "AI")

    @property
    def ai_configured(self) -> bool:
        return self.active_ai_provider is not None

    def startup_errors(self) -> list[str]:
        """Settings the web app cannot run without. Stripe and OpenAI are deliberately optional."""
        errors = []
        if not self.database_url:
            errors.append("DATABASE_URL is required.")
        if not self.demo_access_code:
            errors.append("DEMO_ACCESS_CODE is required.")
        if len(self.session_secret) < MIN_SESSION_SECRET_LENGTH:
            errors.append(
                f"SESSION_SECRET must be at least {MIN_SESSION_SECRET_LENGTH} characters "
                "(python -c 'import secrets; print(secrets.token_urlsafe(32))')."
            )
        return errors


@lru_cache
def get_settings() -> Settings:
    return Settings()
