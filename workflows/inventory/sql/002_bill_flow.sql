-- WhatsApp bill flow: photo -> extraction -> (questions) -> sale/purchase rows -> stock triggers -> Debezium.
-- Idempotent: safe to re-run.

ALTER TABLE bill_extractions
  ADD COLUMN IF NOT EXISTS employee_id  text,
  ADD COLUMN IF NOT EXISTS image_sha256 text,
  ADD COLUMN IF NOT EXISTS engine       text,
  ADD COLUMN IF NOT EXISTS questions    jsonb,     -- what we asked the merchant (and the default answers)
  ADD COLUMN IF NOT EXISTS answers      jsonb,     -- what they replied
  ADD COLUMN IF NOT EXISTS ingested_at  timestamp;

ALTER TABLE bill_extractions DROP CONSTRAINT IF EXISTS bill_extractions_status_check;
ALTER TABLE bill_extractions ADD CONSTRAINT bill_extractions_status_check
  CHECK (status IN ('pending_confirmation', 'confirmed', 'rejected', 'ingested', 'undone'));

-- the same photo forwarded twice must not move stock twice
CREATE UNIQUE INDEX IF NOT EXISTS bill_extractions_one_per_image
  ON bill_extractions (merchant_id, image_sha256) WHERE status NOT IN ('rejected', 'undone');

-- Correction memory: what this shop writes -> what it means.
--   kind 'item':     normalised written name ("u kilangu", "உ.கி") -> sku
--   kind 'supplier': normalised bill header                    -> supplier_id
-- confirmations: times the merchant accepted this mapping (incl. bills saved without being undone)
-- corrections:   times the merchant had to pick it over our guess
-- A mapping is trusted (asked no more) at >= 2 confirmations with no competing value; a correction that picks a
-- different value resets the old one to 0, so one wrong lesson can never silently stick.
CREATE TABLE IF NOT EXISTS shop_memory (
  merchant_id   text REFERENCES merchants,
  kind          text CHECK (kind IN ('item', 'supplier')),
  key           text,
  value         text,
  confirmations int DEFAULT 0,
  corrections   int DEFAULT 0,
  last_writer   text,
  first_seen    timestamp DEFAULT now(),
  last_seen     timestamp DEFAULT now(),
  PRIMARY KEY (merchant_id, kind, key, value)
);

-- UNDO: put stock back exactly as the bill moved it (rows stay for the audit trail)
CREATE OR REPLACE FUNCTION undo_bill(p_extraction bigint) RETURNS text AS $$
DECLARE e bill_extractions; r record;
BEGIN
  SELECT * INTO e FROM bill_extractions WHERE extraction_id = p_extraction FOR UPDATE;
  IF e.status IS DISTINCT FROM 'ingested' THEN
    RETURN 'not_ingested';
  END IF;
  IF e.direction = 'sale' THEN
    FOR r IN SELECT sku, qty FROM sale_items WHERE sale_id = e.ingested_ref LOOP
      PERFORM inv_recalc(e.merchant_id, r.sku, r.qty);
      INSERT INTO inventory_movements (merchant_id, sku, date, type, qty, ref_id)
      VALUES (e.merchant_id, r.sku, current_date, 'sale_undone', r.qty, e.ingested_ref);
    END LOOP;
    UPDATE sales SET status = 'cancelled' WHERE sale_id = e.ingested_ref;
  ELSE
    FOR r IN SELECT sku, qty FROM purchase_items WHERE purchase_id = e.ingested_ref LOOP
      PERFORM inv_recalc(e.merchant_id, r.sku, -r.qty);
      INSERT INTO inventory_movements (merchant_id, sku, date, type, qty, ref_id)
      VALUES (e.merchant_id, r.sku, current_date, 'purchase_undone', -r.qty, e.ingested_ref);
    END LOOP;
    UPDATE purchases SET paid_status = 'undone' WHERE purchase_id = e.ingested_ref;
  END IF;
  UPDATE bill_extractions SET status = 'undone' WHERE extraction_id = p_extraction;
  RETURN 'undone';
END $$ LANGUAGE plpgsql;

GRANT SELECT ON shop_memory TO bot_readonly;
