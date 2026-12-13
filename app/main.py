"""Exception Desk web app: page routes, the Stripe webhook, and the health check."""

from __future__ import annotations

import hmac
import logging
import re
import secrets
import threading
import time
import uuid
from collections import Counter, deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Iterator

import stripe
from fastapi import APIRouter, Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from . import billing, review
from .db import Batch, Decision, Invoice, make_engine, make_session_factory
from .settings import Settings, get_settings

log = logging.getLogger("exception_desk")
BASE_DIR = Path(__file__).resolve().parent

SESSION_COOKIE = "exception_desk_session"
SESSION_MAX_AGE = 14 * 24 * 3600
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "form-action 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
)

TYPE_LABELS = {
    "duplicate_entry": "Duplicate entry",
    "missing_receipt": "Missing receipt",
    "unmatched_refund": "Unmatched refund",
    "suspected_duplicate": "Suspected duplicate",
}
DECISION_LABELS = {
    Decision.PENDING: "Needs review",
    Decision.VERIFIED: "Verified",
    Decision.REJECTED: "Rejected",
    Decision.LEFT_OPEN: "Left open",
}
KIND_LABELS = {
    "bank_transaction": "Bank",
    "ledger_entry": "Ledger",
    "receipt": "Receipt",
    "import_log": "Import log",
}
DISPOSITION_LABELS = {
    "possible_match": "Possible match",
    "needs_review": "Needs review",
    "not_a_match": "Not a match",
}
# Plain-language meaning of each AI verdict, shown next to the label.
DISPOSITION_MEANINGS = {
    "possible_match": "the evidence supports the proposed fix",
    "needs_review": "not enough evidence to decide",
    "not_a_match": "the records show the proposed fix is wrong",
}
BATCH_STATE_LABELS = {"open": "Open", "closed": "Invoiced", "paid": "Paid"}

# The four steps shown at the top of a batch, and which one each stage of the demo is on.
STEPS = (
    ("AI suggests", "points to supporting records"),
    ("You verify", "only verified fixes are billed"),
    ("Stripe invoice", "one invoice per batch"),
    ("Client pays", "signed webhook confirms"),
)
STAGE_STEP = {"ai": 1, "verify": 2, "nothing": 2, "close": 3, "creating": 3, "problem": 3, "pay": 4, "paid": 5}

# References such as BT-88412071, ch_CNV_88213, or IMP-0452. A reference that appears in more than
# one record of a case is highlighted, so the reviewer can see how the records link up.
REF_PATTERN = re.compile(r"\b[A-Za-z]{1,4}[-_][A-Za-z0-9_-]*\d[A-Za-z0-9_-]*\b")


def format_when(value: datetime | None) -> str:
    if value is None:
        return "—"
    value = value.astimezone(timezone.utc)
    return f"{value:%b} {value.day}, {value:%Y %H:%M} UTC"


def format_clock(value: datetime | None) -> str:
    if value is None:
        return "—"
    return f"{value.astimezone(timezone.utc):%H:%M} UTC"


def record_refs(record: dict[str, Any]) -> set[str]:
    refs = {record["id"]}
    for value in (record.get("description") or "", *(record.get("fields") or {}).values()):
        refs.update(REF_PATTERN.findall(str(value)))
    return refs


def shared_refs(records: list[dict[str, Any]]) -> set[str]:
    counts: Counter[str] = Counter()
    for record in records:
        counts.update(record_refs(record))
    return {ref for ref, seen in counts.items() if seen > 1}


def mark_refs(value: Any, shared: set[str] | None = None) -> Markup:
    """Escape text and wrap references shared between records in <mark>."""
    content = "" if value is None else str(value)
    if not shared:
        return escape(content)
    parts, last = [], 0
    for match in REF_PATTERN.finditer(content):
        if match.group(0) in shared:
            parts.append(escape(content[last : match.start()]))
            parts.append(Markup('<mark class="ref">{}</mark>').format(match.group(0)))
            last = match.end()
    parts.append(escape(content[last:]))
    return Markup("").join(parts)


templates = Jinja2Templates(directory=BASE_DIR / "templates")
templates.env.filters["usd"] = billing.format_usd
templates.env.filters["when"] = format_when
templates.env.filters["clock"] = format_clock
templates.env.filters["mark_refs"] = mark_refs
templates.env.globals.update(
    kind_labels=KIND_LABELS,
    disposition_labels=DISPOSITION_LABELS,
    disposition_meanings=DISPOSITION_MEANINGS,
    unit_amount=billing.UNIT_AMOUNT_CENTS,
)


# --- Sessions, CSRF, and access ---------------------------------------------------------------


class NotAuthenticated(Exception):
    pass


class CSRFError(Exception):
    pass


class LoginLimiter:
    """Small in-memory brute-force guard for the demo passcode (single-instance demo)."""

    def __init__(self, max_failures: int = 8, window_seconds: float = 600) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> deque[float]:
        attempts = self._failures.setdefault(key, deque())
        while attempts and now - attempts[0] > self.window_seconds:
            attempts.popleft()
        return attempts

    def blocked(self, key: str) -> bool:
        with self._lock:
            return len(self._recent(key, time.monotonic())) >= self.max_failures

    def record_failure(self, key: str) -> None:
        with self._lock:
            now = time.monotonic()
            self._recent(key, now).append(now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


def get_csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


def verify_csrf(request: Request, submitted: str) -> None:
    expected = request.session.get("csrf")
    if not expected or not submitted or not hmac.compare_digest(expected, submitted):
        raise CSRFError()


def require_owner(request: Request) -> str:
    owner = request.session.get("owner")
    if not owner:
        raise NotAuthenticated()
    return owner


def add_flash(request: Request, level: str, message: str) -> None:
    flashes = request.session.get("flash", [])
    flashes.append([level, message])
    request.session["flash"] = flashes[-4:]


def parse_batch_id(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise review.NotFound("Batch not found.") from None


def short_id(batch_id: uuid.UUID) -> str:
    return str(batch_id)[:8]


def get_db(request: Request) -> Iterator[Session]:
    db = request.app.state.sessions()
    try:
        yield db
    finally:
        db.close()


DB = Annotated[Session, Depends(get_db)]
CSRFField = Annotated[str, Form(alias="csrf_token")]


def render(request: Request, name: str, context: dict[str, Any] | None = None, status_code: int = 200) -> Response:
    settings: Settings = request.app.state.settings
    values: dict[str, Any] = {
        "csrf_token": get_csrf_token(request),
        "flashes": request.session.pop("flash", []),
        "fixture": review.load_fixture(),
        "payments_enabled": settings.payments_enabled,
        "payments_reason": settings.payments_disabled_reason,
    }
    values.update(context or {})
    response = templates.TemplateResponse(request, name, values, status_code=status_code)
    response.headers["Cache-Control"] = "no-store"
    return response


def redirect(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def access_context(settings: Settings, error: str | None = None) -> dict[str, Any]:
    """Sign-in page values. The passcode is shown only when SHOW_DEMO_PASSCODE is enabled."""
    return {"error": error, "judge_passcode": settings.demo_access_code if settings.show_demo_passcode else ""}


# --- View models ------------------------------------------------------------------------------


def ai_panel(batch: Batch, settings: Settings, fresh: bool) -> dict[str, Any]:
    if review.has_saved_suggestions(batch):
        dropped = (batch.ai_suggestions or {}).get("dropped", 0)
        return {
            "mode": "live" if fresh else "saved",
            "label": "Live AI suggestions" if fresh else "Saved suggestions",
            "detail": f"{batch.ai_model} · generated {format_when(batch.ai_generated_at)}"
            + (f" · {dropped} invalid suggestion(s) discarded" if dropped else ""),
            "can_run": False,
        }
    can_run = (
        batch.state == "open" and settings.ai_configured and batch.ai_attempts < review.AI_MAX_ATTEMPTS
    )
    if not settings.ai_configured:
        detail = (
            "AI suggestions are off because no AI key is set (GEMINI_API_KEY or OPENAI_API_KEY). "
            "Review the original evidence below."
        )
    elif batch.ai_last_error:
        detail = f"AI unavailable: {batch.ai_last_error}. The evidence below is unchanged."
    elif batch.state != "open":
        detail = "This batch was reviewed without AI suggestions."
    else:
        detail = (
            f"Run one {settings.ai_provider_label} pass ({settings.ai_model}) to suggest evidence for every case. "
            "Suggestions add $0 until you verify them."
        )
        if can_run:
            return {"mode": "ready", "label": "AI ready", "detail": detail, "can_run": True}
    return {"mode": "manual", "label": "Manual review", "detail": detail, "can_run": can_run}


def ai_summary(batch: Batch) -> str:
    """Count of saved AI verdicts, e.g. 'Possible match ×4 · Needs review ×1 · Not a match ×1'."""
    if not review.has_saved_suggestions(batch):
        return ""
    verdicts = Counter(item["disposition"] for item in (batch.ai_suggestions or {}).get("items", {}).values())
    return " · ".join(f"{label} ×{verdicts[key]}" for key, label in DISPOSITION_LABELS.items() if verdicts[key])


def batch_stage(status_key: str, counts: dict[str, int], decided: int, ai: dict[str, Any]) -> str:
    """Where the demo is: drives the step bar and the "what to do now" panel."""
    if status_key == "paid":
        return "paid"
    if status_key == "awaiting_payment":
        return "pay"
    if status_key == "creating":
        return "creating"
    if status_key != "open":
        return "problem"
    if ai["can_run"] and decided == 0:
        return "ai"
    if counts[Decision.PENDING]:
        return "verify"
    return "close" if counts[Decision.VERIFIED] else "nothing"


def progress_steps(stage: str, ai_used: bool) -> list[dict[str, Any]]:
    current = STAGE_STEP[stage]
    steps = []
    for number, (title, hint) in enumerate(STEPS, start=1):
        if number < current:
            state = "done" if number != 1 or ai_used else "skipped"
        else:
            state = "current" if number == current else "todo"
        if state == "skipped":
            hint = "skipped · manual review"
        steps.append({"number": number, "title": title, "hint": hint, "state": state})
    return steps


def batch_activity(
    batch: Batch, cases: list[Any], invoice: Invoice | None, counts: dict[str, int]
) -> list[dict[str, Any]]:
    """Plain-language log of what the app has done for this batch, oldest first."""
    items: list[tuple[datetime | None, str]] = [
        (batch.created_at, f"Imported {len(cases)} exceptions from the sample bank feed.")
    ]
    if review.has_saved_suggestions(batch):
        found = len((batch.ai_suggestions or {}).get("items", {}))
        items.append(
            (
                batch.ai_generated_at,
                f"AI ({batch.ai_model}) reviewed {found} exceptions: {ai_summary(batch)}. Suggestions only, $0.",
            )
        )
    decided_at = [case.decided_at for case in cases if case.decision != Decision.PENDING and case.decided_at]
    if decided_at:
        parts = [
            f"{counts[key]} {label}"
            for key, label in (
                (Decision.VERIFIED, "verified"),
                (Decision.REJECTED, "rejected"),
                (Decision.LEFT_OPEN, "left open"),
            )
            if counts[key]
        ]
        items.append((max(decided_at), "Bookkeeper decisions: " + ", ".join(parts) + "."))
    if batch.closed_at:
        items.append((batch.closed_at, "Batch closed. Decisions are locked for billing."))
    if invoice is not None and invoice.finalized_at:
        ref = invoice.stripe_invoice_number or invoice.stripe_invoice_id
        items.append(
            (invoice.finalized_at, f"Stripe invoice {ref} created for {billing.format_usd(invoice.amount_cents)}.")
        )
    if invoice is not None and invoice.paid_at:
        items.append((invoice.paid_at, "Stripe sent a signed invoice.paid event. Batch marked Paid."))
    dated = [(at, message) for at, message in items if at is not None]
    return [{"at": at, "text": message} for at, message in sorted(dated, key=lambda item: item[0])]


def batch_context(
    db: Session, settings: Settings, owner: str, batch: Batch, fresh_ai: bool
) -> dict[str, Any]:
    cases = review.load_cases(db, batch.id)
    invoice = db.scalar(select(Invoice).where(Invoice.batch_id == batch.id))
    saved = (batch.ai_suggestions or {}).get("items", {}) if review.has_saved_suggestions(batch) else {}
    editable = batch.state == "open"

    case_views = []
    for position, case in enumerate(cases, start=1):
        suggestion = saved.get(case.case_ref)
        suggested = (
            set(suggestion["suggested_evidence_ids"])
            if suggestion and suggestion["disposition"] == "possible_match"
            else set()
        )
        checked = set(case.linked_evidence_ids) if case.decision == Decision.VERIFIED else suggested
        source, evidence = case.payload["source_records"], case.payload["evidence_records"]
        case_views.append(
            {
                "ref": case.case_ref,
                "position": position,
                "type_label": TYPE_LABELS.get(case.type, case.type),
                "title": case.payload["title"],
                "summary": case.payload["summary"],
                "proposed_resolution": case.payload["proposed_resolution"],
                "source_records": source,
                "evidence_records": evidence,
                "shared": shared_refs(source + evidence),
                "source_amounts": {abs(r["amount_cents"]) for r in source if r.get("amount_cents") is not None},
                "decision": case.decision,
                "decision_label": DECISION_LABELS[case.decision],
                "expanded": editable and case.decision == Decision.PENDING,
                "linked": list(case.linked_evidence_ids),
                "verified_at": case.verified_at,
                "decided_at": case.decided_at,
                "suggestion": suggestion,
                "suggested": suggested,
                "checked": checked,
                "can_verify": bool(case.evidence_ids),
            }
        )

    counts = {key: 0 for key in DECISION_LABELS}
    for case in cases:
        counts[case.decision] += 1
    status_key, status_label = billing.display_status(batch, invoice)
    ai = ai_panel(batch, settings, fresh_ai)
    stage = batch_stage(status_key, counts, len(cases) - counts[Decision.PENDING], ai)

    if invoice is not None:  # frozen snapshot
        included = list(invoice.case_ids)
        quantity, amount = invoice.quantity, invoice.amount_cents
    else:  # live preview while the batch is open
        included = [case.case_ref for case in cases if case.decision == Decision.VERIFIED]
        quantity, amount = len(included), len(included) * billing.UNIT_AMOUNT_CENTS
    # While the batch is open, undecided cases are listed separately from the ones decided as free.
    undecided = [] if invoice is not None else [c.case_ref for c in cases if c.decision == Decision.PENDING]
    excluded = [
        (case.case_ref, DECISION_LABELS[case.decision])
        for case in cases
        if case.case_ref not in included and case.case_ref not in undecided
    ]
    if status_key == "paid":
        amount_due, due_label = 0, f"Due · {billing.format_usd(amount)} paid"
    elif invoice is not None:
        amount_due, due_label = amount, "Due on invoice"
    else:
        amount_due, due_label = amount, "Due if closed now"

    batches = [
        {"id": item.id, "short": short_id(item.id), "label": BATCH_STATE_LABELS.get(item.state, item.state)}
        for item in review.list_batches(db, owner)
    ]
    return {
        "batch": batch,
        "short_id": short_id(batch.id),
        "batches": batches,
        "cases": case_views,
        "counts": {
            "total": len(cases),
            "not_billed": counts[Decision.REJECTED] + counts[Decision.LEFT_OPEN],
            **counts,
        },
        "editable": editable,
        "invoice": invoice,
        "status_key": status_key,
        "status_label": status_label,
        "included": included,
        "undecided": undecided,
        "excluded": excluded,
        "quantity": quantity,
        "amount": amount,
        "amount_due": amount_due,
        "due_label": due_label,
        "ai": ai,
        "ai_summary": ai_summary(batch),
        "stage": stage,
        "step": min(STAGE_STEP[stage], len(STEPS)),
        "steps": progress_steps(stage, review.has_saved_suggestions(batch)),
        "next_case": next((case.case_ref for case in cases if case.decision == Decision.PENDING), None),
        "activity": batch_activity(batch, cases, invoice, counts),
        "provider_label": settings.ai_provider_label,
    }


# --- Routes -----------------------------------------------------------------------------------

router = APIRouter()


@router.get("/healthz")
def healthz(request: Request) -> JSONResponse:
    """App and database readiness only; Stripe and OpenAI configuration don't affect it."""
    settings: Settings = request.app.state.settings
    try:
        with request.app.state.sessions() as db:
            schema = db.execute(text("SELECT version_num FROM alembic_version")).scalar()
    except SQLAlchemyError:
        log.warning("Health check failed: database unavailable", exc_info=True)
        return JSONResponse({"status": "unavailable", "database": "unavailable"}, status_code=503)
    if not schema:
        return JSONResponse({"status": "unavailable", "database": "not migrated"}, status_code=503)
    return JSONResponse(
        {
            "status": "ok",
            "database": "ok",
            "schema": schema,
            "payments": "enabled" if settings.payments_enabled else "disabled",
            "ai": settings.active_ai_provider or "manual review",
        }
    )


@router.get("/", response_class=HTMLResponse)
def index(request: Request, db: DB) -> Response:
    owner = request.session.get("owner")
    if not owner:
        return render(request, "access.html", access_context(request.app.state.settings))
    latest = review.list_batches(db, owner, limit=1)
    if latest:
        return redirect(f"/batches/{latest[0].id}")
    return render(request, "home.html")


@router.post("/access")
def access(request: Request, csrf_token: CSRFField = "", code: Annotated[str, Form()] = "") -> Response:
    verify_csrf(request, csrf_token)
    settings: Settings = request.app.state.settings
    limiter: LoginLimiter = request.app.state.login_limiter
    client = request.client.host if request.client else "unknown"
    if limiter.blocked(client):
        return render(
            request, "access.html", access_context(settings, "Too many attempts. Wait a few minutes and try again."), 429
        )
    if not hmac.compare_digest(code.strip().encode(), settings.demo_access_code.encode()):
        limiter.record_failure(client)
        return render(request, "access.html", access_context(settings, "That passcode didn't work."), 401)
    limiter.reset(client)
    request.session.clear()
    request.session["owner"] = secrets.token_urlsafe(24)
    request.session["csrf"] = secrets.token_urlsafe(32)
    return redirect("/")


@router.post("/batches")
def start_batch(request: Request, db: DB, csrf_token: CSRFField = "") -> Response:
    owner = require_owner(request)
    verify_csrf(request, csrf_token)
    batch, report = review.create_batch(db, owner)
    add_flash(
        request,
        "success",
        f"Started batch {short_id(batch.id)} with {report.inserted} exceptions from the sample import. "
        "Nothing is billable yet.",
    )
    return redirect(f"/batches/{batch.id}")


@router.get("/batches/{batch_id}", response_class=HTMLResponse)
def show_batch(request: Request, batch_id: str, db: DB) -> Response:
    owner = require_owner(request)
    batch = review.get_owned_batch(db, parse_batch_id(batch_id), owner)
    fresh_ai = request.session.pop("ai_fresh", None) == str(batch.id)
    context = batch_context(db, request.app.state.settings, owner, batch, fresh_ai)
    return render(request, "batch.html", context)


@router.get("/batches/{batch_id}/status")
def batch_status(request: Request, batch_id: str, db: DB) -> JSONResponse:
    owner = request.session.get("owner")
    if not owner:
        return JSONResponse({"error": "Not signed in."}, status_code=401)
    batch = review.get_owned_batch(db, parse_batch_id(batch_id), owner)
    invoice = db.scalar(select(Invoice).where(Invoice.batch_id == batch.id))
    key, label = billing.display_status(batch, invoice)
    return JSONResponse({"status": key, "label": label}, headers={"Cache-Control": "no-store"})


DECISION_MESSAGES = {
    Decision.VERIFIED: "{ref} verified with {evidence}. It now counts toward the invoice.",
    Decision.REJECTED: "{ref} rejected. It adds $0.",
    Decision.LEFT_OPEN: "{ref} left open. It adds $0.",
}


@router.post("/batches/{batch_id}/cases/{case_ref}/decision")
def decide(
    request: Request,
    batch_id: str,
    case_ref: str,
    db: DB,
    csrf_token: CSRFField = "",
    action: Annotated[str, Form()] = "",
    evidence_ids: Annotated[list[str] | None, Form()] = None,
) -> Response:
    owner = require_owner(request)
    verify_csrf(request, csrf_token)
    bid = parse_batch_id(batch_id)
    try:
        result = review.record_decision(db, bid, owner, case_ref, action, evidence_ids or [])
    except (review.Invalid, review.Conflict) as exc:
        add_flash(request, "error", str(exc))
    else:
        if result.changed:
            message = DECISION_MESSAGES[result.decision].format(
                ref=result.case_ref, evidence=", ".join(result.linked_evidence_ids)
            )
        else:
            message = (
                f"{result.case_ref} is already {DECISION_LABELS[result.decision].lower()}. "
                "The decision and billing count are unchanged."
            )
        add_flash(request, "success" if result.changed else "info", message)
    return redirect(f"/batches/{bid}#case-{case_ref}")


@router.post("/batches/{batch_id}/replay")
def replay(request: Request, batch_id: str, db: DB, csrf_token: CSRFField = "") -> Response:
    owner = require_owner(request)
    verify_csrf(request, csrf_token)
    bid = parse_batch_id(batch_id)
    try:
        report = review.replay_import(db, bid, owner)
    except review.Conflict as exc:
        add_flash(request, "error", str(exc))
        return redirect(f"/batches/{bid}")
    if report.closed:
        invoice = db.scalar(select(Invoice).where(Invoice.batch_id == bid))
        message = f"Replay found the same {report.total} cases. This batch is closed, so nothing changed"
        if invoice is not None:
            message += (
                f": invoice {invoice.stripe_invoice_id or '(pending)'} still covers {invoice.quantity} verified "
                f"resolutions for {billing.format_usd(invoice.amount_cents)}."
            )
        else:
            message += "."
    else:
        verified = sum(
            1
            for case in review.load_cases(db, bid)
            if case.decision == Decision.VERIFIED
        )
        message = (
            f"Replay checked {report.checked} source cases: {report.inserted} new, {report.existing} already "
            f"imported. Existing decisions are unchanged ({verified} verified)."
        )
    add_flash(request, "info", message)
    return redirect(f"/batches/{bid}")


@router.post("/batches/{batch_id}/suggest")
def suggest(request: Request, batch_id: str, db: DB, csrf_token: CSRFField = "") -> Response:
    owner = require_owner(request)
    verify_csrf(request, csrf_token)
    bid = parse_batch_id(batch_id)
    try:
        result = review.run_ai_review(db, bid, owner, request.app.state.settings, request.app.state.openai_factory)
    except review.Conflict as exc:
        add_flash(request, "error", str(exc))
        return redirect(f"/batches/{bid}")
    if result.status == "generated":
        request.session["ai_fresh"] = str(bid)
    level = {"generated": "success", "saved": "info", "in_progress": "info"}.get(result.status, "warning")
    add_flash(request, level, result.message)
    return redirect(f"/batches/{bid}")


CLOSE_LEVELS = {
    "invoice_ready": "success",
    "paid": "success",
    "in_progress": "info",
    "failed": "error",
    "needs_attention": "error",
    "payments_disabled": "warning",
}


@router.post("/batches/{batch_id}/close")
@router.post("/batches/{batch_id}/invoice/retry")
def close(request: Request, batch_id: str, db: DB, csrf_token: CSRFField = "") -> Response:
    owner = require_owner(request)
    verify_csrf(request, csrf_token)
    bid = parse_batch_id(batch_id)
    settings: Settings = request.app.state.settings
    try:
        result = billing.close_batch(db, bid, owner, settings, request.app.state.stripe_factory)
    except (review.Invalid, review.Conflict) as exc:
        add_flash(request, "error", str(exc))
    else:
        add_flash(request, CLOSE_LEVELS[result.outcome], result.message)
    return redirect(f"/batches/{bid}")


@router.post("/webhooks/stripe")
async def stripe_webhook(request: Request) -> JSONResponse:
    settings: Settings = request.app.state.settings
    if not settings.stripe_webhook_secret.startswith("whsec_"):
        return JSONResponse({"error": "Webhook signing secret is not configured."}, status_code=503)
    payload = await request.body()
    try:
        event = billing.construct_event(payload, request.headers.get("stripe-signature"), settings)
    except (ValueError, stripe.SignatureVerificationError):
        log.warning("Rejected Stripe webhook with an invalid or missing signature")
        return JSONResponse({"error": "Invalid signature."}, status_code=400)
    try:
        outcome = await run_in_threadpool(_process_event, request.app, event)
    except SQLAlchemyError:
        log.exception("Database error while processing Stripe event")
        return JSONResponse({"error": "Temporary database error. Stripe will retry."}, status_code=500)
    return JSONResponse({"received": True, "outcome": outcome})


def _process_event(app: FastAPI, event: Any) -> str:
    with app.state.sessions() as db:
        return billing.process_event(db, event)


# --- App factory ------------------------------------------------------------------------------


async def security_headers(request: Request, call_next: Any) -> Response:
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
    if request.app.state.settings.cookie_secure:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


async def handle_not_authenticated(request: Request, exc: Exception) -> Response:
    if request.url.path.endswith("/status"):
        return JSONResponse({"error": "Not signed in."}, status_code=401)
    return redirect("/")


async def handle_csrf(request: Request, exc: Exception) -> Response:
    return render(
        request,
        "error.html",
        {"title": "Form expired", "message": "That form is out of date. Go back, reload the page, and try again."},
        403,
    )


async def handle_review_error(request: Request, exc: Exception) -> Response:
    status = getattr(exc, "status_code", 400)
    if request.url.path.endswith("/status"):
        return JSONResponse({"error": str(exc)}, status_code=status)
    title = "Not found" if status == 404 else "Request not allowed"
    return render(request, "error.html", {"title": title, "message": str(exc)}, status)


def configure_logging() -> None:
    logger = logging.getLogger("exception_desk")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False


def create_app(
    settings: Settings | None = None,
    *,
    stripe_factory: billing.StripeFactory | None = None,
    openai_factory: review.OpenAIFactory | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        errors = settings.startup_errors()
        if errors:
            raise RuntimeError("Exception Desk can't start: " + " ".join(errors))
        review.load_fixture()  # fail fast on a broken fixture
        if settings.payments_disabled_reason:
            log.warning("Payment actions disabled: %s", settings.payments_disabled_reason)
        if settings.ai_configured:
            log.info("AI suggestions use %s (%s).", settings.ai_provider_label, settings.ai_model)
        else:
            log.info("No AI key set; AI suggestions run in Manual review mode.")
        yield
        if app.state.engine is not None:
            app.state.engine.dispose()

    app = FastAPI(title="Exception Desk", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    engine = make_engine(settings.sqlalchemy_url) if settings.database_url else None
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessions = make_session_factory(engine) if engine is not None else None
    app.state.stripe_factory = stripe_factory or billing.make_stripe_client
    app.state.openai_factory = openai_factory or review.default_ai_client
    app.state.login_limiter = LoginLimiter()

    app.middleware("http")(security_headers)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret or secrets.token_urlsafe(32),
        session_cookie=SESSION_COOKIE,
        max_age=SESSION_MAX_AGE,
        same_site="lax",
        https_only=settings.cookie_secure,
    )
    app.add_exception_handler(NotAuthenticated, handle_not_authenticated)
    app.add_exception_handler(CSRFError, handle_csrf)
    app.add_exception_handler(review.ReviewError, handle_review_error)
    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
    app.include_router(router)
    return app


app = create_app()
