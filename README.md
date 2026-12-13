# Exception Desk

Exception Desk helps an Indian bookkeeping firm close the messy parts of month-end for a U.S. small business. AI suggests how to match duplicate transactions, receipts, and refunds. A bookkeeper reviews the underlying evidence. The client pays **$1 per verified resolution** on a Stripe-hosted invoice. The rate is illustrative for the sandbox demo.

**Implementation status:** Implemented as specified in [ROADMAP.md](ROADMAP.md), with an automated test suite for the release checks (`tests/`), a Render Blueprint (`render.yaml`), and a sandbox setup helper (`scripts/stripe_setup.py`).

## What the demo does

1. Load six synthetic bookkeeping exceptions for one fictional customer.
2. Run an AI review and inspect the suggested matches beside their evidence.
3. Confirm four supported resolutions. Leave one issue open and reject one false match.
4. Close the batch. The server locks the approved decisions, creates one **$4 USD** Stripe sandbox invoice, and shows **Awaiting payment**.
5. Pay on Stripe’s hosted page with a test card. A signed Stripe event updates the batch to **Paid**.
6. Reopen the batch and replay its input. The same four resolutions and the same invoice remain visible.

The batch page guides each step: a four-step progress bar, a **What to do now** panel with the one action that matters next, highlighted references that link the records, and a **What happened** log of the AI call, the Stripe invoice, and the signed webhook.

**Stack:** Python 3.12, FastAPI, server-rendered HTML with Jinja2, PostgreSQL, Alembic, the OpenAI Responses API (or Gemini through its OpenAI-compatible endpoint), and Stripe Invoicing. Deploy the app and database on Render. [OpenAI quickstart](https://developers.openai.com/api/docs/quickstart) · [Stripe Invoicing quickstart](https://docs.stripe.com/invoicing/integration/quickstart) · [Render FastAPI guide](https://render.com/docs/deploy-fastapi)

## Before you start

- Install Python 3.12, Git, Docker with Compose, and the [Stripe CLI](https://docs.stripe.com/stripe-cli) for local webhook testing.
- Select your Stripe sandbox. Copy its `sk_test_…` secret into the server environment. Stripe serves the payment form, so this app has no publishable-key setting.
- In that sandbox, create a dedicated customer for the fictional U.S. business with a synthetic U.S. billing address and email (`send_invoice` invoices need one). Copy its `cus_…` ID. Use a customer with zero credit balance and no default discounts or taxes for the $4 demo. Shortcut: with `STRIPE_SECRET_KEY` in `.env`, `python -m scripts.stripe_setup customer` creates or reuses one, and `python -m scripts.stripe_setup check` verifies the setup. [Stripe India international payments](https://docs.stripe.com/india-accept-international-payments)
- For live model suggestions, create an [OpenAI project API key](https://platform.openai.com/api-keys) and confirm that its project can call the model below. A Gemini API key works too: the app then makes the same single structured-output call through Gemini's OpenAI-compatible endpoint. OpenAI API usage has separate billing. A labeled **Manual review** mode keeps the rest of the demo usable if API access is unavailable. [OpenAI setup](https://developers.openai.com/api/docs/quickstart) · [Model reference](https://developers.openai.com/api/docs/models/gpt-5.4-mini)
- Have GitHub and Render access ready. For the Make it Count entry, use a fresh standalone repository unless the organizers expressly approve reusing Expensea. Confirm the submission cutoff in your organizer portal. [Official rules, §4](https://www.theproductfolks.com/make-it-count-terms-and-conditions)

## Configure and run locally

From the implemented repository root on macOS or Linux:

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
docker compose up -d db
```

Fill in `.env` using the settings below. The local database URL assumes the `db` service in `compose.yaml` binds Postgres to `127.0.0.1:5433`. Generate a session secret with `python -c 'import secrets; print(secrets.token_urlsafe(32))'`.

| Setting | Local value or source | Deployment value or source |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+psycopg://exception_desk:local_demo@127.0.0.1:5433/exception_desk` | Render Postgres internal URL; the app normalizes `postgresql://` for the psycopg driver |
| `STRIPE_SECRET_KEY` | Sandbox `sk_test_…` | Secret key from the same sandbox |
| `STRIPE_CUSTOMER_ID` | Sandbox `cus_…` for the fictional client | Customer ID from the same sandbox |
| `STRIPE_WEBHOOK_SECRET` | `whsec_…` from the local Stripe CLI listener | `whsec_…` from the deployed endpoint in Stripe Workbench |
| `OPENAI_API_KEY` | OpenAI project key for live suggestions | OpenAI project key for live suggestions |
| `OPENAI_MODEL` | `gpt-5.4-mini`, or an available model with Structured Outputs | Same |
| `GEMINI_API_KEY` | Alternative to OpenAI: Gemini API key from Google AI Studio | Same |
| `GEMINI_MODEL` | `gemini-flash-lite-latest` (answers the six cases in about 3 seconds), or another Gemini model with JSON-schema output | Same |
| `AI_PROVIDER` | `auto` (OpenAI if its key is set, otherwise Gemini), `openai`, or `gemini` | Same |
| `DEMO_ACCESS_CODE` | Passcode for opening a demo review session | Strong private passcode to share with judges |
| `SHOW_DEMO_PASSCODE` | `true` prints the passcode, prefilled, on the sign-in page | `true` in `render.yaml`, so judges need only the URL; `false` to share it privately |
| `SESSION_SECRET` | Random value for signing session cookies | Separate random value |
| `COOKIE_SECURE` | `false` for localhost HTTP | `true` for hosted HTTPS |
| `SSL_CERT_FILE` | Optional: PEM bundle for a TLS-inspecting corporate proxy, applied to Stripe and OpenAI calls | Leave unset |

Commit `.env.example` with placeholders only. Keep `.env`, API keys, the database URL, and the judge passcode out of the public repository.

In a second terminal, authenticate Stripe CLI against the same sandbox, then start forwarding:

```sh
stripe login
stripe listen --events invoice.paid --forward-to http://localhost:8000/webhooks/stripe
```

If the browser login selects a different Stripe environment, authenticate the CLI with your sandbox key using `stripe login --interactive` or a securely set `STRIPE_API_KEY`. Copy the listener’s signing secret into the local `.env`. Keep the listener running. [Stripe CLI authentication](https://docs.stripe.com/cli#using-stripe-api-keys) · [Webhook forwarding](https://docs.stripe.com/cli/listen)

```sh
alembic upgrade head
uvicorn app.main:app --reload --port 8000
```

Open `http://localhost:8000/`. Check `http://localhost:8000/healthz` for HTTP 200 and a working database connection. Start a fresh batch, approve four cases, and pay the app-created hosted invoice with `4242 4242 4242 4242`, any future expiry, and any three-digit CVC. Return to the app and verify **Paid**. [Stripe test cards](https://docs.stripe.com/testing)

### Run the release checks

The suite covers ROADMAP section 4 against the compose database (it creates an `exception_desk_test` database) with fake Stripe and OpenAI clients and real webhook signatures:

```sh
python -m pip install -r requirements-dev.txt
pytest
```

## Deploy to Render

1. Push the implemented app to the submission repository. Confirm it contains the migrations, fixtures, dependency file, and `.env.example`.
2. Create a Render Postgres database and a Python Web Service in the same region. Connect the Web Service to the repository. Set Python 3.12 using the checked-in `.python-version` and use the database’s **Internal Database URL** for `DATABASE_URL`. Shortcut: **New → Blueprint** with this repository applies `render.yaml`, which creates both in one region, wires `DATABASE_URL`, generates `SESSION_SECRET`, sets the commands and health check below, and prompts for the remaining secrets.
3. Set the remaining hosted variables from the table in the service’s **Environment** settings. The first deploy can leave `STRIPE_WEBHOOK_SECRET` empty. The app should serve its health page while payment actions remain disabled until the signing secret is configured.
4. Set the health check path to `/healthz` and use these commands for the single-instance demo:

   ```sh
   # Build command
   python -m pip install -r requirements.txt

   # Start command
   alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port "$PORT"
   ```

5. Once the public HTTPS URL is reachable, switch to the same **Stripe sandbox** and open Workbench → Webhooks. Add an event destination for **Your account**, choose snapshot events, select `invoice.paid`, and set the endpoint to `https://<your-service>.onrender.com/webhooks/stripe`. Alternatively, run `python -m scripts.stripe_setup webhook https://<your-service>.onrender.com/webhooks/stripe` locally; it creates the same snapshot endpoint and prints its signing secret.
6. Copy that endpoint’s signing secret into Render as `STRIPE_WEBHOOK_SECRET`. Save and redeploy. Hosted and local listeners have separate signing secrets.
7. Test the published URL in a private browser window. With a fresh batch, pay a real sandbox invoice through the hosted page and check for both a successful webhook delivery in Workbench and **Paid** in the app. Refresh the app to verify the state persists. Share the URL. With `SHOW_DEMO_PASSCODE=true` the sign-in page shows the passcode; otherwise provide it through the approved private submission channel.

[Render Postgres](https://render.com/docs/postgresql-creating-connecting) · [Render environment settings](https://render.com/docs/configure-environment-variables) · [Render health checks](https://render.com/docs/health-checks) · [Stripe webhooks](https://docs.stripe.com/webhooks)

## Troubleshooting

| Symptom | Check |
| --- | --- |
| The service fails to start | Check the Render logs, Python version, and Alembic output. Verify the database URL and that the app binds to `$PORT`. |
| Customer is missing or Stripe rejects the key | Both identifiers must come from the same sandbox. Confirm the deployment uses `sk_test_…`. |
| Invoice has no card payment option | Confirm it is finalized, card payments are enabled, and the synthetic customer has a valid U.S. billing address. |
| Webhook returns 400 | Check the endpoint-specific `whsec_…`, the `Stripe-Signature` header, and signature verification against the raw request body. |
| Stripe shows paid but the app stays pending | Inspect the `invoice.paid` delivery and app logs for the invoice ID. Confirm the stored invoice ID, currency, and expected amount match the event. Resend the same event after fixing the cause. |
| AI suggestions are unavailable | Check the OpenAI or Gemini key, project access, and model settings. Gemini returns HTTP 503 while a model is overloaded; retry or pick another model. The demo can continue in labeled **Manual review** using the original evidence. |
| The first request is slow | If using a free Render service, open the app before presenting and check that the database remains available for judging. [Free service limits](https://render.com/docs/free) |

## Showcase

See [ROADMAP.md](ROADMAP.md) for the implementation order, acceptance checks, demo script, and submission write-up template. The prototype is ready to share once a fresh session completes the full sandbox payment flow using the deployed URL.
