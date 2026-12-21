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
