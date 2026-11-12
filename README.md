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
pip install -r requirements.txt
docker compose up -d --wait      # Postgres + Redis; db/schema.sql runs on first start
python -m db.seed                # dev businesses, departments, users, roles
```

`.env` needs `GROQ_API_KEY`, `JEV_API_KEY`, `DATABASE_URL`, `REDIS_URL`.

Schema changed? `docker compose down -v && docker compose up -d --wait && python -m db.seed` (wipes local data).

## Tests

```bash
pytest -m "not integration and not llm"   # offline, fast
pytest -m "not llm"                       # + Postgres/Redis
pytest                                    # + live Groq calls (~2 min)
```

Integration/LLM tests skip themselves if Docker or the Groq key isn't available, and clean up the rows they create.

## RBAC in one minute

See `rbac/__init__.py` for usage. Roles: `owner` (whole business), `dept_manager` and `staff`
(only their department's domain). Postgres is the source of truth; Redis caches each user's roles —
call `rbac.invalidate_user(phone)` after changing `users` / `memberships`.
