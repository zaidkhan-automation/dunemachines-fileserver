"""Regression tests for explicit Alembic startup checks and bounded hashing."""
import hashlib
import inspect

import pytest

from app.core import database
from app.services.uploads import upload_service as upload_module


def test_production_startup_does_not_create_schema():
    source = inspect.getsource(database)
    assert "async def create_test_schema" in source
    assert "async def init_db" not in source
    assert "Base.metadata.create_all" in source


@pytest.mark.asyncio
async def test_checksum_reads_bounded_chunks_and_closes_body(monkeypatch):
    payload = b"header" + (b"x" * (2 * 1024 * 1024 + 17))

    class Body:
        def __init__(self):
            self.offset = 0
            self.read_sizes = []
            self.closed = False

        async def read(self, size):
            self.read_sizes.append(size)
            chunk = payload[self.offset:self.offset + size]
            self.offset += len(chunk)
            return chunk

        def close(self):
            self.closed = True

    body = Body()

    class S3:
        async def get_object(self, **kwargs):
            return {"Body": body}

    monkeypatch.setattr(upload_module, "get_s3_client", lambda: S3())
    expected = hashlib.sha256(payload).hexdigest()
    assert await upload_module.upload_service.verify_checksum("key", expected)
    assert body.closed
    assert body.read_sizes
    assert max(body.read_sizes) <= upload_module._CHECKSUM_CHUNK_BYTES
    assert len(body.read_sizes) >= 3


@pytest.mark.asyncio
async def test_checksum_mismatch_is_reported_without_unbounded_read(monkeypatch):
    payload = b"safe test payload"

    class Body:
        async def read(self, size):
            if hasattr(self, "done"):
                return b""
            self.done = True
            assert size == upload_module._CHECKSUM_CHUNK_BYTES
            return payload

        def close(self):
            self.closed = True

    body = Body()

    class S3:
        async def get_object(self, **kwargs):
            return {"Body": body}

    monkeypatch.setattr(upload_module, "get_s3_client", lambda: S3())
    assert not await upload_module.upload_service.verify_checksum("key", "0" * 64)
    assert body.closed
