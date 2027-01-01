"""A dependency outage answers 503; other failures keep their status."""
import socket

import asyncpg
import httpx
import pytest
import redis.exceptions
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.core.unavailable import register_unavailable_handlers

OUTAGES = [
    ConnectionRefusedError("down"),
    ConnectionResetError("reset"),
    socket.gaierror("no such host"),
    redis.exceptions.ConnectionError("redis down"),
    redis.exceptions.TimeoutError("redis slow"),
    asyncpg.exceptions.CannotConnectNowError("starting"),
    asyncpg.exceptions.TooManyConnectionsError("full"),
    httpx.ConnectError("refused"),
    httpx.ConnectTimeout("slow"),
]
OTHERS = [ValueError("bug"), KeyError("bug"), FileNotFoundError("gone"), PermissionError("no"), TimeoutError("job")]


def _client(exc: Exception, mode: str) -> TestClient:
    """Build an app whose only route fails with exc in the given way."""
    app = FastAPI()
    register_unavailable_handlers(app)

    @app.get("/x")
    async def route():
        if mode == "raw":
            raise exc
        try:
            raise exc
        except Exception as e:
            if mode == "caught500":
                raise HTTPException(status_code=500, detail=str(e))
            if mode == "caught500from":
                raise HTTPException(status_code=500, detail="x") from e
            raise HTTPException(status_code=404, detail="missing")

    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("mode", ["raw", "caught500", "caught500from"])
@pytest.mark.parametrize("exc", OUTAGES, ids=lambda e: type(e).__name__)
def test_outage_is_503(exc, mode):
    reply = _client(exc, mode).get("/x")
    assert reply.status_code == 503
    assert reply.json() == {"detail": "Service temporarily unavailable"}
    assert reply.headers["retry-after"] == "5"


@pytest.mark.parametrize("mode", ["raw", "caught500"])
@pytest.mark.parametrize("exc", OTHERS, ids=lambda e: type(e).__name__)
def test_other_errors_stay_500(exc, mode):
    assert _client(exc, mode).get("/x").status_code == 500


def test_non_500_replies_are_untouched():
    reply = _client(ConnectionRefusedError("down"), "caught404").get("/x")
    assert (reply.status_code, reply.json()) == (404, {"detail": "missing"})


def test_plain_500_without_a_cause_stays_500():
    app = FastAPI()
    register_unavailable_handlers(app)

    @app.get("/x")
    async def route():
        raise HTTPException(status_code=500, detail="Auth not configured")

    assert TestClient(app).get("/x").json() == {"detail": "Auth not configured"}


def test_unknown_route_stays_404():
    assert _client(ValueError(), "raw").get("/nope").status_code == 404


def _wrapper_errors():
    """SQLAlchemy and Qdrant errors that wrap a driver error, outage and not."""
    from qdrant_client.http.exceptions import ResponseHandlingException
    from sqlalchemy.exc import IntegrityError, OperationalError, TimeoutError as PoolTimeout

    return [
        (OperationalError("q", {}, Exception("gone"), connection_invalidated=True), 503),
        (PoolTimeout("pool exhausted"), 503),
        (ResponseHandlingException(httpx.ConnectError("refused")), 503),
        (OperationalError("q", {}, Exception("deadlock")), 500),
        (IntegrityError("q", {}, Exception("duplicate")), 500),
        (ResponseHandlingException(ValueError("bad reply")), 500),
    ]


@pytest.mark.parametrize("mode", ["raw", "caught500"])
@pytest.mark.parametrize("index", range(6))
def test_wrapper_errors(index, mode):
    pytest.importorskip("qdrant_client")
    pytest.importorskip("sqlalchemy")
    exc, status = _wrapper_errors()[index]
    assert _client(exc, mode).get("/x").status_code == status
