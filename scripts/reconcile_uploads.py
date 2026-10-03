#!/usr/bin/env python3
"""Report upload/object inconsistencies; never deletes by default."""
import argparse
import asyncio

from app.core.database import AsyncSessionLocal
from app.services.uploads.reconciliation import reconcile_uploads


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch-size", type=int, default=100)
    parser.add_argument("--grace-seconds", type=int, default=86400)
    args = parser.parse_args()
    async with AsyncSessionLocal() as db:
        report = await reconcile_uploads(
            db, batch_size=args.batch_size, grace_seconds=args.grace_seconds,
            dry_run=True, allow_delete=False,
        )
    print(report.as_dict())


if __name__ == "__main__":
    asyncio.run(main())
