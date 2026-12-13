"""Sandbox setup helpers for Exception Desk.

Usage (reads STRIPE_SECRET_KEY from the environment or .env):
    python -m scripts.stripe_setup customer          # create or reuse the fictional U.S. customer
    python -m scripts.stripe_setup check             # confirm key, customer, and webhook settings
    python -m scripts.stripe_setup webhook URL       # create an invoice.paid endpoint, print its secret

Only sandbox keys (sk_test_/rk_test_) are accepted.
"""

from __future__ import annotations

import argparse
import sys

import stripe

from app.review import load_fixture
from app.settings import LIVE_KEY_PREFIXES, SANDBOX_KEY_PREFIXES, get_settings

CUSTOMER_EMAIL = "ap@juniper-and-oak.example"
CUSTOMER_ADDRESS = {
    "line1": "418 NW Ninth Avenue, Suite 210",
    "city": "Portland",
    "state": "OR",
    "postal_code": "97209",
    "country": "US",
}


def client() -> stripe.StripeClient:
    settings = get_settings()
    key = settings.stripe_secret_key
    if not key:
        sys.exit("STRIPE_SECRET_KEY is not set (add it to .env).")
    if key.startswith(LIVE_KEY_PREFIXES) or not key.startswith(SANDBOX_KEY_PREFIXES):
        sys.exit("Refusing to continue: use a Stripe sandbox key (sk_test_…).")
    if settings.ssl_cert_file:
        stripe.ca_bundle_path = settings.ssl_cert_file
    return stripe.StripeClient(key, http_client=stripe.new_default_http_client(timeout=30))


def create_customer(_: argparse.Namespace) -> None:
    api = client()
    business = load_fixture().business
    existing = api.v1.customers.list(params={"email": CUSTOMER_EMAIL, "limit": 10}).data
    if existing:
        customer = existing[0]
        print(f"Reusing sandbox customer {customer.id} ({customer.name}).")
    else:
        customer = api.v1.customers.create(
            params={
                "name": business["name"],
                "email": CUSTOMER_EMAIL,
                "address": CUSTOMER_ADDRESS,
                "description": "Fictional U.S. client for the Exception Desk sandbox demo",
                "metadata": {"app": "exception-desk", "synthetic": "true"},
            }
        )
        print(f"Created sandbox customer {customer.id} ({customer.name}).")
    print(f"\nSet this in .env and on Render:\nSTRIPE_CUSTOMER_ID={customer.id}")


def check(_: argparse.Namespace) -> None:
    settings = get_settings()
    api = client()
    problems = []
    if not settings.stripe_customer_id.startswith("cus_"):
        problems.append("STRIPE_CUSTOMER_ID is not set.")
    else:
        customer = api.v1.customers.retrieve(settings.stripe_customer_id).to_dict()
        if customer.get("deleted"):
            problems.append(f"Customer {settings.stripe_customer_id} is deleted.")
        else:
            print(f"Customer: {customer['id']} · {customer.get('name')} · {customer.get('email')}")
            if not customer.get("email"):
                problems.append("Customer needs an email for send_invoice invoices.")
            if (customer.get("address") or {}).get("country") != "US":
                problems.append("Customer needs a U.S. billing address.")
            if customer.get("balance"):
                problems.append(f"Customer balance is {customer['balance']}; use a customer with zero balance.")
            if customer.get("discount"):
                problems.append("Customer has a default discount; remove it for the $4 demo.")
    if not settings.stripe_webhook_secret.startswith("whsec_"):
        problems.append("STRIPE_WEBHOOK_SECRET is not set (payments stay disabled).")
    if problems:
        print("\nNeeds attention:\n- " + "\n- ".join(problems))
        sys.exit(1)
    print("Stripe sandbox configuration looks good.")


def create_webhook(args: argparse.Namespace) -> None:
    url = args.url.rstrip("/")
    if not url.startswith("https://") or not url.endswith("/webhooks/stripe"):
        sys.exit("Use the public HTTPS URL ending in /webhooks/stripe.")
    api = client()
    for endpoint in api.v1.webhook_endpoints.list(params={"limit": 100}).auto_paging_iter():
        if endpoint.url == url:
            if not args.replace:
                sys.exit(
                    f"Endpoint {endpoint.id} already exists for {url}. Its secret is only shown at creation; "
                    "copy it from Workbench or rerun with --replace."
                )
            api.v1.webhook_endpoints.delete(endpoint.id)
            print(f"Deleted existing endpoint {endpoint.id}.")
    endpoint = api.v1.webhook_endpoints.create(
        params={
            "url": url,
            "enabled_events": ["invoice.paid"],
            "description": "Exception Desk hosted demo",
        }
    )
    print(f"Created endpoint {endpoint.id} for {url} (invoice.paid).")
    print(f"\nSet this on Render, then redeploy:\nSTRIPE_WEBHOOK_SECRET={endpoint.secret}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("customer", help="create or reuse the sandbox customer").set_defaults(func=create_customer)
    sub.add_parser("check", help="check sandbox key, customer, and webhook secret").set_defaults(func=check)
    webhook = sub.add_parser("webhook", help="create an invoice.paid endpoint for a public URL")
    webhook.add_argument("url")
    webhook.add_argument("--replace", action="store_true", help="delete an existing endpoint with this URL first")
    webhook.set_defaults(func=create_webhook)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
