# One dataset for the whole app

The inventory workflow's shop dataset is the demo data for **every** workflow:

| Shop | Kind | What it has |
| --- | --- | --- |
| M001 Sri Murugan Stores | kirana | products, stock, bills (cash / UPI / card / khata), UPI payments, settlements, bank statement, khata, suppliers |
| M002 Lakshmi Bakery & Sweets | bakery | the same |
| M003 Sri Sakthi Medicals | pharmacy | the same |

```bash
python -m workflows.inventory.setup_db --dataset ../merchant_bot_dataset_next   # once: load the shop dataset
python -m data.unify                                                              # on any day you demo
```

`data.unify` moves the dataset's dates so its year ends **today**, plants the scenarios below, adds planned
payments (rent, the Aavin dairy payment), and copies the UPI payments into `transactions`. Re-running it on the
same day changes nothing. Rows the app created (WhatsApp bills, sales told by message, stock recounts) keep their
real dates.

## What each answer reads

| Question | Shops with bills (M001-M003) | UPI-only shops (data/synthetic/) |
| --- | --- | --- |
| "Sales today", comparisons, sales alerts and advisories | completed bills, every payment mode | successful customer UPI payments |
| "UPI collected", failed payments, top customers | UPI payments (copied into `transactions`) | the same |
| "Settled to my bank" | settlement records (`settlements`) | yesterday's UPI collections (mocked next-day) |
| "Balance" | latest bank statement balance (`bank_ledger`) | "I can't see your bank balance" plus what we can see |
| Stock questions, sales told by message | products and stock (`workflows/shop`) | not available |

The three UPI-only shops (Sharma Kirana, Pune Megamart, Selvi Vegetables) are kept for now; their scenarios are in
`data/synthetic/SCENARIOS.md`. The "close to the GST threshold" scenario stays with Selvi Vegetables: the
dataset's shops are already GST-registered.

## Planted scenarios

Planted on completed bills by scaling amounts on the chosen days (the linked UPI payments are scaled with them;
quantities and stock are untouched). Dates are relative to the day `data.unify` ran. Each `sql` block is run by
`tests/test_unified_data.py`; keep one block per scenario.

### 1. Sri Murugan Stores: a slow day, then a good one

Two days ago, sales were ₹4,620. Yesterday's sales were 12% above the same weekday last week.

```sql
WITH daily AS (
    SELECT ts::date AS d, SUM(total) AS total FROM sales
    WHERE merchant_id = 'M001' AND status = 'completed' AND sale_id NOT LIKE 'WA-%'
    GROUP BY 1)
SELECT (SELECT total FROM daily WHERE d = (now() AT TIME ZONE 'Asia/Kolkata')::date - 2) AS two_days_ago,
       ROUND((SELECT total FROM daily WHERE d = (now() AT TIME ZONE 'Asia/Kolkata')::date - 1)
             / (SELECT total FROM daily WHERE d = (now() AT TIME ZONE 'Asia/Kolkata')::date - 8), 3) AS yesterday_vs_last_week;
```

Expect `two_days_ago` = 4620 and `yesterday_vs_last_week` = 1.120.

### 2. Sri Murugan Stores: a regular who stopped coming

A UPI customer who paid every 3–5 days hasn't paid for 11 days.

```sql
WITH visits AS (
    SELECT payer_vpa, created_at::date AS d FROM payments
    WHERE merchant_id = 'M001' AND method = 'UPI' AND status = 'SUCCESS' AND payer_vpa IS NOT NULL
      AND payer_vpa NOT LIKE 'walkin.%'
    GROUP BY 1, 2),
regulars AS (
    SELECT payer_vpa, (now() AT TIME ZONE 'Asia/Kolkata')::date - MAX(d) AS days_since_last_visit,
           ROUND((MAX(d) - MIN(d))::numeric / (COUNT(*) - 1), 1) AS usual_gap_days, COUNT(*) AS visits
    FROM visits WHERE d > (now() AT TIME ZONE 'Asia/Kolkata')::date - 140 GROUP BY 1 HAVING COUNT(*) >= 20)
SELECT payer_vpa, days_since_last_visit, usual_gap_days FROM regulars
WHERE usual_gap_days BETWEEN 3 AND 5 ORDER BY days_since_last_visit DESC, visits DESC LIMIT 1;
```

Expect `days_since_last_visit` ≥ 11 and `usual_gap_days` between 3 and 5.

### 3. Sri Murugan Stores: short for Monday's dairy payment

The planned "Aavin milk (dairy)" payment, due every Monday, is about ₹4,000 more than the sales expected from
today up to (not including) next Monday. Expected sales per day = the average of the same weekday over the previous
4 weeks.

```sql
WITH daily AS (
    SELECT ts::date AS d, SUM(total) AS total FROM sales
    WHERE merchant_id = 'M001' AND status = 'completed' AND sale_id NOT LIKE 'WA-%'
    GROUP BY 1),
ahead AS (SELECT (now() AT TIME ZONE 'Asia/Kolkata')::date + i AS d FROM generate_series(0, 7 - EXTRACT(ISODOW FROM (now() AT TIME ZONE 'Asia/Kolkata')::date)::int) AS i),
projection AS (
    SELECT SUM((SELECT COALESCE(SUM(total), 0) FROM daily
                WHERE daily.d IN (a.d - 7, a.d - 14, a.d - 21, a.d - 28)) / 4) AS projected
    FROM ahead a)
SELECT ROUND(projected) AS projected_sales,
       (SELECT amount FROM planned_payments WHERE business_id = 'M001' AND name LIKE 'Aavin%') AS dairy_payment,
       ROUND((SELECT amount FROM planned_payments WHERE business_id = 'M001' AND name LIKE 'Aavin%')
             - projected) AS shortfall
FROM projection;
```

Expect `shortfall` ≈ 4000.

### 4. Lakshmi Bakery: sales slipping

Sales over the last 7 full days are about 20% lower than the 7 days before (what "warn me if sales are slipping"
catches).

```sql
WITH daily AS (
    SELECT ts::date AS d, SUM(total) AS total FROM sales
    WHERE merchant_id = 'M002' AND status = 'completed' AND sale_id NOT LIKE 'WA-%'
    GROUP BY 1)
SELECT ROUND(SUM(total) FILTER (WHERE d BETWEEN (now() AT TIME ZONE 'Asia/Kolkata')::date - 7 AND (now() AT TIME ZONE 'Asia/Kolkata')::date - 1)
             / SUM(total) FILTER (WHERE d BETWEEN (now() AT TIME ZONE 'Asia/Kolkata')::date - 14 AND (now() AT TIME ZONE 'Asia/Kolkata')::date - 8), 3)
       AS last_week_vs_week_before
FROM daily;
```

Expect `last_week_vs_week_before` = 0.800.

