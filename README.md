# HN Digest

Утренний дайджест по IT из Hacker News в Telegram. Каждый день в 9:00:

1. Тянет свежие истории с Hacker News (фронтпейдж + Show HN через Algolia API).
2. Отсеивает те, что **уже присылались раньше** (антидубли).
3. Обогащает ссылочные истории мета-контекстом страницы (title/description),
   чтобы у LLM был не только заголовок, а суть статьи (без LLM, best-effort).
4. Прогоняет остальное через **Claude API** — модель отбирает стоящее
   (стартапы, идеи, крутые фичи), пишет разбор и вердикт
   «🟢 Полезно / 🟡 На заметку / 🔴 Мимо» на русском.
5. Постит результат в Telegram-бота (`@KorneyBurau_bot`).
6. Если прогон падает — бот присылает уведомление об ошибке.

Выпуск собирает сам сервер бота (FastAPI Cloud) по внешнему сигналу, локальная машина не нужна.
Модель вызывается по API-ключу: один запрос на выпуск, поэтому расход не
зависит от числа читателей.

## Структура

```
hn_digest/
├── __main__.py       # точка входа: python -m hn_digest
├── config.py         # настройки из .env → dataclass Settings
├── logging_setup.py  # логирование в stderr
├── models.py         # Story / CuratedItem
├── sources.py        # сбор кандидатов с Hacker News
├── curation.py       # курация через Claude API
├── db/               # модели и запросы Postgres (антидубли, учёт прогонов)
├── bot/              # интерактивный бот (aiogram + FastAPI)
├── formatting.py     # сборка Telegram-сообщений (чанкинг < 4096)
├── telegram.py       # клиент Telegram + уведомление об ошибке
└── pipeline.py       # оркестрация + обработка падений
```

Антидубли — это `hn_id` выпусков за последние `SEEN_TTL_DAYS` дней в таблице `posts`.

## Требования

- [uv](https://docs.astral.sh/uv/) — `curl -LsSf https://astral.sh/uv/install.sh | sh`
- Ключ Claude API ([Console](https://platform.claude.com/)) и база Postgres (Neon).
- Python ≥ 3.10 (uv поставит при необходимости).

Зависимость `httpx` объявлена в `pyproject.toml` — `uv run` поднимет окружение сам.

## Настройка

1. Скопируй `.env.example` → `.env` и впиши значения.
2. Примени миграции: `task db:migrate`.

## Быстрые команды (Taskfile)

Удобная обёртка на [go-task](https://taskfile.dev) (`brew install go-task`):

```bash
task            # список команд
task dry        # тестовый прогон без отправки (~5 постов, в консоль)
task run        # боевой прогон с этой машины
task signal     # послать серверу сигнал собрать выпуск
task test       # юнит-тесты
task health     # самопроверка окружения (ключи, база)
task uninstall  # снять старый автозапуск с Mac (launchd)
```

## Запуск вручную

```bash
# Тест без отправки — печатает дайджест в консоль:
uv run python -m hn_digest --dry-run

# Боевой прогон (если сегодняшнего выпуска ещё нет):
uv run python -m hn_digest

# Самопроверка окружения (без сети и отправки):
uv run python -m hn_digest --health
```

> ⚠️ `--dry-run` не помечает истории как отправленные — они придут при боевом прогоне.

## Ежедневный запуск (сигнал серверу)

Сервер засыпает без трафика, поэтому расписание живёт снаружи. Cloudflare Worker из
`signal/` в 9:00 шлёт запрос, который будит приложение и запускает выпуск, а в 9:15
повторяет его на случай сбоя. Часовой пояс и час — в `signal/wrangler.jsonc`.

```bash
cd signal
npx wrangler secret put DIGEST_URL              # https://<сервер>/internal/digest
npx wrangler secret put DIGEST_TRIGGER_SECRET   # тот же, что на сервере
npx wrangler deploy
```

Послать сигнал руками: `task signal`.

- Ответ приходит после завершения: `published`, `skipped` (уже готов или собирается)
  или код 500 при сбое. Подробности сбоя придут в Telegram.
- Повторять сигнал безопасно. Выпуск на день один; после сбоя повтор продолжает
  с незавершённого шага.
- Брошенный прогон (сервер остановили на середине) повтор подхватит через 12 минут.
- Дата выпуска берётся по часам сервера (обычно UTC).

На сервере, кроме переменных бота, нужны `ANTHROPIC_API_KEY`, `TELEGRAM_CHAT_ID` и
`DIGEST_TRIGGER_SECRET` (например, `openssl rand -hex 32`).

Порядок переезда с Mac: `task db:migrate` → переменные на сервере → деплой → пробный
сигнал → деплой Worker → `task uninstall` на Mac. Без последнего шага уведомления придут дважды.

## Настройки (`.env`)

| Переменная            | По умолчанию      | Смысл                                             |
|-----------------------|-------------------|---------------------------------------------------|
| `TELEGRAM_BOT_TOKEN`  | —                 | Токен бота от @BotFather                          |
| `TELEGRAM_CHAT_ID`    | —                 | Куда постить (твой chat id)                        |
| `ANTHROPIC_API_KEY`   | —                 | Ключ Claude API                                   |
| `DATABASE_URL`        | —                 | Postgres: выпуски и антидубли                     |
| `CLAUDE_MODEL`        | `claude-opus-5-6` | Модель курации                                    |
| `HN_MIN_POINTS`       | `20`              | Мин. рейтинг (Show HN проходит без порога)         |
| `HN_LOOKBACK_HOURS`   | `36`              | За сколько часов брать истории                     |
| `ENRICH_TOP_N`        | `25`              | Сколько top-ссылок обогащать мета-контекстом (0=выкл) |
| `SEEN_TTL_DAYS`       | `30`              | Сколько дней помнить отправленное                  |
| `DIGEST_TRIGGER_SECRET` | —               | Секрет для `POST /internal/digest`                |

## Расход

Токены каждого прогона пишутся в лог, деньги видны на странице
[Cost](https://platform.claude.com/spending/cost) в Claude Console.

## Разработка

Инструменты (astral): **ruff** (линтер+форматтер) и **ty** (тайпчекер) — в dev-группе,
`uv sync` их поднимет. Единый гейт перед коммитом:

```bash
task check      # ruff check + ruff format --check + ty check + pytest
```

Отдельные команды:

```bash
task test       # uv run pytest — чистая логика, без сети/Claude API/telegram
task lint       # uv run ruff check --fix .
task fmt        # uv run ruff format .
task typecheck  # uv run ty check
```

Продолжаешь развивать через CLI-агента? Контекст, конвенции и точки расширения —
в [`AGENTS.md`](AGENTS.md).

## Безопасность

`.env` с токеном исключён из git. Если токен утёк — отзови у @BotFather (`/revoke`).
