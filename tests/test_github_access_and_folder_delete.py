"""Who may use the shared GitHub App, and that recursive folder delete reaches every depth."""
import uuid

import pytest
from fastapi import HTTPException

from app.api.rest.connectors import require_github_app_user
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.asset import AssetStatus
from app.repositories.asset_repo import asset_repo


def test_github_app_is_closed_unless_listed(monkeypatch):
    monkeypatch.setattr(settings, "GITHUB_CONNECTOR_USER_IDS", "")
    with pytest.raises(HTTPException):
        require_github_app_user({"uid": 1})
    monkeypatch.setattr(settings, "GITHUB_CONNECTOR_USER_IDS", "1, 2")
    assert require_github_app_user({"uid": 2})
    for other in ({"uid": 3}, {}):
        with pytest.raises(HTTPException):
            require_github_app_user(other)


async def _make(db, org_id, asset_type, parent_id=None):
    asset = await asset_repo.create(db, {
        "organization_id": org_id,
        "created_by": str(uuid.uuid4()),
        "name": asset_type,
        "asset_type": asset_type,
        "status": AssetStatus.READY,
        "parent_id": parent_id,
    })
    return str(asset.id)


@pytest.mark.asyncio(loop_scope="session")
async def test_soft_delete_tree_reaches_every_depth_and_stays_in_the_folder():
    org = str(uuid.uuid4())
    async with AsyncSessionLocal() as db:
        top = await _make(db, org, "folder")
        sub = await _make(db, org, "folder", top)
        deep = await _make(db, org, "document", sub)
        outside = await _make(db, org, "document")
        deleted = await asset_repo.soft_delete_tree(db, top, org)
        assert {asset_id for asset_id, _ in deleted} == {top, sub, deep}
        assert await asset_repo.get_by_id(db, outside, org) is not None
        await db.rollback()
