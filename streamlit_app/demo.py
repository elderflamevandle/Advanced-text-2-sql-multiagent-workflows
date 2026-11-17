"""Settings for running the Streamlit app as a shared demo, e.g. on Streamlit Community Cloud.

Demo mode is switched on with T2S_DEMO_MODE=true (set it in the app's secrets). It:

* copies the app's secrets into the environment, where the pipeline reads its keys;
* allows only the bundled sample database (no database hosts on private networks, no
  file paths outside data/);
* never shows the app's own API keys in the browser;
* limits how many questions visitors can ask on the app's shared LLM key, per session and
  per hour, so a public link cannot run up the owner's bill. Visitors who enter their
  own key are not limited;
* optionally asks for a password (T2S_DEMO_PASSWORD) before showing anything.
"""
from __future__ import annotations

import hmac
import os
import threading
import time
from collections import deque
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
SAMPLE_DB_PATH = DATA_DIR / "chinook.db"
SAMPLE_DB_LABEL = "Chinook: a digital music store (artists, albums, tracks, customers, invoices)"

_TRUE = {"1", "true", "yes", "on"}


def _flag(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    return default if value is None else value.strip().lower() in _TRUE


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def load_secrets_into_environ(secrets) -> list[str]:
    """Copy root-level scalar secrets into os.environ. Values already set always win.

    Returns the names that were copied (never the values). Missing or unreadable secrets
    are not an error: running locally without a secrets file is normal.
    """
    copied: list[str] = []
    try:
        loader = getattr(secrets, "load_if_toml_exists", None)
        if loader is not None:
            loader()  # reads secrets.toml if there is one; secrets set in code still count
        items = list(secrets.items())
    except Exception:  # noqa: BLE001 - no secrets file, or a malformed one
        return copied
    for key, value in items:
        if isinstance(value, (str, int, float, bool)) and key not in os.environ:
            os.environ[key] = str(value)
            copied.append(key)
    return copied


def is_demo_mode() -> bool:
    return _flag("T2S_DEMO_MODE")


def apply_demo_defaults() -> None:
    """Locked-down settings for a shared deployment. Values set explicitly still win."""
    os.environ.setdefault("T2S_ALLOW_PRIVATE_HOSTS", "false")
    os.environ.setdefault("T2S_ALLOW_FILE_DATABASES", "true")
    os.environ.setdefault("T2S_FILE_DATABASE_ROOT", str(DATA_DIR))


def demo_password() -> str | None:
    return os.getenv("T2S_DEMO_PASSWORD") or None


def password_matches(entered: str | None) -> bool:
    expected = demo_password()
    if expected is None:
        return True
    return hmac.compare_digest((entered or "").encode(), expected.encode())


def shared_key_available() -> bool:
    return bool(os.getenv("GROQ_API_KEY") or os.getenv("OPENAI_API_KEY"))


def max_questions_per_session() -> int:
    return max(0, _int("T2S_DEMO_MAX_QUESTIONS_PER_SESSION", 20))


def max_questions_per_hour() -> int:
    return max(0, _int("T2S_DEMO_MAX_QUESTIONS_PER_HOUR", 200))


class SharedKeyBudget:
    """Process-wide sliding window: at most `limit` questions per `window` seconds."""

    def __init__(self, window: float = 3600.0, clock=time.monotonic) -> None:
        self._window = window
        self._clock = clock
        self._lock = threading.Lock()
        self._times: deque[float] = deque()

    def try_acquire(self, limit: int) -> tuple[bool, float]:
        """(allowed, seconds until the next slot frees up)."""
        now = self._clock()
        with self._lock:
            while self._times and now - self._times[0] >= self._window:
                self._times.popleft()
            if len(self._times) >= limit:
                return False, max(0.0, self._window - (now - self._times[0]))
            self._times.append(now)
            return True, 0.0

    def reset(self) -> None:
        with self._lock:
            self._times.clear()


shared_key_budget = SharedKeyBudget()


def admit_question(session_state) -> str | None:
    """Decide whether this question may run. Returns None to allow, else a message.

    Only questions on the app's shared key count. A visitor's own key is not limited.
    """
    if not is_demo_mode():
        return None
    if session_state.get("groq_api_key") or session_state.get("openai_api_key"):
        return None
    if not shared_key_available():
        return ("This app has no shared LLM key. Enter your own Groq API key in the "
                "sidebar (free at console.groq.com) to ask questions.")
    used = int(session_state.get("demo_questions_used", 0))
    if used >= max_questions_per_session():
        return ("You have used this session's questions on the shared key. Enter your own "
                "Groq API key in the sidebar (free at console.groq.com) to keep going.")
    allowed, retry_after = shared_key_budget.try_acquire(max_questions_per_hour())
    if not allowed:
        minutes = max(1, int(retry_after // 60) + 1)
        return ("The shared key has reached its hourly limit. Try again in about "
                f"{minutes} minutes, or enter your own Groq API key in the sidebar.")
    session_state["demo_questions_used"] = used + 1
    return None
