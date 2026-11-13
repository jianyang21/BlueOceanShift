-- Stock can never go below zero + the tables the alert worker needs. Idempotent.
--
-- If a bill sells more than the system thinks is on the shelf, the shelf was miscounted (or a purchase was never
-- entered). Stock stops at 0 and the gap is recorded in inventory.shortfall, so the Debezium change event itself
-- tells the alert worker "ask the owner to recount".

ALTER TABLE inventory ADD COLUMN IF NOT EXISTS shortfall numeric(12,3) DEFAULT 0;   -- set on the update that hit 0

DROP FUNCTION IF EXISTS inv_recalc(text, text, numeric);
CREATE OR REPLACE FUNCTION inv_recalc(p_merchant text, p_sku text, p_delta numeric) RETURNS numeric AS $$
-- returns the change actually applied (smaller than asked when stock would go negative)
DECLARE cur numeric; newq numeric;
BEGIN
  SELECT qty_on_hand INTO cur FROM inventory WHERE merchant_id = p_merchant AND sku = p_sku FOR UPDATE;
  IF NOT FOUND THEN
    RETURN 0;
  END IF;
  newq := greatest(cur + p_delta, 0);
  UPDATE inventory
     SET qty_on_hand   = newq,
         shortfall     = greatest(-(cur + p_delta), 0),
         days_of_cover = CASE WHEN avg_daily_sales_14d > 0 THEN round(newq / avg_daily_sales_14d, 1) END,
         status        = CASE WHEN newq <= 0 THEN 'out_of_stock'
                              WHEN newq < reorder_level THEN 'low'
                              ELSE 'ok' END,
         updated_at    = now()
   WHERE merchant_id = p_merchant AND sku = p_sku;
  RETURN newq - cur;
END $$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION apply_purchase_item() RETURNS trigger AS $$
DECLARE applied numeric;
BEGIN
  applied := inv_recalc(NEW.merchant_id, NEW.sku, NEW.qty);
  IF NEW.expiry IS NOT NULL AND NEW.expiry ~ '^\d{2}/\d{4}$' THEN
    UPDATE inventory SET nearest_expiry = least(coalesce(nearest_expiry, 'infinity'::date),
                         (to_date(NEW.expiry, 'MM/YYYY') + interval '1 month - 1 day')::date)
     WHERE merchant_id = NEW.merchant_id AND sku = NEW.sku;
  END IF;
  INSERT INTO inventory_movements (merchant_id, sku, date, type, qty, ref_id)
  VALUES (NEW.merchant_id, NEW.sku, current_date, 'purchase_in', applied, NEW.purchase_id);
  RETURN NEW;
END $$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION apply_sale_item() RETURNS trigger AS $$
DECLARE m text; applied numeric;
BEGIN
  SELECT merchant_id INTO m FROM sales WHERE sale_id = NEW.sale_id;
  applied := inv_recalc(m, NEW.sku, -NEW.qty);          -- movement logs what really left the system
  INSERT INTO inventory_movements (merchant_id, sku, date, type, qty, ref_id)
  VALUES (m, NEW.sku, current_date, 'sale_out', applied, NEW.sale_id);
  RETURN NEW;
END $$ LANGUAGE plpgsql;

-- UNDO reverses exactly what each bill moved (so a sale that was capped at 0 does not inflate stock when undone)
CREATE OR REPLACE FUNCTION undo_bill(p_extraction bigint) RETURNS text AS $$
DECLARE e bill_extractions; r record;
BEGIN
  SELECT * INTO e FROM bill_extractions WHERE extraction_id = p_extraction FOR UPDATE;
  IF e.status IS DISTINCT FROM 'ingested' THEN
    RETURN 'not_ingested';
  END IF;
  FOR r IN SELECT sku, sum(qty) AS moved FROM inventory_movements
            WHERE ref_id = e.ingested_ref AND merchant_id = e.merchant_id GROUP BY sku LOOP
    IF r.moved <> 0 THEN
      PERFORM inv_recalc(e.merchant_id, r.sku, -r.moved);
      INSERT INTO inventory_movements (merchant_id, sku, date, type, qty, ref_id)
      VALUES (e.merchant_id, r.sku, current_date, e.direction || '_undone', -r.moved, e.ingested_ref);
    END IF;
  END LOOP;
  IF e.direction = 'sale' THEN
    UPDATE sales SET status = 'cancelled' WHERE sale_id = e.ingested_ref;
  ELSE
    UPDATE purchases SET paid_status = 'undone' WHERE purchase_id = e.ingested_ref;
  END IF;
  UPDATE bill_extractions SET status = 'undone' WHERE extraction_id = p_extraction;
  RETURN 'undone';
END $$ LANGUAGE plpgsql;

-- every alert the worker raised (dedupe + audit; the dashboard reads this)
CREATE TABLE IF NOT EXISTS stock_alerts (
  alert_id    bigserial PRIMARY KEY,
  merchant_id text REFERENCES merchants,
  sku         text,
  level       text CHECK (level IN ('low', 'critical', 'out_of_stock', 'recount', 'back_in_stock', 'near_expiry')),
  qty         numeric(12,3),
  message     text,
  sent_to     text,
  created_at  timestamp DEFAULT now()
);
CREATE INDEX IF NOT EXISTS stock_alerts_recent ON stock_alerts (merchant_id, sku, created_at DESC);
GRANT SELECT ON stock_alerts TO bot_readonly;
