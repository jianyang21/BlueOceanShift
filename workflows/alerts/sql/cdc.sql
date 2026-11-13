-- CDC for alerts: Debezium streams ONLY the tables that active alerts need.
--
--   alerts (threshold, active) --metric--> alert_metric_tables --> publication dbz_alerts --> Debezium --> Kafka
--
-- Whenever alerts (or the built-in stock rules) change, alerts_sync_publication_now() recomputes the table
-- set and ADDs / DROPs tables on the publication. Debezium (pgoutput) picks the change up on the live
-- replication slot, so a new alert's table starts streaming without restarting anything.
-- Re-runnable. Needs the user that owns the shop tables (ALTER PUBLICATION ADD TABLE requires table ownership);
-- the sync function is SECURITY DEFINER so the bot's own inserts into `alerts` can fire it.

-- metric name/alias -> tables. Filled from workflows/alerts/metrics.py by metrics.install().
CREATE TABLE IF NOT EXISTS alert_metric_tables (
    metric  TEXT PRIMARY KEY,
    tables  TEXT[] NOT NULL
);

-- Last evaluation of each threshold alert: it fires only when the condition goes false -> true.
CREATE TABLE IF NOT EXISTS alert_state (
    alert_id    VARCHAR(255) PRIMARY KEY REFERENCES alerts(alert_id) ON DELETE CASCADE,
    is_true     BOOLEAN      NOT NULL,
    last_value  NUMERIC,
    checked_at  TIMESTAMPTZ  NOT NULL DEFAULT now()
);
-- daily "still below" reminders (workflows/alerts/reminders.py): last time one was attempted
ALTER TABLE alert_state ADD COLUMN IF NOT EXISTS reminded_at TIMESTAMPTZ;

-- Debezium heartbeat (heartbeat.action.query in application.properties). If the watched tables are quiet
-- while the rest of the database is busy, Debezium receives nothing, never confirms a newer position, and
-- Postgres keeps every WAL file for the slot - the disk fills. Writing this one row every few seconds puts
-- a change in the stream, so the slot keeps advancing. Always in the publication; the consumer ignores it.
CREATE TABLE IF NOT EXISTS debezium_heartbeat (
    id  INT PRIMARY KEY,
    ts  TIMESTAMPTZ NOT NULL DEFAULT now()
);

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_publication WHERE pubname = 'dbz_alerts') THEN
        CREATE PUBLICATION dbz_alerts;              -- starts empty; tables are added per alert
    END IF;
END $$;

-- The tables active alerts need right now.
CREATE OR REPLACE FUNCTION alerts_wanted_tables() RETURNS TEXT[]
LANGUAGE plpgsql STABLE SET search_path = public AS $$
DECLARE
    want TEXT[];
    builtin BOOLEAN := FALSE;
BEGIN
    SELECT coalesce(array_agg(DISTINCT t), '{}') INTO want
    FROM alerts a
    JOIN alert_metric_tables m ON m.metric = lower(trim(a.rule->>'metric'))
    CROSS JOIN LATERAL unnest(m.tables) AS t
    WHERE a.is_active AND a.alert_type = 'threshold';

    -- Built-in stock warnings (low / dangerously low / out of stock) are alerts too: stream `inventory`
    -- while any shop has an enabled stock rule.
    IF to_regclass('public.alert_rules') IS NOT NULL THEN
        EXECUTE 'SELECT EXISTS (SELECT 1 FROM alert_rules WHERE enabled)' INTO builtin;
    END IF;
    IF builtin THEN
        want := array_append(want, 'inventory');
    END IF;
    want := array_append(want, 'debezium_heartbeat');

    RETURN ARRAY(SELECT DISTINCT t FROM unnest(want) t WHERE to_regclass('public.' || t) IS NOT NULL ORDER BY 1);
END $$;

-- Make dbz_alerts publish exactly alerts_wanted_tables(). Returns the resulting table list.
CREATE OR REPLACE FUNCTION alerts_sync_publication_now() RETURNS TEXT[]
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE
    want TEXT[] := alerts_wanted_tables();
    have TEXT[];
    t    TEXT;
BEGIN
    have := ARRAY(SELECT tablename::text FROM pg_publication_tables
                  WHERE pubname = 'dbz_alerts' AND schemaname = 'public');
    FOR t IN SELECT unnest(want) EXCEPT SELECT unnest(have) LOOP
        EXECUTE format('ALTER PUBLICATION dbz_alerts ADD TABLE public.%I', t);
        RAISE NOTICE 'dbz_alerts: now streaming %', t;
    END LOOP;
    FOR t IN SELECT unnest(have) EXCEPT SELECT unnest(want) LOOP
        EXECUTE format('ALTER PUBLICATION dbz_alerts DROP TABLE public.%I', t);
        RAISE NOTICE 'dbz_alerts: stopped streaming %', t;
    END LOOP;
    RETURN want;
END $$;

CREATE OR REPLACE FUNCTION alerts_sync_publication() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM alerts_sync_publication_now();
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS alerts_sync_publication ON alerts;
CREATE TRIGGER alerts_sync_publication
    AFTER INSERT OR DELETE OR UPDATE OF is_active, rule, alert_type ON alerts
    FOR EACH STATEMENT EXECUTE FUNCTION alerts_sync_publication();

DROP TRIGGER IF EXISTS alerts_sync_publication ON alert_metric_tables;
CREATE TRIGGER alerts_sync_publication
    AFTER INSERT OR DELETE OR UPDATE ON alert_metric_tables
    FOR EACH STATEMENT EXECUTE FUNCTION alerts_sync_publication();

DO $$ BEGIN
    IF to_regclass('public.alert_rules') IS NOT NULL THEN
        DROP TRIGGER IF EXISTS alerts_sync_publication ON alert_rules;
        CREATE TRIGGER alerts_sync_publication
            AFTER INSERT OR DELETE OR UPDATE OF enabled ON alert_rules
            FOR EACH STATEMENT EXECUTE FUNCTION alerts_sync_publication();
    END IF;
END $$;

-- The old inventory-only slot (Debezium -> Redis) is no longer read. An unread slot makes Postgres keep
-- WAL forever, so drop it when nothing is attached to it.
DO $$ BEGIN
    PERFORM pg_drop_replication_slot(slot_name) FROM pg_replication_slots
    WHERE slot_name = 'dbz_inventory' AND NOT active;
EXCEPTION WHEN insufficient_privilege THEN
    RAISE NOTICE 'could not drop old replication slot dbz_inventory (needs REPLICATION); drop it by hand';
END $$;

SELECT alerts_sync_publication_now();
