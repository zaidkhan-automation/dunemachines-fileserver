import asyncio
import logging
from pathlib import Path
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from app.core.config import settings

logger = logging.getLogger(__name__)

engine = create_async_engine(
    settings.DATABASE_URL,
    echo=settings.DEBUG,
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
    pool_timeout=settings.DB_POOL_TIMEOUT,
    # Hygiene additions (2026-08 pool audit — live-measured connection count
    # was 15-17 total across all DBs sharing this Postgres instance, nowhere
    # near the 100 max_connections ceiling or even pool_size, so this is
    # NOT a response to any measured exhaustion). pool_pre_ping issues a
    # cheap SELECT 1 before handing out a pooled connection, so a
    # connection killed server-side (idle timeout, restart) is detected
    # and replaced instead of surfacing as an OperationalError on the
    # caller's real query. pool_recycle forces connections older than an
    # hour to be replaced, ahead of any server-side max-lifetime setting.
    pool_pre_ping=settings.DB_POOL_PRE_PING,
    pool_recycle=settings.DB_POOL_RECYCLE,
    # Keep bound parameter values (share-link tokens, user data) out of
    # exception text and SQL echo logs; tracebacks logged with exc_info
    # would otherwise include them.
    hide_parameters=True,
)

AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)

class Base(DeclarativeBase):
    pass

async def get_db():
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()

async def create_test_schema():
    """Create ORM tables for explicitly disposable test databases only.

    Production startup must use Alembic.  Keeping this helper makes the
    service-layer test fixtures and local experiments explicit without
    allowing application startup to silently repair a production schema.
    """
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


def _migration_heads() -> set[str]:
    migrations_dir = Path(__file__).resolve().parents[2] / "migrations"
    config = Config()
    config.set_main_option("script_location", str(migrations_dir))
    return set(ScriptDirectory.from_config(config).get_heads())


async def verify_schema() -> str:
    """Verify that Alembic has established the current schema before serving.

    This is intentionally read-only.  Missing, empty, branched, or outdated
    version state fails startup instead of falling back to ``create_all``.
    """
    expected_heads = _migration_heads()
    async with engine.connect() as conn:
        try:
            rows = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalars().all()
        except Exception as exc:
            raise RuntimeError(
                "Alembic schema check failed: alembic_version is missing or unreadable; "
                "run the approved migrations before starting fileserver"
            ) from exc
    actual = set(rows)
    if actual != expected_heads:
        raise RuntimeError(
            f"Alembic schema check failed: database revisions {sorted(actual)!r} "
            f"do not match migration heads {sorted(expected_heads)!r}; "
            "run the approved migrations before starting fileserver"
        )
    if len(rows) != 1:
        raise RuntimeError("Alembic schema check failed: expected exactly one migration head")
    return rows[0]


_POOL_LOG_INTERVAL_SECONDS = 300  # 5 min — cheap, in-process pool.status(), no DB round trip


async def log_pool_status_periodically():
    """Background task (started from app/core/events.py's on_startup) —
    logs this engine's own connection-pool usage so a real exhaustion
    trend (checked-out count approaching pool_size+max_overflow) shows
    up in logs before it causes timeouts, instead of only being
    discoverable by someone manually querying pg_stat_activity."""
    pool = engine.pool
    while True:
        try:
            logger.info(
                "[db_pool] size=%d checked_out=%d overflow=%d checked_in=%d",
                pool.size(), pool.checkedout(), pool.overflow(), pool.checkedin(),
            )
        except Exception as e:
            logger.warning(f"[db_pool] status check failed: {e}")
        await asyncio.sleep(_POOL_LOG_INTERVAL_SECONDS)
