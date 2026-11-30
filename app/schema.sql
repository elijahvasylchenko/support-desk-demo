-- Lumen Home support desk schema. Idempotent: safe to run on every start.

CREATE TABLE IF NOT EXISTS orders (
    id                text PRIMARY KEY,               -- e.g. LH-10023
    customer_name     text NOT NULL,
    customer_email    text NOT NULL,
    items             jsonb NOT NULL,                 -- [{sku, name, qty, price}]
    total             numeric(10,2) NOT NULL,
    refunded_amount   numeric(10,2) NOT NULL DEFAULT 0,
    status            text NOT NULL CHECK (status IN ('processing','shipped','delivered','returned','cancelled')),
    shipping_address  text NOT NULL,
    carrier           text,
    tracking_number   text,
    created_at        timestamptz NOT NULL,
    shipped_at        timestamptz,
    delivered_at      timestamptz
);
CREATE INDEX IF NOT EXISTS orders_email_idx ON orders (customer_email);

CREATE TABLE IF NOT EXISTS kb_docs (
    id        serial PRIMARY KEY,
    slug      text UNIQUE NOT NULL,
    title     text NOT NULL,
    category  text NOT NULL,
    body      text NOT NULL,
    tsv       tsvector GENERATED ALWAYS AS (
                  setweight(to_tsvector('english', title), 'A') ||
                  setweight(to_tsvector('english', body), 'B')
              ) STORED
);
CREATE INDEX IF NOT EXISTS kb_docs_tsv_idx ON kb_docs USING gin (tsv);

CREATE TABLE IF NOT EXISTS tickets (
    id              serial PRIMARY KEY,
    external_id     text UNIQUE NOT NULL,            -- T-0001, matches ground truth
    customer_name   text NOT NULL,
    customer_email  text NOT NULL,
    order_ref       text,                            -- as written by the customer, may be missing or wrong
    subject         text NOT NULL,
    body            text NOT NULL,
    status          text NOT NULL DEFAULT 'new'
                    CHECK (status IN ('new','processing','awaiting_approval','resolved','needs_human','failed')),
    category        text,
    urgency         text,
    sentiment       text,
    draft_reply     text,
    final_reply     text,
    summary         text,                            -- supervisor's final outcome
    created_at      timestamptz NOT NULL DEFAULT now(),
    started_at      timestamptz,
    finished_at     timestamptz,
    resolved_at     timestamptz
);
CREATE INDEX IF NOT EXISTS tickets_status_idx ON tickets (status);

CREATE TABLE IF NOT EXISTS agent_runs (
    id                     serial PRIMARY KEY,
    ticket_id              int NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    parent_run_id          int REFERENCES agent_runs(id) ON DELETE CASCADE,
    agent                  text NOT NULL,
    model                  text,
    session_id             text,
    tool_use_id            text,                     -- Agent tool_use id that spawned a subagent
    input_tokens           int NOT NULL DEFAULT 0,
    output_tokens          int NOT NULL DEFAULT 0,
    cache_read_tokens      int NOT NULL DEFAULT 0,
    cache_creation_tokens  int NOT NULL DEFAULT 0,
    cost_usd               numeric(12,6) NOT NULL DEFAULT 0,
    duration_ms            int,
    num_turns              int,
    result                 text,                     -- success / error_max_turns / killed / ...
    output                 text,
    started_at             timestamptz NOT NULL DEFAULT now(),
    finished_at            timestamptz
);
CREATE INDEX IF NOT EXISTS agent_runs_ticket_idx ON agent_runs (ticket_id);

CREATE TABLE IF NOT EXISTS tool_calls (
    id          serial PRIMARY KEY,
    ticket_id   int REFERENCES tickets(id) ON DELETE CASCADE,
    run_id      int REFERENCES agent_runs(id) ON DELETE CASCADE,
    agent       text NOT NULL,                       -- supervisor / triage / ... / human / cli
    tool        text NOT NULL,
    tool_use_id text,
    input       jsonb NOT NULL DEFAULT '{}',
    output      jsonb,
    decision    text NOT NULL CHECK (decision IN ('allowed','queued','blocked','killed','executed','error')),
    reason      text,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS tool_calls_ticket_idx ON tool_calls (ticket_id);

CREATE TABLE IF NOT EXISTS approvals (
    id            serial PRIMARY KEY,
    ticket_id     int NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    tool          text NOT NULL,
    args          jsonb NOT NULL,
    rule_matched  text,
    rationale     text,                              -- why the agent proposed it
    status        text NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending','approved','rejected','executed','failed')),
    edited        boolean NOT NULL DEFAULT false,
    final_args    jsonb,
    result        jsonb,
    decided_by    text,
    decided_at    timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS approvals_status_idx ON approvals (status);

CREATE TABLE IF NOT EXISTS decisions (
    id          serial PRIMARY KEY,
    ticket_id   int REFERENCES tickets(id) ON DELETE CASCADE,
    actor       text NOT NULL,                       -- agent name / human / system
    kind        text NOT NULL,                       -- triage / route / outcome / approval / budget / kill_switch ...
    detail      jsonb NOT NULL DEFAULT '{}',
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS decisions_ticket_idx ON decisions (ticket_id);
CREATE INDEX IF NOT EXISTS decisions_kind_idx ON decisions (kind);

CREATE TABLE IF NOT EXISTS outbox (
    id         serial PRIMARY KEY,
    ticket_id  int NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    to_email   text NOT NULL,
    subject    text NOT NULL,
    body       text NOT NULL,
    sent_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS settings (
    key    text PRIMARY KEY,
    value  jsonb NOT NULL
);
INSERT INTO settings (key, value) VALUES ('kill_switch', 'false') ON CONFLICT (key) DO NOTHING;

-- M3 migrations (idempotent) ------------------------------------------------
-- 'queued': waiting for the worker. Seeded tickets start as 'new' and are queued from the dashboard.
ALTER TABLE tickets DROP CONSTRAINT IF EXISTS tickets_status_check;
ALTER TABLE tickets ADD CONSTRAINT tickets_status_check
    CHECK (status IN ('new','queued','processing','awaiting_approval','resolved','needs_human','failed'));
-- 'superseded': a pending approval cancelled because the ticket was re-run.
ALTER TABLE approvals DROP CONSTRAINT IF EXISTS approvals_status_check;
ALTER TABLE approvals ADD CONSTRAINT approvals_status_check
    CHECK (status IN ('pending','approved','rejected','executed','failed','superseded'));
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS queued_at timestamptz;
CREATE INDEX IF NOT EXISTS tickets_queue_idx ON tickets (queued_at) WHERE status = 'queued';
