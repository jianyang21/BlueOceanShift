-- Inventory workflow additions on top of the dataset's post_load.sql.
-- Idempotent: safe to re-run.
--
-- 1. Stock status is computed in ONE place (inv_recalc) so purchase and sale paths agree:
--      out_of_stock  qty <= 0
--      low           qty < reorder_level
--      ok            otherwise
--    and days_of_cover = qty / avg_daily_sales_14d (used by the low_stock alert rule).
-- 2. Purchases add stock (replaces the dataset's trigger function, same behaviour + cover/status).
-- 3. Sales remove stock (the dataset had no sale-side trigger).
-- Historical rows were bulk-loaded before these triggers existed, so they are not re-applied.

-- re-runnable: 003 changes the return type, so drop the newer version first
DROP FUNCTION IF EXISTS inv_recalc(text, text, numeric);

CREATE OR REPLACE FUNCTION inv_recalc(p_merchant text, p_sku text, p_delta numeric) RETURNS void AS $$
  UPDATE inventory
     SET qty_on_hand   = qty_on_hand + p_delta,
         days_of_cover = CASE WHEN avg_daily_sales_14d > 0
                              THEN round(greatest(qty_on_hand + p_delta, 0) / avg_daily_sales_14d, 1) END,
         status        = CASE WHEN qty_on_hand + p_delta <= 0 THEN 'out_of_stock'
                              WHEN qty_on_hand + p_delta < reorder_level THEN 'low'
                              ELSE 'ok' END,
         updated_at    = now()
   WHERE merchant_id = p_merchant AND sku = p_sku;
$$ LANGUAGE sql;

CREATE OR REPLACE FUNCTION apply_purchase_item() RETURNS trigger AS $$
BEGIN
  PERFORM inv_recalc(NEW.merchant_id, NEW.sku, NEW.qty);
  IF NEW.expiry IS NOT NULL AND NEW.expiry ~ '^\d{2}/\d{4}$' THEN   -- pharmacy "MM/YYYY": track nearest expiry
    UPDATE inventory SET nearest_expiry = least(coalesce(nearest_expiry, 'infinity'::date),
                         (to_date(NEW.expiry, 'MM/YYYY') + interval '1 month - 1 day')::date)
     WHERE merchant_id = NEW.merchant_id AND sku = NEW.sku;
  END IF;
  INSERT INTO inventory_movements (merchant_id, sku, date, type, qty, ref_id)
  VALUES (NEW.merchant_id, NEW.sku, current_date, 'purchase_in', NEW.qty, NEW.purchase_id);
  RETURN NEW;
END $$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION apply_sale_item() RETURNS trigger AS $$
DECLARE m text;
BEGIN
  SELECT merchant_id INTO m FROM sales WHERE sale_id = NEW.sale_id;
  PERFORM inv_recalc(m, NEW.sku, -NEW.qty);
  INSERT INTO inventory_movements (merchant_id, sku, date, type, qty, ref_id)
  VALUES (m, NEW.sku, current_date, 'sale_out', -NEW.qty, NEW.sale_id);
  RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_sale_item_stock ON sale_items;
CREATE TRIGGER trg_sale_item_stock AFTER INSERT ON sale_items
FOR EACH ROW EXECUTE FUNCTION apply_sale_item();

-- where extracted bills land before they touch stock (WhatsApp "confirm?" step)
CREATE TABLE IF NOT EXISTS bill_extractions (
  extraction_id  bigserial PRIMARY KEY,
  merchant_id    text REFERENCES merchants,
  sender_phone   text,
  direction      text CHECK (direction IN ('purchase', 'sale')),
  source_file    text,
  extracted      jsonb,          -- raw model output
  validated      jsonb,          -- after SKU mapping + arithmetic checks
  issues         jsonb,          -- e.g. [{"type":"total_mismatch",...}]
  status         text DEFAULT 'pending_confirmation'
                 CHECK (status IN ('pending_confirmation', 'confirmed', 'rejected', 'ingested')),
  ingested_ref   text,           -- purchase_id / sale_id once applied
  created_at     timestamp DEFAULT now(),
  confirmed_at   timestamp
);
GRANT SELECT ON bill_extractions TO bot_readonly;
