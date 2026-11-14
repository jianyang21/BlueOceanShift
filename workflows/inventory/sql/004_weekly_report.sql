-- Weekly shop report + dashboard links. Idempotent.

-- One random secret per database, used to sign dashboard links (so no extra env var is needed).
-- Changing it makes every link already sent stop working.
CREATE TABLE IF NOT EXISTS dashboard_secret (
  id      int PRIMARY KEY CHECK (id = 1),
  secret  text NOT NULL
);

-- One row per shop per report week: the Sunday job claims the row before sending, so a restart, a second
-- process or a manual run can never send the same week twice.
CREATE TABLE IF NOT EXISTS report_runs (
  business_id  varchar(64) NOT NULL,
  period_end   date        NOT NULL,      -- last day the report covers
  sent_at      timestamptz NOT NULL DEFAULT now(),
  recipients   int         NOT NULL DEFAULT 0,
  PRIMARY KEY (business_id, period_end)
);
