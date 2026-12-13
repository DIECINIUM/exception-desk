"""Database engine, sessions, and models.

Four tables: batches, exceptions, invoices, and stripe_events. The migration in
alembic/versions also installs a trigger that makes an invoice's billing snapshot immutable.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    create_engine,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class BatchState:
    OPEN = "open"
    CLOSED = "closed"
    PAID = "paid"


class Decision:
    PENDING = "pending"
    VERIFIED = "verified"
    REJECTED = "rejected"
    LEFT_OPEN = "left_open"


class InvoiceStatus:
    CREATING = "creating"  # snapshot frozen; Stripe steps not finished yet
    FAILED = "failed"  # a Stripe step failed; retry keeps the frozen total
    NEEDS_ATTENTION = "needs_attention"  # Stripe records disagree with the snapshot
    OPEN = "open"  # finalized and awaiting payment
    PAID = "paid"  # set only by a verified invoice.paid webhook


class Base(DeclarativeBase):
    pass


class Batch(Base):
    __tablename__ = "batches"
    __table_args__ = (CheckConstraint("state IN ('open', 'closed', 'paid')", name="ck_batches_state"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    session_owner: Mapped[str] = mapped_column(String(64), index=True)
    state: Mapped[str] = mapped_column(String(16), default=BatchState.OPEN, server_default=BatchState.OPEN)
    fixture_version: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # AI suggestions are saved once per batch and fixture version.
    ai_suggestions: Mapped[dict | None] = mapped_column(JSONB)
    ai_model: Mapped[str | None] = mapped_column(String(100))
    ai_fixture_version: Mapped[str | None] = mapped_column(String(64))
    ai_generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ai_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    ai_last_error: Mapped[str | None] = mapped_column(String(300))


class ExceptionCase(Base):
    __tablename__ = "exceptions"
    __table_args__ = (
        UniqueConstraint("batch_id", "source_fingerprint", name="uq_exceptions_batch_fingerprint"),
        UniqueConstraint("batch_id", "case_ref", name="uq_exceptions_batch_case_ref"),
        CheckConstraint(
            "decision IN ('pending', 'verified', 'rejected', 'left_open')", name="ck_exceptions_decision"
        ),
        CheckConstraint("(decision = 'verified') = (verified_at IS NOT NULL)", name="ck_exceptions_verified_at"),
        CheckConstraint(
            "decision <> 'verified' OR jsonb_array_length(linked_evidence_ids) > 0",
            name="ck_exceptions_verified_has_evidence",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("batches.id", ondelete="CASCADE"))
    case_ref: Mapped[str] = mapped_column(String(32))
    source_fingerprint: Mapped[str] = mapped_column(String(64))
    type: Mapped[str] = mapped_column(String(32))
    # Evidence records that belong to this case; only these can support a verification.
    evidence_ids: Mapped[list[str]] = mapped_column(JSONB)
    # Snapshot of the case and its source/evidence records at import time.
    payload: Mapped[dict] = mapped_column(JSONB)
    decision: Mapped[str] = mapped_column(String(16), default=Decision.PENDING, server_default=Decision.PENDING)
    linked_evidence_ids: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Invoice(Base):
    __tablename__ = "invoices"
    __table_args__ = (
        UniqueConstraint("batch_id", name="uq_invoices_batch_id"),
        UniqueConstraint("stripe_invoice_id", name="uq_invoices_stripe_invoice_id"),
        UniqueConstraint("stripe_invoice_item_id", name="uq_invoices_stripe_invoice_item_id"),
        CheckConstraint("quantity > 0", name="ck_invoices_quantity_positive"),
        CheckConstraint("amount_cents = unit_amount_cents * quantity", name="ck_invoices_amount_matches"),
        CheckConstraint(
            "status IN ('creating', 'failed', 'needs_attention', 'open', 'paid')", name="ck_invoices_status"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("batches.id"))
    # Frozen billing snapshot (a database trigger rejects later changes).
    stripe_customer_id: Mapped[str] = mapped_column(String(255))
    case_ids: Mapped[list[str]] = mapped_column(JSONB)
    unit_amount_cents: Mapped[int] = mapped_column(Integer)
    quantity: Mapped[int] = mapped_column(Integer)
    amount_cents: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3))
    description: Mapped[str] = mapped_column(String(255))
    # Stripe progress.
    status: Mapped[str] = mapped_column(String(20), default=InvoiceStatus.CREATING)
    stripe_invoice_id: Mapped[str | None] = mapped_column(String(255))
    stripe_invoice_item_id: Mapped[str | None] = mapped_column(String(255))
    stripe_invoice_number: Mapped[str | None] = mapped_column(String(64))
    hosted_invoice_url: Mapped[str | None] = mapped_column(Text)
    idempotency_generation: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    draft_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    item_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finalize_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paid_event_id: Mapped[str | None] = mapped_column(String(255))
    last_error: Mapped[str | None] = mapped_column(String(500))
    # Short-lived processing claim so concurrent requests can report "in progress".
    processing_token: Mapped[str | None] = mapped_column(String(64))
    processing_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class StripeEvent(Base):
    __tablename__ = "stripe_events"
    __table_args__ = (UniqueConstraint("stripe_event_id", name="uq_stripe_events_stripe_event_id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    stripe_event_id: Mapped[str] = mapped_column(String(255))
    event_type: Mapped[str] = mapped_column(String(100))
    stripe_object_id: Mapped[str | None] = mapped_column(String(255))
    outcome: Mapped[str] = mapped_column(String(40))
    processed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


def make_engine(url: str) -> Engine:
    return create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5, pool_recycle=300)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
