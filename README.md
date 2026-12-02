# space

Личное пространство на своём ПК: файлы и заметки, коллекции (фильмы, рецепты, новости), задачи для
LLM, журнал действий агентов и дашборды. Один локальный веб-сервер (FastAPI + SQLite + серверный
HTML, без npm-фронтенда), растёт по одному разделу за раз.

Документация по разделам — в [`docs/`](docs/). Контекст проекта, действующие решения и план работ —
в [`.ai/project.md`](.ai/project.md) и [`.ai/plan.md`](.ai/plan.md).

## Разделы

| Слой | Сервис | Что делает | Документация |
|---|---|---|---|
| core | server | локальный веб-сервер пространства: главная, вход, доступ с других устройств (`run.cmd`) | [docs/space.md](docs/space.md) |
| core | home | главная страница: карточки разделов, поиск, счётчик непрочитанного | [docs/space.md](docs/space.md) |
| core | search | единый поиск по разделам (диск, рецепты, фильмы, новости) | [docs/search.md](docs/search.md) |
| core | ai | консоль: чат с агентом pi из браузера (`pi --mode rpc`); модели для задач | [docs/ai.md](docs/ai.md) |
| core | llm | вызовы моделей через pi: любой провайдер, локальные — через LM Studio; всё попадает в журнал | [docs/ai.md](docs/ai.md) |
| core | agentlog | журнал действий всех агентов (Claude Code, pi) в SQLite | [docs/agentlog.md](docs/agentlog.md) |
| core | dashboards | дашборды: журнал агентов, ошибки инструментов, активность файлов, старьё на диске | [docs/dashboards.md](docs/dashboards.md) |
| core | health | «Здоровье» пространства: базы, размеры, сейф, свободное место — только чтение | [docs/dashboards.md](docs/dashboards.md) |
| core | tokens | расход токенов по моделям, квоты подписки | [docs/tokens.md](docs/tokens.md) |
| core | tools | «Инструменты»: коннектор и pi (статус, установка) в одном окне | [docs/tools.md](docs/tools.md) |
| core | settings | «Настройки»: модели для задач разделов, пароль доступа | [docs/ai.md](docs/ai.md) |
| collections | disk | файлы и папки (md / pdf / drawio / картинки), правка md в браузере, шифрованный сейф | [docs/disk.md](docs/disk.md) |
| collections | films | «Фильмы»: каталог, мой список, добавление по одному через ПоискКино | [docs/films.md](docs/films.md) |
| collections | recipes | «Рецепты»: книга рецептов с расчётом веса/ккал/БЖУ и подбором по ингредиентам | [docs/recipes.md](docs/recipes.md) |
| collections | news | «Новости»: RSS/Atom-ленты, раскладка по категориям агентом, ежедневные дайджесты | [docs/news.md](docs/news.md) |
| integrations | poiskkino | клиент API ПоискКино | [docs/films.md](docs/films.md) |

## Структура репозитория

```
.ai/            служебка агентов: контекст, решения, история задач, планы
docs/           документация: md, html, pdf, схемы
data/
  core/             сервисы ядра (сервер, поиск, AI, журнал, дашборды …)
  collections/      разделы пользователя (диск, фильмы, рецепты, новости)
  integrations/     клиенты внешних API
space-data/     данные пользователя: базы разделов, постеры, .env с ключами — в git не попадает
```

Код можно переписать, данные нужно хранить: поэтому всё личное лежит в `space-data/` и исключено из
git. Журналы сервисов (`data/**/store/`) — тоже.

## Требования

- Windows: запуск через `run.cmd`, PowerShell-скрипты, `pythonw` без консольных окон.
- Python ≥ 3.12 и [uv](https://docs.astral.sh/uv/) — окружение и зависимости ставятся при первом
  запуске в `data/core/server/.venv`.
- Необязательно: агент pi (npm-пакет `@earendil-works/pi-coding-agent`) и
  [LM Studio](https://lmstudio.ai) для локальных моделей; API-ключ ПоискКино для фильмов.

## Запуск

1. При необходимости — ключи в `space-data/.env` (таблица ниже). Без них пространство тоже
   работает: просто без внешнего API и AI-задач.
2. `data\core\server\run.cmd` — двойной клик. Сервер стартует скрыто и открывает
   <http://127.0.0.1:8800>. Если он уже запущен — просто откроется браузер, второй экземпляр
   не стартует.

Управление сервером — меню ⏻ в шапке («Перезагрузить» / «Выключить»), логи — `space-data\logs\`.
Сервер не перезагружает Python-код сам: после правок — «Перезагрузить».

### Настройки

Переменные окружения или `space-data\.env`:

| Переменная | По умолчанию | Что |
|---|---|---|
| `SPACE_DATA` | `<репозиторий>\space-data` | папка данных |
| `SPACE_PORT` | `8800` | порт сервера |
| `SPACE_HOST` | `127.0.0.1` | интерфейс: `0.0.0.0` — слушать всю сеть (нужен файрвол и пароль) |
| `SPACE_ACCESS_PASSWORD` | пусто | пароль входа с других устройств; пусто — только этот ПК |
| `POISKKINO_API_KEY` | пусто | ключ ПоискКино |
| `SPACE_LLM_MODEL` | `space/gemma-4-e4b-it-qat` | локальная модель для мелких задач |

Доступ из домашней сети, пароль и ограничения — в [docs/space.md](docs/space.md).

## Тесты

Тесты — обычные скрипты (без pytest): данные кладут во временную папку, сеть и ключи не нужны.
Запускать python из окружения сервера (появляется после первого запуска `run.cmd`):

```
data\core\server\.venv\Scripts\python.exe data\collections\films\test_films.py
data\core\server\.venv\Scripts\python.exe data\core\server\test_auth.py
```

Остальные (`test_disk_rename.py`, `test_vault.py`, `test_news.py`, `test_recipes.py`,
`test_console.py`) — тем же способом.

## Лицензия

[MIT](LICENSE)
