"""Fixture import, review decisions, and AI suggestions.

Everything that can change a billing count lives here as ordinary server code: the model only
suggests evidence links, and a suggestion adds $0 until a reviewer verifies the case.
"""

from __future__ import annotations

import hashlib
import json
import logging
import ssl
import threading
import time
import uuid
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from .db import Batch, BatchState, Decision, ExceptionCase, utcnow
from .settings import Settings

log = logging.getLogger("exception_desk.review")

FIXTURE_PATH = Path(__file__).resolve().parent.parent / "fixtures" / "demo.json"


# --- Errors -------------------------------------------------------------------------------


class ReviewError(Exception):
    status_code = 400


class NotFound(ReviewError):
    status_code = 404


class Conflict(ReviewError):
    status_code = 409


class Invalid(ReviewError):
    status_code = 422


# --- Fixture ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Fixture:
    version: str
    business: dict[str, str]
    firm: dict[str, str]
    records: dict[str, dict[str, Any]]
    cases: list[dict[str, Any]]


@lru_cache(maxsize=4)
def load_fixture(path: str = str(FIXTURE_PATH)) -> Fixture:
    """Load and validate the synthetic fixture. Raises ValueError on inconsistent data."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    records: dict[str, dict[str, Any]] = {}
    for record in data["records"]:
        if record["id"] in records:
            raise ValueError(f"Duplicate record ID {record['id']} in fixture")
        records[record["id"]] = record
    seen: set[str] = set()
    for case in data["cases"]:
        case_id = case["case_id"]
        if case_id in seen:
            raise ValueError(f"Duplicate case ID {case_id} in fixture")
        seen.add(case_id)
        for record_id in case["source_ids"] + case["evidence_ids"]:
            if record_id not in records:
                raise ValueError(f"Case {case_id} references unknown record {record_id}")
        if set(case["source_ids"]) & set(case["evidence_ids"]):
            raise ValueError(f"Case {case_id} lists the same record as source and evidence")
    return Fixture(
        version=data["version"],
        business=data["business"],
        firm=data["firm"],
        records=records,
        cases=data["cases"],
    )


def source_fingerprint(case: dict[str, Any], records: dict[str, dict[str, Any]]) -> str:
    """Stable hash of the source records behind a case, so a replayed import maps to the same row."""
    material = {
        "type": case["type"],
        "sources": [
            {key: records[record_id].get(key) for key in ("id", "kind", "date", "amount_cents", "description")}
            for record_id in sorted(case["source_ids"])
        ],
    }
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _case_row(batch_id: uuid.UUID, case: dict[str, Any], fixture: Fixture) -> dict[str, Any]:
    records = fixture.records
    return {
        "batch_id": batch_id,
        "case_ref": case["case_id"],
        "source_fingerprint": source_fingerprint(case, records),
        "type": case["type"],
        "evidence_ids": list(case["evidence_ids"]),
        "payload": {
            "case_id": case["case_id"],
            "type": case["type"],
            "title": case["title"],
            "summary": case["summary"],
            "proposed_resolution": case["proposed_resolution"],
            "source_records": [records[i] for i in case["source_ids"]],
            "evidence_records": [records[i] for i in case["evidence_ids"]],
        },
        "decision": Decision.PENDING,
        "linked_evidence_ids": [],
    }


# --- Batches and import -------------------------------------------------------------------


@dataclass(frozen=True)
class ImportReport:
    checked: int  # source cases in the fixture
    inserted: int  # new rows created by this import
    total: int  # cases now in the batch
    closed: bool  # batch was closed, so nothing was modified

    @property
    def existing(self) -> int:
        return self.checked - self.inserted


def get_owned_batch(db: Session, batch_id: uuid.UUID, owner: str, *, lock: bool = False) -> Batch:
    stmt = select(Batch).where(Batch.id == batch_id, Batch.session_owner == owner)
    if lock:
        stmt = stmt.with_for_update()
    batch = db.scalar(stmt)
    if batch is None:
        raise NotFound("Batch not found.")
    return batch


def list_batches(db: Session, owner: str, limit: int = 12) -> list[Batch]:
    stmt = select(Batch).where(Batch.session_owner == owner).order_by(Batch.created_at.desc()).limit(limit)
    return list(db.scalars(stmt))


def load_cases(db: Session, batch_id: uuid.UUID) -> list[ExceptionCase]:
    stmt = select(ExceptionCase).where(ExceptionCase.batch_id == batch_id).order_by(ExceptionCase.case_ref)
    return list(db.scalars(stmt))


def _count_cases(db: Session, batch_id: uuid.UUID) -> int:
    return db.scalar(select(func.count()).select_from(ExceptionCase).where(ExceptionCase.batch_id == batch_id)) or 0


def import_cases(db: Session, batch: Batch, fixture: Fixture) -> ImportReport:
    """Insert fixture cases missing from the batch. The caller holds the batch row lock."""
    if batch.state != BatchState.OPEN:
        total = _count_cases(db, batch.id)
        return ImportReport(checked=len(fixture.cases), inserted=0, total=total, closed=True)
    if batch.fixture_version != fixture.version:
        raise Conflict(
            f"This batch came from fixture {batch.fixture_version}, but the app now ships {fixture.version}. "
            "Start a fresh batch instead."
        )
    rows = [_case_row(batch.id, case, fixture) for case in fixture.cases]
    stmt = (
        pg_insert(ExceptionCase)
        .values(rows)
        .on_conflict_do_nothing(constraint="uq_exceptions_batch_fingerprint")
        .returning(ExceptionCase.id)
    )
    inserted = len(db.execute(stmt).all())
    return ImportReport(checked=len(rows), inserted=inserted, total=_count_cases(db, batch.id), closed=False)


def create_batch(db: Session, owner: str) -> tuple[Batch, ImportReport]:
    fixture = load_fixture()
    batch = Batch(session_owner=owner, state=BatchState.OPEN, fixture_version=fixture.version)
    db.add(batch)
    db.flush()
    report = import_cases(db, batch, fixture)
    db.commit()
    return batch, report


def replay_import(db: Session, batch_id: uuid.UUID, owner: str) -> ImportReport:
    """Re-run the sample import. Existing cases and decisions are never modified."""
    batch = get_owned_batch(db, batch_id, owner, lock=True)
    report = import_cases(db, batch, load_fixture())
    db.commit()
    return report


# --- Review decisions ---------------------------------------------------------------------

ACTIONS = {
    "verify": Decision.VERIFIED,
    "reject": Decision.REJECTED,
    "leave_open": Decision.LEFT_OPEN,
}


@dataclass(frozen=True)
class DecisionResult:
    case_ref: str
    decision: str
    changed: bool
    linked_evidence_ids: list[str]


def record_decision(
    db: Session,
    batch_id: uuid.UUID,
    owner: str,
    case_ref: str,
    action: str,
    evidence_ids: list[str],
) -> DecisionResult:
    target = ACTIONS.get(action)
    if target is None:
        raise Invalid("Unknown review action.")
    # Lock the batch first (same order as Close batch) so no decision can land after the snapshot.
    batch = get_owned_batch(db, batch_id, owner, lock=True)
    if batch.state != BatchState.OPEN:
        raise Conflict("This batch is closed. Decisions are frozen with its invoice.")
    case = db.scalar(
        select(ExceptionCase)
        .where(ExceptionCase.batch_id == batch.id, ExceptionCase.case_ref == case_ref)
        .with_for_update()
    )
    if case is None:
        raise NotFound("Case not found in this batch.")

    if case.decision == target:
        # Repeated actions return the existing decision unchanged.
        db.rollback()
        return DecisionResult(case.case_ref, case.decision, False, list(case.linked_evidence_ids))

    now = utcnow()
    if target == Decision.VERIFIED:
        allowed = list(case.evidence_ids)
        if not allowed:
            raise Invalid(
                f"{case.case_ref} has no supporting evidence, so it can't be verified. Leave it open or reject it."
            )
        selected = [item for item in dict.fromkeys(evidence_ids) if item]
        if not selected:
            raise Invalid(f"Select at least one evidence record that supports resolving {case.case_ref}.")
        if any(item not in allowed for item in selected):
            raise Invalid(f"Evidence must belong to {case.case_ref}.")
        case.linked_evidence_ids = [item for item in allowed if item in selected]
        case.verified_at = now
    else:
        case.linked_evidence_ids = []
        case.verified_at = None
    case.decision = target
    case.decided_at = now
    db.commit()
    return DecisionResult(case.case_ref, case.decision, True, list(case.linked_evidence_ids))


# --- AI suggestions -----------------------------------------------------------------------

AI_MAX_ATTEMPTS = 3
AI_TIMEOUT_SECONDS = 45.0
AI_MAX_RETRIES = 1
AI_MAX_OUTPUT_TOKENS = 6000
AI_EXPLANATION_MAX_CHARS = 400

AI_INSTRUCTIONS = """\
You assist a bookkeeper who reviews month-end exceptions for a small business. All data is synthetic.
For each case, decide which records in that case's candidate_evidence list support its proposed_resolution.

Rules:
- Return exactly one suggestion per case_id in the input.
- suggested_evidence_ids may only contain IDs from that same case's candidate_evidence list.
  Never use source record IDs or IDs from other cases.
- "possible_match": the evidence concretely supports the proposed resolution, for example a shared bank
  transaction ID, a matching merchant + amount + date, or a refund reference that cites the original charge.
  List every candidate record that supports the resolution, not only the strongest one (a bank line, the
  ledger entry it maps to, and an import log can each be evidence). Leave out candidates that conflict
  on amount, date, merchant, card, or reference.
- "not_a_match": the records show the proposed resolution is wrong (for example, different invoice
  references mean two distinct purchases). Return an empty list.
- "needs_review": there is no supporting evidence, or it is ambiguous. Return an empty list.
- explanation: at most two sentences and 40 words, citing the IDs, amounts, dates, or references you used.

You only suggest. A human reviewer verifies every resolution, and nothing is billed from your output.
"""


class AISuggestion(BaseModel):
    case_id: str
    suggested_evidence_ids: list[str]
    disposition: Literal["possible_match", "needs_review", "not_a_match"]
    explanation: str


class AISuggestionSet(BaseModel):
    suggestions: list[AISuggestion]


class AIUnavailable(Exception):
    """The model could not produce usable suggestions; the reviewer continues manually."""


@dataclass(frozen=True)
class AIRunResult:
    status: Literal["generated", "saved", "in_progress", "not_configured", "unavailable"]
    message: str


AIClientFactory = Callable[[Settings], Any]
OpenAIFactory = AIClientFactory  # kept for callers that use the original name

# Gemini is called through its OpenAI-compatible endpoint, so both providers share the OpenAI SDK.
GEMINI_OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
GEMINI_REASONING_EFFORT = "low"
# Flash-Lite answers the six cases in 2-6 s but occasionally stalls; retry a stalled attempt sooner.
GEMINI_TIMEOUT_SECONDS = 20.0

_ai_locks: dict[uuid.UUID, threading.Lock] = {}
_ai_locks_guard = threading.Lock()


def _ai_lock(batch_id: uuid.UUID) -> threading.Lock:
    with _ai_locks_guard:
        return _ai_locks.setdefault(batch_id, threading.Lock())


def default_ai_client(settings: Settings) -> Any:
    import openai

    options: dict[str, Any] = {"timeout": AI_TIMEOUT_SECONDS, "max_retries": AI_MAX_RETRIES}
    if settings.active_ai_provider == "gemini":
        options.update(
            api_key=settings.gemini_api_key, base_url=GEMINI_OPENAI_BASE_URL, timeout=GEMINI_TIMEOUT_SECONDS
        )
    else:
        options["api_key"] = settings.openai_api_key
    if settings.ssl_cert_file:
        context = ssl.create_default_context(cafile=settings.ssl_cert_file)
        options["http_client"] = openai.DefaultHttpxClient(verify=context)
    return openai.OpenAI(**options)


default_openai_client = default_ai_client  # original name


def has_saved_suggestions(batch: Batch) -> bool:
    return bool(batch.ai_suggestions) and batch.ai_fixture_version == batch.fixture_version


# Postgres JSONB reorders object keys (shortest first), which pushed description and amount behind
# the free-form fields and measurably hurt match quality. Records go to the model in this fixed order.
MODEL_RECORD_KEYS = ("id", "kind", "date", "description", "amount_cents", "fields")


def _record_for_model(record: dict[str, Any]) -> dict[str, Any]:
    ordered = {key: record[key] for key in MODEL_RECORD_KEYS if key in record}
    ordered.update((key, value) for key, value in record.items() if key not in ordered)
    return ordered


def build_ai_input(cases: list[ExceptionCase]) -> dict[str, Any]:
    """Only the synthetic case, transaction, and evidence records go to the model."""
    return {
        "cases": [
            {
                "case_id": case.case_ref,
                "type": case.type,
                "title": case.payload["title"],
                "summary": case.payload["summary"],
                "proposed_resolution": case.payload["proposed_resolution"],
                "source_records": [_record_for_model(r) for r in case.payload["source_records"]],
                "candidate_evidence": [_record_for_model(r) for r in case.payload["evidence_records"]],
            }
            for case in cases
        ]
    }


def validate_suggestions(
    parsed: AISuggestionSet, cases: list[ExceptionCase]
) -> tuple[dict[str, dict[str, Any]], int]:
    """Keep only suggestions whose IDs match the supplied cases and their own evidence."""
    allowed = {case.case_ref: list(case.evidence_ids) for case in cases}
    items: dict[str, dict[str, Any]] = {}
    dropped = 0
    for suggestion in parsed.suggestions:
        case_id = suggestion.case_id.strip()
        if case_id not in allowed or case_id in items:
            dropped += 1
            continue
        ids = list(dict.fromkeys(item.strip() for item in suggestion.suggested_evidence_ids))
        if any(item not in allowed[case_id] for item in ids):
            dropped += 1
            continue
        disposition = suggestion.disposition
        if disposition == "possible_match" and not ids:
            disposition = "needs_review"
        if disposition == "not_a_match":
            ids = []
        explanation = " ".join(suggestion.explanation.split())[:AI_EXPLANATION_MAX_CHARS]
        items[case_id] = {
            "suggested_evidence_ids": [item for item in allowed[case_id] if item in ids],
            "disposition": disposition,
            "explanation": explanation or "No explanation returned.",
        }
    if not items:
        raise AIUnavailable("the response contained no valid suggestions")
    return items, dropped


def _request_openai(client: Any, settings: Settings, payload: dict[str, Any]) -> tuple[Any, str]:
    """One OpenAI Responses API call with Structured Outputs."""
    request: dict[str, Any] = {
        "model": settings.openai_model,
        "instructions": AI_INSTRUCTIONS,
        "input": json.dumps(payload, separators=(",", ":")),
        "text_format": AISuggestionSet,
        "max_output_tokens": AI_MAX_OUTPUT_TOKENS,
        "store": False,
    }
    if settings.openai_model.startswith("gpt-5"):
        request["reasoning"] = {"effort": "low"}
    response = client.responses.parse(**request)
    status = getattr(response, "status", None)
    if status == "incomplete":
        details = getattr(response, "incomplete_details", None)
        reason = getattr(details, "reason", None) or "unknown reason"
        raise AIUnavailable(f"the model response was incomplete ({reason})")
    if status not in (None, "completed"):
        raise AIUnavailable(f"the model response ended with status {status}")
    return getattr(response, "output_parsed", None), getattr(response, "model", None) or settings.openai_model


def _request_gemini(client: Any, settings: Settings, payload: dict[str, Any]) -> tuple[Any, str]:
    """One Gemini call (OpenAI-compatible Chat Completions) with a JSON-schema response format."""
    completion = client.chat.completions.parse(
        model=settings.gemini_model,
        messages=[
            {"role": "system", "content": AI_INSTRUCTIONS},
            {"role": "user", "content": json.dumps(payload, separators=(",", ":"))},
        ],
        response_format=AISuggestionSet,
        reasoning_effort=GEMINI_REASONING_EFFORT,
        max_completion_tokens=AI_MAX_OUTPUT_TOKENS,
    )
    choices = getattr(completion, "choices", None) or []
    if not choices:
        raise AIUnavailable("the model returned no answer")
    message = choices[0].message
    if getattr(message, "refusal", None):
        raise AIUnavailable("the model declined to answer")
    return getattr(message, "parsed", None), getattr(completion, "model", None) or settings.gemini_model


def _call_model(settings: Settings, payload: dict[str, Any], factory: AIClientFactory) -> tuple[AISuggestionSet, str]:
    import openai

    provider, model = settings.ai_provider_label, settings.ai_model
    send = _request_gemini if settings.active_ai_provider == "gemini" else _request_openai
    try:
        parsed, model_name = send(factory(settings), settings, payload)
    except AIUnavailable:
        raise
    except openai.APITimeoutError as exc:
        raise AIUnavailable("the model request timed out") from exc
    except openai.AuthenticationError as exc:
        raise AIUnavailable(f"{provider} rejected the API key") from exc
    except (openai.PermissionDeniedError, openai.NotFoundError) as exc:
        raise AIUnavailable(f"this {provider} key can't use {model}") from exc
    except openai.RateLimitError as exc:
        raise AIUnavailable(f"{provider} rate limit or quota reached") from exc
    except openai.APIConnectionError as exc:
        raise AIUnavailable(f"couldn't reach {provider}") from exc
    except openai.APIStatusError as exc:
        log.warning("%s returned HTTP %s: %s", provider, exc.status_code, str(exc)[:300])
        raise AIUnavailable(f"{provider} returned HTTP {exc.status_code}") from exc
    except (openai.LengthFinishReasonError, openai.ContentFilterFinishReasonError) as exc:
        raise AIUnavailable("the model response was incomplete") from exc
    except Exception as exc:  # invalid JSON/schema or an unexpected SDK error
        log.warning("AI suggestion call failed: %s", type(exc).__name__)
        raise AIUnavailable("the model response was invalid") from exc
    if not isinstance(parsed, AISuggestionSet):
        raise AIUnavailable("the model returned no structured suggestions")
    return parsed, model_name


def run_ai_review(
    db: Session,
    batch_id: uuid.UUID,
    owner: str,
    settings: Settings,
    factory: AIClientFactory = default_ai_client,
) -> AIRunResult:
    """Make at most one bounded model call for the batch and save validated results."""
    lock = _ai_lock(batch_id)
    if not lock.acquire(blocking=False):
        return AIRunResult("in_progress", "AI review is already running for this batch.")
    try:
        batch = get_owned_batch(db, batch_id, owner, lock=True)
        if has_saved_suggestions(batch):
            db.rollback()
            return AIRunResult("saved", "Saved suggestions already exist for this batch, so no new model call was made.")
        if batch.state != BatchState.OPEN:
            raise Conflict("This batch is closed, so there is nothing left to review.")
        if not settings.ai_configured:
            db.rollback()
            return AIRunResult(
                "not_configured", "No AI key is set (GEMINI_API_KEY or OPENAI_API_KEY). Continue in Manual review."
            )
        if batch.ai_attempts >= AI_MAX_ATTEMPTS:
            db.rollback()
            return AIRunResult("unavailable", "The AI attempt limit for this batch was reached. Continue in Manual review.")
        batch.ai_attempts += 1
        db.commit()

        cases = load_cases(db, batch_id)
        started = time.monotonic()
        try:
            parsed, model_name = _call_model(settings, build_ai_input(cases), factory)
            items, dropped = validate_suggestions(parsed, cases)
        except AIUnavailable as exc:
            batch = get_owned_batch(db, batch_id, owner, lock=True)
            batch.ai_last_error = str(exc)[:300]
            db.commit()
            return AIRunResult("unavailable", f"AI unavailable: {exc}. Continue in Manual review with the same evidence.")
        elapsed = time.monotonic() - started

        batch = get_owned_batch(db, batch_id, owner, lock=True)
        batch.ai_suggestions = {"items": items, "dropped": dropped}
        batch.ai_model = model_name[:100]
        batch.ai_fixture_version = batch.fixture_version
        batch.ai_generated_at = utcnow()
        batch.ai_last_error = None
        db.commit()
        note = f" {dropped} invalid suggestion(s) were discarded." if dropped else ""
        return AIRunResult("generated", f"Live AI suggestions from {model_name} in {elapsed:.1f}s.{note}")
    finally:
        lock.release()
