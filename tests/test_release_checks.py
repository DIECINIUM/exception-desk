"""Release checks from ROADMAP.md section 4, run against Postgres with fake Stripe and OpenAI."""

from __future__ import annotations

import json
import threading
import uuid

import httpx2
import openai
import pytest
import stripe
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError, OperationalError

from app import billing
from app.db import Batch, ExceptionCase, Invoice, StripeEvent
from app.main import create_app
from app.review import AISuggestion, AISuggestionSet
from app.settings import Settings, normalize_database_url
from tests.conftest import (
    CUSTOMER_ID,
    PASSCODE,
    EXPECTED_VERIFIABLE,
    Desk,
    FakeStripe,
    event_payload,
    make_settings,
    paid_invoice_object,
    sign,
)


def db_session(app):
    return app.state.sessions()


def invoice_row(app, batch_id: str) -> Invoice | None:
    with db_session(app) as db:
        return db.scalar(select(Invoice).where(Invoice.batch_id == uuid.UUID(batch_id)))


def batch_row(app, batch_id: str) -> Batch:
    with db_session(app) as db:
        return db.get(Batch, uuid.UUID(batch_id))


def case_rows(app, batch_id: str) -> dict[str, ExceptionCase]:
    with db_session(app) as db:
        rows = db.scalars(select(ExceptionCase).where(ExceptionCase.batch_id == uuid.UUID(batch_id)))
        return {row.case_ref: row for row in rows}


def send_event(desk: Desk, payload: str, signature: str | None = "auto"):
    headers = {"Content-Type": "application/json"}
    if signature == "auto":
        headers["Stripe-Signature"] = sign(payload)
    elif signature is not None:
        headers["Stripe-Signature"] = signature
    return desk.client.post("/webhooks/stripe", content=payload, headers=headers)


def closed_sample(desk: Desk, fake_stripe: FakeStripe) -> tuple[str, dict]:
    batch_id = desk.start_batch()
    desk.resolve_sample(batch_id)
    assert desk.close(batch_id).status_code == 303
    remote = next(iter(fake_stripe.invoices.values()))
    return batch_id, remote


# --- Health, access, and configuration ------------------------------------------------------------


def test_health_is_independent_of_stripe_and_openai(database_url):
    settings = make_settings(database_url, stripe_secret_key="", stripe_webhook_secret="", openai_api_key="")
    with TestClient(create_app(settings)) as client:
        response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["database"] == "ok"
    assert response.json()["payments"] == "disabled"


def test_health_reports_database_outage(database_url):
    settings = make_settings("postgresql+psycopg://nobody:wrong@127.0.0.1:1/missing")
    with TestClient(create_app(settings)) as client:
        assert client.get("/healthz").status_code == 503


def test_passcode_gates_every_action(app):
    with TestClient(app, follow_redirects=False) as client:
        anonymous = Desk(client)
        assert "Demo passcode" in client.get("/").text
        assert anonymous.login("not-the-code").status_code == 401
        anonymous.refresh_token("/")
        assert anonymous.post("/batches").status_code == 303  # bounced to the passcode page
        assert anonymous.post("/batches").headers["location"] == "/"
        assert anonymous.login().status_code == 303
        assert anonymous.post("/batches").headers["location"].startswith("/batches/")


def test_session_cookie_flags(database_url):
    settings = make_settings(database_url, cookie_secure=True)
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        cookie = client.get("/").headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "secure" in cookie


def test_csrf_is_required_for_writes(desk):
    batch_id = desk.start_batch()
    assert desk.client.post(f"/batches/{batch_id}/replay", data={}).status_code == 403
    assert desk.client.post(f"/batches/{batch_id}/replay", data={"csrf_token": "forged"}).status_code == 403
    assert desk.post(f"/batches/{batch_id}/replay").status_code == 303


def test_live_keys_are_rejected_and_payments_need_a_signing_secret(database_url):
    live = make_settings(database_url, stripe_secret_key="sk_live_123")
    assert "Live Stripe keys are rejected" in live.payments_disabled_reason
    with pytest.raises(billing.PaymentsDisabled):
        billing.make_stripe_client(live)
    no_secret = make_settings(database_url, stripe_webhook_secret="")
    assert not no_secret.payments_enabled
    assert make_settings(database_url).payments_enabled


def test_database_url_is_normalized_for_psycopg():
    assert normalize_database_url("postgres://u:p@host/db") == "postgresql+psycopg://u:p@host/db"
    assert normalize_database_url("postgresql://u:p@host/db") == "postgresql+psycopg://u:p@host/db"
    assert normalize_database_url("postgresql+psycopg://u:p@h/db") == "postgresql+psycopg://u:p@h/db"


def test_startup_requires_passcode_and_session_secret(database_url):
    settings = make_settings(database_url, demo_access_code="", session_secret="short")
    with pytest.raises(RuntimeError, match="DEMO_ACCESS_CODE.*SESSION_SECRET"):
        with TestClient(create_app(settings)):
            pass


# --- Review rules ---------------------------------------------------------------------------------


def test_sample_loads_six_cases_with_zero_due(desk):
    batch_id = desk.start_batch()
    html = desk.page(batch_id)
    assert html.count('class="case case--pending"') == 6
    assert '<span class="stat__value">$0.00</span>' in html


def test_only_the_four_evidence_backed_resolutions_bill_four_dollars(desk, app):
    batch_id = desk.start_batch()
    desk.decide(batch_id, "EXC-105", "verify", [])
    assert "EXC-105 has no supporting evidence, so it can" in desk.page(batch_id)
    desk.decide(batch_id, "EXC-106", "verify", ["BNK-1008"])
    assert "EXC-106 has no supporting evidence" in desk.page(batch_id)
    rows = case_rows(app, batch_id)
    assert rows["EXC-105"].decision == "pending" and rows["EXC-106"].decision == "pending"

    desk.resolve_sample(batch_id)
    rows = case_rows(app, batch_id)
    assert {ref for ref, row in rows.items() if row.decision == "verified"} == set(EXPECTED_VERIFIABLE)
    assert rows["EXC-105"].decision == "left_open"
    assert rows["EXC-106"].decision == "rejected"
    assert rows["EXC-104"].linked_evidence_ids == ["BNK-1004", "LED-2007"]
    html = desk.page(batch_id)
    assert '<span class="stat__value">$4.00</span>' in html
    assert "4 verified resolutions × $1.00" in html


def test_verification_requires_evidence_that_belongs_to_the_case(desk, app):
    batch_id = desk.start_batch()
    desk.decide(batch_id, "EXC-101", "verify", [])
    assert "Select at least one evidence record" in desk.page(batch_id)
    desk.decide(batch_id, "EXC-101", "verify", ["RCT-3001"])  # belongs to EXC-103
    assert "Evidence must belong to EXC-101" in desk.page(batch_id)
    assert case_rows(app, batch_id)["EXC-101"].decision == "pending"


def test_replay_and_repeated_approval_preserve_ids_and_count(desk, app):
    batch_id = desk.start_batch()
    desk.resolve_sample(batch_id)
    before = {ref: (row.id, row.decision, row.verified_at) for ref, row in case_rows(app, batch_id).items()}

    desk.decide(batch_id, "EXC-101", "verify", ["BNK-1001"])
    assert "EXC-101 is already verified" in desk.page(batch_id)
    desk.post(f"/batches/{batch_id}/replay")
    assert "Replay checked 6 source cases: 0 new, 6 already imported" in desk.page(batch_id)

    after = {ref: (row.id, row.decision, row.verified_at) for ref, row in case_rows(app, batch_id).items()}
    assert after == before


def test_closed_batch_rejects_changes_and_replay_reports_without_modifying(desk, app, fake_stripe):
    batch_id, remote = closed_sample(desk, fake_stripe)
    before = {ref: (row.id, row.decision, row.verified_at) for ref, row in case_rows(app, batch_id).items()}

    desk.decide(batch_id, "EXC-105", "verify", [])
    desk.decide(batch_id, "EXC-101", "reject")
    desk.post(f"/batches/{batch_id}/replay")
    html = desk.page(batch_id)
    assert f"invoice {remote['id']} still covers 4 verified resolutions for $4.00" in html

    after = {ref: (row.id, row.decision, row.verified_at) for ref, row in case_rows(app, batch_id).items()}
    assert after == before
    assert invoice_row(app, batch_id).amount_cents == 400


# --- Close batch and Stripe invoicing ---------------------------------------------------------------


def test_closing_with_zero_resolutions_creates_no_invoice(desk, app, fake_stripe):
    batch_id = desk.start_batch()
    desk.close(batch_id)
    assert "Verify at least one resolution" in desk.page(batch_id)
    assert invoice_row(app, batch_id) is None
    assert batch_row(app, batch_id).state == "open"
    assert fake_stripe.calls["invoice.create"] == 0


def test_invoice_matches_the_frozen_snapshot(desk, app, fake_stripe):
    batch_id, remote = closed_sample(desk, fake_stripe)
    invoice = invoice_row(app, batch_id)
    assert invoice.status == "open"
    assert invoice.case_ids == ["EXC-101", "EXC-102", "EXC-103", "EXC-104"]
    assert (invoice.unit_amount_cents, invoice.quantity, invoice.amount_cents, invoice.currency) == (100, 4, 400, "usd")
    assert invoice.stripe_invoice_id == remote["id"]
    assert invoice.hosted_invoice_url == remote["hosted_invoice_url"]

    params = remote["params"]
    assert params["customer"] == CUSTOMER_ID
    assert params["collection_method"] == "send_invoice"
    assert params["days_until_due"] == 7
    assert params["auto_advance"] is False
    assert params["pending_invoice_items_behavior"] == "exclude"
    assert params["payment_settings"] == {"payment_method_types": ["card"]}
    assert params["metadata"]["batch_id"] == batch_id
    (item,) = fake_stripe.items.values()
    assert item["invoice"] == remote["id"] and item["amount"] == 400
    assert item["description"] == "Bookkeeping exception review — 4 verified resolutions × $1.00"

    html = desk.page(batch_id)
    assert "Awaiting payment" in html and "Pay test invoice" in html
    assert remote["hosted_invoice_url"] in html


def test_repeated_close_returns_one_invoice_and_one_line_item(desk, app, fake_stripe):
    batch_id, remote = closed_sample(desk, fake_stripe)
    desk.close(batch_id)
    desk.post(f"/batches/{batch_id}/invoice/retry")
    assert fake_stripe.calls["invoice.create"] == 1
    assert fake_stripe.calls["item.create"] == 1
    assert len(fake_stripe.invoices) == 1 and len(fake_stripe.items) == 1
    assert invoice_row(app, batch_id).stripe_invoice_id == remote["id"]


def test_two_quick_close_clicks_create_one_invoice(desk, app, fake_stripe, settings):
    batch_id = desk.start_batch()
    desk.resolve_sample(batch_id)
    owner = batch_row(app, batch_id).session_owner
    fake_stripe.delay = 0.3
    results = []

    def click() -> None:
        with db_session(app) as db:
            results.append(billing.close_batch(db, uuid.UUID(batch_id), owner, settings, lambda _: fake_stripe))

    threads = [threading.Thread(target=click) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(result.outcome for result in results) in (
        ["in_progress", "invoice_ready"],
        ["invoice_ready", "invoice_ready"],
    )
    assert fake_stripe.calls["invoice.create"] == 1 and fake_stripe.calls["item.create"] == 1
    with db_session(app) as db:
        assert db.scalar(select(func.count()).select_from(Invoice)) == 1


def test_failed_stripe_step_offers_retry_with_the_original_total(desk, app, fake_stripe):
    batch_id = desk.start_batch()
    desk.resolve_sample(batch_id)
    fake_stripe.fail("item.create", stripe.APIConnectionError("network down"))
    desk.close(batch_id)
    html = desk.page(batch_id)
    assert "Retry invoice ($4.00)" in html
    invoice = invoice_row(app, batch_id)
    assert invoice.status == "failed" and invoice.amount_cents == 400 and invoice.stripe_invoice_id

    desk.post(f"/batches/{batch_id}/invoice/retry")
    invoice = invoice_row(app, batch_id)
    assert invoice.status == "open" and invoice.amount_cents == 400
    assert len(fake_stripe.invoices) == 1 and len(fake_stripe.items) == 1
    item_keys = [key for op, key in fake_stripe.keys if op == "item.create"]
    assert len(item_keys) == 2 and item_keys[0] == item_keys[1]  # uncertain error: same key reused


def test_lost_stripe_response_is_reconciled_instead_of_duplicated(desk, app, fake_stripe):
    batch_id = desk.start_batch()
    desk.resolve_sample(batch_id)
    fake_stripe.fail("invoice.create", stripe.APIConnectionError("timeout"), when="after")
    desk.close(batch_id)
    assert invoice_row(app, batch_id).stripe_invoice_id is None
    assert len(fake_stripe.invoices) == 1  # Stripe created it, but we never saw the response

    desk.post(f"/batches/{batch_id}/invoice/retry")
    invoice = invoice_row(app, batch_id)
    assert invoice.status == "open"
    assert invoice.stripe_invoice_id == next(iter(fake_stripe.invoices))
    assert len(fake_stripe.invoices) == 1 and fake_stripe.calls["invoice.list"] == 1


def test_definite_stripe_error_rotates_idempotency_keys(desk, app, fake_stripe):
    batch_id = desk.start_batch()
    desk.resolve_sample(batch_id)
    fake_stripe.fail("invoice.create", stripe.InvalidRequestError("No such customer", "customer"))
    desk.close(batch_id)
    assert "Stripe rejected the request" in desk.page(batch_id)
    desk.post(f"/batches/{batch_id}/invoice/retry")
    keys = [key for op, key in fake_stripe.keys if op == "invoice.create"]
    assert len(keys) == 2 and keys[0] != keys[1]
    assert invoice_row(app, batch_id).status == "open"


def test_billing_snapshot_is_immutable_in_the_database(desk, app, fake_stripe):
    batch_id, _ = closed_sample(desk, fake_stripe)
    with db_session(app) as db:
        with pytest.raises(DBAPIError, match="immutable"):
            db.execute(text("UPDATE invoices SET amount_cents = 500, quantity = 5"))
            db.commit()
        db.rollback()
    assert invoice_row(app, batch_id).amount_cents == 400


def test_payments_disabled_without_signing_secret(database_url, fake_stripe):
    settings = make_settings(database_url, stripe_webhook_secret="")
    app = create_app(settings, stripe_factory=lambda _: fake_stripe)
    with TestClient(app, follow_redirects=False) as client:
        desk = Desk(client)
        desk.login()
        batch_id = desk.start_batch()
        desk.resolve_sample(batch_id)
        desk.close(batch_id)
        html = desk.page(batch_id)
        assert "Payment actions are disabled" in html
        assert "Close batch &amp; create invoice" not in html
        assert send_event(desk, event_payload({"id": "in_x"})).status_code == 503
    assert invoice_row(app, batch_id) is None
    assert fake_stripe.calls["invoice.create"] == 0


# --- Webhook ----------------------------------------------------------------------------------------


def test_signed_paid_event_marks_paid_exactly_once(desk, app, fake_stripe):
    batch_id, remote = closed_sample(desk, fake_stripe)
    payload = event_payload(paid_invoice_object(remote), event_id="evt_paid_1")

    first = send_event(desk, payload)
    assert first.status_code == 200 and first.json()["outcome"] == "applied"
    again = send_event(desk, payload)
    assert again.status_code == 200 and again.json()["outcome"] == "duplicate"

    invoice = invoice_row(app, batch_id)
    assert invoice.status == "paid" and invoice.paid_event_id == "evt_paid_1"
    assert batch_row(app, batch_id).state == "paid"
    with db_session(app) as db:
        events = list(db.scalars(select(StripeEvent)))
    assert [(e.stripe_event_id, e.outcome) for e in events] == [("evt_paid_1", "applied")]

    html = desk.page(batch_id)
    assert "Paid $4.00" in html and "evt_paid_1" in html
    assert desk.client.get(f"/batches/{batch_id}/status").json()["status"] == "paid"


def test_unsigned_and_unrelated_events_cannot_update_a_batch(desk, app, fake_stripe):
    batch_id, remote = closed_sample(desk, fake_stripe)
    good = paid_invoice_object(remote)

    assert send_event(desk, event_payload(good), signature=None).status_code == 400
    assert send_event(desk, event_payload(good), signature="t=1,v1=deadbeef").status_code == 400
    forged = event_payload(good)
    assert send_event(desk, forged, signature=sign(forged, secret="whsec_wrong")).status_code == 400

    cases = {
        "unknown_invoice": event_payload({**good, "id": "in_somebody_else"}),
        "mismatch": event_payload({**good, "amount_paid": 500}),
        "ignored_livemode": event_payload(good, livemode=True),
        "ignored_type": event_payload(good, event_type="invoice.payment_failed"),
    }
    for expected, payload in cases.items():
        response = send_event(desk, payload)
        assert response.status_code == 200 and response.json()["outcome"] == expected
    for field, value in (("customer", "cus_other"), ("currency", "inr"), ("status", "open")):
        response = send_event(desk, event_payload({**good, field: value}))
        assert response.json()["outcome"] == "mismatch"

    assert invoice_row(app, batch_id).status == "open"
    assert batch_row(app, batch_id).state == "closed"
    assert "Awaiting payment" in desk.page(batch_id)


def test_ignored_event_can_be_resent_after_the_cause_is_fixed(desk, app, fake_stripe):
    batch_id, remote = closed_sample(desk, fake_stripe)
    # First delivery doesn't match (e.g. wrong configuration), so it is recorded but not final.
    early = event_payload({**paid_invoice_object(remote), "customer": "cus_misconfigured"}, event_id="evt_retry_me")
    assert send_event(desk, early).json()["outcome"] == "mismatch"
    fixed = event_payload(paid_invoice_object(remote), event_id="evt_retry_me")
    assert send_event(desk, fixed).json()["outcome"] == "applied"
    assert send_event(desk, fixed).json()["outcome"] == "duplicate"
    assert invoice_row(app, batch_id).status == "paid"


def test_webhook_database_error_is_retryable(desk, app, fake_stripe, monkeypatch):
    _, remote = closed_sample(desk, fake_stripe)

    def broken(db, event):
        raise OperationalError("SELECT 1", {}, Exception("database is down"))

    monkeypatch.setattr(billing, "process_event", broken)
    response = send_event(desk, event_payload(paid_invoice_object(remote)))
    assert response.status_code == 500


def test_failed_card_payment_leaves_awaiting_payment(desk, app, fake_stripe):
    batch_id, remote = closed_sample(desk, fake_stripe)
    failed = event_payload({**paid_invoice_object(remote), "status": "open", "amount_paid": 0}, event_type="invoice.payment_failed")
    assert send_event(desk, failed).json()["outcome"] == "ignored_type"
    assert desk.client.get(f"/batches/{batch_id}/status").json()["status"] == "awaiting_payment"


# --- Sessions ---------------------------------------------------------------------------------------


def test_second_session_cannot_see_or_change_the_first_batch(desk, new_desk, app):
    batch_id = desk.start_batch()
    other = new_desk()
    other_batch = other.start_batch()
    assert other_batch != batch_id

    assert other.client.get(f"/batches/{batch_id}").status_code == 404
    assert other.client.get(f"/batches/{batch_id}/status").status_code == 404
    assert other.decide(batch_id, "EXC-101", "verify", ["BNK-1001"]).status_code == 404
    assert other.post(f"/batches/{batch_id}/close").status_code == 404
    assert other.post(f"/batches/{batch_id}/replay").status_code == 404
    assert case_rows(app, batch_id)["EXC-101"].decision == "pending"


def test_paid_state_survives_a_restart(desk, app, fake_stripe, settings):
    batch_id, remote = closed_sample(desk, fake_stripe)
    send_event(desk, event_payload(paid_invoice_object(remote)))
    cookies = dict(desk.client.cookies)
    restarted = create_app(settings, stripe_factory=lambda _: fake_stripe)
    with TestClient(restarted, cookies=cookies) as client:
        assert "Paid $4.00" in client.get(f"/batches/{batch_id}").text


# --- AI suggestions ---------------------------------------------------------------------------------


class FakeOpenAI:
    def __init__(self, result=None, error=None, status="completed"):
        self.result, self.error, self.status, self.calls = result, error, status, 0
        self.requests: list[dict] = []
        self.responses = self

    def parse(self, **request):
        self.calls += 1
        self.requests.append(request)
        if self.error:
            raise self.error
        return type("Resp", (), {"status": self.status, "model": "gpt-5.4-mini", "output_parsed": self.result,
                                 "incomplete_details": type("D", (), {"reason": "max_output_tokens"})()})()


def ai_settings(database_url) -> Settings:
    return make_settings(database_url, openai_api_key="sk-test-openai")


def test_ai_outage_keeps_manual_review_usable(database_url, fake_stripe):
    timeout = openai.APITimeoutError(request=httpx2.Request("POST", "https://api.openai.com/v1/responses"))
    fake = FakeOpenAI(error=timeout)
    app = create_app(ai_settings(database_url), stripe_factory=lambda _: fake_stripe, openai_factory=lambda _: fake)
    with TestClient(app, follow_redirects=False) as client:
        desk = Desk(client)
        desk.login()
        batch_id = desk.start_batch()
        desk.post(f"/batches/{batch_id}/suggest")
        html = desk.page(batch_id)
        assert "AI unavailable: the model request timed out" in html
        assert "Manual review" in html
        desk.resolve_sample(batch_id)
        assert '<span class="stat__value">$4.00</span>' in desk.page(batch_id)


def test_incomplete_ai_response_falls_back_to_manual_review(database_url, fake_stripe):
    fake = FakeOpenAI(result=None, status="incomplete")
    app = create_app(ai_settings(database_url), stripe_factory=lambda _: fake_stripe, openai_factory=lambda _: fake)
    with TestClient(app, follow_redirects=False) as client:
        desk = Desk(client)
        desk.login()
        batch_id = desk.start_batch()
        desk.post(f"/batches/{batch_id}/suggest")
        assert "incomplete (max_output_tokens)" in desk.page(batch_id)


def test_ai_suggestions_are_validated_saved_and_add_nothing(database_url, fake_stripe):
    result = AISuggestionSet(
        suggestions=[
            AISuggestion(case_id="EXC-104", suggested_evidence_ids=["BNK-1004", "LED-2007"],
                         disposition="possible_match", explanation="Refund rf_CNV_4410 cites charge ch_CNV_88213 on BNK-1004."),
            AISuggestion(case_id="EXC-103", suggested_evidence_ids=["RCT-9999"],  # unknown ID: discarded
                         disposition="possible_match", explanation="Made-up receipt."),
            AISuggestion(case_id="EXC-106", suggested_evidence_ids=[], disposition="not_a_match",
                         explanation="Different invoices INV-55120 and INV-55187."),
            AISuggestion(case_id="EXC-999", suggested_evidence_ids=[], disposition="needs_review",
                         explanation="Unknown case."),
        ]
    )
    fake = FakeOpenAI(result=result)
    app = create_app(ai_settings(database_url), stripe_factory=lambda _: fake_stripe, openai_factory=lambda _: fake)
    with TestClient(app, follow_redirects=False) as client:
        desk = Desk(client)
        desk.login()
        batch_id = desk.start_batch()
        desk.post(f"/batches/{batch_id}/suggest")
        html = desk.page(batch_id)
        assert "Live AI suggestions" in html and "2 invalid suggestion(s)" in html
        assert "Refund rf_CNV_4410 cites charge" in html and "Not a match" in html
        assert "AI verdicts:</strong> Possible match ×1 · Not a match ×1." in html
        assert "the records show the proposed fix is wrong" in html  # plain meaning of the verdict
        assert "Made-up receipt" not in html
        assert '<span class="stat__value">$0.00</span>' in html  # suggestions add $0

        sent = fake.requests[0]["input"]
        assert "EXC-101" in sent and "session" not in sent.lower()
        assert fake.requests[0]["store"] is False

        desk.post(f"/batches/{batch_id}/suggest")
        assert fake.calls == 1  # one bounded call per batch
        assert "Saved suggestions" in desk.page(batch_id)


def test_ai_not_configured_is_labeled_manual_review(desk):
    batch_id = desk.start_batch()
    html = desk.page(batch_id)
    assert "Manual review" in html and "OPENAI_API_KEY" in html
    assert "Run AI review" not in html


# --- Gemini provider --------------------------------------------------------------------------------


class FakeGemini:
    """Stands in for the OpenAI SDK pointed at Gemini's OpenAI-compatible endpoint."""

    def __init__(self, parsed=None, refusal=None):
        self.parsed, self.refusal, self.requests = parsed, refusal, []
        self.chat = self.completions = self

    def parse(self, **request):
        self.requests.append(request)
        message = type("Msg", (), {"parsed": self.parsed, "refusal": self.refusal})()
        choice = type("Choice", (), {"message": message, "finish_reason": "stop"})()
        return type("Completion", (), {"choices": [choice], "model": "gemini-test-flash"})()


def test_ai_provider_selection(database_url):
    assert make_settings(database_url).active_ai_provider is None
    gemini = make_settings(database_url, gemini_api_key="AIza-test")
    assert (gemini.active_ai_provider, gemini.ai_provider_label) == ("gemini", "Gemini")
    assert gemini.ai_model == gemini.gemini_model
    both = make_settings(database_url, gemini_api_key="AIza-test", openai_api_key="sk-test")
    assert both.active_ai_provider == "openai"
    forced = make_settings(database_url, gemini_api_key="AIza-test", openai_api_key="sk-test", ai_provider="gemini")
    assert forced.active_ai_provider == "gemini"
    assert make_settings(database_url, ai_provider="gemini").active_ai_provider is None


def test_default_client_points_at_gemini_endpoint(database_url):
    from app.review import GEMINI_OPENAI_BASE_URL, GEMINI_TIMEOUT_SECONDS, default_ai_client

    client = default_ai_client(make_settings(database_url, gemini_api_key="AIza-test"))
    assert str(client.base_url) == GEMINI_OPENAI_BASE_URL
    assert client.api_key == "AIza-test"
    assert client.timeout == GEMINI_TIMEOUT_SECONDS and client.max_retries == 1


def test_gemini_suggestions_are_validated_and_saved(database_url, fake_stripe):
    result = AISuggestionSet(
        suggestions=[
            AISuggestion(case_id="EXC-103", suggested_evidence_ids=["RCT-3001"], disposition="possible_match",
                         explanation="RCT-3001 matches Staples, $63.27, 2026-11-09."),
            AISuggestion(case_id="EXC-105", suggested_evidence_ids=[], disposition="needs_review",
                         explanation="No receipt candidate exists."),
        ]
    )
    fake = FakeGemini(parsed=result)
    settings = make_settings(database_url, gemini_api_key="AIza-test")
    app = create_app(settings, stripe_factory=lambda _: fake_stripe, openai_factory=lambda _: fake)
    with TestClient(app, follow_redirects=False) as client:
        desk = Desk(client)
        desk.login()
        batch_id = desk.start_batch()
        fresh = desk.page(batch_id)
        assert "Run one Gemini pass" in fresh
        assert "The AI suggests, for each exception" in fresh and "You decide, and only that is billed" in fresh
        desk.post(f"/batches/{batch_id}/suggest")
        html = desk.page(batch_id)
        assert "Live AI suggestions" in html and "gemini-test-flash" in html
        assert "RCT-3001 matches Staples" in html
        assert "Possible match ×1 · Needs review ×1" in html
        assert '<span class="stat__value">$0.00</span>' in html

    request = fake.requests[0]
    assert request["model"] == settings.gemini_model
    assert request["response_format"] is AISuggestionSet
    assert [m["role"] for m in request["messages"]] == ["system", "user"]
    assert "EXC-106" in request["messages"][1]["content"]
    # Records reach the model in a fixed key order, not Postgres JSONB order (which hurt match quality).
    sent = json.loads(request["messages"][1]["content"])
    for case in sent["cases"]:
        for record in case["source_records"] + case["candidate_evidence"]:
            assert list(record) == ["id", "kind", "date", "description", "amount_cents", "fields"]


def test_gemini_refusal_falls_back_to_manual_review(database_url, fake_stripe):
    fake = FakeGemini(parsed=None, refusal="I can't help with that.")
    app = create_app(make_settings(database_url, gemini_api_key="AIza-test"),
                     stripe_factory=lambda _: fake_stripe, openai_factory=lambda _: fake)
    with TestClient(app, follow_redirects=False) as client:
        desk = Desk(client)
        desk.login()
        batch_id = desk.start_batch()
        desk.post(f"/batches/{batch_id}/suggest")
        html = desk.page(batch_id)
        assert "AI unavailable: the model declined to answer" in html and "Manual review" in html


# --- Guided UI and judge access ---------------------------------------------------------------------


def test_judge_passcode_is_shown_only_when_enabled(database_url, fake_stripe):
    hidden = create_app(make_settings(database_url), stripe_factory=lambda _: fake_stripe)
    with TestClient(hidden) as client:
        html = client.get("/").text
        assert PASSCODE not in html and "For judges" not in html

    shown = create_app(make_settings(database_url, show_demo_passcode=True), stripe_factory=lambda _: fake_stripe)
    with TestClient(shown, follow_redirects=False) as client:
        html = client.get("/").text
        assert "For judges" in html and f'value="{PASSCODE}"' in html
        assert Desk(client).login().status_code == 303  # the prefilled passcode opens the desk


def test_guide_walks_through_the_four_steps(desk, fake_stripe):
    batch_id = desk.start_batch()  # no AI key in the default test settings: manual review
    html = desk.page(batch_id)
    assert "Step 2 of 4" in html and "Decide each exception · 6 of 6 left" in html
    assert "Close batch &amp; create invoice" not in html  # offered once every exception is decided

    desk.resolve_sample(batch_id)
    html = desk.page(batch_id)
    assert "Step 3 of 4" in html and "Close batch &amp; create invoice" in html
    assert "<strong>$4.00</strong> (4 verified × $1.00)" in html

    assert desk.close(batch_id).status_code == 303
    html = desk.page(batch_id)
    assert "Step 4 of 4" in html and "Pay test invoice" in html and "4242 4242 4242 4242" in html
    assert "Stripe invoice" in html and "created for $4.00." in html  # activity log

    remote = next(iter(fake_stripe.invoices.values()))
    assert send_event(desk, event_payload(paid_invoice_object(remote))).status_code == 200
    html = desk.page(batch_id)
    assert "Done · all 4 steps complete" in html and "Paid $4.00" in html
    assert "Stripe sent a signed invoice.paid event. Batch marked Paid." in html


def test_shared_references_and_matching_amounts_are_highlighted(desk):
    html = desk.page(desk.start_batch())
    assert '<mark class="ref">BT-88412071</mark>' in html  # links LED-2001/LED-2002 to BNK-1001
    assert '<mark class="ref">ch_CNV_88213</mark>' in html  # refund cites the original charge
    assert "ch_CNV_79120" in html and '<mark class="ref">ch_CNV_79120</mark>' not in html  # distractor
    assert '<mark class="amount" title="Same amount as the exception">$63.27</mark>' in html  # RCT-3001
    assert '<mark class="amount" title="Same amount as the exception">$36.27</mark>' not in html  # RCT-3002


def test_highlighting_escapes_html():
    from app.main import mark_refs

    assert str(mark_refs("<b>BT-1</b>", {"BT-1"})) == '&lt;b&gt;<mark class="ref">BT-1</mark>&lt;/b&gt;'
    assert str(mark_refs("<i>x</i>", set())) == "&lt;i&gt;x&lt;/i&gt;"
