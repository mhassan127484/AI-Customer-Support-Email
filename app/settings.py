"""Operational settings, read from the environment once at startup."""
import logging
import os
import re

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ON_FLY = bool(os.getenv("FLY_APP_NAME"))


def env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        raise RuntimeError(f"{name} must be a whole number, got {raw!r}") from None


# Largest request the app reads. The webhook is higher because mail services post attachments.
MAX_REQUEST_BYTES = env_int("MAX_REQUEST_BYTES", 1_000_000)
MAX_WEBHOOK_BYTES = env_int("MAX_WEBHOOK_BYTES", 5_000_000)
# Emails larger than this are only read up to the first part.
MAX_EMAIL_BYTES = env_int("MAX_EMAIL_BYTES", 30_000_000)
MAX_BODY_CHARS = 100_000
AI_BODY_CHARS = 8_000

# Automatic AI drafts. Over the limit a ticket is still saved, and a person can start its draft.
AI_MAX_PER_SENDER_HOUR = env_int("AI_MAX_PER_SENDER_HOUR", 10)
AI_MAX_PER_HOUR = env_int("AI_MAX_PER_HOUR", 200)

_EMAIL_IN_TEXT = re.compile(r"([A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]*@([A-Za-z0-9.\-]+)")


class _MaskingFormatter(logging.Formatter):
    """Keeps full email addresses out of the server logs."""

    def format(self, record: logging.LogRecord) -> str:
        return _EMAIL_IN_TEXT.sub(r"\1***@\2", super().format(record))


def setup_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(_MaskingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger("agent")
    root.handlers[:] = [handler]
    root.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
    root.propagate = False
