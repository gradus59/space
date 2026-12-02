-- recipes: the recipe book. Products reference + recipes with nutrition math.
-- User's own data (products, recipes, cooking log) — must be kept.
-- Database: SPACE_DATA/recipes/recipes.sqlite, photos in SPACE_DATA/recipes/photos/
-- Seed products (products_seed.json, a rebuildable cache in the repo) are copied in at first run.

PRAGMA journal_mode = WAL;

-- Справочник продуктов. kcal/Б/Ж/У — на 100 г (basis='g') или на 100 мл (basis='ml').
-- piece_g — вес одной штуки («яйцо = 55 г»), без него «шт» не считается.
CREATE TABLE IF NOT EXISTS products (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    name_key   TEXT NOT NULL UNIQUE,
    kcal       REAL,
    protein    REAL,
    fat        REAL,
    carb       REAL,
    basis      TEXT NOT NULL DEFAULT 'g',
    piece_g    REAL,
    group_name TEXT,
    note       TEXT,
    origin     TEXT NOT NULL DEFAULT 'user',   -- seed | user | auto (создан из строки рецепта)
    created_at TEXT NOT NULL,
    updated_at TEXT
);

-- Алиасы пополняет пользователь (и авто-запоминание при совпадении «капустка» -> «Капуста»).
CREATE TABLE IF NOT EXISTS product_aliases (
    alias_key  TEXT PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    alias      TEXT NOT NULL
);

-- Категории рецептов: стартовый список + свои («копчение», «диеты»).
CREATE TABLE IF NOT EXISTS categories (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    ord  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS recipes (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
    portions    INTEGER NOT NULL DEFAULT 1,
    output_g    REAL,                          -- готовый вес (если указан; иначе сумма ингредиентов)
    note        TEXT,                          -- свободная заметка
    photo       TEXT,                          -- файл в photos/
    created_at  TEXT NOT NULL,
    updated_at  TEXT
);

-- Строка-ингредиент: продукт, количество, единица, примечание, «можно без».
CREATE TABLE IF NOT EXISTS recipe_items (
    id         INTEGER PRIMARY KEY,
    recipe_id  INTEGER NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
    ord        INTEGER NOT NULL,
    product_id INTEGER NOT NULL REFERENCES products(id),
    qty        REAL,
    unit       TEXT NOT NULL DEFAULT 'g',      -- g | ml | pc | pinch | taste
    note       TEXT,
    optional   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_items_recipe ON recipe_items(recipe_id);
CREATE INDEX IF NOT EXISTS ix_items_product ON recipe_items(product_id);

-- «Готовил сегодня»: счётчик и «давно не готовил».
CREATE TABLE IF NOT EXISTS cooked_log (
    id        INTEGER PRIMARY KEY,
    recipe_id INTEGER NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
    cooked_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_cooked_recipe ON cooked_log(recipe_id);

PRAGMA user_version = 1;
