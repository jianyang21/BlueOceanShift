# blue_ocean_shift

WhatsApp assistant for Indian merchants (kirana → large-format stores).

```
whatsapp/          Vonage webhook server            python -m whatsapp.server
orchestrator/      message → workflow classifier
workflows/
  alerts/          threshold / scheduled / advisory alerts   python -m workflows.alerts --as <phone> "<text>"
                   threshold alerts fire via Debezium -> Kafka   python -m workflows.alerts.cdc
  finance/         (to do)
  inventory/       (to do)
rbac/              shared permission gate - every workflow calls rbac.authorize() first
db/                connection.py, schema.sql, seed.py        python -m db.seed
tests/             pytest
```

## Setup

```bash
cp docker-compose.example.yml docker-compose.yml   # local copy, gitignored
cp .env.example .env                               # local copy, gitignored; fill in the keys you need
pip install -r requirements.txt
docker compose up -d --wait      # Postgres + Redis; db/schema.sql runs on first start
python -m db.seed                # dev businesses, departments, users, roles
```

Port 5432 already taken (e.g. a Postgres installed on your machine)? In `.env` set `POSTGRES_PORT=5433`
and change the port in `DATABASE_URL` to `5433`, then run `docker compose up -d --wait` again.

Schema changed? `docker compose down -v && docker compose up -d --wait && python -m db.seed` (wipes local data).

### Environment variables

All of them are in `.env.example`. Secrets are blank there; everything else has a working default.

| Variable | Needed for | What it is |
| --- | --- | --- |
| `DATABASE_URL` | everything | Postgres connection string; matches `docker-compose.example.yml` |
| `REDIS_URL` | everything | Redis for the RBAC cache (default `redis://localhost:6379/0`) |
| `POSTGRES_PORT` | docker compose | Host port for the Postgres container (default 5432) |
| `RBAC_CACHE_TTL` | optional | Seconds a user's roles stay cached in Redis (default 600) |
| `GROQ_API_KEY` | alerts, `llm` tests | Groq key for alert extraction |
| `GROQ_MODEL` | optional | Groq model (default `openai/gpt-oss-120b`) |
| `JEV_API_KEY` | webhook server | OpenRouter key for the orchestrator classifier |
| `VONAGE_API_KEY` | sending replies | Vonage API key (top of the dashboard) |
| `VONAGE_API_SECRET` | sending replies | Vonage API secret |
| `VONAGE_FROM_NUMBER` | optional | Sender number, digits only (default: the sandbox number) |
| `VONAGE_MESSAGES_URL` | optional | Messages API endpoint (default: sandbox; production is `https://api.nexmo.com/v1/messages`) |
| `VONAGE_SIGNATURE_SECRET` | from Phase 1 | Secret for verifying Vonage's signed webhooks |
| `WEBHOOK_TOKEN` | from Phase 1 | Fallback shared secret, sent as `?token=` on the webhook URL |
| `APP_ENV` | from Phase 1 | `dev` or `prod`; only `dev` accepts unsigned webhooks |
| `ALERT_TZ` | optional | Timezone for alert times (default `Asia/Kolkata`) |
| `ALERT_EOD_TIME` | from Phase 5 | When "drops below" daily thresholds are checked (default `21:30`) |
| `ADVISORY_TIME` | from Phase 5 | When nightly advisory alerts run (default `22:00`) |
| `DEV_USERS_FILE` | optional | JSON file of extra dev users loaded by `db.seed` (default `db/dev_users.local.json`) |
| `GEMINI_API_KEY` | bill photos | Gemini key for reading bill photos (inventory workflow) |
| `GEMINI_MODEL` | optional | Gemini model (default `gemini-3.5-flash-lite`) |
| `GEMINI_MIN_INTERVAL` | optional | Minimum seconds between Gemini calls (default 4) |
| `INVENTORY_CACHE_DIR` | optional | Cache for bill-photo results (default `~/.cache/blueoceanshift/bills`) |
| `CATALOG_COLD` | optional | `1` = treat the shop as brand new: product list only, no sales history |
| `INVENTORY_ALERTS` | optional | `inline` (default) or `cdc` (Debezium -> Kafka -> `workflows.alerts.cdc`) |
| `DB_CONNECT_TIMEOUT` | optional | Seconds before a Postgres connect attempt gives up (default 10) |
| `KAFKA_BOOTSTRAP` | cdc alerts | Kafka broker (default `localhost:29092`) |
| `KAFKA_GROUP` | optional | Kafka consumer group for the alert evaluator (default `alerts-evaluator`) |
| `KAFKA_TOPIC_PATTERN` | optional | Topics the consumer reads (default `^mb\.public\..*`) |
| `KAFKA_METADATA_REFRESH_MS` | optional | How fast the consumer picks up new topics (default 10000) |
| `ALERT_MAX_EVENT_AGE_S` | optional | Older changes skip built-in stock warnings (default 1800) |
| `REMINDER_CHECK_S` | optional | How often "still below" reminders are checked (default 900) |

### Testing with your own WhatsApp number

The seed only has fake numbers. To message the bot from your phone, add yourself locally without committing your number:

```bash
cp db/dev_users.example.json db/dev_users.local.json   # gitignored
# edit it: your number with country code, name, business, role, department
python -m db.seed
```

Each entry is one role: `{"phone", "name", "business_id", "role", "department_id"}`. Owners have
`"department_id": null`; `dept_manager` and `staff` need one of the departments in `db/seed.py`.
List the same phone twice to put someone in two departments or businesses.

## Tests

```bash
pytest -m "not integration and not llm"   # offline, fast
pytest -m "not llm"                       # + Postgres/Redis
pytest                                    # + live Groq calls (~2 min)
```

Integration/LLM tests skip themselves if Docker or the Groq key isn't available, and clean up the rows they create.

CI (`.github/workflows/tests.yml`) runs the setup steps above and `pytest -m "not llm"` on every push and
pull request. It fails, rather than skipping, if Postgres or Redis doesn't come up. LLM tests only run locally.

## RBAC in one minute

See `rbac/__init__.py` for usage. Roles: `owner` (whole business), `dept_manager` and `staff`
(only their department's domain). Postgres is the source of truth; Redis caches each user's roles —
call `rbac.invalidate_user(phone)` after changing `users` / `memberships`.
