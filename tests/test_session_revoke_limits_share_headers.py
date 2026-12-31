"""
Edge cases for: signed-out device sessions (auth:sid_revoked:<sid>),
bounded list limit/offset, per-user upload rate limits, and the security
headers on the public share endpoint.

Needs a throwaway Redis: REDIS_URL (limiter storage) and
AUTH_REVOKE_REDIS_URL must point at it. Requests go through
httpx.ASGITransport on one session event loop, without the app lifespan.
"""
import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import redis as sync_redis
from jose import jwt

from main import app
from app.core import security
from app.core.config import settings
from app.core.database import get_db
from app.core.rate_limit import user_or_ip_key
from app.services.presentation_service import ResolveResult

pytestmark = pytest.mark.asyncio(loop_scope="session")

ME = "/api/v1/auth/me"


def _token(secret=None, **claims):
    """Sign a test JWT with the native secret unless another is given."""
    body = {"exp": datetime.utcnow() + timedelta(minutes=10), "iat": datetime.utcnow()}
    body.update(claims)
    return jwt.encode(body, secret or settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def _bearer(tok):
    """Authorization header for a token."""
    return {"Authorization": f"Bearer {tok}"}


def _revoke_db():
    """Sync client on the revocation Redis used by the test."""
    return sync_redis.Redis.from_url(settings.AUTH_REVOKE_REDIS_URL)


def _limiter_db():
    """Sync client on the limiter Redis used by the test."""
    return sync_redis.Redis.from_url(settings.REDIS_URL)


@pytest.fixture(autouse=True)
def _clean():
    """Guard against live Redis, flush the throwaway Redis, reset overrides."""
    assert ":6379" not in settings.AUTH_REVOKE_REDIS_URL and ":6379" not in settings.REDIS_URL
    _revoke_db().flushdb()
    _limiter_db().flushdb()
    security._revoke_redis = None
    app.dependency_overrides.clear()
    yield
    app.dependency_overrides.clear()
    security._revoke_redis = None


def _client():
    """Async client that calls the app in-process from 127.0.0.1."""
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 5000)), base_url="http://t")


# ── Signed-out sessions ─────────────────────────────────────────────────

async def test_revoked_sid_native_token_refused():
    sid = str(uuid.uuid4())
    _revoke_db().set(f"auth:sid_revoked:{sid}", "1")
    async with _client() as c:
        r = await c.get(ME, headers=_bearer(_token(sub="alice", sid=sid)))
    assert r.status_code == 401 and r.json()["detail"] == "Session ended"


async def test_revoked_sid_duniverse_token_refused():
    sid = str(uuid.uuid4())
    _revoke_db().set(f"auth:sid_revoked:{sid}", "1")
    tok = _token(settings.DUNIVERSE_JWT_SECRET, sub="alice", uid=7, sid=sid)
    async with _client() as c:
        r = await c.get(ME, headers=_bearer(tok))
    assert r.status_code == 401 and r.json()["detail"] == "Session ended"


async def test_not_revoked_sid_allowed():
    _revoke_db().set("auth:sid_revoked:someone-else", "1")
    async with _client() as c:
        r = await c.get(ME, headers=_bearer(_token(sub="alice", sid=str(uuid.uuid4()))))
    assert r.status_code == 200


async def test_no_sid_allowed():
    async with _client() as c:
        r = await c.get(ME, headers=_bearer(_token(sub="alice")))
    assert r.status_code == 200


async def test_non_string_sid_skipped():
    async with _client() as c:
        r = await c.get(ME, headers=_bearer(_token(sub="alice", sid=12345)))
    assert r.status_code == 200


async def test_redis_down_allows_with_warning(caplog):
    with patch.object(settings, "AUTH_REVOKE_REDIS_URL", "redis://127.0.0.1:1/0"):
        security._revoke_redis = None
        with caplog.at_level(logging.WARNING, logger="app.core.security"):
            async with _client() as c:
                r = await c.get(ME, headers=_bearer(_token(sub="alice", sid="abc")))
    assert r.status_code == 200
    assert any("session revocation check failed" in m for m in caplog.messages)


async def test_slow_redis_gives_up_in_about_one_second(caplog):
    class _Slow:
        async def exists(self, key):
            await asyncio.sleep(10)
            return 1

    security._revoke_redis = _Slow()
    with caplog.at_level(logging.WARNING, logger="app.core.security"):
        started = time.monotonic()
        async with _client() as c:
            r = await c.get(ME, headers=_bearer(_token(sub="alice", sid="abc")))
        took = time.monotonic() - started
    assert r.status_code == 200
    assert 0.9 <= took < 2.0, took
    assert any("TimeoutError" in m for m in caplog.messages)


async def test_expired_token_still_refused():
    tok = _token(sub="alice", exp=datetime.utcnow() - timedelta(minutes=1))
    async with _client() as c:
        r = await c.get(ME, headers=_bearer(tok))
    assert r.status_code == 401 and r.json()["detail"] == "Invalid or expired token"


async def test_bad_signature_still_refused():
    async with _client() as c:
        r = await c.get(ME, headers=_bearer(_token("wrong-secret", sub="alice", sid="abc")))
    assert r.status_code == 401 and r.json()["detail"] == "Invalid or expired token"


async def test_missing_bearer_still_refused():
    async with _client() as c:
        r = await c.get(ME)
    assert r.status_code in (401, 403)


async def test_omnius_minted_token_still_accepted():
    now = int(time.time())
    tok = jwt.encode(
        {"sub": "50618", "uid": 50618, "email": "", "roles": ["editor"], "issuer": "omnius_backend",
         "iat": now, "exp": now + 600},
        settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM,
    )
    async with _client() as c:
        r = await c.get(ME, headers=_bearer(tok))
    assert r.status_code == 200 and r.json()["uid"] == 50618


async def test_token_exchange_refuses_revoked_and_keeps_sid():
    sid = str(uuid.uuid4())
    duni = _token(settings.DUNIVERSE_JWT_SECRET, sub="alice", uid=7, sid=sid)
    async with _client() as c:
        r = await c.post("/api/v1/auth/token", json={"duniverse_token": duni})
        assert r.status_code == 200
        native = r.json()["access_token"]
        assert jwt.get_unverified_claims(native)["sid"] == sid
        assert (await c.get(ME, headers=_bearer(native))).status_code == 200
        _revoke_db().set(f"auth:sid_revoked:{sid}", "1")
        r2 = await c.get(ME, headers=_bearer(native))
        assert r2.status_code == 401 and r2.json()["detail"] == "Session ended"
        r3 = await c.post("/api/v1/auth/token", json={"duniverse_token": duni})
        assert r3.status_code == 401 and r3.json()["detail"] == "Session ended"


async def test_graphql_context_drops_revoked_user():
    from app.api.graphql.schema import get_context
    sid = str(uuid.uuid4())

    def _req(tok):
        return SimpleNamespace(headers={"authorization": f"Bearer {tok}"}, state=SimpleNamespace())

    ok = _req(_token(sub="alice", sid=sid))
    await get_context(ok)
    assert ok.state.user is not None
    _revoke_db().set(f"auth:sid_revoked:{sid}", "1")
    gone = _req(_token(sub="alice", sid=sid))
    await get_context(gone)
    assert gone.state.user is None


async def test_websocket_auth_drops_revoked_user():
    from app.api.ws.collaboration import authenticate_ws
    sid = str(uuid.uuid4())
    assert await authenticate_ws(_token(sub="alice", sid=sid)) is not None
    _revoke_db().set(f"auth:sid_revoked:{sid}", "1")
    assert await authenticate_ws(_token(sub="alice", sid=sid)) is None


# ── List limit / offset bounds ──────────────────────────────────────────

async def _fake_user():
    return {"user_id": "11111111-1111-1111-1111-111111111111", "org_id": "22222222-2222-2222-2222-222222222222",
            "roles": ["owner"]}


LIST_URLS = [
    "/api/v1/assets/",
    "/api/v1/folders/33333333-3333-3333-3333-333333333333/contents",
    "/api/v1/projects/",
]


@pytest.mark.parametrize("url", LIST_URLS)
@pytest.mark.parametrize("query", [
    "limit=-1", "limit=0", "limit=201", "limit=99999999999999999999999", "limit=abc",
    "offset=-1", "offset=99999999999999999999999", "offset=x",
])
async def test_bad_list_params_are_422(url, query):
    app.dependency_overrides[get_current_user_dep()] = _fake_user
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    with patch("app.services.permissions.rbac.check_permission", return_value=True):
        async with _client() as c:
            r = await c.get(f"{url}?{query}")
    assert r.status_code == 422, (url, query, r.status_code)


def get_current_user_dep():
    """The shared auth dependency, for overrides."""
    return security.get_current_user


async def test_bad_search_offset_and_tree_depth_are_422():
    app.dependency_overrides[security.get_current_user] = _fake_user
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    async with _client() as c:
        assert (await c.get("/api/v1/assets/search?q=x&offset=-1")).status_code == 422
        assert (await c.get("/api/v1/assets/tree?max_depth=-1")).status_code == 422


@pytest.mark.parametrize("query", ["", "limit=1", "limit=200&offset=0", "limit=50&offset=10"])
async def test_valid_asset_list_passes(query):
    app.dependency_overrides[security.get_current_user] = _fake_user
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    with patch("app.api.rest.files.asset_repo.list", AsyncMock(return_value=([], 0))) as lst:
        async with _client() as c:
            r = await c.get(f"/api/v1/assets/?{query}")
    assert r.status_code == 200, r.text
    assert lst.await_count == 1


async def test_valid_project_list_passes():
    app.dependency_overrides[security.get_current_user] = _fake_user
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    with patch("app.api.rest.projects.project_repo.list", AsyncMock(return_value=([], 0))):
        async with _client() as c:
            r = await c.get("/api/v1/projects/?limit=10&offset=0")
    assert r.status_code == 200, r.text


class _FakeSession:
    async def __aenter__(self):
        return AsyncMock()

    async def __aexit__(self, *a):
        return False


@pytest.mark.parametrize("limit,offset,expect_limit,expect_offset", [
    (-1, -5, 1, 0), (0, 0, 1, 0), (5000, 3, 200, 3), (20, 0, 20, 0),
])
async def test_graphql_assets_limit_clamped(limit, offset, expect_limit, expect_offset):
    q = {"query": f"{{ assets(limit: {limit}, offset: {offset}) {{ total }} }}"}
    with patch("app.repositories.asset_repo.asset_repo.list", AsyncMock(return_value=([], 0))) as lst, \
         patch("app.core.database.AsyncSessionLocal", _FakeSession):
        async with _client() as c:
            r = await c.post("/graphql", json=q, headers=_bearer(_token(sub="alice")))
    assert r.status_code == 200, r.text
    assert "errors" not in r.json(), r.json()
    kw = lst.await_args.kwargs
    assert (kw["limit"], kw["offset"]) == (expect_limit, expect_offset)


async def test_graphql_projects_limit_clamped():
    with patch("app.repositories.project_repo.project_repo.list", AsyncMock(return_value=([], 0))) as lst, \
         patch("app.core.database.AsyncSessionLocal", _FakeSession):
        async with _client() as c:
            r = await c.post("/graphql", json={"query": "{ projects(limit: -3) { id } }"},
                             headers=_bearer(_token(sub="alice")))
    assert r.status_code == 200 and "errors" not in r.json(), r.text
    assert lst.await_args.kwargs["limit"] == 1


async def test_graphql_huge_limit_is_clean_error_not_500():
    async with _client() as c:
        r = await c.post("/graphql", json={"query": "{ assets(limit: 99999999999) { total } }"},
                         headers=_bearer(_token(sub="alice")))
    assert r.status_code < 500
    assert r.json().get("errors")


# ── Per-user upload rate limit ──────────────────────────────────────────

INIT = "/api/v1/uploads/init"
BODY = {"filename": "a.txt", "mime_type": "text/plain", "size_bytes": 10}


def _upload_patches():
    """Allow the permission check and stop init_upload before storage/DB."""
    return (patch("app.services.permissions.rbac.check_permission", return_value=True),
            patch("app.api.rest.uploads.upload_service.init_upload", AsyncMock(side_effect=RuntimeError("stop"))))


async def test_two_users_same_ip_have_own_budgets():
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    a = _bearer(_token(sub="50001", uid=50001, issuer="omnius_backend"))
    b = _bearer(_token(sub="50002", uid=50002, issuer="omnius_backend"))
    p1, p2 = _upload_patches()
    with p1, p2:
        async with _client() as c:
            a_codes = [(await c.post(INIT, json=BODY, headers=a)).status_code for _ in range(10)]
            b_codes = [(await c.post(INIT, json=BODY, headers=b)).status_code for _ in range(10)]
            a11 = (await c.post(INIT, json=BODY, headers=a)).status_code
            b_after = (await c.post(INIT, json=BODY, headers=_bearer(_token(sub="50003", uid=50003)))).status_code
    assert 429 not in a_codes and 429 not in b_codes, (a_codes, b_codes)
    assert a11 == 429
    assert b_after != 429


async def test_same_user_concurrent_requests_both_count():
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    a = _bearer(_token(sub="60001", uid=60001))
    p1, p2 = _upload_patches()
    with p1, p2:
        async with _client() as c:
            for _ in range(9):
                assert (await c.post(INIT, json=BODY, headers=a)).status_code != 429
            r1, r2 = await asyncio.gather(c.post(INIT, json=BODY, headers=a), c.post(INIT, json=BODY, headers=a))
    assert sorted([r1.status_code, r2.status_code]).count(429) == 1


def _req(headers):
    """A minimal request for the key function."""
    from starlette.requests import Request
    return Request({"type": "http", "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
                    "client": ("10.0.0.9", 1234), "path": "/", "method": "POST", "query_string": b""})


def test_rate_key_falls_back_to_ip():
    assert user_or_ip_key(_req({})) == "10.0.0.9"
    assert user_or_ip_key(_req({"Authorization": "Bearer garbage"})) == "10.0.0.9"
    assert user_or_ip_key(_req({"Authorization": "Basic abc"})) == "10.0.0.9"
    assert user_or_ip_key(_req(_bearer(_token("forged", sub="x")))) == "10.0.0.9"
    expired = _token(sub="x", exp=datetime.utcnow() - timedelta(minutes=1))
    assert user_or_ip_key(_req(_bearer(expired))) == "10.0.0.9"
    assert user_or_ip_key(_req(_bearer(_token(sub="")))) == "10.0.0.9"


def test_rate_key_uses_user():
    assert user_or_ip_key(_req(_bearer(_token(sub="u-1")))) == "user:u-1"
    assert user_or_ip_key(_req(_bearer(_token(sub="n", uid=42)))) == "user:42"
    assert user_or_ip_key(_req(_bearer(_token(settings.DUNIVERSE_JWT_SECRET, sub="bob")))) == "user:bob"


async def test_garbage_token_uploads_share_ip_budget():
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    app.dependency_overrides[security.get_current_user] = _fake_user
    p1, p2 = _upload_patches()
    with p1, p2:
        async with _client() as c:
            codes = [(await c.post(INIT, json=BODY, headers=_bearer(f"garbage-{i}"))).status_code for i in range(11)]
    assert codes[-1] == 429 and 429 not in codes[:10]


async def test_presentation_unlock_limit_still_per_ip_and_token():
    from app.api.rest.presentation_links import _unlock_rate_key
    assert _unlock_rate_key(SimpleNamespace(path_params={"token": "tk"}, client=SimpleNamespace(host="1.2.3.4"),
                                            headers={})) == "1.2.3.4:tk"


# ── /p/{token} share headers ────────────────────────────────────────────

SHARE_HEADERS = {
    "content-security-policy": "default-src 'none'; frame-ancestors 'none'",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store",
}


def _assert_share_headers(r):
    for k, v in SHARE_HEADERS.items():
        assert r.headers.get(k) == v, (k, r.headers.get(k))


async def test_share_success_has_headers_and_same_body():
    md = "# Hi\n<script>alert(1)</script><img src=x onerror=alert(1)>"
    data = {"title": "T", "markdown": md, "fileName": "a.md", "revisionId": None, "mode": "live",
            "publishedAt": datetime(2026, 1, 1), "options": {}}
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    with patch("app.api.rest.presentation_links.presentation_service.resolve_link",
               new=AsyncMock(return_value=SimpleNamespace(status=ResolveResult.OK, data=data))):
        async with _client() as c:
            r = await c.get("/api/v1/p/sometoken")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    assert r.json()["markdown"] == md
    _assert_share_headers(r)


@pytest.mark.parametrize("st,code", [(ResolveResult.NOT_FOUND, 404), (ResolveResult.PASSWORD_REQUIRED, 403)])
async def test_share_errors_have_headers(st, code):
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    with patch("app.api.rest.presentation_links.presentation_service.resolve_link",
               new=AsyncMock(return_value=SimpleNamespace(status=st, data=None))):
        async with _client() as c:
            r = await c.get("/api/v1/p/sometoken")
    assert r.status_code == code
    assert r.headers["content-type"].startswith("application/json")
    _assert_share_headers(r)


async def test_unlock_not_found_has_headers():
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    with patch("app.api.rest.presentation_links.presentation_link_repo.get_by_token", AsyncMock(return_value=None)):
        async with _client() as c:
            r = await c.post("/api/v1/p/sometoken/unlock", json={"password": "x"})
    assert r.status_code == 404
    _assert_share_headers(r)
