from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


def load_dotenv(path: Path | None = None) -> None:
    """Minimal .env loader. Never overwrites values already present in the environment."""
    env_path = path or DEFAULT_ENV_FILE
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a float, got {raw!r}") from None


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_price(name: str) -> float:
    value = _env_float(name, 0.0)
    if value < 0:
        raise ValueError(f"{name} must be nonnegative, got {value!r}")
    return value


def _env_list(name: str, default: str = "") -> tuple[str, ...]:
    raw = os.environ.get(name, default)
    return tuple(item.strip() for item in raw.split(",") if item.strip())


@dataclass(frozen=True)
class Settings:
    amqp_url: str
    prefetch: int

    jev_backend: str
    jev_base_url: str
    jev_api_key: str
    jev_model: str
    jev_timeout: int
    jev_min_confidence: float

    smart_model_name: str
    smart_model_base_url: str
    smart_model_api_key: str

    fast_model_name: str
    fast_model_base_url: str
    fast_model_api_key: str

    worker_mock_delay: float

    gitlab_secret: str
    gitlab_bind_host: str
    gitlab_bind_port: int
    gitlab_webhook_path: str
    gitlab_complex_labels: tuple[str, ...]

    email_imap_host: str
    email_imap_port: int
    email_imap_user: str
    email_imap_password: str
    email_mailbox: str
    email_imap_ssl: bool
    email_poll_seconds: int
    email_max_per_poll: int
    email_dedupe_ttl: int

    management_dir: Path
    push_channels: tuple[str, ...]
    push_stop_on_success: bool
    push_email_enabled: bool
    push_email_to: str
    push_email_smtp_host: str
    push_email_smtp_port: int
    push_email_from: str
    push_email_auth_code: str
    push_email_credentials_file: str
    push_wecom_webhook_file: str
    push_pushplus_token_file: str
    outbox_retry_minutes: float
    outbox_max_attempts: int

    state_dir: Path
    worker_backend: str = "echo"
    worker_timeout: int = 30
    webhook_signing_key: str = ""
    webhook_per_minute: int = 0
    reasoning_effort: str = ""
    price_judge_input: float = 0.0
    price_judge_output: float = 0.0
    price_fast_input: float = 0.0
    price_fast_output: float = 0.0
    price_smart_input: float = 0.0
    price_smart_output: float = 0.0
    price_currency: str = "USD"


def load_settings() -> Settings:
    load_dotenv()
    state_dir = Path(_env("STATE_DIR", ".state"))
    if not state_dir.is_absolute():
        state_dir = DEFAULT_ENV_FILE.parent / state_dir
    management_dir = Path(_env("MANAGEMENT_DIR", "management"))
    if not management_dir.is_absolute():
        management_dir = state_dir / management_dir
    return Settings(
        amqp_url=_env("AMQP_URL", "amqp://guest:guest@127.0.0.1:5672/%2Fagent-hub"),
        prefetch=_env_int("MQ_PREFETCH", 20),
        jev_backend=_env("JEV_BACKEND", "heuristic").strip().lower(),
        jev_base_url=_env("JEV_BASE_URL"),
        jev_api_key=_env("JEV_API_KEY"),
        jev_model=_env("JEV_MODEL", "jev-judge"),
        jev_timeout=_env_int("JEV_TIMEOUT", 30),
        jev_min_confidence=_env_float("JEV_MIN_CONFIDENCE", 0.7),
        smart_model_name=_env("SMART_MODEL_NAME", "claude"),
        smart_model_base_url=_env("SMART_MODEL_BASE_URL"),
        smart_model_api_key=_env("SMART_MODEL_API_KEY"),
        fast_model_name=_env("FAST_MODEL_NAME", "command"),
        fast_model_base_url=_env("FAST_MODEL_BASE_URL"),
        fast_model_api_key=_env("FAST_MODEL_API_KEY"),
        worker_backend=_env("WORKER_BACKEND", "echo").strip().lower(),
        worker_timeout=_env_int("WORKER_TIMEOUT", 30),
        webhook_signing_key=_env("WEBHOOK_SIGNING_KEY"),
        webhook_per_minute=_env_int("WEBHOOK_PER_MINUTE", 0),
        reasoning_effort=_env("MODEL_REASONING_EFFORT"),
        price_judge_input=_env_price("PRICE_JUDGE_INPUT"),
        price_judge_output=_env_price("PRICE_JUDGE_OUTPUT"),
        price_fast_input=_env_price("PRICE_FAST_INPUT"),
        price_fast_output=_env_price("PRICE_FAST_OUTPUT"),
        price_smart_input=_env_price("PRICE_SMART_INPUT"),
        price_smart_output=_env_price("PRICE_SMART_OUTPUT"),
        price_currency=_env("PRICE_CURRENCY", "USD").strip() or "USD",
        worker_mock_delay=_env_float("WORKER_MOCK_DELAY", 0.2),
        gitlab_secret=_env("GITLAB_SECRET"),
        gitlab_bind_host=_env("GITLAB_BIND_HOST", "127.0.0.1"),
        gitlab_bind_port=_env_int("GITLAB_BIND_PORT", 8088),
        gitlab_webhook_path=_env("GITLAB_WEBHOOK_PATH", "/webhook/gitlab"),
        gitlab_complex_labels=_env_list(
            "GITLAB_COMPLEX_LABELS", "urgent,critical,security,architecture"
        ),
        email_imap_host=_env("EMAIL_IMAP_HOST"),
        email_imap_port=_env_int("EMAIL_IMAP_PORT", 993),
        email_imap_user=_env("EMAIL_IMAP_USER"),
        email_imap_password=_env("EMAIL_IMAP_PASSWORD"),
        email_mailbox=_env("EMAIL_MAILBOX", "INBOX"),
        email_imap_ssl=_env_bool("EMAIL_IMAP_SSL", True),
        email_poll_seconds=_env_int("EMAIL_POLL_SECONDS", 30),
        email_max_per_poll=_env_int("EMAIL_MAX_PER_POLL", 20),
        email_dedupe_ttl=_env_int("EMAIL_DEDUPE_TTL", 86400),
        management_dir=management_dir,
        push_channels=_env_list("PUSH_CHANNELS", "email"),
        push_stop_on_success=_env_bool("PUSH_STOP_ON_SUCCESS", True),
        push_email_enabled=_env_bool("PUSH_EMAIL_ENABLED", True),
        push_email_to=_env("PUSH_EMAIL_TO"),
        push_email_smtp_host=_env("PUSH_EMAIL_SMTP_HOST"),
        push_email_smtp_port=_env_int("PUSH_EMAIL_SMTP_PORT", 465),
        push_email_from=_env("PUSH_EMAIL_FROM"),
        push_email_auth_code=_env("PUSH_EMAIL_AUTH_CODE"),
        push_email_credentials_file=_env("PUSH_EMAIL_CREDENTIALS_FILE"),
        push_wecom_webhook_file=_env("PUSH_WECOM_WEBHOOK_FILE", "~/.config/workspace-wecom.json"),
        push_pushplus_token_file=_env("PUSH_PUSHPLUS_TOKEN_FILE", "~/.config/pushplus.token"),
        outbox_retry_minutes=_env_float("OUTBOX_RETRY_MINUTES", 5),
        outbox_max_attempts=_env_int("OUTBOX_MAX_ATTEMPTS", 0),
        state_dir=state_dir,
    )


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {"time": self.formatTime(record), "level": record.levelname,
                 "logger": record.name, "message": record.getMessage()}
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)


def configure_logging(log_level: str = "INFO") -> None:
    level = getattr(logging, log_level.upper(), logging.INFO)
    logging.getLogger("pika").setLevel(logging.WARNING)
    root = logging.getLogger()
    if root.handlers:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s", "%Y-%m-%d %H:%M:%S")
    )
    root.addHandler(handler)
    if _env("LOG_FORMAT", "text") == "json":
        handler.setFormatter(JsonFormatter())
    root.setLevel(level)


def log_level() -> str:
    return _env("LOG_LEVEL", "INFO")
