"""Conservative upload/object reconciliation.

The default operation is report-only.  Objects are never deleted by this
module: an object without a matching asset row is only reported because a
transient database failure cannot prove it is orphaned.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.s3_client import get_s3_client
from app.models.asset import Asset, AssetStatus
from app.services.uploads.upload_service import upload_service


@dataclass
class ReconciliationReport:
    pending_object_exists: int = 0
    pending_object_missing: int = 0
    completed_object_missing: int = 0
    abandoned_uploads: int = 0
    attributable_orphans: int = 0
    unknown_objects: int = 0
    storage_errors: int = 0
    database_errors: int = 0
    deletion_attempts: int = 0

    def as_dict(self) -> Dict[str, int]:
        return asdict(self)


async def reconcile_uploads(
    db: AsyncSession,
    *,
    batch_size: int = 100,
    grace_seconds: int = 86400,
    dry_run: bool = True,
    allow_delete: bool = False,
    object_prefix: Optional[str] = None,
) -> ReconciliationReport:
    """Inspect upload state with bounded reads and no destructive default.

    ``allow_delete`` is intentionally ineffective unless a future reviewed
    provenance policy is added.  This release reports unknown objects only.
    Storage or database errors stop object classification for that phase.
    """
    report = ReconciliationReport()
    now = datetime.utcnow()
    cutoff = now - timedelta(seconds=max(0, grace_seconds))
    try:
        rows = (await db.execute(
            select(Asset)
            .where(Asset.status.in_([AssetStatus.PENDING, AssetStatus.UPLOADING,
                                     AssetStatus.PROCESSING, AssetStatus.READY]),
                   Asset.deleted_at.is_(None))
            .order_by(Asset.created_at, Asset.id)
            .limit(max(1, min(batch_size, 1000)))
        )).scalars().all()
    except Exception:
        report.database_errors += 1
        return report

    s3 = get_s3_client()
    for asset in rows:
        key = asset.blob_ref
        if not key:
            key = upload_service._get_object_key(
                str(asset.organization_id), str(asset.id), asset.name
            )
        try:
            await s3.head_object(Bucket=asset.blob_bucket or upload_service.bucket, Key=key)
            exists = True
        except Exception:
            exists = False
        if asset.status in (AssetStatus.PENDING, AssetStatus.UPLOADING):
            if exists:
                report.pending_object_exists += 1
            else:
                report.pending_object_missing += 1
            if asset.created_at and asset.created_at <= cutoff:
                report.abandoned_uploads += 1
        elif asset.status in (AssetStatus.PROCESSING, AssetStatus.READY) and not exists:
            report.completed_object_missing += 1

    # Listing is paginated by the S3 API.  Unknown objects are report-only:
    # lack of a matching row is not sufficient provenance for deletion.
    token = None
    prefix = object_prefix or "orgs/"
    seen = 0
    while seen < max(1, min(batch_size, 1000)):
        try:
            kwargs: Dict[str, Any] = {"Bucket": upload_service.bucket, "Prefix": prefix,
                                      "MaxKeys": min(100, batch_size - seen)}
            if token:
                kwargs["ContinuationToken"] = token
            page = await s3.list_objects_v2(**kwargs)
        except Exception:
            report.storage_errors += 1
            break
        objects = page.get("Contents") or []
        if not objects:
            break
        for obj in objects:
            seen += 1
            key = obj.get("Key")
            if not key:
                continue
            parts = key.split("/")
            if len(parts) < 4 or parts[0] != "orgs" or parts[2] != "assets":
                report.unknown_objects += 1
                continue
            try:
                org_id, asset_id = parts[1], parts[3]
                row = (await db.execute(select(Asset.id).where(
                    Asset.id == asset_id,
                    Asset.organization_id == org_id,
                    Asset.blob_ref == key,
                ))).scalar_one_or_none()
            except Exception:
                report.database_errors += 1
                break
            if row is None:
                report.attributable_orphans += 1
                # Deliberately no delete: provenance is not proven by a key
                # shape alone and dry-run is the default.
                if not dry_run and allow_delete:
                    report.deletion_attempts += 0
        if not page.get("IsTruncated") or not page.get("NextContinuationToken"):
            break
        token = page["NextContinuationToken"]
    return report
