-- films: the catalog (a cache of ПоискКино, can be rebuilt) and the user's own data (must be kept).
-- Database: SPACE_DATA/films/films.sqlite

PRAGMA journal_mode = WAL;
-- v2: inbox (история добавлений); v3: showcase (витринка); v4: recommendations + rec_feedback.

-- Catalog: one row per Kinopoisk title. detail_level: 'search' (from title search) or 'full' (full record).
CREATE TABLE IF NOT EXISTS films (
    kp_id              INTEGER PRIMARY KEY,
    name               TEXT,
    en_name            TEXT,
    alternative_name   TEXT,
    type               TEXT,              -- movie | tv-series | cartoon | anime | ...
    is_series          INTEGER,
    year               INTEGER,
    description        TEXT,
    short_description  TEXT,
    slogan             TEXT,
    movie_length       INTEGER,           -- minutes (series: episode length)
    age_rating         INTEGER,
    rating_kp          REAL,
    rating_imdb        REAL,
    rating_tmdb        REAL,
    votes_kp           INTEGER,
    votes_imdb         INTEGER,
    poster_url         TEXT,
    poster_preview_url TEXT,
    poster_file        TEXT,              -- SPACE_DATA/films/posters/<file>, full size
    poster_small_file  TEXT,              -- preview size, used by the gallery
    backdrop_url       TEXT,
    imdb_id            TEXT,
    tmdb_id            INTEGER,
    detail_level       TEXT NOT NULL DEFAULT 'search',
    raw_json           TEXT,              -- the provider record as received
    fetched_at         TEXT
);

-- The user's collection. Only this table (and inbox history) is the user's own data.
CREATE TABLE IF NOT EXISTS my_films (
    kp_id       INTEGER PRIMARY KEY REFERENCES films(kp_id),
    watched     INTEGER NOT NULL DEFAULT 0,          -- 1 смотрел, 0 не смотрел
    rating      INTEGER CHECK (rating BETWEEN 1 AND 10),
    note        TEXT,
    source_text TEXT,                                -- what the user typed when adding
    added_at    TEXT NOT NULL,
    watched_at  TEXT,
    updated_at  TEXT
);

CREATE TABLE IF NOT EXISTS persons (
    id      INTEGER PRIMARY KEY,
    name    TEXT,
    en_name TEXT,
    photo   TEXT
);

CREATE TABLE IF NOT EXISTS film_persons (
    kp_id         INTEGER NOT NULL,
    ord           INTEGER NOT NULL,                  -- order in the provider's credits
    person_id     INTEGER NOT NULL,
    profession    TEXT,                              -- актеры | режиссеры | ...
    en_profession TEXT,                              -- actor | director | writer | ...
    role          TEXT,                              -- character name for actors
    PRIMARY KEY (kp_id, ord)
);
CREATE INDEX IF NOT EXISTS ix_film_persons_person ON film_persons(person_id);

CREATE TABLE IF NOT EXISTS film_genres (
    kp_id INTEGER NOT NULL,
    genre TEXT NOT NULL,
    PRIMARY KEY (kp_id, genre)
);

CREATE TABLE IF NOT EXISTS film_countries (
    kp_id   INTEGER NOT NULL,
    country TEXT NOT NULL,
    PRIMARY KEY (kp_id, country)
);

-- Similar movies, sequels and prequels: recommendation candidates and a growing local dictionary of titles.
CREATE TABLE IF NOT EXISTS film_links (
    kp_id            INTEGER NOT NULL,
    linked_id        INTEGER NOT NULL,
    kind             TEXT NOT NULL,                  -- similar | sequel
    name             TEXT,
    en_name          TEXT,
    alternative_name TEXT,
    year             INTEGER,
    type             TEXT,
    poster_url       TEXT,
    rating_kp        REAL,
    PRIMARY KEY (kp_id, linked_id, kind)
);

-- Facts and bloopers ("знаете ли вы, что..."), tags stripped. Spoilers are flagged.
CREATE TABLE IF NOT EXISTS film_facts (
    kp_id   INTEGER NOT NULL,
    ord     INTEGER NOT NULL,
    type    TEXT,                                    -- FACT | BLOOPER
    spoiler INTEGER NOT NULL DEFAULT 0,
    text    TEXT NOT NULL,
    PRIMARY KEY (kp_id, ord)
);

-- Every attempt to add a film: input -> normalization -> confirmed query -> candidates -> pick.
-- Doubles as a test log for the normalizer.
CREATE TABLE IF NOT EXISTS inbox (
    id              INTEGER PRIMARY KEY,
    created_at      TEXT NOT NULL,
    input           TEXT NOT NULL,
    cleaned         TEXT,
    local_match     TEXT,                            -- JSON: found in own database without LLM/API
    llm_json        TEXT,
    llm_text        TEXT,
    llm_ms          INTEGER,
    llm_error       TEXT,
    confirmed_query TEXT,
    candidates_json TEXT,
    picked_kp_id    INTEGER,
    status          TEXT NOT NULL                    -- normalized | searched | picked
);

-- Requests to ПоискКино (the demo plan allows 200 per day).
CREATE TABLE IF NOT EXISTS api_calls (
    id       INTEGER PRIMARY KEY,
    ts       TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    params   TEXT,
    status   INTEGER,
    ms       INTEGER,
    error    TEXT
);

-- Витринка: снимок дня — новинки мира (популярные и высоко оценённые). kp_ids — JSON в порядке показа.
CREATE TABLE IF NOT EXISTS showcase (
    id        INTEGER PRIMARY KEY,
    day       TEXT NOT NULL UNIQUE,
    popular   TEXT NOT NULL DEFAULT '[]',
    rated     TEXT NOT NULL DEFAULT '[]',
    built_at  TEXT NOT NULL
);

-- Рекомендации «под себя»: единственный снимок (кеш, пересобирается по триггеру).
-- items — JSON [{kp_id, score, why}] в порядке показа; built_at — момент сборки, от него
-- считается триггер (+N добавлений / +M просмотров с этого момента).
CREATE TABLE IF NOT EXISTS recommendations (
    id        INTEGER PRIMARY KEY,
    built_at  TEXT NOT NULL,
    items     TEXT NOT NULL DEFAULT '[]'
);

-- Обратная связь по рекомендациям: «не интересно» (×). Пока только скрывает карточку;
-- как учитывать сигнал в счёте — открытый вопрос, данные копятся с первого дня.
CREATE TABLE IF NOT EXISTS rec_feedback (
    kp_id  INTEGER PRIMARY KEY,
    hidden INTEGER NOT NULL DEFAULT 1,
    ts     TEXT NOT NULL
);

PRAGMA user_version = 4;
