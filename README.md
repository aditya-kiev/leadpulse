# LeadPulse

[![Backend](https://github.com/aditya-kiev/leadpulse/actions/workflows/ci.yml/badge.svg)](https://github.com/aditya-kiev/leadpulse/actions/workflows/ci.yml)

LeadPulse supports a supervised 30-day callback-intake pilot. A visitor consents to email follow-up on a hosted form. The service stores the request in Postgres and attempts to alert an organization administrator. A named staff member checks the queue and replies. Multiple organizations share the application with tenant-scoped records. AI chat is beta and requires separate evaluation.

```mermaid
flowchart LR
  Site[Client link] --> Form[Hosted intake]
  Form --> API[FastAPI]
  API --> DB[(Postgres)]
  API --> Alert[Resend]
  Staff[Organization admin] --> API
  API --> Redis[(Redis)]
  Chat[Optional beta chat] --> API
  Chat --> Gemini
  Redis --> Worker[CRM retry worker]
  Worker --> CRM[Optional CRM]
```

## Quick start

Use Python 3.12, a fresh Postgres 16 database and an isolated Redis 7 instance. Clone this repository and enter its directory. Activate a new virtual environment. Set DATABASE_URL to your asyncpg DSN using the postgresql+asyncpg scheme and REDIS_URL to the Redis DSN through the process environment. Never reuse a client database for tests. For a disposable local development checkout without an existing .env file, run these commands from the root.

```sh
python -m pip install -r requirements.txt
python -c "import secrets; f=open('.env','x'); f.writelines(k+'='+secrets.token_urlsafe(48)+chr(10) for k in ('API_KEY','JWT_SECRET_KEY','DEMO_TOKEN_SECRET','CRM_ENCRYPTION_KEY')); f.close()"
python -m alembic upgrade head
python -m alembic check
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
```

Open /health and run `python -m app.services.crm_worker` in a second shell with the same environment. Development uses legacy authentication unless configured. Keep it local and synthetic. For tests set TEST_DATABASE_URL to the disposable DATABASE_URL and run `python -m pytest -q`. The Compose stack has its own database and Redis, a single migration service and a worker. The host quick start uses your existing disposable services.

## Integration status

| Integration | Status | Evidence and limits |
|---|---|---|
| Hosted intake and staff CSV | Verified locally | Real Postgres and Redis tests cover replay and tenant isolation |
| Resend | Beta | Simulated acceptance and failure tests. Inbox receipt unverified |
| Follow Up Boss and kvCORE | Beta | Synthetic contract fixtures only. Live acceptance unverified |
| Signed HTTPS webhook | Beta | Requires a URL, signing secret, 2xx and remote record ID |
| AMS360 | Unsupported | SOAP/WCF and a Vertafore WSAPI partner agreement are required |
| Calendar reservations | Unsupported in pilot | Request-only flow |
| Gemini | Beta | Live evaluation pending. Free tier for synthetic demos only. Real leads require a paid project |

## What we do NOT promise

No guaranteed delivery, response times, appointment confirmations, automatic sales qualification, conversion lift, unrestricted capacity, legal compliance or live CRM acceptance. Staff must reconcile failures. A provider acceptance is separate from a human reply. Chat scores reflect configured rules and have no demonstrated revenue correlation.

See the [demo](DEMO.md), [operations](docs/RUNBOOK.md), [data handling](docs/COMPLIANCE.md), [costs](docs/LLM_COSTS.md), [evaluation rubric](docs/eval/RUBRIC.md) and [restore procedure](docs/backup-restore.md).
