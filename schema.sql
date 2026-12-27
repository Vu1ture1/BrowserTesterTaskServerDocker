CREATE TABLE IF NOT EXISTS companies (
    id                 SERIAL      PRIMARY KEY,
    company_name       TEXT        NOT NULL UNIQUE,
    language           TEXT,
    country            TEXT,
    postcode           TEXT,
    city               TEXT,
    street             TEXT,
    house_no           TEXT,
    web                TEXT,                -- company home page URL
    status             INTEGER,             -- NULL = not yet processed, see impressum.Status
    impressum_url      TEXT,                -- resolved Impressum/Imprint URL
    legal_name         TEXT,                -- extracted company name
    postal_address     TEXT,                -- extracted postal address
    handelsregister    TEXT,                -- trade registry number (HRB/HRA)
    vat_number         TEXT,                -- VAT id (USt-IdNr., DE...)
    phone              TEXT,
    email              TEXT,
    responsible_person TEXT,                -- e.g. Geschäftsführer / responsible editor
    raw_json           JSONB,               -- full structured DeepSeek response
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS companies_status ON companies (status);

ALTER TABLE companies
    ADD COLUMN IF NOT EXISTS link_token TEXT UNIQUE,
    ADD COLUMN IF NOT EXISTS video_opened INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS pipeline_state (
    id          SERIAL PRIMARY KEY,
    company_id  INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    stage       TEXT NOT NULL CHECK (stage IN ('enrich', 'record', 'link')),
    status      TEXT NOT NULL CHECK (status IN ('pending', 'running', 'done', 'skipped', 'failed')),
    started_at  TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    error       TEXT,
    detail      JSONB,
    UNIQUE (company_id, stage)
);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    id          SERIAL PRIMARY KEY,
    started_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    status      TEXT NOT NULL CHECK (status IN ('running', 'completed', 'aborted')),
    total       INTEGER NOT NULL,
    summary     JSONB
);
