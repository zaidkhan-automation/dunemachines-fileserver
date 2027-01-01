"""Answer 503 instead of 500 when a service this app depends on cannot be reached."""
import importlib
import logging
import socket

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)

RETRY_AFTER_SECONDS = 5

# Looked up by name so a library one service does not install is simply skipped.
_OUTAGE_NAMES = (
    ("redis.exceptions", "ConnectionError"),
    ("redis.exceptions", "TimeoutError"),
    ("asyncpg.exceptions", "PostgresConnectionError"),
    ("asyncpg.exceptions", "CannotConnectNowError"),
    ("asyncpg.exceptions", "TooManyConnectionsError"),
    ("sqlalchemy.exc", "TimeoutError"),
    ("httpx", "ConnectError"),
    ("httpx", "ConnectTimeout"),
    ("httpx", "PoolTimeout"),
    ("aiohttp", "ClientConnectionError"),
    ("botocore.exceptions", "ConnectionError"),
    ("botocore.exceptions", "HTTPClientError"),
)


def _load_outage_types() -> tuple:
    """Return the exception classes that mean a dependency is unreachable."""
    types = [ConnectionError, socket.gaierror]
    for module, name in _OUTAGE_NAMES:
        try:
            types.append(getattr(importlib.import_module(module), name))
        except (ImportError, AttributeError):
            continue
    return tuple(types)


OUTAGE_TYPES = _load_outage_types()


def is_outage(exc: BaseException | None) -> bool:
    """True when the error, or the error it was raised from, is an unreachable dependency."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        # SQLAlchemy marks a dropped connection; Qdrant wraps the HTTP error in .source.
        if isinstance(exc, OUTAGE_TYPES) or getattr(exc, "connection_invalidated", False) is True:
            return True
        source = getattr(exc, "source", None)
        if isinstance(source, OUTAGE_TYPES):
            return True
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return False


def _unavailable(request: Request, exc: BaseException) -> JSONResponse:
    """Log the failed dependency by type only and build the 503 reply."""
    logger.warning("Dependency unavailable on %s %s: %s", request.method, request.url.path, type(exc).__name__)
    return JSONResponse(
        status_code=503,
        content={"detail": "Service temporarily unavailable"},
        headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
    )


async def _outage_handler(request: Request, exc: Exception):
    """Handle an outage error that no route caught."""
    return _unavailable(request, exc)


async def _wrapped_handler(request: Request, exc: Exception):
    """Handle library wrapper errors, re-raising those that are not outages."""
    if is_outage(exc):
        return _unavailable(request, exc)
    raise exc


async def _http_handler(request: Request, exc: StarletteHTTPException):
    """Turn a route's own 500 into 503 when an outage caused it."""
    if exc.status_code == 500 and is_outage(exc.__context__ or exc.__cause__):
        return _unavailable(request, exc.__context__ or exc.__cause__)
    return await http_exception_handler(request, exc)


def register_unavailable_handlers(app: FastAPI) -> None:
    """Install the 503 handlers on the app."""
    for outage_type in OUTAGE_TYPES:
        app.add_exception_handler(outage_type, _outage_handler)
    for module, name in (("sqlalchemy.exc", "DBAPIError"), ("qdrant_client.http.exceptions", "ResponseHandlingException")):
        try:
            app.add_exception_handler(getattr(importlib.import_module(module), name), _wrapped_handler)
        except (ImportError, AttributeError):
            continue
    app.add_exception_handler(StarletteHTTPException, _http_handler)
