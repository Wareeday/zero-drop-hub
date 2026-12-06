"""Environment-driven settings. Everything has a safe default so the stack boots with zero paid services."""
from __future__ import annotations

import os
from dataclasses import dataclass, field

DEFAULT_ROUTES = {
    "lead": "crm-lead-enrichment",
    "listing": "photo-pdf-to-listing",
    "reply": "reply-optout",
}

DEFAULT_FOOTER = (
    "If you would rather not hear from me, reply with the word unsubscribe "
    "and I will remove you right away."
)


def _env(name: str, default: str = "") -> str:
    v = os.environ.get(name, "").strip()
    return v if v else default


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name, "").strip().lower()
    return default if not v else v in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


def _kv(raw: str) -> dict:
    """'a=1,b=2' -> {'a': '1', 'b': '2'}"""
    out = {}
    for part in raw.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() and v.strip():
                out[k.strip()] = v.strip()
    return out


@dataclass
class Settings:
    # storage + ingest security
    db_path: str = "./data/hub.db"
    webhook_secret: str = ""
    source_secrets: dict = field(default_factory=dict)
    require_timestamp: bool = True
    timestamp_tolerance: int = 300
    max_body_bytes: int = 1_000_000
    hub_api_key: str = ""
    # n8n routing
    n8n_base_url: str = "http://n8n:5678"
    n8n_routes: dict = field(default_factory=lambda: dict(DEFAULT_ROUTES))
    # retry queue
    max_attempts: int = 8
    backoff_base: float = 10.0
    backoff_max: float = 900.0
    forward_timeout: float = 30.0
    worker_poll: float = 1.0
    worker_enabled: bool = True
    retention_days: int = 30
    # LLM (OpenAI-compatible; default Groq free tier, works with Ollama too)
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_api_key: str = ""
    llm_model_fast: str = "llama-3.1-8b-instant"
    llm_model_smart: str = "llama-3.3-70b-versatile"
    llm_vision_model: str = "meta-llama/llama-4-scout-17b-16e-instruct"
    # alerts + mail
    slack_webhook_url: str = ""
    alert_email_to: str = ""
    alert_cooldown: float = 300.0
    smtp_host: str = ""
    smtp_port: int = 1025
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_starttls: bool = False
    mail_from: str = "hub@localhost"
    # outreach
    auto_send_replies: bool = False
    sender_name: str = ""
    booking_url: str = ""
    outreach_footer: str = DEFAULT_FOOTER

    def secret_for(self, source: str) -> str:
        return self.source_secrets.get(source) or self.webhook_secret

    @classmethod
    def from_env(cls) -> "Settings":
        routes = dict(DEFAULT_ROUTES)
        routes.update(_kv(_env("N8N_ROUTES")))
        return cls(
            db_path=_env("DB_PATH", "./data/hub.db"),
            webhook_secret=_env("WEBHOOK_SECRET"),
            source_secrets=_kv(_env("SOURCE_SECRETS")),
            require_timestamp=_bool("REQUIRE_TIMESTAMP", True),
            timestamp_tolerance=_int("TIMESTAMP_TOLERANCE_SEC", 300),
            max_body_bytes=_int("MAX_BODY_BYTES", 1_000_000),
            hub_api_key=_env("HUB_API_KEY"),
            n8n_base_url=_env("N8N_BASE_URL", "http://n8n:5678"),
            n8n_routes=routes,
            max_attempts=_int("MAX_ATTEMPTS", 8),
            backoff_base=_float("BACKOFF_BASE_SEC", 10.0),
            backoff_max=_float("BACKOFF_MAX_SEC", 900.0),
            forward_timeout=_float("FORWARD_TIMEOUT_SEC", 30.0),
            worker_enabled=_bool("WORKER_ENABLED", True),
            retention_days=_int("RETENTION_DAYS", 30),
            llm_base_url=_env("LLM_BASE_URL", "https://api.groq.com/openai/v1"),
            llm_api_key=_env("LLM_API_KEY"),
            llm_model_fast=_env("LLM_MODEL_FAST", "llama-3.1-8b-instant"),
            llm_model_smart=_env("LLM_MODEL_SMART", "llama-3.3-70b-versatile"),
            llm_vision_model=_env("LLM_VISION_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct"),
            slack_webhook_url=_env("SLACK_WEBHOOK_URL"),
            alert_email_to=_env("ALERT_EMAIL_TO"),
            alert_cooldown=_float("ALERT_COOLDOWN_SEC", 300.0),
            smtp_host=_env("SMTP_HOST"),
            smtp_port=_int("SMTP_PORT", 1025),
            smtp_user=_env("SMTP_USER"),
            smtp_password=_env("SMTP_PASSWORD"),
            smtp_starttls=_bool("SMTP_STARTTLS", False),
            mail_from=_env("MAIL_FROM", "hub@localhost"),
            auto_send_replies=_bool("AUTO_SEND_REPLIES", False),
            sender_name=_env("SENDER_NAME"),
            booking_url=_env("BOOKING_URL"),
            outreach_footer=_env("OUTREACH_FOOTER", DEFAULT_FOOTER),
        )
