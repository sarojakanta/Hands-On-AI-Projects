from __future__ import annotations

import logging
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.logging_config import JsonFormatter, RedactionFilter, redact


def test_default_database_is_sqlite_inside_data_dir(tmp_path: Path) -> None:
    s = Settings(data_dir=tmp_path, database_url="", _env_file=None)
    assert s.resolved_database_url == f"sqlite:///{(tmp_path / 'fraud_platform.db').as_posix()}"


def test_explicit_database_url_wins(tmp_path: Path) -> None:
    url = "postgresql+psycopg://u:p@db:5432/fraud"
    assert Settings(data_dir=tmp_path, database_url=url, _env_file=None).resolved_database_url == url


def test_settings_read_from_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("API_PORT", "9123")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    s = Settings(_env_file=None)
    assert s.api_port == 9123
    assert s.data_dir == tmp_path


def test_invalid_log_level_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(log_level="LOUD", _env_file=None)


def test_secret_not_exposed_in_repr() -> None:
    secret = "super-secret-value-that-is-long-enough-1234"
    s = Settings(jwt_secret_key=secret, _env_file=None)
    assert secret not in repr(s)
    assert secret not in s.model_dump_json()


@pytest.mark.parametrize(
    "raw",
    [
        "api_key=sk-abcdefghijklmnop12345",
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
        'password="hunter2"',
        "using key gsk_ABCDEFGHIJKLMNOP",
        "token=abc123def456",
    ],
)
def test_redact_masks_credentials(raw: str) -> None:
    out = redact(raw)
    assert "***REDACTED***" in out
    for secret in ("sk-abcdefghijklmnop12345", "eyJhbGciOiJIUzI1NiJ9", "hunter2", "gsk_ABCDEFGHIJKLMNOP", "abc123def456"):
        assert secret not in out


def test_redaction_applies_to_log_records_and_extras() -> None:
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "calling with api_key=%s", ("sk-secretsecret123",), None)
    record.provider_header = "Bearer abc.def.ghi"
    RedactionFilter().filter(record)
    rendered = JsonFormatter().format(record)
    assert "sk-secretsecret123" not in rendered
    assert "abc.def.ghi" not in rendered
    assert "REDACTED" in rendered
