"""Account purge — erase everything one org owns across the database, the
object store and the search index. Used by the backend's account-deletion
worker to remove a user's fileserver data when their account is deleted."""
import logging
import uuid
from typing import Dict, List

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.s3_client import get_s3_client
from app.models.asset import Asset
from app.models.embedding import Embedding
from app.models.organization import Organization
from app.models.permission import Permission
from app.models.presentation_link import PresentationLink
from app.models.project import Project
from app.models.version import Version
from app.services.search.indexer import delete_many_from_index

logger = logging.getLogger(__name__)

_S3_DELETE_BATCH = 1000  # S3/MinIO DeleteObjects hard limit per request
_ZERO = {"assets": 0, "folders": 0, "projects": 0, "links": 0, "objects_removed": 0, "objects_failed": 0}


async def _remove_objects(blob_refs: List[str]) -> Dict[str, int]:
    """Hard-delete object-store keys in batches; return removed/failed counts.
    Best-effort: a store error is counted and logged, never raised, so the
    DB rows are still purged (GDPR erasure must not stall on a flaky store)."""
    keys = [b for b in blob_refs if b]
    if not keys:
        return {"removed": 0, "failed": 0}
    try:
        s3 = get_s3_client()
    except Exception as e:
        logger.error("object purge skipped, storage client unavailable: %s", type(e).__name__)
        return {"removed": 0, "failed": len(keys)}

    removed = 0
    failed = 0
    for start in range(0, len(keys), _S3_DELETE_BATCH):
        batch = keys[start:start + _S3_DELETE_BATCH]
        try:
            resp = await s3.delete_objects(
                Bucket=settings.STORAGE_BUCKET,
                Delete={"Objects": [{"Key": k} for k in batch], "Quiet": False},
            )
            removed += len(resp.get("Deleted", []))
            errors = resp.get("Errors", [])
            failed += len(errors)
            if errors:
                logger.warning("object purge: %d keys could not be removed", len(errors))
        except Exception as e:
            failed += len(batch)
            logger.warning("object purge batch failed for %d keys: %s", len(batch), type(e).__name__)
    return {"removed": removed, "failed": failed}


async def purge_org(db: AsyncSession, org_id: str) -> Dict[str, int]:
    """Erase every asset, folder, project, presentation link, version,
    embedding and permission under org_id, the org row itself, their
    object-store blobs and their search-index points. Idempotent: returns
    zero counts when nothing is left, never raises on 'already gone'."""
    try:
        org_uuid = uuid.UUID(str(org_id))
    except (ValueError, AttributeError, TypeError):
        return dict(_ZERO)

    # Gather first: blob keys for the object store, asset ids for the search
    # index, and the file/folder split for the counts.
    rows = (await db.execute(
        select(Asset.id, Asset.asset_type, Asset.blob_ref).where(Asset.organization_id == org_uuid)
    )).all()
    asset_ids = [str(r.id) for r in rows]
    folders = sum(1 for r in rows if r.asset_type == "folder")
    assets = len(rows) - folders
    blob_refs = [r.blob_ref for r in rows if r.blob_ref]

    version_blobs = (await db.execute(
        select(Version.blob_ref).where(Version.organization_id == org_uuid)
    )).scalars().all()
    blob_refs.extend(b for b in version_blobs if b)

    projects = (await db.execute(
        select(func.count()).select_from(Project).where(Project.organization_id == org_uuid)
    )).scalar() or 0
    links = (await db.execute(
        select(func.count()).select_from(PresentationLink).where(PresentationLink.organization_id == org_uuid)
    )).scalar() or 0

    # Remove objects before the rows so a store outage can't strand blobs
    # whose DB rows we already deleted; failures are counted, not fatal.
    obj = await _remove_objects(blob_refs)

    # Delete child-first so foreign keys never dangle: presentation links
    # (-> assets, versions) and embeddings/versions (-> assets) go before
    # assets, and assets (-> projects) go before projects.
    for model in (PresentationLink, Embedding, Version):
        await db.execute(
            delete(model).where(model.organization_id == org_uuid)
            .execution_options(synchronize_session=False)
        )
    await db.execute(
        delete(Asset).where(Asset.organization_id == org_uuid)
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        delete(Project).where(Project.organization_id == org_uuid)
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        delete(Permission).where(Permission.organization_id == org_uuid)
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        delete(Organization).where(Organization.id == org_uuid)
        .execution_options(synchronize_session=False)
    )
    await db.flush()

    # Each org has its own Qdrant collection; drop the points we gathered.
    # Best-effort inside delete_many_from_index — a Qdrant error only logs.
    if asset_ids:
        await delete_many_from_index(asset_ids, str(org_uuid))

    return {
        "assets": assets,
        "folders": folders,
        "projects": int(projects),
        "links": int(links),
        "objects_removed": obj["removed"],
        "objects_failed": obj["failed"],
    }
