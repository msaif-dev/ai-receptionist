# AI Receptionist

Answers a business's phone (through Vapi) and chat (web and WhatsApp). It books, reschedules and cancels
appointments against rules enforced in code, confirms by SMS, hands over to a human when needed, and
shows the owner what happened on every call.

```
Caller ──phone──> Vapi (speech, turn-taking, transfer) ──signed webhooks──┐
Web chat / WhatsApp ──> LangGraph agent (in-process) ─────────────────────┤
                                                                          ▼
                                   Booking service (FastAPI, this repo)
                     availability · book · reschedule · cancel · lookup · messages
                       rules engine · idempotency · tenant scoping · outbox
                         │                 │                    │
                     Postgres        Calendar adapter     SMS / email adapter
               (source of truth,     (Google; optional)   (Twilio, SMTP; simulated
                overlap constraint)                        when no keys are set)
```

* `src/booking_service/`: the service: tools, Vapi webhooks, chat, admin API, dashboard, jobs.
* `src/appointment_agent/`: the LangGraph text agent. It uses the same tools and prompt as voice.
* `tenants/*.yaml`: one file per business. It seeds the database, which you can then edit through the admin API.

## Run it (Docker, recommended)

```sh
cp .env.example .env        # then set POSTGRES_PASSWORD, ADMIN_API_KEY, VAPI_SECRET, GOOGLE_API_KEY
docker compose up -d --build
curl http://localhost:8000/ready
```

| What | Where |
|---|---|
| API docs | http://localhost:8000/docs |
| Web chat (demo tenant) | http://localhost:8000/chat/demo-dental |
| Operator dashboard | http://localhost:8000/dashboard (user `admin`, password = `ADMIN_API_KEY`) |
| Owner dashboard | Set a password: `POST /admin/tenants/demo-dental/dashboard-password`, then log in as `demo-dental` |

Without Twilio or SMTP keys, texts and emails are **simulated**: they are stored and appear on the
dashboard as `simulated`, but nothing is sent. The app refuses to start with `APP_ENV=production` if it is
unsafe: default passwords, SQLite, missing secrets, or a non-https URL.

## Run it without Docker

```sh
uv venv && uv pip install -e ".[dev]"      # or: python -m venv .venv && pip install -e ".[dev]"
cp .env.example .env                       # SQLite is used when DATABASE_URL is unset
.venv/Scripts/uvicorn booking_service.app:app --reload     # Windows; use .venv/bin on macOS/Linux
```

## Try a phone call without a phone

```sh
python scripts/simulate_call.py --flow all         # assistant-request, tool calls, end-of-call report
```

This sends the same signed webhooks Vapi would send. You can then see each call, its outcome, cost and
actions on the dashboard.

## Connect a real phone number (Vapi)

1. Expose the server over HTTPS. In production, deploy behind TLS. For testing, use
   `docker compose --profile tunnel up -d` and take the `trycloudflare.com` URL from
   `docker compose logs cloudflared`.
2. Set `PUBLIC_BASE_URL` to that URL and `VAPI_SECRET` to a long random string in `.env`, then run
   `docker compose up -d app`.
3. In Vapi, buy or import a number. Set the tenant's `phone_number` to it (in YAML or through the admin API).
4. Run `python scripts/provision_vapi.py demo-dental --phone-number-id <id> --apply`. This sets the
   server URL, the secret header and the **fallback to the business line**.
5. Call the number.

## Tests

```sh
pytest                                   # 130+ tests on SQLite, about 1 minute
TEST_DB=postgres pytest                  # whole suite on Postgres (TEST_POSTGRES_URL or .env.test)
pytest --cov=booking_service             # coverage (currently about 91%)
RUN_LIVE_TESTS=1 pytest tests/live       # real-model checks (uses AGENT_MODEL and its key)
ruff check src tests scripts && mypy src
```

`tests/conversation` holds 45 scripted dialogues running through the real graph, tools and database with a
scripted model. `tests/live` checks the model's own judgment.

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

## LangGraph Studio

`langgraph.json` registers `appointment_agent`. Run `langgraph dev` and pass
`{"tenant_id": "demo-dental"}` as the configurable.
