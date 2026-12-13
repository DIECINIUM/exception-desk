"""Stripe invoice creation and webhook handling.

Close batch freezes a billing snapshot in the database before any Stripe call. Each Stripe step
(draft, line item, finalize) uses its own stable idempotency key, and every provider ID is saved
as soon as Stripe returns it, so a retry continues from the last completed step. Payment status
changes only through a signed invoice.paid event that matches the stored invoice.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable, Literal

import stripe
from sqlalchemy import case, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from .db import Batch, BatchState, Decision, ExceptionCase, Invoice, InvoiceStatus, StripeEvent, utcnow
from .review import Conflict, Invalid, NotFound
from .settings import Settings

log = logging.getLogger("exception_desk.billing")

UNIT_AMOUNT_CENTS = 100
CURRENCY = "usd"
DAYS_UNTIL_DUE = 7
PROCESSING_CLAIM = timedelta(seconds=60)
STRIPE_TIMEOUT_SECONDS = 20
STRIPE_NETWORK_RETRIES = 2

# Errors where Stripe may or may not have applied the request. Retry with the same idempotency key.
UNCERTAIN_ERRORS = (stripe.APIConnectionError, stripe.APIError, stripe.RateLimitError)

StripeFactory = Callable[[Settings], Any]


def format_usd(cents: int) -> str:
    sign = "−" if cents < 0 else ""
    return f"{sign}${abs(cents) / 100:,.2f}"


def line_description(quantity: int) -> str:
    noun = "resolution" if quantity == 1 else "resolutions"
    return f"Bookkeeping exception review — {quantity} verified {noun} × {format_usd(UNIT_AMOUNT_CENTS)}"


def make_stripe_client(settings: Settings) -> stripe.StripeClient:
    reason = settings.payments_disabled_reason
    if reason:  # never build a client for live or incomplete configuration
        raise PaymentsDisabled(reason)
    if settings.ssl_cert_file:
        stripe.ca_bundle_path = settings.ssl_cert_file
    return stripe.StripeClient(
        settings.stripe_secret_key,
        max_network_retries=STRIPE_NETWORK_RETRIES,
        http_client=stripe.new_default_http_client(timeout=STRIPE_TIMEOUT_SECONDS),
    )


class PaymentsDisabled(Exception):
    pass


class NeedsAttention(Exception):
    """Stripe's records disagree with the frozen snapshot; a person has to look before retrying."""


class ClaimLost(Exception):
    """Another request took over this invoice's processing claim."""


def _as_dict(obj: Any) -> dict[str, Any]:
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    return obj.to_dict()


def _customer_id(value: Any) -> str | None:
    if isinstance(value, dict):
        return value.get("id")
    return value


# --- Close batch ----------------------------------------------------------------------------


@dataclass(frozen=True)
class CloseResult:
    outcome: Literal["invoice_ready", "paid", "in_progress", "failed", "needs_attention", "payments_disabled"]
    message: str


def close_batch(
    db: Session,
    batch_id: uuid.UUID,
    owner: str,
    settings: Settings,
    stripe_factory: StripeFactory = make_stripe_client,
) -> CloseResult:
    """Freeze the verified cases and create (or resume) the batch's single Stripe invoice."""
    reason = settings.payments_disabled_reason
    if reason:
        return CloseResult("payments_disabled", f"Payment actions are disabled: {reason}")
    invoice_id = freeze_snapshot(db, batch_id, owner, settings)
    return advance_invoice(db, invoice_id, settings, stripe_factory)


def freeze_snapshot(db: Session, batch_id: uuid.UUID, owner: str, settings: Settings) -> uuid.UUID:
    """Lock the batch, then create its one billing record. Duplicate requests reuse the record."""
    batch = db.scalar(
        select(Batch).where(Batch.id == batch_id, Batch.session_owner == owner).with_for_update()
    )
    if batch is None:
        raise NotFound("Batch not found.")
    existing = db.scalar(select(Invoice.id).where(Invoice.batch_id == batch.id))
    if existing is not None:
        db.commit()
        return existing
    if batch.state != BatchState.OPEN:
        raise Conflict("This batch is closed but has no billing record.")
    verified = list(
        db.scalars(
            select(ExceptionCase.case_ref)
            .where(ExceptionCase.batch_id == batch.id, ExceptionCase.decision == Decision.VERIFIED)
            .order_by(ExceptionCase.case_ref)
        )
    )
    if not verified:
        raise Invalid("Verify at least one resolution before closing the batch. No invoice was created.")
    quantity = len(verified)
    invoice = Invoice(
        batch_id=batch.id,
        stripe_customer_id=settings.stripe_customer_id,
        case_ids=verified,
        unit_amount_cents=UNIT_AMOUNT_CENTS,
        quantity=quantity,
        amount_cents=quantity * UNIT_AMOUNT_CENTS,
        currency=CURRENCY,
        description=line_description(quantity),
        status=InvoiceStatus.CREATING,
    )
    db.add(invoice)
    batch.state = BatchState.CLOSED
    batch.closed_at = utcnow()
    db.commit()  # the snapshot is durable before Stripe is called
    return invoice.id


def advance_invoice(
    db: Session, invoice_id: uuid.UUID, settings: Settings, stripe_factory: StripeFactory
) -> CloseResult:
    token = uuid.uuid4().hex
    early = _claim(db, invoice_id, token)
    if early is not None:
        return early
    try:
        client = stripe_factory(settings)
        _ensure_draft(db, invoice_id, token, client)
        _ensure_line_item(db, invoice_id, token, client)
        _ensure_finalized(db, invoice_id, token, client)
    except ClaimLost:
        return CloseResult("in_progress", "Another request is finishing this invoice. This page refreshes when it's ready.")
    except PaymentsDisabled as exc:
        _release(db, invoice_id, token, InvoiceStatus.FAILED, f"Payment actions are disabled: {exc}")
        return CloseResult("payments_disabled", f"Payment actions are disabled: {exc}")
    except NeedsAttention as exc:
        log.warning("Invoice %s needs attention: %s", invoice_id, exc)
        _release(db, invoice_id, token, InvoiceStatus.NEEDS_ATTENTION, str(exc))
        return CloseResult("needs_attention", str(exc))
    except stripe.StripeError as exc:
        uncertain = isinstance(exc, UNCERTAIN_ERRORS)
        message = _stripe_error_message(exc, uncertain)
        log.warning("Stripe step failed for invoice %s (%s): %s", invoice_id, type(exc).__name__, exc)
        _release(db, invoice_id, token, InvoiceStatus.FAILED, message, new_keys=not uncertain)
        return CloseResult("failed", message)
    except Exception:
        log.exception("Unexpected error while creating invoice %s", invoice_id)
        db.rollback()
        message = "Unexpected error while creating the Stripe invoice. Retry is safe and keeps the same total."
        _release(db, invoice_id, token, InvoiceStatus.FAILED, message)
        return CloseResult("failed", message)
    invoice = db.get(Invoice, invoice_id, populate_existing=True)
    if invoice is not None and invoice.status == InvoiceStatus.PAID:
        return CloseResult("paid", "This invoice is already paid.")
    return CloseResult("invoice_ready", "Stripe invoice is ready. Use Pay test invoice to pay it in the Stripe sandbox.")


def _stripe_error_message(exc: stripe.StripeError, uncertain: bool) -> str:
    detail = (getattr(exc, "user_message", None) or str(exc) or type(exc).__name__).strip()
    if uncertain:
        return (
            f"Stripe didn't confirm the last step ({detail[:200]}). Retry checks Stripe for records from "
            "the earlier attempt before creating anything, and keeps the same total."
        )
    return f"Stripe rejected the request: {detail[:250]}. Retry keeps the same total."


def _claim(db: Session, invoice_id: uuid.UUID, token: str) -> CloseResult | None:
    invoice = db.scalar(select(Invoice).where(Invoice.id == invoice_id).with_for_update())
    if invoice is None:
        raise NotFound("Invoice not found.")
    now = utcnow()
    if invoice.status == InvoiceStatus.PAID:
        db.commit()
        return CloseResult("paid", "This invoice is already paid.")
    if invoice.status == InvoiceStatus.OPEN:
        db.commit()
        return CloseResult("invoice_ready", "Stripe invoice is ready. Use Pay test invoice to pay it in the Stripe sandbox.")
    if invoice.processing_until is not None and invoice.processing_until > now:
        db.commit()
        return CloseResult("in_progress", "Stripe invoice is being created. This page refreshes when it's ready.")
    invoice.processing_token = token
    invoice.processing_until = now + PROCESSING_CLAIM
    invoice.status = InvoiceStatus.CREATING
    invoice.last_error = None
    db.commit()
    return None


def _update_claimed(db: Session, invoice_id: uuid.UUID, token: str, **values: Any) -> None:
    """Persist a completed step while holding the claim (and extend it)."""
    values.setdefault("processing_until", utcnow() + PROCESSING_CLAIM)
    result = db.execute(
        update(Invoice).where(Invoice.id == invoice_id, Invoice.processing_token == token).values(**values)
    )
    db.commit()
    if result.rowcount != 1:
        raise ClaimLost()


def _release(
    db: Session, invoice_id: uuid.UUID, token: str, status: str, error: str, *, new_keys: bool = False
) -> None:
    values: dict[str, Any] = {
        "status": case((Invoice.status == InvoiceStatus.PAID, InvoiceStatus.PAID), else_=status),
        "last_error": error[:500],
        "processing_token": None,
        "processing_until": None,
    }
    if new_keys:
        # Stripe returned a definite error, so nothing was applied; the next attempt uses fresh keys.
        values["idempotency_generation"] = Invoice.idempotency_generation + 1
    db.execute(update(Invoice).where(Invoice.id == invoice_id, Invoice.processing_token == token).values(**values))
    db.commit()


def _load(db: Session, invoice_id: uuid.UUID) -> Invoice:
    invoice = db.get(Invoice, invoice_id, populate_existing=True)
    db.commit()  # end the read transaction before calling Stripe
    if invoice is None:
        raise NotFound("Invoice not found.")
    return invoice


def _idempotency_key(invoice: Invoice, step: str) -> str:
    return f"exception-desk/{invoice.id}/{invoice.idempotency_generation}/{step}"


def _metadata(invoice: Invoice) -> dict[str, str]:
    return {
        "app": "exception-desk",
        "batch_id": str(invoice.batch_id),
        "invoice_record_id": str(invoice.id),
        "case_ids": ",".join(invoice.case_ids),
    }


def _ensure_draft(db: Session, invoice_id: uuid.UUID, token: str, client: Any) -> None:
    invoice = _load(db, invoice_id)
    if invoice.stripe_invoice_id:
        return
    if invoice.draft_requested_at is not None:
        # An earlier attempt may have created the draft even though we never saw the response.
        found = _find_remote_invoice(client, invoice)
        if found is not None:
            _update_claimed(db, invoice_id, token, stripe_invoice_id=found["id"])
            return
    else:
        _update_claimed(db, invoice_id, token, draft_requested_at=utcnow())
    created = _as_dict(
        client.v1.invoices.create(
            params={
                "customer": invoice.stripe_customer_id,
                "currency": invoice.currency,
                "collection_method": "send_invoice",
                "days_until_due": DAYS_UNTIL_DUE,
                "auto_advance": False,
                "pending_invoice_items_behavior": "exclude",
                "payment_settings": {"payment_method_types": ["card"]},
                "description": (
                    f"Verified bookkeeping resolutions: {', '.join(invoice.case_ids)}. "
                    f"{invoice.quantity} × {format_usd(invoice.unit_amount_cents)} = {format_usd(invoice.amount_cents)}."
                ),
                "metadata": _metadata(invoice),
            },
            options={"idempotency_key": _idempotency_key(invoice, "draft")},
        )
    )
    _update_claimed(db, invoice_id, token, stripe_invoice_id=created["id"])


def _find_remote_invoice(client: Any, invoice: Invoice) -> dict[str, Any] | None:
    listing = client.v1.invoices.list(params={"customer": invoice.stripe_customer_id, "limit": 100})
    matches = [
        candidate
        for candidate in map(_as_dict, listing.auto_paging_iter())
        if (candidate.get("metadata") or {}).get("invoice_record_id") == str(invoice.id)
    ]
    if any(candidate.get("status") == "void" for candidate in matches):
        raise NeedsAttention("A Stripe invoice for this batch was voided. Start a fresh batch to bill again.")
    if len(matches) > 1:
        ids = ", ".join(candidate["id"] for candidate in matches)
        raise NeedsAttention(f"Stripe has more than one invoice for this batch ({ids}). Void the extras, then retry.")
    return matches[0] if matches else None


def _ensure_line_item(db: Session, invoice_id: uuid.UUID, token: str, client: Any) -> None:
    invoice = _load(db, invoice_id)
    if invoice.stripe_invoice_item_id:
        return
    if invoice.item_requested_at is not None:
        found = _find_remote_line_item(client, invoice)
        if found is not None:
            _update_claimed(db, invoice_id, token, stripe_invoice_item_id=found["id"])
            return
    else:
        _update_claimed(db, invoice_id, token, item_requested_at=utcnow())
    item = _as_dict(
        client.v1.invoice_items.create(
            params={
                "customer": invoice.stripe_customer_id,
                "invoice": invoice.stripe_invoice_id,
                "amount": invoice.amount_cents,
                "currency": invoice.currency,
                "description": invoice.description,
                "metadata": _metadata(invoice),
            },
            options={"idempotency_key": _idempotency_key(invoice, "line-item")},
        )
    )
    _update_claimed(db, invoice_id, token, stripe_invoice_item_id=item["id"])


def _find_remote_line_item(client: Any, invoice: Invoice) -> dict[str, Any] | None:
    listing = client.v1.invoice_items.list(params={"invoice": invoice.stripe_invoice_id, "limit": 100})
    matches = [
        item
        for item in map(_as_dict, listing.auto_paging_iter())
        if (item.get("metadata") or {}).get("invoice_record_id") == str(invoice.id)
    ]
    if len(matches) > 1:
        raise NeedsAttention(
            f"Stripe draft {invoice.stripe_invoice_id} has more than one line item for this batch. "
            "Remove the extra item in Stripe, then retry."
        )
    return matches[0] if matches else None


def _check_against_snapshot(remote: dict[str, Any], invoice: Invoice, *, finalized: bool) -> None:
    problems = []
    if _customer_id(remote.get("customer")) != invoice.stripe_customer_id:
        problems.append("customer")
    if remote.get("currency") != invoice.currency:
        problems.append("currency")
    if remote.get("total") != invoice.amount_cents:
        problems.append(f"total {format_usd(remote.get('total') or 0)}")
    if finalized and remote.get("amount_due") != invoice.amount_cents:
        problems.append(f"amount due {format_usd(remote.get('amount_due') or 0)}")
    if (remote.get("metadata") or {}).get("invoice_record_id") != str(invoice.id):
        problems.append("metadata")
    if problems:
        raise NeedsAttention(
            f"Stripe invoice {remote.get('id')} doesn't match the frozen snapshot of "
            f"{format_usd(invoice.amount_cents)} ({', '.join(problems)}). Check it in the Stripe dashboard."
        )


def _ensure_finalized(db: Session, invoice_id: uuid.UUID, token: str, client: Any) -> None:
    invoice = _load(db, invoice_id)
    remote = _as_dict(client.v1.invoices.retrieve(invoice.stripe_invoice_id))
    status = remote.get("status")
    if status == "draft":
        _check_against_snapshot(remote, invoice, finalized=False)
        if invoice.finalize_requested_at is None:
            _update_claimed(db, invoice_id, token, finalize_requested_at=utcnow())
        remote = _as_dict(
            client.v1.invoices.finalize_invoice(
                invoice.stripe_invoice_id,
                params={"auto_advance": False},
                options={"idempotency_key": _idempotency_key(invoice, "finalize")},
            )
        )
        status = remote.get("status")
    if status not in ("open", "paid"):
        raise NeedsAttention(f"Stripe invoice {remote.get('id')} is {status}, so it can't be paid. Start a fresh batch.")
    _check_against_snapshot(remote, invoice, finalized=True)
    if not remote.get("hosted_invoice_url"):
        raise NeedsAttention(f"Stripe invoice {remote.get('id')} has no hosted payment page.")
    # Payment status still comes only from the webhook; this just publishes the payment link.
    _update_claimed(
        db,
        invoice_id,
        token,
        hosted_invoice_url=remote["hosted_invoice_url"],
        stripe_invoice_number=remote.get("number"),
        finalized_at=utcnow(),
        status=case((Invoice.status == InvoiceStatus.PAID, InvoiceStatus.PAID), else_=InvoiceStatus.OPEN),
        last_error=None,
        processing_token=None,
        processing_until=None,
    )


# --- Webhook --------------------------------------------------------------------------------


def construct_event(payload: bytes, signature: str | None, settings: Settings) -> Any:
    """Verify Stripe-Signature against the raw body. Raises ValueError or SignatureVerificationError."""
    if not signature:
        raise stripe.SignatureVerificationError("Missing Stripe-Signature header", signature, payload)
    return stripe.Webhook.construct_event(payload, signature, settings.stripe_webhook_secret)


def process_event(db: Session, event: Any) -> str:
    """Apply a verified event in one transaction. Returns the outcome recorded for troubleshooting."""
    try:
        outcome = _apply_event(db, event)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return outcome


def _apply_event(db: Session, event: Any) -> str:
    event_id = event["id"]
    event_type = event["type"]
    remote = _as_dict(event["data"]["object"])
    object_id = remote.get("id")

    previous = db.scalar(select(StripeEvent.outcome).where(StripeEvent.stripe_event_id == event_id))
    if previous == "applied":
        return "duplicate"

    if event_type != "invoice.paid":
        outcome = "ignored_type"
    elif event["livemode"]:
        outcome = "ignored_livemode"
    else:
        invoice = db.scalar(select(Invoice).where(Invoice.stripe_invoice_id == object_id).with_for_update())
        if invoice is None:
            outcome = "unknown_invoice"
        elif invoice.status == InvoiceStatus.PAID:
            outcome = "already_paid"
        else:
            mismatches = _payment_mismatches(remote, invoice)
            if mismatches:
                outcome = "mismatch"
                log.warning("Ignoring %s for %s: %s", event_id, object_id, ", ".join(mismatches))
            else:
                invoice.status = InvoiceStatus.PAID
                invoice.paid_at = utcnow()
                invoice.paid_event_id = event_id
                invoice.last_error = None
                db.execute(update(Batch).where(Batch.id == invoice.batch_id).values(state=BatchState.PAID))
                outcome = "applied"

    stmt = pg_insert(StripeEvent).values(
        stripe_event_id=event_id,
        event_type=event_type[:100],
        stripe_object_id=str(object_id)[:255] if object_id else None,
        outcome=outcome,
        processed_at=utcnow(),
    )
    # Ignored events stay re-processable (e.g. resent after fixing a mismatch); "applied" is final.
    stmt = stmt.on_conflict_do_update(
        constraint="uq_stripe_events_stripe_event_id",
        set_={"outcome": stmt.excluded.outcome, "processed_at": stmt.excluded.processed_at},
        where=StripeEvent.outcome != "applied",
    )
    db.execute(stmt)
    log.info("Stripe event %s (%s) for %s: %s", event_id, event_type, object_id, outcome)
    return outcome


def _payment_mismatches(remote: dict[str, Any], invoice: Invoice) -> list[str]:
    mismatches = []
    if _customer_id(remote.get("customer")) != invoice.stripe_customer_id:
        mismatches.append("customer")
    if remote.get("currency") != invoice.currency:
        mismatches.append("currency")
    if remote.get("status") != "paid":
        mismatches.append(f"status {remote.get('status')}")
    if remote.get("amount_paid") != invoice.amount_cents:
        mismatches.append(f"amount_paid {remote.get('amount_paid')} != {invoice.amount_cents}")
    return mismatches


# --- Display helpers ------------------------------------------------------------------------


def display_status(batch: Batch, invoice: Invoice | None) -> tuple[str, str]:
    """(key, label) for the dashboard. Payment state is read from the database only."""
    if batch.state == BatchState.OPEN:
        return "open", "Open for review"
    if invoice is None:
        return "failed", "Billing record missing"
    if invoice.status == InvoiceStatus.PAID:
        return "paid", "Paid"
    if invoice.status == InvoiceStatus.OPEN:
        return "awaiting_payment", "Awaiting payment"
    if invoice.status == InvoiceStatus.NEEDS_ATTENTION:
        return "needs_attention", "Needs attention"
    if invoice.status == InvoiceStatus.CREATING and invoice.processing_until and invoice.processing_until > utcnow():
        return "creating", "Creating invoice…"
    return "failed", "Invoice not created yet"
