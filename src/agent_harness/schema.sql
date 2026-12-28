CREATE TABLE IF NOT EXISTS runs (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    request_key      text UNIQUE,
    agent            text NOT NULL,
    input            jsonb NOT NULL,
    max_steps        integer NOT NULL CHECK (max_steps > 0),
    status           text NOT NULL DEFAULT 'queued' CHECK (status IN
        ('queued', 'running', 'waiting', 'paused', 'succeeded', 'failed', 'cancelled')),
    result           jsonb,
    reason           text,
    cancel_requested boolean NOT NULL DEFAULT false,
    wake_at          timestamptz NOT NULL DEFAULT now(),
    lease_owner      text,
    lease_token      bigint NOT NULL DEFAULT 0,
    lease_expires_at timestamptz,
    crashes          integer NOT NULL DEFAULT 0,
    failures         integer NOT NULL DEFAULT 0,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS runs_ready ON runs (wake_at) WHERE status IN ('queued', 'waiting');
CREATE INDEX IF NOT EXISTS runs_leased ON runs (lease_expires_at) WHERE status = 'running';

CREATE TABLE IF NOT EXISTS steps (
    run_id     uuid NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
    seq        integer NOT NULL,
    tool       text NOT NULL,
    arguments  jsonb NOT NULL,
    status     text NOT NULL DEFAULT 'decided' CHECK (status IN
        ('decided', 'started', 'unknown', 'succeeded', 'failed')),
    outcome    jsonb,
    tries      integer NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, seq)
);

CREATE TABLE IF NOT EXISTS attempts (
    run_id      uuid NOT NULL,
    seq         integer NOT NULL,
    attempt     integer NOT NULL,
    lease_token bigint NOT NULL,
    status      text NOT NULL DEFAULT 'started' CHECK (status IN
        ('started', 'succeeded', 'failed', 'unknown', 'not_sent')),
    detail      jsonb,
    started_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    PRIMARY KEY (run_id, seq, attempt),
    FOREIGN KEY (run_id, seq) REFERENCES steps (run_id, seq) ON DELETE CASCADE
);

-- json, not jsonb: jsonb reorders keys, and an agent must get back exactly what it saved.
ALTER TABLE steps ADD COLUMN IF NOT EXISTS agent_state json;

CREATE TABLE IF NOT EXISTS approvals (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id     uuid NOT NULL,
    seq        integer NOT NULL,
    status     text NOT NULL DEFAULT 'pending' CHECK (status IN
        ('pending', 'approved', 'rejected')),
    note       text,
    created_at timestamptz NOT NULL DEFAULT now(),
    decided_at timestamptz,
    UNIQUE (run_id, seq),
    FOREIGN KEY (run_id, seq) REFERENCES steps (run_id, seq) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS approvals_pending ON approvals (created_at) WHERE status = 'pending';

ALTER TABLE steps ADD COLUMN IF NOT EXISTS tokens bigint NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS compactions (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id      uuid NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
    upto_seq    integer NOT NULL,
    made_at_seq integer NOT NULL,
    strategy    text NOT NULL,
    summary     text,
    tokens      bigint NOT NULL DEFAULT 0,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS compactions_run ON compactions (run_id, id);

CREATE TABLE IF NOT EXISTS conversations (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    agent      text NOT NULL,
    status     text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    max_tokens bigint NOT NULL CHECK (max_tokens > 0),
    created_at timestamptz NOT NULL DEFAULT now()
);

-- A turn of a conversation is a run: its input is the user's message, its result the reply.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS conversation_id uuid
    REFERENCES conversations (id) ON DELETE CASCADE;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS turn integer;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS reply_state json;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS reply_tokens bigint NOT NULL DEFAULT 0;
CREATE UNIQUE INDEX IF NOT EXISTS runs_turn ON runs (conversation_id, turn);
CREATE UNIQUE INDEX IF NOT EXISTS runs_one_active_turn ON runs (conversation_id)
    WHERE status = 'running';

-- In compactions, upto_seq and made_at_seq count every entry of the history: messages and steps.
ALTER TABLE compactions ADD COLUMN IF NOT EXISTS pinned_seq integer;
