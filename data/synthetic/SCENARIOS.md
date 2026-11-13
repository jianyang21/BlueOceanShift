# Planted demo scenarios

`python -m data.synthetic.generate --reset` plants these into the synthetic UPI data. Dates are relative to the
day you generate (IST). Run each SQL block with `psql` (or any client) right after generating.
`tests/test_synthetic_data.py` runs these exact blocks, so keep one `sql` block per scenario.

"Sales" everywhere means `direction = 'credit' AND status = 'success' AND counterparty_type = 'customer'`.

## 1. Sharma Kirana: a slow day, then a good one

`biz_sharma`. Two days ago, sales were under ₹5,000 (planted: ₹4,620). Yesterday's sales were 12% above the
same weekday last week.

```sql
WITH t AS (SELECT (now() AT TIME ZONE 'Asia/Kolkata')::date AS today),
daily AS (
    SELECT (ts AT TIME ZONE 'Asia/Kolkata')::date AS d, SUM(amount) AS total
    FROM transactions
    WHERE business_id = 'biz_sharma' AND direction = 'credit' AND status = 'success'
      AND counterparty_type = 'customer'
    GROUP BY 1)
SELECT (SELECT total FROM daily, t WHERE d = today - 2) AS two_days_ago,
       ROUND((SELECT total FROM daily, t WHERE d = today - 1)
             / (SELECT total FROM daily, t WHERE d = today - 8), 3) AS yesterday_vs_last_week;
```

Expect `two_days_ago` = 4620 and `yesterday_vs_last_week` = 1.120.

## 2. Sharma Kirana: a regular who stopped coming

`biz_sharma`. Selvi (`selvi.m@okdemo`) paid every 4 days for the whole year, then stopped 11 days ago.

```sql
WITH visits AS (
    SELECT DISTINCT (ts AT TIME ZONE 'Asia/Kolkata')::date AS d
    FROM transactions
    WHERE business_id = 'biz_sharma' AND payer_vpa = 'selvi.m@okdemo' AND direction = 'credit')
SELECT (now() AT TIME ZONE 'Asia/Kolkata')::date - MAX(d) AS days_since_last_visit,
       ROUND((MAX(d) - MIN(d))::numeric / (COUNT(*) - 1), 1) AS usual_gap_days,
       COUNT(*) AS visits
FROM visits;
```

Expect `days_since_last_visit` = 11 and `usual_gap_days` = 4.0.

## 3. Sharma Kirana: short for Monday's dairy payment

`biz_sharma`. The planned payment "Aavin milk (dairy)" is due every Monday. Projected UPI collections from today
up to (not including) next Monday are about ₹4,000 less than it. Projection rule: for each of those days, the
average sales of the same weekday over the previous 4 weeks. (The dairy amount is set from this projection when
the data is generated, so the scenario holds whichever day you generate on.)

```sql
WITH t AS (SELECT (now() AT TIME ZONE 'Asia/Kolkata')::date AS today),
daily AS (
    SELECT (ts AT TIME ZONE 'Asia/Kolkata')::date AS d, SUM(amount) AS total
    FROM transactions
    WHERE business_id = 'biz_sharma' AND direction = 'credit' AND status = 'success'
      AND counterparty_type = 'customer'
    GROUP BY 1),
ahead AS (SELECT t.today + i AS d FROM t, generate_series(0, 7 - EXTRACT(ISODOW FROM t.today)::int) AS i),
projection AS (
    SELECT SUM((SELECT COALESCE(SUM(total), 0) FROM daily
                WHERE daily.d IN (a.d - 7, a.d - 14, a.d - 21, a.d - 28)) / 4) AS projected
    FROM ahead a)
SELECT ROUND(projected) AS projected_collections,
       (SELECT amount FROM planned_payments WHERE business_id = 'biz_sharma' AND name LIKE 'Aavin%') AS dairy_payment,
       ROUND((SELECT amount FROM planned_payments WHERE business_id = 'biz_sharma' AND name LIKE 'Aavin%')
             - projected) AS shortfall
FROM projection;
```

Expect `shortfall` ≈ 4000.

## 4. Selvi Vegetables: close to the GST threshold

`biz_selvi_veg` (sells only exempt fresh vegetables). Sales over the last 365 days (including today) total
₹32 lakh, 80% of the ₹40 lakh registration threshold for goods.

```sql
SELECT SUM(amount) AS last_12_months
FROM transactions
WHERE business_id = 'biz_selvi_veg' AND direction = 'credit' AND status = 'success'
  AND counterparty_type = 'customer'
  AND (ts AT TIME ZONE 'Asia/Kolkata')::date > (now() AT TIME ZONE 'Asia/Kolkata')::date - 365;
```

Expect `last_12_months` = 3200000 (± a few hundred rupees of rounding).

## 5. Pune Megamart: sales slipping

`biz_megamart`. Sales over the last 7 full days (yesterday and the 6 days before) are about 20% lower than the
7 days before that. This is what the advisory alert "warn me if sales are slipping" should catch.

```sql
WITH t AS (SELECT (now() AT TIME ZONE 'Asia/Kolkata')::date AS today),
daily AS (
    SELECT (ts AT TIME ZONE 'Asia/Kolkata')::date AS d, SUM(amount) AS total
    FROM transactions
    WHERE business_id = 'biz_megamart' AND direction = 'credit' AND status = 'success'
      AND counterparty_type = 'customer'
    GROUP BY 1)
SELECT ROUND(SUM(total) FILTER (WHERE d BETWEEN today - 7 AND today - 1)
             / SUM(total) FILTER (WHERE d BETWEEN today - 14 AND today - 8), 3) AS last_week_vs_week_before
FROM daily, t;
```

Expect `last_week_vs_week_before` = 0.800.

## Not planted, but true of the data

- 1–2% of customer payments failed (`status = 'failed'`).
- A few personal transfers a month from family members, in round amounts (`counterparty_type = 'personal'`).
- Festival lifts on Pongal, Ganesh Chaturthi and Diwali (`data/synthetic/festivals.py`), and +10% on the 1st–5th.
- Regular customers (fixed handles, 1–7 days between visits) make up about 28% of Sharma's payments, 19% of
  Selvi Vegetables' and 4% of Megamart's. The build plan asked for 60–70%, but with 30–50 regulars visiting every
  1–7 days that can't add up to 60–600 payments a day; the visit pattern was kept.
- Past planned payments appear as `debit` rows with `counterparty_type = 'supplier'`.
