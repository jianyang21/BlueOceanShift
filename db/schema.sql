-- PostgreSQL 16
-- Runs automatically on first `docker compose up` (fresh volume).
-- After changing this file: `docker compose down -v && docker compose up -d --wait && python -m db.seed`

-- =========================================================================
-- RBAC  (database is the source of truth; Redis caches it - see rbac/store.py)
-- =========================================================================

-- A merchant: anything from a single kirana to a large-format store.
CREATE TABLE IF NOT EXISTS businesses (
    business_id    VARCHAR(64)  PRIMARY KEY DEFAULT gen_random_uuid()::text,
    name           TEXT         NOT NULL,
    business_type  VARCHAR(32)  NOT NULL DEFAULT 'kirana',   -- kirana / supermarket / chain / wholesale ...
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- A department belongs to one business and covers exactly one domain.
CREATE TABLE IF NOT EXISTS departments (
    department_id  VARCHAR(64)  PRIMARY KEY DEFAULT gen_random_uuid()::text,
    business_id    VARCHAR(64)  NOT NULL REFERENCES businesses(business_id) ON DELETE CASCADE,
    name           TEXT         NOT NULL,
    domain         VARCHAR(32)  NOT NULL CHECK (domain IN ('finance', 'inventory')),
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    UNIQUE (business_id, department_id)          -- target for the composite FKs below
);

-- A person, identified by their WhatsApp number (digits only, with country code: 919876543210).
CREATE TABLE IF NOT EXISTS users (
    user_id        VARCHAR(64)  PRIMARY KEY DEFAULT gen_random_uuid()::text,
    phone          VARCHAR(20)  NOT NULL UNIQUE CHECK (phone ~ '^[0-9]{8,15}$'),
    name           TEXT         NOT NULL,
    is_active      BOOLEAN      NOT NULL DEFAULT TRUE,
    -- For people in more than one business: the one they're acting for ("switch to ..."). NULL = not chosen.
    active_business_id VARCHAR(64) REFERENCES businesses(business_id) ON DELETE SET NULL,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- The RBAC record: who works where, in what role.
--   owner        -> whole business, every domain (department_id must be NULL)
--   dept_manager -> one department (department_id required)
--   staff        -> one department (department_id required)
-- Someone in two departments gets two rows.
CREATE TABLE IF NOT EXISTS memberships (
    membership_id  BIGSERIAL    PRIMARY KEY,
    user_id        VARCHAR(64)  NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    business_id    VARCHAR(64)  NOT NULL REFERENCES businesses(business_id) ON DELETE CASCADE,
    role           VARCHAR(32)  NOT NULL CHECK (role IN ('owner', 'dept_manager', 'staff')),
    department_id  VARCHAR(64),
    valid_until    TIMESTAMPTZ,                  -- NULL = permanent; set for seasonal/temporary staff
    is_active      BOOLEAN      NOT NULL DEFAULT TRUE,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    FOREIGN KEY (business_id, department_id)
        REFERENCES departments(business_id, department_id) ON DELETE CASCADE,
    CONSTRAINT owner_has_no_department
        CHECK ((role = 'owner') = (department_id IS NULL))
);

-- One role per person per department (or per business for owners).
CREATE UNIQUE INDEX IF NOT EXISTS uq_memberships_user_scope
    ON memberships (user_id, business_id, COALESCE(department_id, ''));

-- Loader query: all memberships of a user.
CREATE INDEX IF NOT EXISTS idx_memberships_user
    ON memberships (user_id) WHERE is_active;

-- Audience lookup: everyone in a department / business.
CREATE INDEX IF NOT EXISTS idx_memberships_department
    ON memberships (department_id) WHERE is_active;
CREATE INDEX IF NOT EXISTS idx_memberships_business
    ON memberships (business_id) WHERE is_active;

-- Every gate decision, allowed or denied.
CREATE TABLE IF NOT EXISTS audit_log (
    audit_id         BIGSERIAL    PRIMARY KEY,
    ts               TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    phone            VARCHAR(20)  NOT NULL,
    user_id          VARCHAR(64),
    business_id      VARCHAR(64),
    permission       VARCHAR(64)  NOT NULL,
    domain           VARCHAR(32),
    requested_scope  VARCHAR(32),
    granted_scope    VARCHAR(32),
    allowed          BOOLEAN      NOT NULL,
    reason           TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_user_ts     ON audit_log (user_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_audit_business_ts ON audit_log (business_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_audit_denied_ts   ON audit_log (ts DESC) WHERE NOT allowed;

-- =========================================================================
-- Alerts
-- =========================================================================
CREATE TABLE IF NOT EXISTS alerts (
    alert_id       VARCHAR(255) PRIMARY KEY,
    business_id    VARCHAR(64)  NOT NULL REFERENCES businesses(business_id) ON DELETE CASCADE,
    created_by     VARCHAR(64)  NOT NULL REFERENCES users(user_id),
    alert_type     VARCHAR(32)  NOT NULL
                   CHECK (alert_type IN ('threshold', 'scheduled', 'advisory')),
    domain         VARCHAR(32)  NOT NULL CHECK (domain IN ('finance', 'inventory', 'general')),
    -- Who receives it. Resolved to people at fire time from memberships, so joiners/leavers are handled.
    scope          VARCHAR(32)  NOT NULL CHECK (scope IN ('personal', 'department', 'business')),
    department_id  VARCHAR(64),
    rule           JSONB        NOT NULL,        -- validated by workflows/alerts/models.py
    source_text    TEXT,                         -- original user message, for audit/debug
    visible_ppl    JSONB        NOT NULL DEFAULT '[]'::jsonb,   -- extra people named in the message (non-personal scope only)
    is_active      BOOLEAN      NOT NULL DEFAULT TRUE,
    -- workers/alert_runner.py: when to check/fire next (scheduled alerts, end-of-day thresholds,
    -- nightly advisories; NULL = every tick or not set up yet), and when it last fired (cooldowns).
    next_run_at    TIMESTAMPTZ,
    last_fired_at  TIMESTAMPTZ,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    FOREIGN KEY (business_id, department_id)
        REFERENCES departments(business_id, department_id) ON DELETE CASCADE,
    CONSTRAINT rule_type_matches  CHECK (rule->>'alert_type' = alert_type),
    CONSTRAINT department_scope   CHECK ((scope = 'department') = (department_id IS NOT NULL))
);

-- Scheduler / nightly advisory job: "load all active alerts of type X".
CREATE INDEX IF NOT EXISTS idx_alerts_active_type
    ON alerts (alert_type) WHERE is_active;

-- Alert runner: "which alerts are due?"
CREATE INDEX IF NOT EXISTS idx_alerts_due
    ON alerts (next_run_at) WHERE is_active;

-- "Show me my alerts", newest first.
CREATE INDEX IF NOT EXISTS idx_alerts_creator_created
    ON alerts (created_by, created_at DESC);

-- "Alerts in this business / department".
CREATE INDEX IF NOT EXISTS idx_alerts_business_scope
    ON alerts (business_id, scope, department_id) WHERE is_active;

-- Kafka stream evaluator: an event for (business, entity, metric) arrives ->
-- find matching active threshold rules without scanning the table.
CREATE INDEX IF NOT EXISTS idx_alerts_threshold_lookup
    ON alerts (business_id, (rule->>'entity'), (rule->>'metric'))
    WHERE alert_type = 'threshold' AND is_active;

-- Advisory alerts: "which advisory alerts in this business watch metric X?"
CREATE INDEX IF NOT EXISTS idx_alerts_advisory_lookup
    ON alerts (business_id, (rule->>'metric'))
    WHERE alert_type = 'advisory' AND is_active;

-- "Which alerts name person X?"  (visible_ppl @> '["Ravi"]')
CREATE INDEX IF NOT EXISTS idx_alerts_visible_ppl
    ON alerts USING GIN (visible_ppl jsonb_path_ops);

-- One row per alert notification sent on WhatsApp. Lets a "STOP" reply find
-- the alert the user was most recently notified about.
CREATE TABLE IF NOT EXISTS alert_deliveries (
    delivery_id    BIGSERIAL    PRIMARY KEY,
    alert_id       VARCHAR(255) NOT NULL REFERENCES alerts(alert_id) ON DELETE CASCADE,
    user_id        VARCHAR(64)  NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    sent_at        TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_alert_deliveries_user_sent
    ON alert_deliveries (user_id, sent_at DESC);

-- People who replied STOP to a shared (department/business) alert they didn't create.
-- The alert stays active for everyone else. (Creators and personal alerts are deactivated instead.)
CREATE TABLE IF NOT EXISTS alert_unsubscribes (
    alert_id       VARCHAR(255) NOT NULL REFERENCES alerts(alert_id) ON DELETE CASCADE,
    user_id        VARCHAR(64)  NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    PRIMARY KEY (alert_id, user_id)
);

-- One number per day for each series an advisory alert watches (workflows/alerts/series.py).
-- The nightly advisory check reads its history from here instead of re-scanning bills / payments.
--   entity = '' for the whole business, else the item's sku.
-- Flow metrics (sales, collections) are computed from the source rows once per past day;
-- level metrics (stock) are a reading taken each night, so their history starts when they are first watched.
CREATE TABLE IF NOT EXISTS daily_metrics (
    business_id    VARCHAR(64)    NOT NULL REFERENCES businesses(business_id) ON DELETE CASCADE,
    metric         VARCHAR(32)    NOT NULL,
    entity         VARCHAR(64)    NOT NULL DEFAULT '',
    day            DATE           NOT NULL,
    value          NUMERIC(14,3)  NOT NULL,
    updated_at     TIMESTAMPTZ    NOT NULL DEFAULT NOW(),
    PRIMARY KEY (business_id, metric, entity, day)
);

-- =========================================================================
-- Paytm UPI data. Synthetic for now (data/synthetic/), so is_synthetic marks
-- the rows `python -m data.synthetic.generate --reset` may delete.
-- =========================================================================
CREATE TABLE IF NOT EXISTS transactions (
    txn_id             VARCHAR(40)    PRIMARY KEY,
    business_id        VARCHAR(64)    NOT NULL REFERENCES businesses(business_id) ON DELETE CASCADE,
    ts                 TIMESTAMPTZ    NOT NULL,
    amount             NUMERIC(12,2)  NOT NULL CHECK (amount > 0),
    direction          VARCHAR(8)     NOT NULL CHECK (direction IN ('credit', 'debit')),
    status             VARCHAR(8)     NOT NULL CHECK (status IN ('success', 'failed')),
    payer_vpa          TEXT,          -- the other side's UPI handle (for debits: who was paid)
    payer_name         TEXT,
    counterparty_type  VARCHAR(10)    NOT NULL CHECK (counterparty_type IN ('customer', 'personal', 'supplier')),
    is_synthetic       BOOLEAN        NOT NULL DEFAULT TRUE
);

CREATE INDEX IF NOT EXISTS idx_transactions_business_ts ON transactions (business_id, ts);
CREATE INDEX IF NOT EXISTS idx_transactions_business_payer_ts ON transactions (business_id, payer_vpa, ts);

-- Known outflows (dairy every Monday, rent on the 5th) for the cash-flow forecast.
CREATE TABLE IF NOT EXISTS planned_payments (
    payment_id     BIGSERIAL      PRIMARY KEY,
    business_id    VARCHAR(64)    NOT NULL REFERENCES businesses(business_id) ON DELETE CASCADE,
    name           TEXT           NOT NULL,
    amount         NUMERIC(12,2)  NOT NULL CHECK (amount > 0),
    schedule       VARCHAR(8)     NOT NULL CHECK (schedule IN ('weekly', 'monthly')),
    weekday        SMALLINT       CHECK (weekday BETWEEN 0 AND 6),        -- weekly: 0 = Monday
    day_of_month   SMALLINT       CHECK (day_of_month BETWEEN 1 AND 28),  -- monthly
    is_synthetic   BOOLEAN        NOT NULL DEFAULT TRUE,
    CONSTRAINT weekly_has_weekday   CHECK ((schedule = 'weekly') = (weekday IS NOT NULL)),
    CONSTRAINT monthly_has_day      CHECK ((schedule = 'monthly') = (day_of_month IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_planned_payments_business ON planned_payments (business_id);
