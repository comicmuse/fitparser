"""Shared pytest fixtures for RunCoach tests."""

from __future__ import annotations

import pytest
from pathlib import Path
from runcoach.config import Config
from runcoach.db import RunCoachDB


@pytest.fixture
def sample_fit_file():
    """Path to a small sample FIT file."""
    return Path("data/activities/2026/01/20260129_day_25_-_testing/20260129_day_25_-_testing.fit")


@pytest.fixture
def sample_yaml_file():
    """Path to a sample parsed YAML file."""
    return Path("data/activities/2026/01/20260129_day_25_-_testing/20260129_day_25_-_testing.yaml")


ADMIN_USERNAME = "athlete"
ADMIN_PASSWORD = "test-password"
ADMIN_EMAIL = "athlete@example.com"


def seed_admin(
    db: RunCoachDB,
    username: str = ADMIN_USERNAME,
    password: str = ADMIN_PASSWORD,
    email: str | None = ADMIN_EMAIL,
) -> int:
    """Create the first admin, as /setup would, with a verified email.
    Production no longer creates a default user, so tests that need one call
    this. Returns the user ID."""
    from runcoach.auth import hash_password
    user_id = db.ensure_default_user(username, hash_password(password))
    if email:
        db.set_user_email(user_id, email, verified=True)
    return user_id


class FakeMailer:
    """Stands in for runcoach.mailer.Mailer and records what would be sent."""

    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.sent: list[dict] = []

    def send(self, to: str, subject: str, body: str) -> None:
        if self.enabled:
            self.sent.append({"to": to, "subject": subject, "body": body})

    def last_code(self, to: str | None = None) -> str:
        """The 6-digit code in the most recent message (to ``to``, if given)."""
        import re
        for msg in reversed(self.sent):
            if to is None or msg["to"] == to:
                m = re.search(r"\b(\d{6})\b", msg["body"])
                if m:
                    return m.group(1)
        raise AssertionError("no code sent")


@pytest.fixture(autouse=True)
def _reset_account_rate_limits():
    """The per-IP limiters are module-level; start each test with them empty."""
    from runcoach import accounts
    accounts.email_request_limiter.reset()
    accounts.code_attempt_limiter.reset()
    accounts.login_failure_ip_limiter.reset()
    accounts.login_failure_account_limiter.reset()
    yield


@pytest.fixture
def temp_db(tmp_path):
    """Create a temporary database for testing."""
    db_path = tmp_path / "test.db"
    db = RunCoachDB(db_path)
    seed_admin(db)
    return db


@pytest.fixture
def test_config(tmp_path):
    """Test configuration with dummy values."""
    return Config(
        openai_api_key="test-key",
        openai_model="gpt-4o",
        data_dir=tmp_path / "data",
        timezone="Europe/London",
    )


@pytest.fixture
def mock_openai_client(mocker):
    """Mock OpenAI client that returns predictable responses."""
    mock_response = mocker.Mock()
    mock_response.choices = [mocker.Mock(message=mocker.Mock(content="Test commentary"))]
    mock_response.usage = mocker.Mock(prompt_tokens=100, completion_tokens=50, total_tokens=150)

    mock_client = mocker.Mock()
    mock_client.chat.completions.create.return_value = mock_response

    mocker.patch("runcoach.analyzer.OpenAI", return_value=mock_client)
    return mock_client


@pytest.fixture
def claude_config(tmp_path):
    """Test configuration using Claude as the LLM provider."""
    return Config(
        anthropic_api_key="test-anthropic-key",
        anthropic_model="claude-opus-4-6",
        data_dir=tmp_path / "data",
        timezone="Europe/London",
    )


@pytest.fixture
def ollama_config(tmp_path):
    """Test configuration using Ollama as the LLM provider."""
    return Config(
        ollama_base_url="http://localhost:11434",
        ollama_model="llama3.2",
        data_dir=tmp_path / "data",
        timezone="Europe/London",
    )


@pytest.fixture
def mock_anthropic_client(mocker):
    """Mock Anthropic client that returns predictable responses."""
    mock_usage = mocker.Mock(input_tokens=80, output_tokens=40)
    mock_content = mocker.Mock(text="Test commentary")
    mock_response = mocker.Mock(content=[mock_content], usage=mock_usage)

    mock_client = mocker.Mock()
    mock_client.messages.create.return_value = mock_response

    mock_anthropic = mocker.Mock()
    mock_anthropic.Anthropic.return_value = mock_client
    mocker.patch.dict("sys.modules", {"anthropic": mock_anthropic})
    return mock_client
