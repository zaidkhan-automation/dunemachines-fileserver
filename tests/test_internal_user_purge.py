"""Edge-case tests for the internal account-purge endpoint.

Runs against a throwaway Postgres (real schema, real FK ordering) with a fake
object store, a stubbed search index and a stubbed omnius membership read —
never a live bucket, Qdrant or omnius_db. Service and route functions are
called directly, same as the other DB-backed tests in this suite; the pure
validation/schema cases use TestClient against a throwaway app.
"""
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.datastructures import Headers
from sqlalchemy import select

import app.models  # noqa: F401 — registers every table on Base
from app.core.config import Settings, settings
from app.core.database import AsyncSessionLocal, Base, engine, get_db
from app.core.security import _BRIDGED_ORG_NAMESPACE, _BRIDGED_USER_NAMESPACE, resolve_identity
from app.models.asset import Asset, AssetStatus
from app.models.embedding import Embedding
from app.models.organization import Organization
from app.models.permission import Permission
from app.models.presentation_link import PresentationLink
from app.models.project import Project
from app.models.version import Version
from app.services.purge import account_purge
from app.services.purge.account_purge import purge_user as purge_service
from app.api.rest.internal import purge_user as purge_endpoint, verify_internal_caller, router as internal_router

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
    def __init__(self, fail_keys=None):
        self.deleted = []
        self.fail_keys = set(fail_keys or [])

    async def delete_objects(self, Bucket, Delete):
        deleted, errors = [], []
        for obj in Delete["Objects"]:
            key = obj["Key"]
            if key in self.fail_keys:
                errors.append({"Key": key, "Code": "InternalError"})
            else:
                deleted.append({"Key": key})
                self.deleted.append(key)
        return {"Deleted": deleted, "Errors": errors}


def _install_fakes(monkeypatch, s3, other_members=0):
    """Point the purge service at a fake store, a no-op index and a stubbed
    omnius membership count (so no live bucket/Qdrant/omnius_db is touched)."""
    index_calls = []

    async def _fake_index_delete(asset_ids, org_id):
        index_calls.append((list(asset_ids), org_id))

    async def _fake_member_count(org_id, exclude_user_id):
        return other_members

    monkeypatch.setattr(account_purge, "get_s3_client", lambda: s3)
    monkeypatch.setattr(account_purge, "delete_many_from_index", _fake_index_delete)
    monkeypatch.setattr(account_purge, "count_other_org_members", _fake_member_count)
    return index_calls


async def _seed_assets(db, org_uuid, creator, *, files=2, folders=1, blobs=True, with_children=True):
    """Seed one user's asset graph under an org; return their blob keys."""
    blob_keys = []
    first = None
    for i in range(files):
        aid = uuid.uuid4()
        key = f"{creator}/file-{i}.bin" if blobs else None
        if key:
            blob_keys.append(key)
        db.add(Asset(id=aid, organization_id=org_uuid, created_by=creator, name=f"f{i}",
                     asset_type="document", status=AssetStatus.READY, blob_ref=key))
        if first is None:
            first = aid
            db.add(Version(id=uuid.uuid4(), asset_id=aid, organization_id=org_uuid,
                           created_by=creator, version_number=1, blob_ref=f"{creator}/ver.bin"))
            if blobs:
                blob_keys.append(f"{creator}/ver.bin")
            db.add(Embedding(id=uuid.uuid4(), asset_id=aid, organization_id=org_uuid, model="m"))
            db.add(PresentationLink(id=uuid.uuid4(), file_id=aid, created_by=creator,
                                    organization_id=org_uuid, token=uuid.uuid4().hex[:16], mode="live"))
    folder_ids = []
    for i in range(folders):
        fid = uuid.uuid4()
        folder_ids.append(fid)
        db.add(Asset(id=fid, organization_id=org_uuid, created_by=creator, name=f"dir{i}",
                     asset_type="folder", status=AssetStatus.READY))
    db.add(Project(id=uuid.uuid4(), organization_id=org_uuid, created_by=creator, name="proj"))
    db.add(Permission(id=uuid.uuid4(), organization_id=org_uuid, user_id=creator,
                      resource_type="asset", resource_id=first, role="editor"))
    return blob_keys, folder_ids


async def _count(db, model, **eq):
    from sqlalchemy import func, select
    q = select(func.count()).select_from(model)
    for col, val in eq.items():
        q = q.where(getattr(model, col) == val)
    return (await db.execute(q)).scalar()


# ── Internal-caller guard ───────────────────────────────────────────────────

def test_guard_rejects_non_loopback(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_SECRET", "testsecret")
    with pytest.raises(HTTPException) as e:
        verify_internal_caller(_fake_request(host="10.1.2.3", headers={"X-Internal-Secret": "testsecret"}))
    assert e.value.status_code == 404


def test_guard_rejects_proxied(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_SECRET", "testsecret")
    with pytest.raises(HTTPException) as e:
        verify_internal_caller(_fake_request(headers={"X-Internal-Secret": "testsecret", "x-forwarded-for": "9.9.9.9"}))
    assert e.value.status_code == 404


def test_guard_rejects_missing_secret_header(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_SECRET", "testsecret")
    with pytest.raises(HTTPException) as e:
        verify_internal_caller(_fake_request(headers={}))
    assert e.value.status_code == 403


def test_guard_rejects_wrong_secret(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_SECRET", "testsecret")
    with pytest.raises(HTTPException) as e:
        verify_internal_caller(_fake_request(headers={"X-Internal-Secret": "nope"}))
    assert e.value.status_code == 403


def test_guard_rejects_when_secret_unset(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_SECRET", "")
    with pytest.raises(HTTPException) as e:
        verify_internal_caller(_fake_request(headers={"X-Internal-Secret": "whatever"}))
    assert e.value.status_code == 403


def test_guard_allows_loopback_with_right_secret(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_SECRET", "testsecret")
    verify_internal_caller(_fake_request(headers={"X-Internal-Secret": "testsecret"}))


# ── user_id / org_id derivation matches resolve_identity ────────────────────

async def test_identity_derivation_matches_resolve_identity(monkeypatch):
    _install_fakes(monkeypatch, _FakeS3())
    username = "purge-user-alice"
    exp_user = str(uuid.uuid5(_BRIDGED_USER_NAMESPACE, username))
    exp_org = str(uuid.uuid5(_BRIDGED_ORG_NAMESPACE, username))
    direct = await resolve_identity({"sub": username, "uid": "424242"}, trust_claims=False)
    assert direct["user_id"] == exp_user and direct["org_id"] == exp_org
    async with AsyncSessionLocal() as db:
        resp = await purge_endpoint(username=username, uid="424242", db=db)
    assert resp["user_id"] == exp_user and resp["org_id"] == exp_org
    assert resp["ok"] is True and resp["deleted"]["assets"] == 0 and resp["org_removed"] is False


async def test_endpoint_purges_app_and_omnius_sync_identities(monkeypatch):
    _install_fakes(monkeypatch, _FakeS3())
    username, uid = "purge-two-identities", "515151"
    names = (username, uid)
    users = [uuid.uuid5(_BRIDGED_USER_NAMESPACE, n) for n in names]
    orgs = [uuid.uuid5(_BRIDGED_ORG_NAMESPACE, n) for n in names]
    async with AsyncSessionLocal() as db:
        for org, user in zip(orgs, users):
            db.add(Organization(id=org, name="o", slug=uuid.uuid4().hex, owner_id=user))
            await db.flush()
            await _seed_assets(db, org, user)
        await db.commit()
    async with AsyncSessionLocal() as db:
        resp = await purge_endpoint(username=username, uid=uid, db=db)
        await db.commit()
    assert resp["org_removed"] is True
    async with AsyncSessionLocal() as db:
        left = (await db.execute(select(Asset).where(Asset.created_by.in_(users)))).scalars().all()
        left_orgs = (await db.execute(select(Organization).where(Organization.id.in_(orgs)))).scalars().all()
    assert left == [] and left_orgs == []
    async with AsyncSessionLocal() as db:
        again = await purge_endpoint(username=username, uid=uid, db=db)
        await db.commit()
    assert again["deleted"]["assets"] == 0 and again["org_removed"] is False


def test_secret_is_read_from_the_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("INTERNAL_SECRET", raising=False)
    env = tmp_path / ".env"
    env.write_text("INTERNAL_SECRET=from-the-file\n")
    assert Settings(_env_file=str(env)).INTERNAL_SECRET == "from-the-file"


# ── Sole member: content gone AND org removed ───────────────────────────────

async def test_sole_member_org_removed(monkeypatch):
    s3 = _FakeS3()
    _install_fakes(monkeypatch, s3)
    org = uuid.uuid4()
    user = uuid.uuid4()
    async with AsyncSessionLocal() as db:
        db.add(Organization(id=org, name="solo", slug=f"s-{org.hex[:8]}", owner_id=user))
        keys, _ = await _seed_assets(db, org, user, files=2, folders=1)
        await db.commit()

    async with AsyncSessionLocal() as db:
        counts = await purge_service(db, str(user), str(org), uid=None)
        await db.commit()

    assert counts["assets"] == 2 and counts["folders"] == 1
    assert counts["projects"] == 1 and counts["links"] == 1
    assert counts["objects_removed"] == len(keys) and counts["objects_failed"] == 0
    assert counts["org_removed"] is True and counts["org_kept_other_members"] is False

    async with AsyncSessionLocal() as db:
        assert await _count(db, Asset, organization_id=org) == 0
        assert await _count(db, Organization, id=org) == 0
        assert await _count(db, Version, organization_id=org) == 0
        assert await _count(db, PresentationLink, organization_id=org) == 0

    # Idempotent second call.
    async with AsyncSessionLocal() as db:
        again = await purge_service(db, str(user), str(org), uid=None)
        await db.commit()
    assert again["assets"] == 0 and again["links"] == 0
    assert again["org_removed"] is False and again["org_kept_other_members"] is False


# ── Shared org (content of another member remains): only user's own goes ────

async def test_shared_org_keeps_other_members_content(monkeypatch):
    s3 = _FakeS3()
    _install_fakes(monkeypatch, s3)
    org = uuid.uuid4()
    user = uuid.uuid4()
    other = uuid.uuid4()
    async with AsyncSessionLocal() as db:
        db.add(Organization(id=org, name="shared", slug=f"sh-{org.hex[:8]}", owner_id=user))
        _, folder_ids = await _seed_assets(db, org, user, files=1, folders=1)
        # Other member's file nested inside the purged user's folder.
        other_asset = uuid.uuid4()
        db.add(Asset(id=other_asset, organization_id=org, created_by=other, name="theirs",
                     asset_type="document", status=AssetStatus.READY, parent_id=folder_ids[0],
                     blob_ref=f"{other}/keep.bin"))
        await db.commit()

    async with AsyncSessionLocal() as db:
        counts = await purge_service(db, str(user), str(org), uid=None)
        await db.commit()

    assert counts["org_removed"] is False
    assert counts["org_kept_other_members"] is True
    assert f"{other}/keep.bin" not in s3.deleted  # other member's blob untouched

    async with AsyncSessionLocal() as db:
        # user's own gone, other member's asset + org row kept
        assert await _count(db, Asset, created_by=user) == 0
        assert await _count(db, Asset, id=other_asset) == 1
        assert await _count(db, Organization, id=org) == 1
        # reparented to root (its parent folder was the purged user's, now gone)
        kept = (await db.execute(select(Asset).where(Asset.id == other_asset))).scalar_one()
        assert kept.parent_id is None


# ── Shared org confirmed only via omnius membership (no content remains) ────

async def test_shared_org_kept_via_membership(monkeypatch):
    _install_fakes(monkeypatch, _FakeS3(), other_members=1)
    org = uuid.uuid4()
    user = uuid.uuid4()
    async with AsyncSessionLocal() as db:
        db.add(Organization(id=org, name="m", slug=f"m-{org.hex[:8]}", owner_id=user))
        await _seed_assets(db, org, user, files=1, folders=0)
        await db.commit()

    async with AsyncSessionLocal() as db:
        counts = await purge_service(db, str(user), str(org), uid=999)
        await db.commit()

    assert counts["org_removed"] is False and counts["org_kept_other_members"] is True
    async with AsyncSessionLocal() as db:
        assert await _count(db, Organization, id=org) == 1  # org kept — another member exists
        assert await _count(db, Asset, created_by=user) == 0


async def test_last_member_confirmed_via_membership(monkeypatch):
    _install_fakes(monkeypatch, _FakeS3(), other_members=0)
    org = uuid.uuid4()
    user = uuid.uuid4()
    async with AsyncSessionLocal() as db:
        db.add(Organization(id=org, name="m0", slug=f"m0-{org.hex[:8]}", owner_id=user))
        await _seed_assets(db, org, user, files=1, folders=0)
        await db.commit()

    async with AsyncSessionLocal() as db:
        counts = await purge_service(db, str(user), str(org), uid=999)
        await db.commit()

    assert counts["org_removed"] is True
    async with AsyncSessionLocal() as db:
        assert await _count(db, Organization, id=org) == 0


# ── Best-effort object store + invalid input ────────────────────────────────

async def test_object_removal_failure_still_deletes_rows(monkeypatch):
    org = uuid.uuid4()
    user = uuid.uuid4()
    async with AsyncSessionLocal() as db:
        db.add(Organization(id=org, name="b", slug=f"b-{org.hex[:8]}", owner_id=user))
        keys, _ = await _seed_assets(db, org, user, files=2, folders=0)
        await db.commit()
    s3 = _FakeS3(fail_keys={keys[0]})
    _install_fakes(monkeypatch, s3)

    async with AsyncSessionLocal() as db:
        counts = await purge_service(db, str(user), str(org), uid=None)
        await db.commit()

    assert counts["objects_failed"] == 1
    assert counts["objects_removed"] == len(keys) - 1
    async with AsyncSessionLocal() as db:
        assert await _count(db, Asset, created_by=user) == 0


async def test_invalid_ids_return_zeros():
    async with AsyncSessionLocal() as db:
        counts = await purge_service(db, "not-a-uuid", "also-bad", uid=None)
    assert counts["assets"] == 0 and counts["org_removed"] is False


# ── Validation + schema (no DB) ─────────────────────────────────────────────

def _throwaway_app():
    app = FastAPI()
    app.include_router(internal_router)
    app.dependency_overrides[verify_internal_caller] = lambda: None
    app.dependency_overrides[get_db] = lambda: None
    return app


def test_missing_username_is_422():
    assert TestClient(_throwaway_app()).request("DELETE", "/internal/user").status_code == 422


def test_non_numeric_uid_is_422():
    r = TestClient(_throwaway_app()).request("DELETE", "/internal/user", params={"username": "x", "uid": "abc"})
    assert r.status_code == 422


def test_route_absent_from_public_openapi():
    app = FastAPI()
    app.include_router(internal_router)
    assert "/internal/user" not in app.openapi().get("paths", {})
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
        listing = await list_assets(db=db, user={"org_id": org, "roles": ["editor"]}, limit=50, offset=0)
        assert str(asset.id) in {a["id"] for a in listing["assets"]}
