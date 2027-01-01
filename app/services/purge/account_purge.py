"""Account purge — erase one user's own fileserver content everywhere, and
remove the whole org only when that user was its last member. Used by the
backend's account-deletion worker when a Duniverse account is deleted.

Content is scoped by created_by (the user's stable fileserver user_id), never
by org alone, so a co-member's files in a shared org are never touched. The
org row itself is deleted only when no other member remains — confirmed from
omnius_db's organization_members and from whatever content is left under the
org — otherwise the org and its other members' data are kept."""
import logging
import uuid
from typing import Dict, List, Optional

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.omnius_client import count_other_org_members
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


async def _remove_objects(blob_refs: List[str]) -> Dict[str, int]:
    """Hard-delete object-store keys in batches; return removed/failed counts.
    Best-effort: a store error is counted and logged, never raised, so DB rows
    are still purged (GDPR erasure must not stall on a flaky store)."""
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


async def _remove_user_content(db: AsyncSession, user_uuid: uuid.UUID) -> Dict:
    """Erase everything created_by user_uuid across every org: assets and their
    versions/embeddings/presentation links, the user's own versions and links,
    their projects and permission rows, plus the blobs and search-index points.
    Other users' rows that merely referenced the deleted ones are detached
    (parent/version/project links nulled), never deleted."""
    own_assets = select(Asset.id).where(Asset.created_by == user_uuid)

    # Gather blobs and per-org asset ids before anything is deleted.
    rows = (await db.execute(
        select(Asset.id, Asset.organization_id, Asset.asset_type, Asset.blob_ref)
        .where(Asset.created_by == user_uuid)
    )).all()
    folders = sum(1 for r in rows if r.asset_type == "folder")
    assets = len(rows) - folders
    ids_by_org: Dict[str, List[str]] = {}
    blob_refs: List[str] = []
    for r in rows:
        ids_by_org.setdefault(str(r.organization_id), []).append(str(r.id))
        if r.blob_ref:
            blob_refs.append(r.blob_ref)

    version_blobs = (await db.execute(
        select(Version.blob_ref).where(
            (Version.created_by == user_uuid) | (Version.asset_id.in_(own_assets))
        )
    )).scalars().all()
    blob_refs.extend(b for b in version_blobs if b)

    obj = await _remove_objects(blob_refs)

    # Detach other users' rows that point at what we're about to delete, so no
    # foreign key dangles and no co-member's file is removed — only moved up.
    await db.execute(update(Asset).where(
        Asset.created_by != user_uuid, Asset.parent_id.in_(own_assets)
    ).values(parent_id=None).execution_options(synchronize_session=False))
    await db.execute(update(Asset).where(
        Asset.created_by != user_uuid, Asset.version_of.in_(own_assets)
    ).values(version_of=None).execution_options(synchronize_session=False))
    await db.execute(update(Asset).where(
        Asset.created_by != user_uuid,
        Asset.project_id.in_(select(Project.id).where(Project.created_by == user_uuid)),
    ).values(project_id=None).execution_options(synchronize_session=False))
    # A presentation link (even another member's) may point at a version we're
    # about to delete; null that reference first.
    doomed_versions = select(Version.id).where(
        (Version.created_by == user_uuid) | (Version.asset_id.in_(own_assets))
    )
    await db.execute(update(PresentationLink).where(
        PresentationLink.revision_id.in_(doomed_versions)
    ).values(revision_id=None).execution_options(synchronize_session=False))

    # Delete child rows first, then the assets, projects and permissions.
    links_res = await db.execute(delete(PresentationLink).where(
        (PresentationLink.created_by == user_uuid) | (PresentationLink.file_id.in_(own_assets))
    ).execution_options(synchronize_session=False))
    await db.execute(delete(Embedding).where(
        Embedding.asset_id.in_(own_assets)
    ).execution_options(synchronize_session=False))
    await db.execute(delete(Version).where(
        (Version.created_by == user_uuid) | (Version.asset_id.in_(own_assets))
    ).execution_options(synchronize_session=False))
    await db.execute(delete(Asset).where(
        Asset.created_by == user_uuid
    ).execution_options(synchronize_session=False))
    projects_res = await db.execute(delete(Project).where(
        Project.created_by == user_uuid
    ).execution_options(synchronize_session=False))
    await db.execute(delete(Permission).where(
        Permission.user_id == user_uuid
    ).execution_options(synchronize_session=False))
    await db.flush()

    # Search index is per-org; drop the user's points in each org they touched.
    for org, ids in ids_by_org.items():
        if ids:
            await delete_many_from_index(ids, org)

    return {
        "assets": assets,
        "folders": folders,
        "projects": projects_res.rowcount or 0,
        "links": links_res.rowcount or 0,
        "objects_removed": obj["removed"],
        "objects_failed": obj["failed"],
    }


async def _maybe_remove_org(db: AsyncSession, org_uuid: uuid.UUID, exclude_uid: Optional[int]) -> Dict:
    """Remove the org row (and sweep anything left under it) only when the
    purged user was its last member: no content by anyone else remains AND
    omnius_db confirms no other membership. Fails closed — if membership can't
    be confirmed, the org is kept."""
    remaining = (
        (await db.execute(select(func.count()).select_from(Asset)
                          .where(Asset.organization_id == org_uuid))).scalar() or 0
    ) + (
        (await db.execute(select(func.count()).select_from(Project)
                          .where(Project.organization_id == org_uuid))).scalar() or 0
    )

    # A private per-user derived org (no uid given) has no shared membership to
    # check; otherwise ask omnius_db. None means "unknown" -> do not remove.
    other_members = 0 if exclude_uid is None else await count_other_org_members(str(org_uuid), exclude_uid)

    can_remove = remaining == 0 and other_members == 0
    if not can_remove:
        kept_for_others = remaining > 0 or bool(other_members)
        return {"org_removed": False, "org_kept_other_members": kept_for_others}

    # Nobody else left: sweep any stragglers under the org, then the org row.
    for model in (PresentationLink, Embedding, Version, Asset, Project, Permission):
        await db.execute(delete(model).where(model.organization_id == org_uuid)
                         .execution_options(synchronize_session=False))
    org_res = await db.execute(delete(Organization).where(Organization.id == org_uuid)
                               .execution_options(synchronize_session=False))
    await db.flush()
    return {"org_removed": (org_res.rowcount or 0) > 0, "org_kept_other_members": False}


async def purge_user(db: AsyncSession, user_id: str, org_id: str, uid: Optional[int]) -> Dict:
    """Erase the user's own content everywhere, then remove their org only if
    they were its last member. Idempotent: a repeat call returns zero counts
    and org_removed False, never raises on 'already gone'."""
    zero = {"assets": 0, "folders": 0, "projects": 0, "links": 0,
            "objects_removed": 0, "objects_failed": 0,
            "org_removed": False, "org_kept_other_members": False}
    try:
        user_uuid = uuid.UUID(str(user_id))
        org_uuid = uuid.UUID(str(org_id))
    except (ValueError, AttributeError, TypeError):
        return dict(zero)

    counts = await _remove_user_content(db, user_uuid)
    org = await _maybe_remove_org(db, org_uuid, uid)
    counts.update(org)
    return counts
