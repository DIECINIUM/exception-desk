"""Test fixtures: a migrated Postgres test database, a fake Stripe client, and session helpers.

Requires the compose Postgres (docker compose up -d db). Override with TEST_DATABASE_URL.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import time
import uuid
from collections import Counter
from types import SimpleNamespace
from typing import Any, Callable

import pytest
import stripe
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from alembic import command
from alembic.config import Config
from app.main import create_app
from app.settings import Settings, normalize_database_url

TEST_DATABASE_URL = normalize_database_url(
    os.environ.get(
        "TEST_DATABASE_URL",
        "postgresql+psycopg://exception_desk:local_demo@127.0.0.1:5433/exception_desk_test",
    )
)
WEBHOOK_SECRET = "whsec_test_exception_desk"
CUSTOMER_ID = "cus_TESTCUSTOMER"
PASSCODE = "judge-passcode-123"
EXPECTED_VERIFIABLE = {
    "EXC-101": ["BNK-1001"],
    "EXC-102": ["BNK-1002", "IMP-0452"],
    "EXC-103": ["RCT-3001"],
    "EXC-104": ["BNK-1004", "LED-2007"],
}


# --- Database -------------------------------------------------------------------------------


def _ensure_database(url: str) -> None:
    parsed = make_url(url)
    admin = create_engine(parsed.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        exists = conn.scalar(text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": parsed.database})
        if not exists:
            conn.execute(text(f'CREATE DATABASE "{parsed.database}"'))
    admin.dispose()


@pytest.fixture(scope="session")
def database_url() -> str:
    _ensure_database(TEST_DATABASE_URL)
    config = Config("alembic.ini")
    config.attributes["database_url"] = TEST_DATABASE_URL
    command.downgrade(config, "base")  # exercises the downgrade path too
    command.upgrade(config, "head")
    return TEST_DATABASE_URL


@pytest.fixture(autouse=True)
def clean_tables(database_url: str) -> None:
    engine = create_engine(database_url)
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE stripe_events, invoices, exceptions, batches RESTART IDENTITY CASCADE"))
    engine.dispose()


def make_settings(database_url: str, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": database_url,
        "stripe_secret_key": "sk_test_fake_key",
        "stripe_customer_id": CUSTOMER_ID,
        "stripe_webhook_secret": WEBHOOK_SECRET,
        # Explicit values beat exported environment variables, keeping tests hermetic.
        "ai_provider": "auto",
        "openai_api_key": "",
        "openai_model": "gpt-5.4-mini",
        "gemini_api_key": "",
        "gemini_model": "gemini-flash-lite-latest",
        "demo_access_code": PASSCODE,
        "show_demo_passcode": False,
        "session_secret": "s" * 40,
        "cookie_secure": False,
        "ssl_cert_file": "",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


# --- Fake Stripe ----------------------------------------------------------------------------


class Obj(dict):
    """Dict with attribute access, standing in for a StripeObject."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def to_dict(self) -> dict[str, Any]:
        return dict(self)


class FakeList:
    def __init__(self, items: list[Obj]) -> None:
        self.data = items

    def auto_paging_iter(self):
        return iter(self.data)


class FakeStripe:
    """In-memory Stripe with idempotency keys, failure injection, and call counters."""

    def __init__(self) -> None:
        self.invoices: dict[str, dict[str, Any]] = {}
        self.items: dict[str, dict[str, Any]] = {}
        self.idempotency: dict[str, dict[str, Any]] = {}
        self.keys: list[tuple[str, str]] = []
        self.calls: Counter[str] = Counter()
        self.failures: dict[str, list[tuple[str, Exception]]] = {}
        self.delay = 0.0
        self.lock = threading.Lock()
        self.v1 = SimpleNamespace(invoices=_Invoices(self), invoice_items=_InvoiceItems(self))

    def fail(self, op: str, exc: Exception, when: str = "before") -> None:
        """Make the next `op` call fail before applying, or after applying (response lost)."""
        self.failures.setdefault(op, []).append((when, exc))

    def run(self, op: str, key: str | None, apply: Callable[[], dict[str, Any]]) -> Obj:
        if self.delay:
            time.sleep(self.delay)
        with self.lock:
            self.calls[op] += 1
            if key:
                self.keys.append((op, key))
            pending = self.failures.get(op)
            failure = pending.pop(0) if pending else None
            if failure and failure[0] == "before":
                raise failure[1]
            if key and key in self.idempotency:
                result = self.idempotency[key]
            else:
                result = apply()
                if key:
                    self.idempotency[key] = result
            if failure and failure[0] == "after":
                raise failure[1]
            return Obj(result)


def _key(options: dict[str, Any] | None) -> str | None:
    return (options or {}).get("idempotency_key")


class _Invoices:
    def __init__(self, fake: FakeStripe) -> None:
        self.fake = fake

    def create(self, params: dict[str, Any], options: dict[str, Any] | None = None) -> Obj:
        def apply() -> dict[str, Any]:
            invoice_id = f"in_test_{len(self.fake.invoices) + 1}"
            invoice = {
                "id": invoice_id,
                "object": "invoice",
                "customer": params["customer"],
                "currency": params["currency"],
                "status": "draft",
                "total": 0,
                "amount_due": 0,
                "number": None,
                "hosted_invoice_url": None,
                "metadata": dict(params.get("metadata") or {}),
                "params": params,
            }
            self.fake.invoices[invoice_id] = invoice
            return invoice

        return self.fake.run("invoice.create", _key(options), apply)

    def retrieve(self, invoice_id: str, params: Any = None, options: Any = None) -> Obj:
        return self.fake.run("invoice.retrieve", None, lambda: self.fake.invoices[invoice_id])

    def finalize_invoice(self, invoice_id: str, params: Any = None, options: dict[str, Any] | None = None) -> Obj:
        def apply() -> dict[str, Any]:
            invoice = self.fake.invoices[invoice_id]
            if invoice["status"] != "draft":
                raise stripe.InvalidRequestError("This invoice is already finalized.", "invoice")
            invoice["status"] = "open"
            invoice["number"] = f"TEST-{len(self.fake.invoices):04d}"
            invoice["hosted_invoice_url"] = f"https://invoice.stripe.test/{invoice_id}"
            invoice["amount_due"] = invoice["total"]
            return invoice

        return self.fake.run("invoice.finalize", _key(options), apply)

    def list(self, params: dict[str, Any], options: Any = None) -> FakeList:
        with self.fake.lock:
            self.fake.calls["invoice.list"] += 1
            return FakeList([Obj(i) for i in self.fake.invoices.values() if i["customer"] == params["customer"]])


class _InvoiceItems:
    def __init__(self, fake: FakeStripe) -> None:
        self.fake = fake

    def create(self, params: dict[str, Any], options: dict[str, Any] | None = None) -> Obj:
        def apply() -> dict[str, Any]:
            invoice = self.fake.invoices[params["invoice"]]
            if invoice["status"] != "draft":
                raise stripe.InvalidRequestError("Invoice is not a draft.", "invoice")
            item_id = f"ii_test_{len(self.fake.items) + 1}"
            item = {
                "id": item_id,
                "invoice": params["invoice"],
                "amount": params["amount"],
                "currency": params["currency"],
                "description": params["description"],
                "metadata": dict(params.get("metadata") or {}),
            }
            self.fake.items[item_id] = item
            invoice["total"] += params["amount"]
            invoice["amount_due"] = invoice["total"]
            return item

        return self.fake.run("item.create", _key(options), apply)

    def list(self, params: dict[str, Any], options: Any = None) -> FakeList:
        with self.fake.lock:
            self.fake.calls["item.list"] += 1
            return FakeList([Obj(i) for i in self.fake.items.values() if i["invoice"] == params["invoice"]])


# --- Webhook helpers ------------------------------------------------------------------------


def sign(payload: str, secret: str = WEBHOOK_SECRET, timestamp: int | None = None) -> str:
    stamp = timestamp or int(time.time())
    signature = hmac.new(secret.encode(), f"{stamp}.{payload}".encode(), hashlib.sha256).hexdigest()
    return f"t={stamp},v1={signature}"


def event_payload(
    obj: dict[str, Any], *, event_type: str = "invoice.paid", event_id: str | None = None, livemode: bool = False
) -> str:
    return json.dumps(
        {
            "id": event_id or f"evt_test_{uuid.uuid4().hex[:16]}",
            "object": "event",
            "type": event_type,
            "livemode": livemode,
            "api_version": "2026-11-18.endive",
            "created": int(time.time()),
            "data": {"object": obj},
        }
    )


def paid_invoice_object(invoice: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    obj = {
        "id": invoice["id"],
        "object": "invoice",
        "customer": invoice["customer"],
        "currency": invoice["currency"],
        "status": "paid",
        "amount_paid": invoice["total"],
        "amount_due": invoice["total"],
        "total": invoice["total"],
        "metadata": invoice["metadata"],
    }
    obj.update(overrides)
    return obj


# --- Browser-like session helper ------------------------------------------------------------


class Desk:
    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.token = ""

    def refresh_token(self, path: str = "/") -> str:
        html = self.client.get(path, follow_redirects=True).text
        match = re.search(r'name="csrf_token" value="([^"]+)"', html)
        assert match, "no CSRF token on page"
        self.token = match.group(1)
        return self.token

    def login(self, code: str = PASSCODE):
        self.refresh_token("/")
        response = self.client.post("/access", data={"csrf_token": self.token, "code": code})
        if response.status_code == 303:
            self.refresh_token("/")
        return response

    def post(self, path: str, data: dict[str, Any] | None = None):
        payload = {"csrf_token": self.token, **(data or {})}
        return self.client.post(path, data=payload)

    def start_batch(self) -> str:
        response = self.post("/batches")
        assert response.status_code == 303
        return response.headers["location"].rsplit("/", 1)[-1]

    def page(self, batch_id: str) -> str:
        response = self.client.get(f"/batches/{batch_id}")
        assert response.status_code == 200
        return response.text

    def decide(self, batch_id: str, case_ref: str, action: str, evidence: list[str] | None = None):
        return self.post(
            f"/batches/{batch_id}/cases/{case_ref}/decision",
            {"action": action, "evidence_ids": evidence or []},
        )

    def resolve_sample(self, batch_id: str) -> None:
        for case_ref, evidence in EXPECTED_VERIFIABLE.items():
            assert self.decide(batch_id, case_ref, "verify", evidence).status_code == 303
        assert self.decide(batch_id, "EXC-105", "leave_open").status_code == 303
        assert self.decide(batch_id, "EXC-106", "reject").status_code == 303

    def close(self, batch_id: str):
        return self.post(f"/batches/{batch_id}/close")


@pytest.fixture
def fake_stripe() -> FakeStripe:
    return FakeStripe()


@pytest.fixture
def settings(database_url: str) -> Settings:
    return make_settings(database_url)


@pytest.fixture
def openai_stub() -> SimpleNamespace:
    """Replace `.client` to control what the AI factory returns."""
    return SimpleNamespace(client=None)


@pytest.fixture
def app(settings: Settings, fake_stripe: FakeStripe, openai_stub: SimpleNamespace):
    return create_app(settings, stripe_factory=lambda _: fake_stripe, openai_factory=lambda _: openai_stub.client)


@pytest.fixture
def desk(app):
    with TestClient(app, follow_redirects=False) as client:
        helper = Desk(client)
        assert helper.login().status_code == 303
        yield helper


@pytest.fixture
def new_desk(app):
    """Factory for extra, independent browser sessions."""
    clients: list[TestClient] = []

    def make() -> Desk:
        client = TestClient(app, follow_redirects=False)
        client.__enter__()
        clients.append(client)
        helper = Desk(client)
        assert helper.login().status_code == 303
        return helper

    yield make
    for client in clients:
        client.__exit__(None, None, None)
