# Inventory workflow

Staff send a **photo of any bill** on WhatsApp (printed, handwritten, Tamil/English, supplier invoice PDF).
Stock updates by itself. The bot asks only when it is unsure, and every answer is remembered for that shop.
The owner gets warned before something runs out.

```
photo ──► rbac.authorize(INVENTORY_WRITE) ──► vision.py (Gemini, cached by image hash)
      ──► parser.py: sale or purchase? which product is "poondu" / "A.Rasam"? do the sums add up?
      ──► sure:   saved at once ─► "Saved #12 ... reply UNDO within 10 min"
          unsure: asks only those lines ("1a 2b", "2 poondu", OK) ─► saved ─► shop_memory learns
      ──► sales / purchases rows ─► triggers move stock (never below 0) ─► stock_alerts.py
```

| File | What it does |
|---|---|
| `bill_flow.py` | Entry points `process_bill(photo, phone)` and `handle_message(phone, text)`; questions, UNDO, `STOCK <item> <qty>`, `NOTIFY <item>` |
| `parser.py` | Bill → products (fuzzy match + Tamil names typed in English + price check), direction, arithmetic checks |
| `memory.py` | Per-shop learning: an answer is trusted after 2 confirmations; a correction resets it; UNDO un-learns |
| `vision.py` | Photo → JSON with the shop's own product list in the prompt; results cached by image hash |
| `stock_alerts.py` | Low / **dangerously low** (runs out before the supplier can deliver) / out of stock / recount / back in stock, plus **threshold alerts made with `workflows/alerts`** ("tell me when Maggi goes below 20") |
| `chat.py` | `workflows.inventory.handle(text, phone)`, the entry point `whatsapp/server.py` calls for "Inventory-workflow" messages: bill replies and commands first, then `ask.py`, then `workflows/shop` (prices, stock summary, sales told by message, and its LLM for looser wording) |
| `ask.py` | Stock questions answered from the database, no LLM: "how much poondu left?", "rice stock" (every rice), "what should I order" (grouped by supplier, with pack sizes), "top selling this week", "slow moving". English, Tanglish or Tamil. Alert requests are left to the Alerts workflow |
| `report.py` | The numbers behind the weekly report and the dashboard: sales, earned (selling minus buying price on the day of sale), top/bottom 5, sells-a-lot-earns-little, earnings that fell, khata, busy days/hours, payment mix. All SQL, no LLM |
| `dashboard.py` + `dashboard.html` | The shop dashboard at `/d/<token>`: a signed link per owner that expires after 8 days; the page is built for phones |
| `weekly_report.py` | Sunday 9 pm: 4-5 insights + the dashboard link on WhatsApp to each shop's owners, once per shop per week. Owners can also send "report" any time |
| `whatsapp_bridge.py` | `whatsapp/server.py` plus routing for photos, bill replies and stock questions (that file is not changed) |
| `setup_db.py` | Loads the shop data, applies `db/schema.sql` + `sql/*.sql`, registers the shops in RBAC |

## How it fits the rest of the repo (nothing outside this folder is edited)

- **RBAC:** every action calls `rbac.authorize(phone, Permission.INVENTORY_WRITE)`.
  - Owners and inventory `dept_manager`s can UNDO any bill, correct counts and message waiting customers.
  - `staff` can only UNDO their own bill, within 10 minutes.
- **Shops:** each shop in the shop data becomes a `business` (business_id = merchant_id, e.g. `M002`) with a
  "Stock" (inventory) and an "Accounts" (finance) department. Its employees become `users` (`91` + their number).
  The dev seed (`db.seed`) still works next to them. A business without stock data gets "Stock tracking isn't set up".
- **Alerts workflow:**
  - Its saved threshold rules (`alerts` table) are checked by `workflows/alerts/threshold.py`; stock changes go
    there from `stock_alerts.py` (inline) or from the Kafka consumer (cdc). See "Alerts over CDC" below.
  - They are delivered with `fire_alert`, so STOP works.
  - Built-in warnings go to the owner and the inventory managers.
- **WhatsApp:** run `python -m workflows.inventory.whatsapp_bridge` instead of `python -m whatsapp.server` (same port,
  same webhook URL).
  - Photos/PDFs and the replies a pending bill is waiting for come here.
  - Everything else (STOP, the orchestrator, alerts) goes to `whatsapp/server.py` unchanged.
  - Bill replies don't pass through the LLM classifier, so "1a 2b" is instant and costs nothing.

## Setup

```bash
pip install -r requirements.txt -r workflows/inventory/requirements.txt
# Postgres + Redis: your own, or workflows/inventory/infra/docker-compose.inventory.yml (adds Debezium)
python -m workflows.inventory.setup_db --dataset ../merchant_bot_dataset_next    # re-runnable
python -m db.seed                                                                 # the team's dev users, as before
```

`.env`:
- `DATABASE_URL` and `REDIS_URL`: same as the rest of the repo.
- `GEMINI_API_KEY`: only for photos not seen before.
- Optional:
  - `INVENTORY_ALERTS=cdc` to use Debezium -> Kafka (see below); `KAFKA_BOOTSTRAP` (default `localhost:29092`).
  - `GEMINI_MODEL`
  - `INVENTORY_CACHE_DIR`

## Alerts over CDC (Debezium -> Kafka -> WhatsApp)

```
alerts row (threshold, active) ──trigger──► publication dbz_alerts = only the tables those alerts need
                                                   │
Postgres WAL ──► Debezium Server ──► Kafka mb.public.<table> ──► python -m workflows.alerts.cdc
                                                                   └► threshold.on_change ─► fire_alert ─► WhatsApp
```

- **Only alerted tables are streamed.** `workflows/alerts/metrics.py` maps each metric to its table(s):
  stock → `inventory`, price/cost → `products`, sales → `sales` + `sale_items`, balance → `bank_ledger`.
  A trigger on `alerts` (`workflows/alerts/sql/cdc.sql`) adds a table to the publication when the first alert
  needs it and drops it when the last one is stopped. `inventory` also stays in while built-in stock rules are on.
  Check what is streamed: `SELECT alerts_wanted_tables();`
- **No restart needed.** Debezium reads the live slot, so a newly added table streams immediately; its Kafka topic is
  created on the first change and the consumer (topic regex `^mb\.public\..*`) joins it within 10 s.
- **Fires once per crossing.** The evaluator reads the current value from Postgres, stores the result in
  `alert_state` and sends only on false → true. After a message, the same alert stays quiet for 24 h
  (`cooldown_minutes`, default 1440; built-in stock warnings: `REPEAT_HOURS = 24`), so a level bouncing around
  the threshold doesn't spam.
- **Daily reminder while it stays true.** `workflows/alerts/reminders.py` checks every 15 min: an alert that is
  still true and has sent nothing for 24 h gets "Still below your limit: Maggi stock is 12 pcs (limit 20) ...".
  It re-reads the live value first (recovered → no reminder). Runs inside `workflows.alerts.cdc` and the bridge,
  or alone: `python -m workflows.alerts.reminders [--once]`. Row-locked, so several runners never double-send.
- Alerts for metrics with no table ("footfall") or item metrics without an item are not saved; the bot asks instead.
- **Delivery:** at-least-once. Offsets are committed only after an event is handled; a DB/network error is retried
  (never skipped), any other error 5 times and then skipped. Firing is claimed atomically in `alert_state`, so two
  consumers can't both send the same alert; a failed send releases the claim for the retry.
- **Every change is judged in order.** For values a row carries (stock `qty_on_hand`, price, cost, `balance_after`)
  the evaluator uses the event's own value, so a backlog (consumer down, then catching up) still sees a
  dip-and-recover. Totals (today's sales) are read from the DB. DB connects time out after 10 s
  (`DB_CONNECT_TIMEOUT`), so an outage becomes a retry instead of a hang.
- **Replays:** a new consumer group starts at the oldest event. Built-in stock warnings ignore changes older than
  `ALERT_MAX_EVENT_AGE_S` (30 min); threshold alerts still check the current value, so they stay correct.
- **Heartbeat:** Debezium writes `debezium_heartbeat` every 10 s, so the replication slot keeps advancing (and Postgres
  can recycle WAL) while the watched tables are quiet.

```bash
docker compose -f workflows/inventory/infra/docker-compose.inventory.yml --profile cdc up -d --wait kafka debezium
python -m workflows.alerts.cdc
```

The bridge also starts the consumer in-process when `INVENTORY_ALERTS=cdc`. Upgrading from the Redis stream: re-run
`setup_db` (creates `dbz_alerts`, drops the old idle `dbz_inventory` slot).

## Try it without WhatsApp

```bash
python -m workflows.inventory --as 919003341209 path/to/bill.jpg   # bakery staff sends a bill
python -m workflows.inventory --as 919003341209 "1a 2 poondu"      # answers its questions
python -m workflows.inventory --as 919840112233 "how much poondu left?"   # kirana owner asks about stock
python -m workflows.inventory --as 919840112233 "what should I order"
python -m workflows.inventory --as 919840112233 report          # owner: weekly summary + dashboard link
python -m workflows.inventory.weekly_report --print M001        # the Sunday message for a shop (sends nothing)
python -m workflows.inventory --as 919841556677 "STOCK B004 12"    # bakery owner corrects a count
```

## Tests

```bash
pytest tests/test_inventory_offline.py tests/test_alert_cdc.py      # no services
pytest tests/test_inventory_flow.py         # Postgres + Redis + shop data; never calls the vision model
```

The flow tests generate their own bill images and put their "reads" in the cache. They put every stock
quantity back and delete every row they create.

## When a bill photo fails (network / Gemini): kept and retried

Every photo goes to Supabase first, then is drained from there into the database (`photo_retry.py`):

1. the photo goes to **Supabase Storage** (`bill-photos/<sender>/<date>/<sha256>.jpg`, private bucket created on
   first use) and a row to `photo_retry` (our Postgres; the table creates itself).
2. it is processed straight away and the sender gets the usual reply in seconds. If reading it fails
   (network / Gemini), they get *"Got your bill photo, I'll process it in a few minutes. No need to send it
   again."* (a crash half-way is also picked up by the next step).
3. every few minutes the same `bill_flow.process_bill` runs on it again and the sender gets the usual reply
   (saved / a question), marked with when they sent it. Still failing: retried after 5, 10, 15 ... min; after 6
   tries they are asked to send it again. Locally a thread does this; on Render, `/tasks/tick` does (the bridge
   adds the job to `workers.jobs.run_due` without editing it).

Only photos go to Supabase; no table moves. Without `SUPABASE_URL` / `SUPABASE_SERVICE_KEY` the photo is kept on
the server's disk instead (fine locally, lost on a Render restart).

Supabase setup (free tier): supabase.com -> New project -> Project Settings -> API: copy the Project URL into
`SUPABASE_URL` and the `service_role` key into `SUPABASE_SERVICE_KEY` (in `.env`, or Render's environment). That's
all: the bucket is created by the bot. Free projects pause after a week with no use; open the dashboard to wake it.

## Eval: how accurate is it, and where does it break?

```bash
python -m evals.inventory_eval                    # 130 cases: stock questions, search, 44 bill photos, 9 role flows
python -m evals.inventory_eval --sets heldout     # 40 messages never used to fix anything: the number to quote
```

Every case runs the real code and is checked stage by stage (read -> quantities -> product -> questions -> save,
and route -> question type -> products -> numbers -> access for messages); the report shows the first stage that
broke, splits by bill type, shop, language and tuned-on vs unseen bills, and fails below `thresholds.json`.
No Gemini calls: the pack in `evals/inventory_bills/` replays the readings (`--live` reads the photos again).
Needs the shop dataset loaded (setup_db). In CI, `.github/workflows/inventory-eval.yml` runs it every morning
(and on pushes to main that touch inventory) from `evals/inventory_dataset.tar.xz`; the job summary has the
accuracy by stage and p50 / p95 / p99 latency per case group.

Results on 14 Nov 2026, on data never used for tuning:

| | |
|---|---|
| Bill lines fully right (65 unseen bills, 254 lines) | 98.8% (product 99.2%, qty 99.2%, amount 99.6%) |
| Wrong bill lines saved without asking | 1 of 254 |
| Questions per bill for a new shop | 0.2 |
| Bill flow as real roles (save / duplicate / CANCEL / UNDO / refused) | 9 of 9, database left unchanged |
| Stock questions, fresh messages | 26 of 30; stock figures in replies match the database 100% |
| Search, fresh queries / every product 5 ways | 9 of 10 / 948 of 948 |
