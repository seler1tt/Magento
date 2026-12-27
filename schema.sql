-- Таблица компаний.
-- Выполняется при старте веб-сервиса (init_storage) идемпотентно.
CREATE TABLE IF NOT EXISTS companies (
    id                 SERIAL PRIMARY KEY,
    company_name       TEXT NOT NULL UNIQUE,
    language           TEXT,
    country            TEXT,
    postcode           TEXT,
    city               TEXT,
    street             TEXT,
    house_no           TEXT,
    web                TEXT,                    -- URL домашней страницы компании
    status             INTEGER,                 -- NULL = ещё не обработано (см. коды ниже)
    impressum_url      TEXT,                    -- найденный URL Impressum/Imprint
    legal_name         TEXT,                    -- извлечённое название компании
    postal_address     TEXT,                    -- извлечённый почтовый адрес
    handelsregister    TEXT,                    -- номер торгового реестра (HRB/HRA)
    vat_number         TEXT,                    -- ID НДС (USt-IdNr., DE...)
    phone              TEXT,
    email              TEXT,
    responsible_person TEXT,                    -- напр. Geschäftsführer / ответственный редактор
    raw_json           JSONB,                   -- полный структурированный ответ DeepSeek
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ссылка /watch?id=<link_token> и время просмотра видео.
-- link_token — NULL, пока у компании нет ссылки; UNIQUE даёт индекс для поиска по токену.
-- video_opened («VideoOpened») — самый долгий просмотр в секундах (> 5 с); 0 — ни разу не смотрели достаточно долго.
ALTER TABLE companies
    ADD COLUMN IF NOT EXISTS link_token   TEXT UNIQUE,
    ADD COLUMN IF NOT EXISTS video_opened INTEGER NOT NULL DEFAULT 0;

-- Состояние этапов run_pipeline.py. Хранится отдельно от companies.status: тот описывает только результат обогащения.
-- UNIQUE (company_id, stage) даёт идемпотентный upsert и быстрый поиск при возобновлении.
CREATE TABLE IF NOT EXISTS pipeline_state (
    id          SERIAL PRIMARY KEY,
    company_id  INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    stage       TEXT    NOT NULL CHECK (stage IN ('enrich','record','link')),
    status      TEXT    NOT NULL CHECK (status IN ('pending','running','done','skipped','failed')),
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
    status      TEXT,                           -- 'running' | 'completed' | 'aborted'
    total       INTEGER,
    summary     JSONB                           -- {"enrich":{"done":3,"skipped":5,"failed":1,"blocked":0}, ...}
);
