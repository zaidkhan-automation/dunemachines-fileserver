"""Edge-case tests for the internal account-purge endpoint.

Runs against a throwaway Postgres (real asset/version/link schema, real FK
ordering) with a fake object store and a stubbed search index — never a live
bucket or Qdrant. Service and route functions are called directly, same as
the other DB-backed tests in this suite (TestClient's portal doesn't mix with
an async DB created outside it); the pure validation/schema cases that don't
touch the DB use TestClient against a throwaway app.
"""
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.datastructures import Headers

import app.models  # noqa: F401 — registers every table on Base
from app.core.database import AsyncSessionLocal, Base, engine, get_db
from app.core.security import _BRIDGED_ORG_NAMESPACE, resolve_identity
from app.models.asset import Asset, AssetStatus
from app.models.embedding import Embedding
from app.models.organization import Organization
from app.models.permission import Permission
from app.models.presentation_link import PresentationLink
from app.models.project import Project
from app.models.version import Version
from app.services.purge import account_purge
from app.services.purge.account_purge import purge_org
from app.api.rest.internal import purge_user, verify_internal_caller, router as internal_router

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(scope="session", loop_scope="session", autouse=True)
async def _schema():
    """Build the whole schema once in the throwaway database."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield


# ── Helpers ───────────────────────────────────────────────────────────────

def _fake_request(host="127.0.0.1", headers=None):
    return SimpleNamespace(client=SimpleNamespace(host=host), headers=Headers(headers or {}))


class _FakeS3:
    """Stand-in for the MinIO client: records deleted keys, can fail some."""
    def __init__(self, fail_keys=None, raise_batch=False):
        self.deleted = []
        self.fail_keys = set(fail_keys or [])
        self.raise_batch = raise_batch

    async def delete_objects(self, Bucket, Delete):
        if self.raise_batch:
            raise RuntimeError("object store unreachable")
        deleted, errors = [], []
        for obj in Delete["Objects"]:
            key = obj["Key"]
            if key in self.fail_keys:
                errors.append({"Key": key, "Code": "InternalError"})
            else:
                deleted.append({"Key": key})
                self.deleted.append(key)
        return {"Deleted": deleted, "Errors": errors}


def _install_fakes(monkeypatch, s3):
    """Point the purge service at a fake store and a no-op index."""
    index_calls = []

    async def _fake_index_delete(asset_ids, org_id):
        index_calls.append((list(asset_ids), org_id))

    monkeypatch.setattr(account_purge, "get_s3_client", lambda: s3)
    monkeypatch.setattr(account_purge, "delete_many_from_index", _fake_index_delete)
    return index_calls


async def _seed_org(db, org_id, *, files=2, folders=1, blobs=True):
    """Seed a full object graph for one org; return the file blob keys."""
    org_uuid = uuid.UUID(org_id)
    creator = uuid.uuid4()
    blob_keys = []
    db.add(Organization(id=org_uuid, name=f"org-{org_id[:8]}", slug=f"slug-{org_id[:8]}", owner_id=creator))
    db.add(Project(id=uuid.uuid4(), organization_id=org_uuid, created_by=creator, name="proj"))

    first_file = None
    for i in range(files):
        aid = uuid.uuid4()
        key = f"{org_id}/file-{i}.bin" if blobs else None
        if key:
            blob_keys.append(key)
        db.add(Asset(id=aid, organization_id=org_uuid, created_by=creator, name=f"f{i}",
                     asset_type="document", status=AssetStatus.READY, blob_ref=key))
        if first_file is None:
            first_file = aid
            db.add(Version(id=uuid.uuid4(), asset_id=aid, organization_id=org_uuid,
                           created_by=creator, version_number=1, blob_ref=f"{org_id}/ver-0.bin"))
            if blobs:
                blob_keys.append(f"{org_id}/ver-0.bin")
            db.add(Embedding(id=uuid.uuid4(), asset_id=aid, organization_id=org_uuid, model="m"))
            db.add(PresentationLink(id=uuid.uuid4(), file_id=aid, created_by=creator,
                                    organization_id=org_uuid, token=uuid.uuid4().hex[:16], mode="live"))
    for i in range(folders):
        db.add(Asset(id=uuid.uuid4(), organization_id=org_uuid, created_by=creator,
                     name=f"dir{i}", asset_type="folder", status=AssetStatus.READY))
    db.add(Permission(id=uuid.uuid4(), organization_id=org_uuid, user_id=creator,
                      resource_type="asset", resource_id=first_file, role="editor"))
    await db.commit()
    return blob_keys


async def _org_counts(db, org_id):
    from sqlalchemy import func, select
    org_uuid = uuid.UUID(org_id)
    out = {}
    for name, model in (("assets", Asset), ("projects", Project), ("versions", Version),
                        ("embeddings", Embedding), ("links", PresentationLink), ("perms", Permission)):
        out[name] = (await db.execute(
            select(func.count()).select_from(model).where(model.organization_id == org_uuid)
        )).scalar()
    out["orgs"] = (await db.execute(
        select(func.count()).select_from(Organization).where(Organization.id == org_uuid)
    )).scalar()
    return out


# ── Internal-caller guard ───────────────────────────────────────────────────

def test_guard_rejects_non_loopback(monkeypatch):
    monkeypatch.setenv("INTERNAL_SECRET", "testsecret")
    with pytest.raises(HTTPException) as e:
        verify_internal_caller(_fake_request(host="10.1.2.3", headers={"X-Internal-Secret": "testsecret"}))
    assert e.value.status_code == 404


def test_guard_rejects_proxied(monkeypatch):
    monkeypatch.setenv("INTERNAL_SECRET", "testsecret")
    with pytest.raises(HTTPException) as e:
        verify_internal_caller(_fake_request(headers={"X-Internal-Secret": "testsecret",
                                                       "x-forwarded-for": "9.9.9.9"}))
    assert e.value.status_code == 404


def test_guard_rejects_missing_secret_header(monkeypatch):
    monkeypatch.setenv("INTERNAL_SECRET", "testsecret")
    with pytest.raises(HTTPException) as e:
        verify_internal_caller(_fake_request(headers={}))
    assert e.value.status_code == 403


def test_guard_rejects_wrong_secret(monkeypatch):
    monkeypatch.setenv("INTERNAL_SECRET", "testsecret")
    with pytest.raises(HTTPException) as e:
        verify_internal_caller(_fake_request(headers={"X-Internal-Secret": "nope"}))
    assert e.value.status_code == 403


def test_guard_rejects_when_secret_unset(monkeypatch):
    monkeypatch.delenv("INTERNAL_SECRET", raising=False)
    with pytest.raises(HTTPException) as e:
        verify_internal_caller(_fake_request(headers={"X-Internal-Secret": "whatever"}))
    assert e.value.status_code == 403


def test_guard_allows_loopback_with_right_secret(monkeypatch):
    monkeypatch.setenv("INTERNAL_SECRET", "testsecret")
    # No exception == allowed.
    verify_internal_caller(_fake_request(headers={"X-Internal-Secret": "testsecret"}))


# ── org_id derivation matches resolve_identity ──────────────────────────────

async def test_org_id_derivation_matches_resolve_identity():
    username = "purge-user-alice"
    expected = str(uuid.uuid5(_BRIDGED_ORG_NAMESPACE, username))
    direct = await resolve_identity({"sub": username, "uid": "424242"}, trust_claims=False)
    assert direct["org_id"] == expected
    # The endpoint derives org_id the same way (empty org → zero counts).
    async with AsyncSessionLocal() as db:
        resp = await purge_user(username=username, uid="424242", db=db)
    assert resp["org_id"] == expected
    assert resp["ok"] is True
    assert resp["deleted"]["assets"] == 0


# ── Full purge + isolation + idempotency ────────────────────────────────────

async def test_purge_removes_everything_and_leaves_other_orgs(monkeypatch):
    s3 = _FakeS3()
    index_calls = _install_fakes(monkeypatch, s3)
    org_a, org_b = str(uuid.uuid4()), str(uuid.uuid4())
    async with AsyncSessionLocal() as db:
        keys_a = await _seed_org(db, org_a, files=3, folders=2)
        await _seed_org(db, org_b, files=1, folders=1)

    async with AsyncSessionLocal() as db:
        counts = await purge_org(db, org_a)
        await db.commit()

    assert counts["assets"] == 3
    assert counts["folders"] == 2
    assert counts["projects"] == 1
    assert counts["links"] == 1
    assert counts["objects_removed"] == len(keys_a)
    assert counts["objects_failed"] == 0
    assert set(s3.deleted) == set(keys_a)
    assert index_calls and index_calls[0][1] == org_a and len(index_calls[0][0]) == 5

    async with AsyncSessionLocal() as db:
        gone = await _org_counts(db, org_a)
        kept = await _org_counts(db, org_b)
    assert all(v == 0 for v in gone.values()), gone
    assert kept["assets"] == 2 and kept["projects"] == 1 and kept["orgs"] == 1

    # Idempotent: a second purge finds nothing, returns zeros, never raises.
    async with AsyncSessionLocal() as db:
        again = await purge_org(db, org_a)
        await db.commit()
    assert again == {"assets": 0, "folders": 0, "projects": 0, "links": 0,
                     "objects_removed": 0, "objects_failed": 0}


async def test_purge_best_effort_when_object_removal_fails(monkeypatch):
    org = str(uuid.uuid4())
    async with AsyncSessionLocal() as db:
        keys = await _seed_org(db, org, files=2, folders=0)
    s3 = _FakeS3(fail_keys={keys[0]})
    _install_fakes(monkeypatch, s3)

    async with AsyncSessionLocal() as db:
        counts = await purge_org(db, org)
        await db.commit()

    assert counts["objects_failed"] == 1
    assert counts["objects_removed"] == len(keys) - 1
    # DB rows are still fully gone despite the store failure.
    async with AsyncSessionLocal() as db:
        gone = await _org_counts(db, org)
    assert all(v == 0 for v in gone.values()), gone


async def test_purge_endpoint_end_to_end(monkeypatch):
    s3 = _FakeS3()
    _install_fakes(monkeypatch, s3)
    username = "purge-user-bob"
    org = str(uuid.uuid5(_BRIDGED_ORG_NAMESPACE, username))  # uid omitted -> pure derivation
    async with AsyncSessionLocal() as db:
        await _seed_org(db, org, files=2, folders=1)

    async with AsyncSessionLocal() as db:
        resp = await purge_user(username=username, uid=None, db=db)
        await db.commit()

    assert resp["ok"] is True
    assert resp["org_id"] == org
    assert resp["deleted"] == {"assets": 2, "folders": 1, "projects": 1, "links": 1, "objects_removed": 3}
    assert resp["objects_failed"] == 0


async def test_purge_invalid_org_id_returns_zeros():
    async with AsyncSessionLocal() as db:
        counts = await purge_org(db, "not-a-uuid")
    assert counts["assets"] == 0 and counts["objects_removed"] == 0


# ── Validation + schema (no DB) ─────────────────────────────────────────────

def _throwaway_app():
    app = FastAPI()
    app.include_router(internal_router)
    app.dependency_overrides[verify_internal_caller] = lambda: None
    app.dependency_overrides[get_db] = lambda: None
    return app


def test_missing_username_is_422():
    client = TestClient(_throwaway_app())
    assert client.request("DELETE", "/internal/user").status_code == 422


def test_non_numeric_uid_is_422():
    client = TestClient(_throwaway_app())
    r = client.request("DELETE", "/internal/user", params={"username": "x", "uid": "abc"})
    assert r.status_code == 422


def test_route_absent_from_public_openapi():
    app = FastAPI()
    app.include_router(internal_router)
    paths = app.openapi().get("paths", {})
    assert "/internal/user" not in paths
    # but the route really is registered (just hidden)
    assert any(getattr(r, "path", "") == "/internal/user" for r in app.routes)


# ── Normal asset flow still works ───────────────────────────────────────────

async def test_normal_asset_listing_unaffected():
    from app.api.rest.files import list_assets
    from app.repositories.asset_repo import asset_repo
    org = str(uuid.uuid4())
    async with AsyncSessionLocal() as db:
        asset = await asset_repo.create(db, {
            "organization_id": org, "created_by": str(uuid.uuid4()),
            "name": "keep.txt", "asset_type": "document", "status": AssetStatus.READY,
        })
        await db.commit()
        listing = await list_assets(db=db, user={"org_id": org, "roles": ["editor"]},
                                    limit=50, offset=0)
        assert str(asset.id) in {a["id"] for a in listing["assets"]}
