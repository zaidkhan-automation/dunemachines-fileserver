"""Transactional event outbox rows.

Only events whose business mutation is committed in this database belong
here. Ephemeral presence/UI events continue to use Redis Pub/Sub directly.
"""
import uuid
from datetime import datetime

from sqlalchemy import Column, DateTime, Integer, String, Text, Index
from sqlalchemy.dialects.postgresql import UUID, JSONB

from app.core.database import Base


class OutboxEvent(Base):
    __tablename__ = "event_outbox"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_type = Column(String(128), nullable=False)
    payload = Column(JSONB, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    attempt_count = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    locked_until = Column(DateTime, nullable=True)
    last_error = Column(Text, nullable=True)
    delivered_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index("idx_event_outbox_pending", "next_attempt_at", "locked_until"),
        Index("idx_event_outbox_delivered", "delivered_at"),
    )
