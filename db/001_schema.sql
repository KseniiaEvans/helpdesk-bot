-- Базова схема. Студент розширює під власні потреби.

CREATE TABLE IF NOT EXISTS requests (
    request_id          UUID PRIMARY KEY, -- унікальний ідентифікатор запиту.
    conversation_id     UUID NULL, -- унікальний ідентифікатор розмови.
    -- call_type           TEXT NOT NULL,
    -- attempt_no          INTEGER NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    model               TEXT,
    provider            TEXT,
    prompt_version      TEXT,
    app_version         TEXT, -- build (git SHA) of the service that handled the request
    latency_ms          INTEGER,
    finish_reason       TEXT,
    prompt_tokens       INTEGER,
    completion_tokens   INTEGER,
    cost_usd            NUMERIC(10, 6),
    status              TEXT,
    tier                TEXT,
    route_reason        TEXT,
    intent              TEXT,
    resolved_model      TEXT,
    budget_mode         TEXT DEFAULT 'normal',
    budget_reason       TEXT,
    cache_status        TEXT CHECK (cache_status IN ('hit', 'miss'))
);

CREATE TABLE budget_alerts (
  id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  day        DATE NOT NULL,
  threshold  NUMERIC(4,2) NOT NULL,
  spent_usd  NUMERIC(10,6),
  budget_usd NUMERIC(10,4),
  created_at TIMESTAMPTZ DEFAULT now(),
  UNIQUE (day, threshold)
);

CREATE TABLE IF NOT EXISTS prompts (
    name        TEXT NOT NULL,
    version     TEXT NOT NULL,
    body        TEXT NOT NULL,
    active      BOOLEAN NOT NULL DEFAULT false,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (name, version)
);

CREATE TABLE prompt_activations (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name         TEXT NOT NULL,
    from_version TEXT,
    to_version   TEXT NOT NULL,
    action       TEXT NOT NULL CHECK (action IN ('promote', 'rollback')),
    actor        TEXT,
    reason       TEXT,
    activated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (name, to_version) REFERENCES prompts (name, version)
);

CREATE INDEX IF NOT EXISTS idx_requests_created_at ON requests (created_at);
CREATE INDEX IF NOT EXISTS idx_requests_model ON requests (model);
CREATE INDEX IF NOT EXISTS idx_requests_tier ON requests (tier);

CREATE UNIQUE INDEX IF NOT EXISTS idx_prompts_one_active
    ON prompts (name)
    WHERE active;
