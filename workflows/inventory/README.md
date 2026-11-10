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
| `whatsapp_bridge.py` | `whatsapp/server.py` plus photo routing (that file is not changed) |
| `setup_db.py` | Loads the shop data, applies `db/schema.sql` + `sql/*.sql`, registers the shops in RBAC |

## How it fits the rest of the repo (nothing outside this folder is edited)

- **RBAC:** every action calls `rbac.authorize(phone, Permission.INVENTORY_WRITE)`.
  - Owners and inventory `dept_manager`s can UNDO any bill, correct counts and message waiting customers.
  - `staff` can only UNDO their own bill, within 10 minutes.
- **Shops:** each shop in the shop data becomes a `business` (business_id = merchant_id, e.g. `M002`) with a
  "Stock" (inventory) and an "Accounts" (finance) department. Its employees become `users` (`91` + their number).
  The dev seed (`db.seed`) still works next to them. A business without stock data gets "Stock tracking isn't set up".
- **Alerts workflow:**
  - Its saved threshold rules (`alerts` table, `metric=stock`) are checked on every stock change. This is the
    "stream evaluator" `alerts/models.py` mentions.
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
  - `INVENTORY_ALERTS=cdc` to use the Debezium stream.
  - `GEMINI_MODEL`
  - `INVENTORY_CACHE_DIR`

## Try it without WhatsApp

```bash
python -m workflows.inventory --as 919003341209 path/to/bill.jpg   # bakery staff sends a bill
python -m workflows.inventory --as 919003341209 "1a 2 poondu"      # answers its questions
python -m workflows.inventory --as 919841556677 "STOCK B004 12"    # bakery owner corrects a count
```

## Tests

```bash
pytest tests/test_inventory_offline.py      # no services
pytest tests/test_inventory_flow.py         # Postgres + Redis + shop data; never calls the vision model
```

The flow tests generate their own bill images and put their "reads" in the cache. They put every stock
quantity back and delete every row they create.
