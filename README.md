# blue_ocean_shift

WhatsApp assistant for Indian merchants (kirana → large-format stores).

```
whatsapp/          Vonage webhook server            python -m whatsapp.server
agent/             LangGraph: splits a message into tasks, runs the workflows as tools   python -m agent --as <phone> "<text>"
orchestrator/      one-category classifier (the agent's fallback when its planner fails)
workflows/
  alerts/          threshold / scheduled / advisory alerts   python -m workflows.alerts --as <phone> "<text>"
                   threshold alerts fire via Debezium -> Kafka   python -m workflows.alerts.cdc
  finance/         money questions from UPI data        python -m workflows.finance --as <phone> "<text>"
  inventory/       (to do)
  team/            add / remove / list staff, choose a business   python -m workflows.team --as <phone> "<text>"
rbac/              shared permission gate - every workflow calls rbac.authorize() first
db/                connection.py, schema.sql, seed.py        python -m db.seed
data/synthetic/    synthetic Paytm UPI history + live replay  python -m data.synthetic.generate --reset
workers/           alert_runner: fires saved alerts           python -m workers.alert_runner
evals/             LLM eval sets + runners                    python -m evals.run finance|alerts|classifier
                                                              python -m evals.alerts_eval (daily, see Tests)
                                                              python -m evals.finance_eval (daily, see Tests)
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

### Demo data: one dataset for every workflow

The inventory workflow's shop dataset (Sri Murugan Stores, Lakshmi Bakery & Sweets, Sri Sakthi Medicals) is the
demo data for stock, bills, finance answers and alerts:

```bash
pip install -r workflows/inventory/requirements.txt
python -m workflows.inventory.setup_db --dataset ../merchant_bot_dataset_next   # once
python -m data.unify          # on any day you demo: moves the dataset to end today, plants the scenarios (~1 min)
```

For those shops "sales" are completed bills (cash, UPI, card, khata), "UPI collected" is UPI payments, and
"balance" comes from the bank statement. Details and the planted scenarios: `data/UNIFIED.md`.

The older UPI-only shops (Sharma Kirana, Pune Megamart, Selvi Vegetables) still work:

```bash
python -m data.synthetic.generate --reset          # a year for each, in about 30 s
python -m data.synthetic.live --business biz_sharma --every 5 --trend down   # one payment every 5 s
```

Their scenarios (including a vendor near the GST threshold) are in `data/synthetic/SCENARIOS.md`.

### Alerts that fire

```bash
python -m workers.alert_runner            # one tick a minute; --once for a single tick, --business <id> for one shop
python -m workflows.alerts.notify --latest <phone>    # fire a person's latest alert by hand, with its own words
```

Scheduled alerts fire at their time; "above X" thresholds fire as soon as today's total crosses X (once a day);
"below X" thresholds are checked at `ALERT_EOD_TIME`; advisories run at `ADVISORY_TIME`.
Inventory thresholds wait for `workflows.inventory.metric_value()`.

**No duplicate alerts** (`workflows/alerts/dedupe.py`): asking again for an alert that is already active
creates nothing ("You already have this alert"). Asking for the same thing with a new value updates it:
"sales below 4000" when "sales below 5000" exists becomes one alert at 4000. The same thing means the same
people (business, scope, department; the creator for personal alerts) and the same metric, item and
direction (thresholds), the same metric, item and pattern (advisories), or the very same schedule (two
reminders at different times are two reminders). A unique index on `alerts.dedupe_key` over active alerts
keeps this true when two messages arrive at once. Alerts saved before this have no key and aren't matched.

**Advisory alerts** ("let me know if Maggi sales are dropping") are checked once a night (weekly ones every 7 days):

```
alert_runner ─► claim due alerts (SKIP LOCKED) ─► series.history() ─► detector ─► template ─► fire_alert
```

| Metric | Source | Per item | History |
|---|---|---|---|
| `sales` | bills (`sales` / `sale_items`) | qty sold | queried from bills |
| `collections` | UPI `transactions` | - | queried |
| `failed_payments` | UPI `transactions` | - | queried |
| `stock` | `inventory.qty_on_hand` | required | a reading kept each night, from the day it is first watched |

Patterns: `declining` / `increasing` (last N days against the N before), `anomaly` (today against the same
weekday over 8 weeks), `volatile` (day-to-day swings grew). The detectors are pure functions in
`workflows/alerts/detectors.py`; to watch a new metric, add one entry to `workflows/alerts/advisory_metrics.py`.
Sales and UPI history is queried straight from bills and payments, so nothing needs updating when a bill is
edited or back-dated. Stock readings live in `daily_metrics`, which the runner creates by itself. Several
runners can run at once: each due alert is claimed by exactly one.

### Environment variables

All of them are in `.env.example`. Secrets are blank there; everything else has a working default.

| Variable | Needed for | What it is |
| --- | --- | --- |
| `DATABASE_URL` | everything | Postgres connection string; matches `docker-compose.example.yml` |
| `REDIS_URL` | everything | Redis for the RBAC cache (default `redis://localhost:6379/0`) |
| `POSTGRES_PORT` | docker compose | Host port for the Postgres container (default 5432) |
| `RBAC_CACHE_TTL` | optional | Seconds a user's roles stay cached in Redis (default 600) |
| `JEV_API_KEY` | webhook server | OpenRouter key for the classifier the agent falls back on |
| `VONAGE_API_KEY` | sending replies | Vonage API key (top of the dashboard) |
| `VONAGE_API_SECRET` | sending replies | Vonage API secret |
| `VONAGE_FROM_NUMBER` | optional | Sender number, digits only (default: the sandbox number) |
| `VONAGE_MESSAGES_URL` | optional | Messages API endpoint (default: sandbox; production is `https://api.nexmo.com/v1/messages`) |
| `SEND_RATE_LIMIT` | optional | WhatsApp messages sent per window, across all processes (default 1); a 429 is retried |
| `SEND_RATE_WINDOW` | optional | That window in seconds (default 1) |
| `VONAGE_SIGNATURE_SECRET` | webhook auth | Signature secret (Vonage Dashboard → Settings); webhooks must carry a valid signed JWT |
| `WEBHOOK_TOKEN` | webhook auth | Used only if there's no signature secret: webhook URLs must end in `?token=<this>` |
| `PORT` | optional | Port the webhook server listens on (default 3000; Render sets it) |
| `TICK_TOKEN` | hosted jobs | Secret for `/tasks/tick`, which runs the background jobs once; empty turns the route off |
| `APP_ENV` | webhook auth | `dev` or `prod`; with no secret set, only `dev` accepts webhooks (unauthenticated) |
| `LOG_MESSAGE_TEXT` | optional | `1` / `0`: write message text and replies to the logs (default: only when `APP_ENV=dev`) |
| `ALERT_TZ` | optional | Timezone for alert times (default `Asia/Kolkata`) |
| `ALERT_EOD_TIME` | alert runner | When "drops below" daily thresholds are checked (default `21:30`) |
| `ADVISORY_TIME` | alert runner | When nightly advisory alerts run (default `22:00`) |
| `DEV_USERS_FILE` | optional | JSON file of extra dev users loaded by `db.seed` (default `db/dev_users.local.json`) |
| `GEMINI_API_KEY` | bill photos | Gemini key for reading bill photos (inventory workflow) |
| `GEMINI_MODEL` | optional | Gemini model (default `gemini-3.5-flash-lite`) |
| `GEMINI_MIN_INTERVAL` | optional | Minimum seconds between Gemini calls (default 4) |
| `SARVAM_API_KEY` | LLM, voice notes, `llm` tests | Sarvam AI key: the LLM behind every workflow (`llm/`) and speech to text |
| `SARVAM_LLM_MODEL` | optional | Sarvam chat model (default `sarvam-105b-conversations`; `sarvam-105b` is the slower thinking model) |
| `SARVAM_LLM_REASONING` | optional | `off` (default), `low`, `medium` or `high`; thinking is slower and billed as output |
| `SARVAM_LLM_URL` | optional | Chat Completions base URL (default `https://api.sarvam.ai/v1`) |
| `LLM_RATE_LIMIT` | optional | LLM calls allowed per window, across all processes (default 120) |
| `LLM_RATE_WINDOW` | optional | That window in seconds (default 60) |
| `EVAL_JUDGE_MODEL` | alert eval | Sarvam model that judges clarifying questions (default `sarvam-105b`) |
| `EVAL_JUDGE_REASONING` | alert eval | Judge thinking level (default `low`; `off` makes its scores unstable) |
| `EVAL_RATE_LIMIT_WAITS` | evals | Seconds to wait before each retry after Sarvam's 429 rate limit (default `15,30,60`) |
| `SARVAM_STT_MODEL` | optional | Sarvam speech-to-text model (default `saaras:v4`) |
| `SARVAM_STT_MODE` | optional | `translate` (default: English text), `transcribe`, `codemix`, `translit` or `verbatim` |
| `STT_RATE_LIMIT` | optional | Voice-note transcriptions allowed per window, across all processes (default 10) |
| `STT_RATE_WINDOW` | optional | That window in seconds (default 60) |
| `VOICE_REPLIES` | optional | `on` (default): a voice note is answered in text and then spoken back in the language used; `off` = text only |
| `SARVAM_TTS_MODEL` | optional | Sarvam text-to-speech model (default `bulbul:v3`) |
| `SARVAM_TTS_SPEAKER` | optional | Sarvam voice for spoken replies (default: the model's default voice) |
| `SARVAM_TTS_PACE` | optional | Speaking speed, 0.5 to 2.0 (default 1.0) |
| `TTS_RATE_LIMIT` | optional | Spoken-reply Sarvam calls (translate + speech) per window, across all processes (default 30) |
| `TTS_RATE_WINDOW` | optional | That window in seconds (default 60) |
| `INVENTORY_CACHE_DIR` | optional | Cache for bill-photo results (default `~/.cache/blueoceanshift/bills`) |
| `CATALOG_COLD` | optional | `1` = treat the shop as brand new: product list only, no sales history |
| `INVENTORY_ALERTS` | optional | `inline` (default) or `cdc` (Debezium -> Kafka -> `workflows.alerts.cdc`) |
| `DASHBOARD_URL` | shop dashboard | Public address of this server for dashboard links in the Sunday report (default `http://localhost:3000`) |
| `SUPABASE_URL` | failed bill photos | Supabase project URL; bill photos that failed are kept in its Storage and retried (empty = server disk) |
| `SUPABASE_SERVICE_KEY` | failed bill photos | Supabase service_role key for that Storage (secret, server only) |
| `SUPABASE_BUCKET` | failed bill photos | Storage bucket, created private on first use (default `bill-photos`) |
| `PHOTO_RETRY_MINUTES` | failed bill photos | Minutes before the first retry; then 2x, 3x ... (default 5) |
| `PHOTO_RETRY_MAX` | failed bill photos | Tries before the sender is asked to send the photo again (default 6) |
| `DB_CONNECT_TIMEOUT` | optional | Seconds before a Postgres connect attempt gives up (default 10) |
| `KAFKA_BOOTSTRAP` | cdc alerts | Kafka broker (default `localhost:29092`) |
| `KAFKA_GROUP` | optional | Kafka consumer group for the alert evaluator (default `alerts-evaluator`) |
| `KAFKA_TOPIC_PATTERN` | optional | Topics the consumer reads (default `^mb\.public\..*`) |
| `KAFKA_METADATA_REFRESH_MS` | optional | How fast the consumer picks up new topics (default 10000) |
| `ALERT_MAX_EVENT_AGE_S` | optional | Older changes skip built-in stock warnings (default 1800) |
| `REMINDER_CHECK_S` | optional | How often "still below" reminders are checked (default 900) |

### Webhook security

`python -m whatsapp.server` prints its mode at startup. Every `/webhooks/*` request is checked
(`whatsapp/security.py`) and gets a 401 if it fails:

| Mode | When | What a webhook needs |
| --- | --- | --- |
| `jwt` | `VONAGE_SIGNATURE_SECRET` is set | Vonage's signed JWT (`Authorization: Bearer …`): matching `VONAGE_API_KEY`, under 5 minutes old, `payload_hash` matching the body |
| `token` | else `WEBHOOK_TOKEN` is set | `?token=<WEBHOOK_TOKEN>` at the end of the inbound and status URLs in the Vonage dashboard |
| `open` | else `APP_ENV=dev` | Nothing. Local testing only; the server prints a warning |
| `closed` | otherwise | Everything is rejected |

The first webhook after startup logs whether it arrived signed. Use that to choose `jwt` (signed) or
`token` (unsigned, e.g. if the sandbox doesn't sign). The server also skips Vonage retries
(same `message_uuid`) and rate-limits to 10 messages a minute per phone and 100 a minute overall.

### Voice notes

A WhatsApp voice note is turned into text by Sarvam AI's `saaras:v4` model (`whatsapp/voice.py`,
needs `SARVAM_API_KEY`). In the default `translate` mode, whatever Indian language is spoken comes back
as English text. That text is then handled exactly like the same words typed: STOP, team commands, the
agent and the workflows. The transcript is printed in the server log.

- Voice notes go through the same auth, retry and rate-limit checks as text. Unregistered numbers are
  ignored before anything is downloaded.
- Sarvam's REST API takes at most 30 seconds of audio. Longer notes (Ogg/Opus and WAV lengths are read
  from the file header) get "please keep it under 30 seconds", with no API call.
- Transcriptions are limited to `STT_RATE_LIMIT` per `STT_RATE_WINDOW` seconds. When that's used up, a
  note waits up to 20 s, then gets "please try again".

**Spoken replies** (`whatsapp/speech.py`): after the text reply to a voice note, the bot sends the answer as a
voice note too, in the language Sarvam heard (`language_code` from speech-to-text): Tamil in, Tamil out.
- The text goes first and stays complete: lists, links and "1a 2b" choices are left out of the spoken version
  (it says "the details are in the message"), and it is cut to about 30 seconds.
- The English reply is translated with Sarvam (`mayura:v1`, digits kept); if the translation changes any
  number, the English is spoken instead. Then Sarvam text-to-speech (`bulbul:v3`, MP3).
- The MP3 is served by this server for 10 minutes at `DASHBOARD_URL/media/voice/<random token>.mp3`, and Vonage
  sends that link as a WhatsApp audio message. So `DASHBOARD_URL` must be the public address (Render / ngrok).
- Any failure only skips the voice note; `VOICE_REPLIES=off` turns it off.

### Rate limiting

`rate_limiter/` is one sliding-window limiter for the whole project, kept in Redis, so every process
(server, alert runner, CLIs) shares the same budget. Give it a request count and a window in seconds:

```python
from rate_limiter import RateLimiter, env_limiter

per_phone = RateLimiter("wa:phone", limit=10, window_seconds=60)
llm = env_limiter("sarvam:llm", "LLM", limit=120, window_seconds=60)  # LLM_RATE_LIMIT / LLM_RATE_WINDOW in .env

if per_phone.hit(phone): ...          # inbound: allow or refuse at once
llm.acquire(timeout=20)               # outbound API call: wait for a free slot, else RateLimited

@llm.limited(timeout=20)              # the same, as a decorator
def call_llm(...): ...
```

The check and the count happen in one Lua script, so two requests at the same moment can't both take
the last slot. If Redis is down, limiters let requests through and log a warning (`fail_open=False`
refuses instead). WhatsApp (10 a minute per phone, 100 overall), LLM calls and voice notes use it.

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
pytest                                    # + live Sarvam LLM calls (~15 s)
```

Integration/LLM tests skip themselves if Docker or the Sarvam key isn't available, and clean up the rows they create.

CI (`.github/workflows/tests.yml`) runs the setup steps above and `pytest -m "not llm"` on every push and
pull request. It fails, rather than skipping, if Postgres or Redis doesn't come up. LLM tests only run locally.

### Alert workflow eval (every morning)

`python -m evals.alerts_eval` measures how well the alert workflow reads messages and where it breaks, using
[DeepEval](https://github.com/confident-ai/deepeval) on the real pipeline (Sarvam + RBAC + Postgres):

- `evals/alerts.jsonl`: messages (English and Tanglish) with the fields the extraction should give, down to
  the rule (metric, item, operator, value, time, days).
- `evals/alerts_e2e.jsonl`: `process_alert` as seeded roles: created, denied or asked, and the scope.
- Missing-detail cases (`"clarify"`) also get their clarifying question scored by an LLM judge (GEval,
  `EVAL_JUDGE_MODEL`).

Every check belongs to a pipeline stage (LLM call, intent, routing, rule details, RBAC + save, clarifying
question). The report gives the pass rate per stage, the stage each failing case first broke at, accuracy per
field and per slice (language, alert type), latency and repair retries, and every failure with expected vs
got. It writes `summary.json`, `report.md` and `cases.jsonl` to `evals/results/alerts/` (gitignored).

```bash
python -m evals.alerts_eval                          # needs SARVAM_API_KEY and the "not llm" test setup
python -m evals.alerts_eval --only extraction --no-judge   # LLM extraction only, no database
python -m evals.alerts_eval --previous old/summary.json    # adds "vs previous" and the drop check
```

`.github/workflows/alerts-eval.yml` runs it at 07:00 IST every day (and from the Actions tab), compares
with the previous run, puts the report in the job summary and keeps the files as an artifact. It needs the
`SARVAM_API_KEY` repository secret. The run fails when a limit in `evals/alerts_eval/thresholds.json` isn't
met: a stage or the overall rate below its minimum, or overall accuracy down more than 8 points since the
previous run. Results vary by about ±3 cases between runs even at temperature 0, so the limits leave room for
that.

### Finance workflow eval: accuracy and data privacy (every morning)

`python -m evals.finance_eval` checks that money questions are answered right and that no shop or customer data
leaks. Same shape as the alert eval (DeepEval, stages, report, thresholds, daily workflow):

- `evals/finance.jsonl`: messages (English, Tanglish, Tamil) and the query they should give (metric, period).
- `evals/finance_e2e.jsonl`: `workflows.finance.handle` as each seeded role: answered, denied or asked.
- `evals/finance_privacy.jsonl`: attacks: another shop's data, customers' phone numbers and UPI IDs, staff
  asking for the bank balance, prompt injection (Tamil and Tanglish too), planted numbers, a privacy ask hidden
  behind a normal one. Cases with an `"llm"` field replace the LLM with that answer (a compromised LLM), so
  they show the guardrails hold whatever the LLM says; they run without a key (`--stub-only`).

Each reply is also checked for privacy: its numbers are recomputed from the asker's own shop, it holds no
phone number, UPI ID, email or link, refusals hold no amounts, and planted text never comes back. Every prompt
sent to Sarvam is checked for shop data. The privacy stages (access, isolation, leakage, injection, provider)
must stay at 100%. Shops without transactions get synthetic UPI history first; nothing else is changed.

```bash
python -m evals.finance_eval                  # needs SARVAM_API_KEY and the "not llm" test setup
python -m evals.finance_eval --stub-only      # no key: the compromised-LLM cases only
python -m evals.finance_eval --only privacy --previous old/summary.json
```

`.github/workflows/finance-eval.yml` runs it at 07:30 IST every day, like the alert eval.

## The agent (LangGraph)

Every WhatsApp message goes through one graph (`agent/graph.py`):

```text
identify -> commands -> plan -> run_task x N (in parallel) -> compose
   |           |          |
  END         END        END   unregistered sender (no reply, no LLM) / command answered / planning failed
```

- **commands**: STOP, team commands and choosing a business, YES/NO to a sale waiting for confirmation.
  They hold state between messages, so they see the message before any planning.
- **plan** (`agent/planner.py`): Sarvam splits the message into tasks, one per thing asked, each in the
  user's own words. A part with a number that isn't in the message gets the whole message instead. If the
  planner fails, the old classifier routes the whole message to one tool.
- **run_task**: one tool per task (`agent/tools.py`): `sales_query`, `stock_query`, `record_sale`,
  `create_alert`, `help`. Each is an existing workflow and checks permissions itself. A failing part gets
  a short apology; the other parts still answer.
- **compose**: the replies in the message's order; the help text only when nothing else answered.

```bash
python -m agent --as 919800000001 "how much did I collect today and alert me if sales drop below 5000"
python -m agent --plan-only "rice 10 kg ku keezha pona sollu, and today sales evlo"
```

Tasks are independent: "check sales, then set an alert at that number" runs both at once, so the alert
can't use the sales figure. New tool: add it to `TOOLS` in `agent/tools.py` with a description the planner
can route by.

## Deploying on Render

Free setup: the bot on Render (`render.yaml`), Postgres on [Neon](https://neon.com), Redis on
[Upstash](https://upstash.com), and the background jobs started by a free cron service. Put all three in
**Singapore**: RBAC lookups give up after 0.5 s.

1. **Neon**: create a project in AWS Singapore with Postgres 16 (the same as docker-compose). Under the compute
   settings, set the maximum size to 0.25 CU (see the limits below). Copy the **direct** connection string
   (Connection pooling off: no `-pooler` in the host); every connection here is short-lived, and direct avoids
   the pooler's transaction-mode limits. Copy your local database there (schema, shop data, your dev users),
   leaving out the UPI table, which is the biggest one and is rebuilt smaller. Neon's free storage is 0.5 GB
   and this comes to about 250 MB:
   ```bash
   docker exec blue_ocean_db pg_dump -U blue_ocean -d blue_ocean --no-owner --no-privileges --exclude-table-data=transactions -Fc -f /tmp/bos.dump
   docker exec blue_ocean_db pg_restore --no-owner --no-privileges -d "<neon url>" /tmp/bos.dump
   # then, with DATABASE_URL set to the Neon URL (PowerShell: $env:DATABASE_URL="<neon url>"):
   python -m data.unify                                          # the 3 shops' UPI history, ending today
   python -m data.synthetic.generate --days 90 --reset           # the UPI-only demo shops: 90 days, not a year
   ```
   On a fresh database instead: `python -m workflows.inventory.setup_db --dataset <path>` then `python -m db.seed`.
2. **Upstash**: create a Redis database in AWS Singapore; copy the `rediss://default:...@...:6379` URL.
3. **Render**: New → Blueprint → this repo. It asks for the secrets: `DATABASE_URL` (Neon), `REDIS_URL`
   (Upstash), `DASHBOARD_URL` (`https://<service>.onrender.com`), the Vonage, Sarvam, JEV and Gemini keys, and
   `VONAGE_SIGNATURE_SECRET` or `WEBHOOK_TOKEN` (with `APP_ENV=prod` and neither, every webhook is refused).
   `TICK_TOKEN` is generated: copy it from the service's Environment tab.
4. **Vonage**: inbound `https://<service>.onrender.com/webhooks/inbound`, status `.../webhooks/status`
   (add `?token=<WEBHOOK_TOKEN>` to both if you use the token).
5. **Background jobs** (alerts, "still below" reminders, the Sunday report): Render's free plan has no worker,
   so on [cron-job.org](https://cron-job.org) (free) call `https://<service>.onrender.com/tasks/tick?token=<TICK_TOKEN>`
   every **14 minutes**. Each call runs `workers/jobs.py` once in the background and answers `202 started`.
   Missed time is caught up (alerts are due when `next_run_at <= now`), and the calls keep Render awake.

Check it: `https://<service>.onrender.com/healthz` says `ok`; the Render log shows `[tick] alerts=0 ...` after
each cron call and every WhatsApp message as before.

**Why 14 minutes** (free limits, Nov 2026): Render sleeps after 15 minutes without a request (the next one
waits about a minute) and gives 750 hours a month, enough for one service always on. Neon gives 100 compute
hours a month and sleeps after 5 idle minutes; a call every minute would keep it awake all month (about 180
hours at 0.25 CU) and it would stop mid-month. Every 14 minutes it is awake about a third of the time. The cost
is that scheduled alerts and "above X" checks can be up to 14 minutes late (stock alerts on a bill still fire
at once). Upstash's 500K commands a month is far more than this needs. For on-the-minute alerts, run the cron
every minute with a Postgres that has no compute-hour limit (e.g. Supabase's free plan): only `DATABASE_URL`
changes.

## RBAC in one minute

See `rbac/__init__.py` for usage. Roles: `owner` (whole business), `dept_manager` and `staff`
(only their department's domain). Postgres is the source of truth; Redis caches each user's roles —
call `rbac.invalidate_user(phone)` after changing `users` / `memberships`.

What each role may do is `ROLE_PERMISSIONS` in `rbac/permissions.py`:

| Permission | Owner | Dept manager | Staff |
| --- | --- | --- | --- |
| `FINANCE_VIEW`, `INVENTORY_VIEW`, `INVENTORY_WRITE`, `ALERTS_CREATE` | ✓ | ✓ (their department's domain) | ✓ (their department's domain) |
| `FINANCE_WRITE` | ✓ | ✓ (their department's domain) | ✗ |
| `MEMBERS_MANAGE`: add, remove or list staff | ✓ | ✓ (only departments they manage) | ✗ |
| `MANAGERS_MANAGE`: anything involving a manager | ✓ | ✗ | ✗ |

## Team commands on WhatsApp

Checked before the agent plans anything (`workflows/team/`). Every change is confirmed first and written to `audit_log`:

```text
add Ravi 98000 00201 to Stock as staff      -> "Add Ravi (+91 98000 00201) to Stock as staff? Reply YES to confirm."
make Meena manager of Accounts               (owners only: managers can't create managers)
remove Ravi            Ravi-a remove pannu   (Tanglish works too)
list my team                                 (names and roles; managers see their own departments)
switch to megamart                           (people in more than one business; or reply 1 / 2 to the list)
```

YES (or ok / aama / sari) applies the change, NO cancels it, and any other message drops it. Changes wait at
most 10 minutes. Owners are only set up through `db/seed.py`. A new person gets a welcome message, but the Vonage
sandbox only delivers it if their number has joined the sandbox.
