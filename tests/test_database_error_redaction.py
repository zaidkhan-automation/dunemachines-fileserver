"""Regression test: database errors must not carry bound parameter values."""

import logging

import sqlalchemy.exc

from app.core.database import engine


def test_engine_hides_bound_parameters():
    assert engine.sync_engine.hide_parameters is True


def test_logged_traceback_omits_parameter_values(caplog):
    error = sqlalchemy.exc.IntegrityError(
        "INSERT INTO presentation_links (token) VALUES (%(token)s)",
        {"token": "share-link-secret"},
        Exception("duplicate key"),
        hide_parameters=engine.sync_engine.hide_parameters,
    )
    logger = logging.getLogger("database-redaction-test")
    with caplog.at_level(logging.ERROR, logger="database-redaction-test"):
        try:
            raise error
        except sqlalchemy.exc.IntegrityError:
            logger.error("Unhandled error on %s %s: %s", "POST", "/api/links", "IntegrityError", exc_info=True)
    assert "share-link-secret" not in caplog.text
    assert "hidden due to hide_parameters" in caplog.text
