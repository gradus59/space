-- news: читалка новостей (RSS/Atom) с разбором агента.
-- Настройки пользователя (источники, категории) и состояние чтения (прочитано/избранное) — сохранять.
-- База: SPACE_DATA/news/news.sqlite

PRAGMA journal_mode = WAL;

-- Источники добавляет пользователь (Настройки → «Новости»). category — категория по умолчанию:
-- новость получает её сразу при загрузке, агент может поменять при разборе.
CREATE TABLE IF NOT EXISTS sources (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    url         TEXT NOT NULL UNIQUE,
    category    TEXT NOT NULL DEFAULT '',
    enabled     INTEGER NOT NULL DEFAULT 1,
    last_fetch  TEXT,
    last_status TEXT,
    created_at  TEXT NOT NULL
);

-- Категории — закрытый список: стартовые 4 направления + свои.
CREATE TABLE IF NOT EXISTS categories (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    ord  INTEGER NOT NULL DEFAULT 0
);

-- Новости. verdict: pending (не разобрано) | ok | noise (шум) | error (разбор упал, будет повтор).
-- Сигналы интереса для дайджестов: read_at, faved_at, opened (переход по оригиналу).
-- text_tried: текст страницы уже дотягивался (ленты без описания — Лента.ру, Ведомости).
-- read_via: 'digest', если прочитано открытием дайджеста (своё время чтения не перетирается).
CREATE TABLE IF NOT EXISTS items (
    id         INTEGER PRIMARY KEY,
    source_id  INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    guid       TEXT NOT NULL,
    link       TEXT,
    title      TEXT NOT NULL,
    summary    TEXT,
    content    TEXT,
    published  TEXT,
    fetched_at TEXT NOT NULL,
    category   TEXT NOT NULL DEFAULT '',
    tags       TEXT NOT NULL DEFAULT '',
    verdict    TEXT NOT NULL DEFAULT 'pending',
    agent_raw  TEXT,
    read_at    TEXT,
    read_via   TEXT,
    faved_at   TEXT,
    opened     INTEGER NOT NULL DEFAULT 0,
    text_tried INTEGER NOT NULL DEFAULT 0,
    UNIQUE(source_id, guid)
);
CREATE INDEX IF NOT EXISTS ix_items_verdict ON items(verdict);
CREATE INDEX IF NOT EXISTS ix_items_cat ON items(category);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- Дайджесты: один на календарный день, собирается агентом (news_agent.digest).
-- bullets/item_ids секции — JSON; agent_raw — сырой ответ модели для аудита.
CREATE TABLE IF NOT EXISTS digests (
    id          INTEGER PRIMARY KEY,
    day         TEXT NOT NULL UNIQUE,
    status      TEXT NOT NULL DEFAULT 'pending',
    error       TEXT,
    model       TEXT,
    created_at  TEXT NOT NULL,
    finished_at TEXT,
    read_at     TEXT               -- открытие дайджеста; пересборка сбрасывает
);

CREATE TABLE IF NOT EXISTS digest_sections (
    id         INTEGER PRIMARY KEY,
    digest_id  INTEGER NOT NULL REFERENCES digests(id) ON DELETE CASCADE,
    category   TEXT NOT NULL,
    bullets    TEXT NOT NULL,
    item_ids   TEXT NOT NULL,
    agent_raw  TEXT,
    snap       TEXT               -- JSON-снимок [{"id","t","s"}]: дайджест переживает удаление новостей
);

PRAGMA user_version = 2;
