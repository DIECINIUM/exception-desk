# Exception Desk · Build to showcase

**Target:** A fresh demo that a judge can open in a private browser window, run with synthetic data, and pay through the Stripe sandbox. Budget about **3 hours** with GitHub, Render, Stripe sandbox, and OpenAI project access already available. Keep a buffer for first-time account setup and deploys. Follow the commands and configuration in [README.md](README.md).

## The story and the scope

An Indian bookkeeping firm serves a U.S. small business. Unmatched refunds, missing receipts, and duplicate entries slow down month-end. Exception Desk suggests resolutions with evidence, asks a bookkeeper to verify them, and gives the client an invoice for completed work. The client can see how the number of resolved cases maps to the charge.

Build one review screen, one fictional business, one USD rate, one Stripe invoice per batch, and one signed webhook. Use built-in synthetic fixtures and a **Replay sample import** action. A live bank connector, document OCR, customer accounts, automated monthly billing, and volume tiers are later work. The submission version uses usage-priced batch invoicing, with the approved count computed by the app. The official prompt’s native metering, tiers, and recurring invoices are a separate follow-up. [Organizer’s bookkeeping prompt](https://www.commudle.com/communities/the-product-folks/p/make-it-count-50-more-problems-to-build)

## Timeline

| Elapsed time | Build | Checkpoint |
| --- | --- | --- |
| 0:00–0:25 | Create the fresh repo, app scaffold, database migration, health endpoint, and synthetic fixtures. | Local app loads and displays six cases. |
| 0:25–1:15 | Save review decisions, lock the billable items, implement Stripe invoicing and the signed webhook. | Pay the app-created $4 sandbox invoice locally and see **Paid**. |
| 1:15–1:55 | Add live AI suggestions, the evidence view, and the replay demonstration. | Four supported cases can be resolved from evidence. Replaying input keeps the same count. |
| 1:55–2:40 | Deploy app and Postgres, configure the deployed signing secret, and test via the public URL. | A fresh public run goes from **Awaiting payment** to **Paid**. |
| 2:40–3:00 | Rehearse, capture a fallback recording, complete submission materials, and confirm links. | A teammate can open the app and repeat the demo with the README. |

If the timeline slips, keep the built-in fixtures and focus on deployed payment confirmation before adding polish. Keep the reviewer workflow usable if the AI call fails and show which mode you’re using.

## 1. Scaffold and seed

Create these files first. Names match the commands in the README.

```text
app/
  main.py              # App, page routes, and health endpoint
  settings.py          # Environment, validation, and shared DB URL
  db.py                # Sessions and database models
  review.py            # Fixture import, review decisions, and AI suggestions
  billing.py           # Stripe invoice creation and webhook handling
  templates/           # Review and payment status page
  static/              # Styles and small browser scripts
fixtures/
  demo.json            # Synthetic bank rows, ledger entries, and receipt evidence
alembic/               # Versioned database migrations
alembic.ini
compose.yaml           # Local PostgreSQL db service, bound to 127.0.0.1:5433
requirements.txt
.python-version         # Python 3.12, with one tested patch version
.env.example
.gitignore
README.md
ROADMAP.md
```

Use FastAPI, Uvicorn, Jinja2, SQLAlchemy, `psycopg[binary]`, Alembic, Pydantic Settings, the Stripe and OpenAI SDKs, `python-multipart` for HTML forms, and `itsdangerous` for signed session cookies. Pin the versions that pass the local smoke test. Read `.env` locally with process environment variables taking precedence. Use the same database configuration in Alembic and the app. Reject live Stripe keys and keep all payment actions disabled until sandbox configuration and a signing secret are present. Health checks should verify app and database readiness independently of Stripe and OpenAI.

Use four tables:

- `batches` — session owner, state, stable fixture version, creation time.
- `exceptions` — batch ID, stable source fingerprint, type, evidence IDs, decision, and verification time. Enforce uniqueness on `(batch_id, source_fingerprint)` so an import replay leaves decisions intact. After a batch closes, replay reports the existing cases without modifying them.
- `invoices` — unique batch ID, unique Stripe invoice ID, Stripe customer ID, frozen case IDs, unit rate, billing amount in integer cents, currency, hosted URL, and status.
- `stripe_events` — unique Stripe event ID and processing timestamp. Store minimal metadata for troubleshooting.

Seed six cases with stable identifiers:

| Case | Evidence and review outcome |
| --- | --- |
| Duplicate SaaS booking | Two ledger entries share the same source transaction. Verify and resolve. |
| Duplicate supplier charge entry | A repeated import produced a second entry for the same source payment. Verify and resolve. |
| Missing receipt | A receipt candidate in the fixture matches the merchant, amount, and date. Link it and resolve. |
| Unmatched refund | A refund reference ties the credit to the original charge. Link it and resolve. |
| Missing receipt with no evidence | No supporting receipt appears in the fixture. Leave open. |
| Suspected duplicate with different references | Two same-amount purchases are distinct. Reject the match. |

## 2. Ship the review and payment loop

1. **Access and review.** Serve `/` with a private demo code prompt. After the code is accepted, use a signed, HttpOnly session cookie (`SameSite=Lax`, Secure on Render). Scope each batch and mutation to that session. Use CSRF protection on browser write actions. The Stripe webhook has its own signature verification. Show the original evidence beside **Verify resolution**, **Reject**, and **Leave open**. Require evidence that belongs to the case before it can be verified. Repeated approvals should return the same decision.
2. **Freeze the invoice.** On **Close batch**, acquire a database lock on the batch. Require at least one verified case. Freeze the case IDs, billing rate, and amount, then create one local billing record under a unique batch constraint. The rate is 100 cents per case. Commit the snapshot before calling Stripe and keep it immutable even if an API call fails. Duplicate requests reuse that record. Keep a short-lived processing claim so concurrent requests can return an in-progress status while the first request completes.
3. **Create and link the Stripe invoice.** Use the dedicated sandbox customer. Create a draft invoice with `collection_method=send_invoice`, `days_until_due=7`, `auto_advance=false`, card payments, and pending invoice items excluded. Attach the batch ID as metadata. Save the Stripe invoice ID before publishing a payment link. Add a line item to that exact draft for the frozen amount with description `Bookkeeping exception review — 4 verified resolutions × $1.00` for the sample batch. Finalize and store `hosted_invoice_url`. Expose it as **Pay test invoice**. Use the hosted link as the demo handoff. [Stripe Invoicing quickstart](https://docs.stripe.com/invoicing/integration/quickstart) · [Create invoice items](https://docs.stripe.com/api/invoiceitems/create)
4. **Make retries safe.** Use distinct, stable Stripe idempotency keys for draft, line item, and finalization operations. Persist the provider IDs at each completed step and use the existing invoice when retrying. If a previous result is uncertain and the idempotency window may have expired, show a recoverable error and reconcile the existing Stripe records before issuing another invoice. A failed operation shows a retry action with the original total. [Stripe idempotent requests](https://docs.stripe.com/api/idempotent_requests)
5. **Confirm payment from Stripe.** At `POST /webhooks/stripe`, verify `Stripe-Signature` against the raw body using the endpoint’s signing secret. Process a sandbox `invoice.paid` only when Stripe’s invoice ID, customer, currency, paid status, and amount match the stored invoice. Record the event ID and set **Paid** in one database transaction. Signed unrelated or duplicate events return success without a state change. A database error returns a retryable failure. Payment status on the dashboard comes from the database. [Stripe webhook guide](https://docs.stripe.com/webhooks) · [Invoice state transitions](https://docs.stripe.com/invoicing/integration/workflow-transitions)

## 3. Add the AI suggestions

- Use one bounded OpenAI Responses API call per batch. Send only the synthetic case, transaction, and evidence records. Ask for structured results with `case_id`, `suggested_evidence_ids`, a short explanation, and a disposition such as `possible_match` or `needs_review`. Validate all IDs against the supplied case and evidence. Display source records alongside the explanation. [OpenAI Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs)
- Save successful results per fixture version and batch. Give the request a timeout, limit retries, and handle unavailable, incomplete, or invalid responses. Provide **Manual review** with the same evidence when the model is unavailable. Label previously generated output **Saved suggestions**.
- Keep review decisions and all Stripe calls in ordinary server code. A suggested match adds **$0** until a reviewer verifies it. An unresolved, rejected, or replayed case adds **$0**.

## 4. Release checks

Use the [README deployment steps](README.md#deploy-to-render). Run these checks locally and repeat the payment and persistence checks against the hosted service.

- [ ] Loading the sample shows six cases and $0 due. Only the four evidence-backed resolutions can make the sample total $4.
- [ ] Replaying the fixture and repeating a resolution preserve the existing IDs and billing count.
- [ ] Closing with zero resolutions creates no invoice. Repeating **Close batch** (including two quick clicks) returns one invoice ID and one $4 line item.
- [ ] A failed or abandoned card payment leaves the app **Awaiting payment**. On a fresh run, the Stripe test card pays the correct USD invoice and the app displays **Paid** after the matching signed event. [Stripe success and decline test cards](https://docs.stripe.com/testing)
- [ ] Resending the paid event produces one durable payment transition. An unsigned request is rejected, and a valid event for an unrelated invoice cannot update a batch.
- [ ] Reloading and restarting the hosted service preserve the paid state. A second browser session can start a separate batch and cannot change the first session’s batch.
- [ ] A model outage leaves the review page usable and clearly labeled. Test one actual model run before claiming live AI in the submission.
- [ ] The public HTTPS URL loads in a private browser window. Judges can get the demo passcode privately. The repository and recording contain synthetic data and placeholders for secrets only.

## 5. Showcase and submit

**Opening line**

> An Indian bookkeeping firm uses Exception Desk to resolve messy close issues for a U.S. small business. The customer pays once for each resolution the bookkeeper can verify.

**Two-minute walkthrough**

| Time | Show |
| --- | --- |
| 0:00–0:25 | Open a fresh batch. Point to the six exceptions and describe the fictional buyer. |
| 0:25–0:55 | Show how AI linked one refund to the original payment. Verify four cases and point out the case that stays open and the false duplicate you rejected. |
| 0:55–1:25 | Close the batch, show the $4 breakdown, and pay the hosted test invoice. |
| 1:25–1:50 | Return to the app, show **Paid**, replay the same input, and show the same count and invoice ID. |
| 1:50–2:00 | Explain the illustrative $1 rate and why a client can check what they’re paying for. |

Have the app and hosted invoice flow rehearsed. Keep a pre-verified paid batch and a short recording as fallbacks if connectivity is poor. Record the hosted run once before the showcase. Use the portal deadline and instructions communicated to your team. [Organizer submission checklist](https://www.commudle.com/communities/the-product-folks/events/make-it-count-stripe-x-the-product-folks-bengaluru)

### One-page write-up template

Fill in the links and confirmed results after the hosted run.

**Exception Desk · Usage-Based track**

U.S. small businesses outsource bookkeeping but still spend time chasing missing receipts, duplicate entries, and unmatched refunds. Exception Desk gives an Indian bookkeeping team a single place to review those exceptions and show clients the evidence behind each resolution.

AI proposes links to source records. A human verifies the resolution and the application records that decision once. At the illustrative rate of $1 per issue, the sample has four billable resolutions for a total of $4. The remaining cases are excluded. The client pays through a Stripe-hosted sandbox invoice and Stripe’s signed event updates the dashboard. Replaying the same sample preserves the invoice total.

- **Working prototype** — `[public HTTPS URL]`
- **Public source repository** — `[GitHub URL]`
- **Demo video** — `[optional recording URL]`
- **Verified hosted result** — `[date and outcome of the fresh sandbox run]`

### If there is time after the rehearsal

Add native Stripe usage metering as the next billing mode. Emit a single usage event per verified resolution, then test a metered billing period that produces an invoice in the sandbox. Keep this as a separate mode so the same cases are billed once. Add tiers after the count and invoice agree. This gives more Stripe depth while preserving the rehearsed batch path. [Stripe usage recording](https://docs.stripe.com/billing/subscriptions/usage-based/recording-usage) · [Stripe Billing simulations](https://docs.stripe.com/billing/testing)
