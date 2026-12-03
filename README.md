# AI Receptionist

Answers a business's phone (through Vapi) and chat (web and WhatsApp). It books, reschedules and cancels
appointments against rules enforced in code, confirms by SMS, hands over to a human when needed, makes
reminder and recall calls, and shows the business and the operator what happened on every call.

```
Caller ──phone──> Vapi (speech, turn-taking, transfer) ──signed webhooks──┐
Web chat / WhatsApp / Streamlit chat ──> LangGraph agent (in-process) ────┤
                                                                          ▼
                                   Booking service (FastAPI, this repo)
                availability · book · reschedule · cancel · queue · messages · outbound calls
                rules engine · confirmation and ownership checks · idempotency · tenant scoping
                         │                 │                    │               │
                     Postgres        Calendar adapter     SMS / email      CRM adapter
               (source of truth,     (Google, per-business  (Twilio, SMTP)  (webhook, HubSpot)
                overlap constraint)   OAuth)
                         ▲
              Streamlit UI (ui/) ── portal API ──┘
```

* `src/booking_service/`: the service: tools, Vapi webhooks, chat, portal and admin API, dashboard, jobs.
* `src/appointment_agent/`: the LangGraph text agent. It uses the same tools and prompt as voice.
* `ui/`: the **Streamlit front end** (customer chat, business pages, operator pages).
* `tenants/*.yaml`: one file per business. It seeds the database, which you can then edit in the UI or the admin API.

## Run it (Docker, recommended)

```sh
cp .env.example .env        # set POSTGRES_PASSWORD, ADMIN_API_KEY, VAPI_SECRET, CREDENTIALS_KEY, GOOGLE_API_KEY
docker compose up -d --build
```

| What | Where | Sign-in |
|---|---|---|
| **Streamlit app** (start here) | http://localhost:8501 | Chat is open; staff sign in with `admin` + `ADMIN_API_KEY`, or a business id + its owner password |
| API docs | http://localhost:8000/docs | Endpoints need `X-Admin-Key` or `X-API-Key` |
| Embeddable web chat | http://localhost:8000/chat/demo-dental | none |
| Lightweight dashboard | http://localhost:8000/dashboard | same as the Streamlit app |

### The Streamlit app

| Page | Who | What |
|---|---|---|
| Chat with the assistant | everyone | Talk to a business's assistant as a customer would (book, move, cancel, questions) |
| Overview | owner, operator | Calls, chats, bookings, booking-completion rate, no-shows, daily activity charts, call outcomes, this month's usage |
| Appointments | owner, operator | Search; book for a customer (with live free slots); move, cancel, mark completed or no-show |
| Calls and chats | owner, operator | Every conversation: outcome, actions taken, transcript, cost, response time |
| Messages and texts | owner, operator | Messages and callback requests for the team; every text and email sent |
| Walk-ins and waiting list | owner, operator | Walk-in queue (add, served, left) and the waiting list |
| Customers | owner, operator | Customers, language, verified number, opt-outs; GDPR erasure (operator) |
| Settings | owner (read-only), operator | Business details, hours, services, FAQs, rules, languages; full YAML for everything else |
| All businesses | operator | Usage, cost per minute, latency, alerts, billing with CSV, add a business, owner passwords, API keys, Google Calendar link, CRM credentials, jobs |

Without Twilio, SMTP or Vapi keys, texts, emails and outbound calls are **simulated**: they are stored
and shown in the app, but nothing is sent. With `APP_ENV=production` the app refuses to start if it is
unsafe (default passwords, SQLite, missing secrets, non-https URL).

## Run it without Docker

```sh
uv venv && uv pip install -e ".[dev]"      # includes the Streamlit UI dependencies
cp .env.example .env                       # SQLite is used when DATABASE_URL is unset
.venv/Scripts/uvicorn booking_service.app:app --reload      # API on :8000 (Windows; .venv/bin elsewhere)
.venv/Scripts/streamlit run ui/app.py                       # UI on :8501, BACKEND_URL defaults to :8000
```

## Try a phone call without a phone

```sh
python scripts/simulate_call.py --flow all         # assistant-request, tool calls, end-of-call report
```

## Connect a real phone number (Vapi)

1. Expose the API over HTTPS: `docker compose --profile prod up -d` with `API_DOMAIN` and `UI_DOMAIN`
   set, or for testing `docker compose --profile tunnel up -d`.
2. Set `PUBLIC_BASE_URL`, `VAPI_SECRET` and `VAPI_API_KEY` in `.env`, then run `docker compose up -d app`.
3. Set the business's `phone_number` (Settings → Advanced) to the Vapi number.
4. Run `python scripts/provision_vapi.py demo-dental --phone-number-id <id> --apply`. This sets the
   server URL, the secret and the fallback to the business line.
5. For outbound calls, set `outbound.enabled: true` and `outbound.phone_number_id`.

## Tests

```sh
pytest                                   # 198 tests on SQLite (incl. 49 conversation scenarios and the UI)
TEST_DB=postgres pytest                  # the same on Postgres (TEST_POSTGRES_URL or .env.test)
pytest --cov=booking_service             # coverage (about 90%)
RUN_LIVE_TESTS=1 pytest tests/live       # real-model checks (uses AGENT_MODEL and its key)
ruff check src tests scripts ui && mypy src ui
```

## Tenant API

Any client can call the tools with a tenant API key. The tenant always comes from the key, never from
the request body:

```sh
curl -X POST localhost:8000/admin/tenants/demo-dental/api-keys -H "X-Admin-Key: $ADMIN_API_KEY"
curl -X POST localhost:8000/api/v1/tools/check_availability -H "X-API-Key: rk_..." \
     -H "Content-Type: application/json" -d '{"service":"check-up","date":"2026-12-08"}'
```

Optional request signing: rotate a secret with `POST /admin/tenants/{id}/signing-secret`. Every
request then needs `X-Timestamp` and an `X-Signature` header holding a hex HMAC-SHA256 of
`"<timestamp>.<raw body>"`.
