"""Regression tests for explicit browser origins and token redaction."""

import logging

import pytest

from app.core.config import Settings
from app.core.logging_filters import RedactTokenFilter


def test_cors_origins_are_explicit_and_normalized():
    settings = Settings(
        DATABASE_URL="postgresql+asyncpg://test:test@localhost/test",
        STORAGE_ACCESS_KEY="test",
        STORAGE_SECRET_KEY="test",
        JWT_SECRET="test",
        DUNIVERSE_JWT_SECRET="test",
        MISTRAL_API_KEY="test",
        GITHUB_WEBHOOK_SECRET="test",
        GITHUB_CLIENT_ID="test",
        GITHUB_CLIENT_SECRET="test",
        CORS_ALLOWED_ORIGINS="https://app.example, https://app.example/",
    )
    assert settings.cors_allowed_origins == ["https://app.example"]


def test_cors_wildcard_and_non_http_origins_fail_closed():
    settings = Settings(
        DATABASE_URL="postgresql+asyncpg://test:test@localhost/test",
        STORAGE_ACCESS_KEY="test",
        STORAGE_SECRET_KEY="test",
        JWT_SECRET="test",
        DUNIVERSE_JWT_SECRET="test",
        MISTRAL_API_KEY="test",
        GITHUB_WEBHOOK_SECRET="test",
        GITHUB_CLIENT_ID="test",
        GITHUB_CLIENT_SECRET="test",
        CORS_ALLOWED_ORIGINS="*",
    )
    with pytest.raises(ValueError):
        _ = settings.cors_allowed_origins


def test_token_filter_redacts_query_secret_in_message_and_arguments(caplog):
    logger = logging.getLogger("security-test")
    logger.addFilter(RedactTokenFilter())
    try:
        with caplog.at_level(logging.INFO, logger="security-test"):
            logger.info("GET /ws?token=message-secret")
            logger.info("GET %s", "/ws?token=argument-secret")
        output = "\n".join(record.getMessage() for record in caplog.records)
        assert "message-secret" not in output
        assert "argument-secret" not in output
        assert output.count("<redacted>") == 2
    finally:
        logger.removeFilter(logger.filters[-1])
