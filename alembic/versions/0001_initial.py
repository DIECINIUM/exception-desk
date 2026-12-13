"""Create batches, exceptions, invoices, and stripe_events.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-13
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None

FREEZE_FUNCTION = """
CREATE FUNCTION invoices_freeze_snapshot() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.batch_id IS DISTINCT FROM OLD.batch_id
       OR NEW.stripe_customer_id IS DISTINCT FROM OLD.stripe_customer_id
       OR NEW.case_ids IS DISTINCT FROM OLD.case_ids
       OR NEW.unit_amount_cents IS DISTINCT FROM OLD.unit_amount_cents
       OR NEW.quantity IS DISTINCT FROM OLD.quantity
       OR NEW.amount_cents IS DISTINCT FROM OLD.amount_cents
       OR NEW.currency IS DISTINCT FROM OLD.currency
       OR NEW.description IS DISTINCT FROM OLD.description
       OR (OLD.stripe_invoice_id IS NOT NULL AND NEW.stripe_invoice_id IS DISTINCT FROM OLD.stripe_invoice_id)
       OR (OLD.stripe_invoice_item_id IS NOT NULL
           AND NEW.stripe_invoice_item_id IS DISTINCT FROM OLD.stripe_invoice_item_id)
    THEN
        RAISE EXCEPTION 'billing snapshot for invoice % is immutable', OLD.id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END;
$$;
"""


def upgrade() -> None:
    op.create_table(
        "batches",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("session_owner", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), server_default="open", nullable=False),
        sa.Column("fixture_version", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.Column("ai_suggestions", JSONB()),
        sa.Column("ai_model", sa.String(100)),
        sa.Column("ai_fixture_version", sa.String(64)),
        sa.Column("ai_generated_at", sa.DateTime(timezone=True)),
        sa.Column("ai_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("ai_last_error", sa.String(300)),
        sa.CheckConstraint("state IN ('open', 'closed', 'paid')", name="ck_batches_state"),
    )
    op.create_index("ix_batches_session_owner", "batches", ["session_owner"])

    op.create_table(
        "exceptions",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("batch_id", sa.Uuid(), sa.ForeignKey("batches.id", ondelete="CASCADE"), nullable=False),
        sa.Column("case_ref", sa.String(32), nullable=False),
        sa.Column("source_fingerprint", sa.String(64), nullable=False),
        sa.Column("type", sa.String(32), nullable=False),
        sa.Column("evidence_ids", JSONB(), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("decision", sa.String(16), server_default="pending", nullable=False),
        sa.Column("linked_evidence_ids", JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column("verified_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("batch_id", "source_fingerprint", name="uq_exceptions_batch_fingerprint"),
        sa.UniqueConstraint("batch_id", "case_ref", name="uq_exceptions_batch_case_ref"),
        sa.CheckConstraint(
            "decision IN ('pending', 'verified', 'rejected', 'left_open')", name="ck_exceptions_decision"
        ),
        sa.CheckConstraint("(decision = 'verified') = (verified_at IS NOT NULL)", name="ck_exceptions_verified_at"),
        sa.CheckConstraint(
            "decision <> 'verified' OR jsonb_array_length(linked_evidence_ids) > 0",
            name="ck_exceptions_verified_has_evidence",
        ),
    )

    op.create_table(
        "invoices",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("batch_id", sa.Uuid(), sa.ForeignKey("batches.id"), nullable=False),
        sa.Column("stripe_customer_id", sa.String(255), nullable=False),
        sa.Column("case_ids", JSONB(), nullable=False),
        sa.Column("unit_amount_cents", sa.Integer(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("amount_cents", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("description", sa.String(255), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("stripe_invoice_id", sa.String(255)),
        sa.Column("stripe_invoice_item_id", sa.String(255)),
        sa.Column("stripe_invoice_number", sa.String(64)),
        sa.Column("hosted_invoice_url", sa.Text()),
        sa.Column("idempotency_generation", sa.Integer(), server_default="0", nullable=False),
        sa.Column("draft_requested_at", sa.DateTime(timezone=True)),
        sa.Column("item_requested_at", sa.DateTime(timezone=True)),
        sa.Column("finalize_requested_at", sa.DateTime(timezone=True)),
        sa.Column("finalized_at", sa.DateTime(timezone=True)),
        sa.Column("paid_at", sa.DateTime(timezone=True)),
        sa.Column("paid_event_id", sa.String(255)),
        sa.Column("last_error", sa.String(500)),
        sa.Column("processing_token", sa.String(64)),
        sa.Column("processing_until", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("batch_id", name="uq_invoices_batch_id"),
        sa.UniqueConstraint("stripe_invoice_id", name="uq_invoices_stripe_invoice_id"),
        sa.UniqueConstraint("stripe_invoice_item_id", name="uq_invoices_stripe_invoice_item_id"),
        sa.CheckConstraint("quantity > 0", name="ck_invoices_quantity_positive"),
        sa.CheckConstraint("amount_cents = unit_amount_cents * quantity", name="ck_invoices_amount_matches"),
        sa.CheckConstraint(
            "status IN ('creating', 'failed', 'needs_attention', 'open', 'paid')", name="ck_invoices_status"
        ),
    )
    op.execute(FREEZE_FUNCTION)
    op.execute(
        "CREATE TRIGGER invoices_freeze_snapshot BEFORE UPDATE ON invoices "
        "FOR EACH ROW EXECUTE FUNCTION invoices_freeze_snapshot()"
    )

    op.create_table(
        "stripe_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("stripe_event_id", sa.String(255), nullable=False),
        sa.Column("event_type", sa.String(100), nullable=False),
        sa.Column("stripe_object_id", sa.String(255)),
        sa.Column("outcome", sa.String(40), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("stripe_event_id", name="uq_stripe_events_stripe_event_id"),
    )


def downgrade() -> None:
    op.drop_table("stripe_events")
    op.execute("DROP TRIGGER IF EXISTS invoices_freeze_snapshot ON invoices")
    op.execute("DROP FUNCTION IF EXISTS invoices_freeze_snapshot()")
    op.drop_table("invoices")
    op.drop_table("exceptions")
    op.drop_index("ix_batches_session_owner", table_name="batches")
    op.drop_table("batches")
