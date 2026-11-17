"""Demo mode for shared deployments (streamlit_app/demo.py) and its wiring in the app."""
import os
from pathlib import Path

import pytest

import demo

APP_PATH = str(Path(__file__).resolve().parents[2] / "streamlit_app" / "app.py")
SECRET = "gsk_this_must_never_reach_the_browser"

DEMO_VARS = ("T2S_DEMO_MODE", "T2S_DEMO_PASSWORD", "T2S_DEMO_MAX_QUESTIONS_PER_SESSION",
             "T2S_DEMO_MAX_QUESTIONS_PER_HOUR", "T2S_ALLOW_PRIVATE_HOSTS",
             "T2S_ALLOW_FILE_DATABASES", "T2S_FILE_DATABASE_ROOT", "GROQ_API_KEY",
             "OPENAI_API_KEY")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    # setenv first so monkeypatch records the original state and undoes whatever the app
    # itself writes to os.environ (apply_demo_defaults, the app's setdefault calls).
    for name in DEMO_VARS + ("T2S_METADATA_URL",):
        monkeypatch.setenv(name, "placeholder")
        monkeypatch.delenv(name)
    demo.shared_key_budget.reset()
    yield
    demo.shared_key_budget.reset()
    # The app starts catalog builds in a background pool: let them finish before the
    # metadata engine they write to is disposed.
    from catalog.jobs import shutdown
    shutdown(wait=True)
    from database.metadata import reset_engine
    from database.registry import set_registry
    set_registry(None)
    reset_engine()


class FakeSecrets(dict):
    def __init__(self, data, exists=True):
        super().__init__(data)
        self._exists = exists

    def load_if_toml_exists(self):
        return self._exists


# --- secrets -> environment -------------------------------------------------

def test_secrets_are_copied_without_overriding(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "from-env")
    secrets = FakeSecrets({"GROQ_API_KEY": "g", "OPENAI_API_KEY": "s",
                           "T2S_DEMO_MAX_QUESTIONS_PER_HOUR": 50,
                           "section": {"nested": "x"}})
    copied = demo.load_secrets_into_environ(secrets)
    assert sorted(copied) == ["GROQ_API_KEY", "T2S_DEMO_MAX_QUESTIONS_PER_HOUR"]
    assert os.environ["GROQ_API_KEY"] == "g"
    assert os.environ["OPENAI_API_KEY"] == "from-env"
    assert os.environ["T2S_DEMO_MAX_QUESTIONS_PER_HOUR"] == "50"
    assert "section" not in os.environ


def test_missing_or_broken_secrets_are_not_an_error():
    assert demo.load_secrets_into_environ(FakeSecrets({}, exists=False)) == []

    class Broken:
        def items(self):
            raise FileNotFoundError("no secrets.toml")

    assert demo.load_secrets_into_environ(Broken()) == []


# --- locked-down defaults ---------------------------------------------------

def test_demo_defaults_lock_down_hosts_and_paths(monkeypatch):
    demo.apply_demo_defaults()
    assert os.environ["T2S_ALLOW_PRIVATE_HOSTS"] == "false"
    assert os.environ["T2S_ALLOW_FILE_DATABASES"] == "true"
    assert Path(os.environ["T2S_FILE_DATABASE_ROOT"]) == demo.DATA_DIR
    assert demo.SAMPLE_DB_PATH.exists()


def test_explicit_settings_win_over_demo_defaults(monkeypatch):
    monkeypatch.setenv("T2S_ALLOW_PRIVATE_HOSTS", "true")
    demo.apply_demo_defaults()
    assert os.environ["T2S_ALLOW_PRIVATE_HOSTS"] == "true"


def test_password(monkeypatch):
    assert demo.password_matches(None)  # no password configured
    monkeypatch.setenv("T2S_DEMO_PASSWORD", "open sesame")
    assert demo.password_matches("open sesame")
    assert not demo.password_matches("open")
    assert not demo.password_matches(None)


# --- question budget --------------------------------------------------------

def test_budget_is_not_applied_outside_demo_mode():
    state = {}
    for _ in range(100):
        assert demo.admit_question(state) is None
    assert "demo_questions_used" not in state


def test_own_key_is_never_limited(monkeypatch):
    monkeypatch.setenv("T2S_DEMO_MODE", "true")
    monkeypatch.setenv("T2S_DEMO_MAX_QUESTIONS_PER_SESSION", "1")
    state = {"groq_api_key": "visitor-key"}
    for _ in range(5):
        assert demo.admit_question(state) is None
    assert "demo_questions_used" not in state


def test_without_a_shared_key_a_visitor_key_is_required(monkeypatch):
    monkeypatch.setenv("T2S_DEMO_MODE", "true")
    message = demo.admit_question({})
    assert message and "own Groq API key" in message


def test_session_cap(monkeypatch):
    monkeypatch.setenv("T2S_DEMO_MODE", "true")
    monkeypatch.setenv("GROQ_API_KEY", SECRET)
    monkeypatch.setenv("T2S_DEMO_MAX_QUESTIONS_PER_SESSION", "3")
    state = {}
    assert [demo.admit_question(state) for _ in range(3)] == [None, None, None]
    assert "this session's questions" in demo.admit_question(state)
    assert state["demo_questions_used"] == 3


def test_hourly_cap_is_shared_by_all_sessions(monkeypatch):
    monkeypatch.setenv("T2S_DEMO_MODE", "true")
    monkeypatch.setenv("GROQ_API_KEY", SECRET)
    monkeypatch.setenv("T2S_DEMO_MAX_QUESTIONS_PER_HOUR", "4")
    sessions = [{} for _ in range(4)]
    assert all(demo.admit_question(s) is None for s in sessions)
    refused = demo.admit_question({})
    assert refused and "hourly limit" in refused


def test_budget_window_slides():
    now = [0.0]
    budget = demo.SharedKeyBudget(window=60.0, clock=lambda: now[0])
    assert budget.try_acquire(2)[0] and budget.try_acquire(2)[0]
    allowed, retry_after = budget.try_acquire(2)
    assert not allowed and retry_after == pytest.approx(60.0)
    now[0] = 61.0
    assert budget.try_acquire(2)[0]


# --- the running app --------------------------------------------------------

def _run_app(monkeypatch, secrets=None, **env):
    from streamlit.testing.v1 import AppTest

    monkeypatch.setenv("T2S_METADATA_URL", "sqlite://")
    # Keep the developer's own .env (and its real keys) out of these tests.
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args, **kwargs: False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    from database.metadata import reset_engine
    from database.registry import set_registry
    reset_engine()
    set_registry(None)
    at = AppTest.from_file(APP_PATH, default_timeout=60)
    for name, value in (secrets or {}).items():
        at.secrets[name] = value
    at.run()
    return at


def _widget_values(at):
    values = []
    for widget in list(at.text_input) + list(at.sidebar.text_input):
        values.append(widget.value)
    return values


@pytest.mark.parametrize("demo_mode", ["true", "false"])
def test_the_apps_key_is_never_put_in_a_widget(monkeypatch, demo_mode):
    at = _run_app(monkeypatch, T2S_DEMO_MODE=demo_mode, GROQ_API_KEY=SECRET)
    assert not at.exception and not at.error
    assert SECRET not in _widget_values(at)
    assert all(SECRET not in str(v) for v in _widget_values(at))


def test_demo_mode_connects_the_sample_database(monkeypatch):
    at = _run_app(monkeypatch, T2S_DEMO_MODE="true", GROQ_API_KEY=SECRET)
    assert not at.exception
    assert any("Connected" in s.value for s in at.sidebar.success)
    labels = [w.label for w in at.sidebar.text_input]
    assert "File Path" not in labels and "Host" not in labels
    assert "Pinecone API Key" not in labels
    assert not at.sidebar.toggle  # unwired approval toggle is hidden in demo mode


def test_demo_password_gate(monkeypatch):
    at = _run_app(monkeypatch, T2S_DEMO_MODE="true", T2S_DEMO_PASSWORD="letmein")
    assert not at.exception
    assert [w.label for w in at.text_input] == ["Password"]
    assert not at.sidebar.text_input  # nothing else rendered yet


def test_settings_from_streamlit_secrets_switch_on_demo_mode(monkeypatch):
    """On Community Cloud the settings arrive as secrets, not environment variables."""
    at = _run_app(monkeypatch, secrets={"T2S_DEMO_MODE": "true", "GROQ_API_KEY": SECRET})
    assert not at.exception and not at.error
    copied = os.environ.get("GROQ_API_KEY") == SECRET        # reached the pipeline
    assert copied
    assert os.environ.get("T2S_ALLOW_PRIVATE_HOSTS") == "false"
    assert any("Connected" in s.value for s in at.sidebar.success)
    assert all(SECRET not in str(v) for v in _widget_values(at))
