# Unified Proxy — Двойной User-Agent Роутер

OpenAI-совместимый прокси-сервер с **двумя upstream-агентами** и автоматической маршрутизацией моделей.

| Агент | User-Agent | Upstream | Модели |
|-------|-----------|----------|--------|
| **AgentRouter** | Kilo-Code/4.99.1 | `agentrouter.org` | Claude Opus 4.6, Claude Sonnet 4, GPT-4o и др. |
| **CodeBuddy** | CLI/1.0.7 CodeBuddy/1.0.7 | `codebuddy.ai` | GPT-5.5, GPT-5.4, Gemini 3.1 Pro, GLM-5.0, Kimi-K2.5 |

Каждый агент использует собственные заголовки User-Agent и аутентификацию при обращении к upstream-провайдеру. Прокси автоматически направляет запросы нужному агенту на основе запрошенной модели.

## Возможности

- **Двойная маршрутизация User-Agent** — один ключ прокси, два upstream-провайдера с разными идентичностями
- **OpenAI-совместимый API** — `/v1/chat/completions`, `/v1/models`, `/v1/completions`, `/v1/embeddings`
- **Anthropic-совместимый API** — `/v1/messages` с автоматической конвертацией форматов OpenAI↔Anthropic
- **Поддержка стриминга** — SSE-стриминг для обоих агентов
- **Управление аккаунтами CodeBuddy** — ротация аккаунтов с отслеживанием кредитов
- **Фоновое обновление кредитов** — автоматическое периодическое обновление баланса
- **Поддержка CORS** — работает из браузерных клиентов
- **Поддержка SOCKS/HTTP прокси** — маршрутизация через внешние прокси

## Быстрый старт

### 1. Установка зависимостей

```bash
pip install aiohttp
# Опционально: для поддержки SOCKS прокси
pip install aiohttp-socks
```

### 2. Создание конфигурации

```bash
cp config.example.json config.json
```

Отредактируйте `config.json` и укажите свои API-ключи:

```json
{
  "agentrouter": {
    "apiKey": "sk-ВАШ-КЛЮЧ-AGENTROUTER",
    "upstream": "https://agentrouter.org",
    "models": [
      {"id": "claude-opus-4.6", "owned_by": "anthropic", "upstream_id": "claude-opus-4.6"}
    ]
  },
  "codebuddy": {
    "baseUrl": "https://www.codebuddy.ai",
    "models": [
      {"id": "gpt-5.5", "credit_cost": 3.31, "owned_by": "openai", "upstream_id": "gpt-5.5"}
    ]
  }
}
```

### 3. Импорт аккаунтов CodeBuddy (опционально)

Создайте `accounts.txt`:
```
user@example.com|ck_ваш_api_ключ
```

Импортируйте:
```bash
python proxy.py import accounts.txt
```

### 4. Запуск сервера

```bash
python proxy.py
```

Прокси запускается на `http://0.0.0.0:8080` по умолчанию и выводит сгенерированный API-ключ.

## API Эндпоинты

| Метод | Путь | Описание |
|-------|------|----------|
| `GET` | `/` | Информация о сервисе |
| `GET` | `/health` | Проверка здоровья с состоянием агентов |
| `GET` | `/v1/models` | Список всех доступных моделей (оба агента) |
| `POST` | `/v1/chat/completions` | OpenAI chat completions (авто-маршрутизация) |
| `POST` | `/v1/messages` | Anthropic messages API (авто-маршрутизация) |
| `POST` | `/v1/completions` | Legacy completions (AgentRouter) |
| `POST` | `/v1/embeddings` | Embeddings (AgentRouter) |

## Примеры использования

### OpenAI-совместимый (Claude через AgentRouter)

```bash
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer ВАШ_КЛЮЧ_ПРОКСИ" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-opus-4.6",
    "messages": [{"role": "user", "content": "Привет!"}],
    "stream": true
  }'
```

### OpenAI-совместимый (GPT через CodeBuddy)

```bash
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer ВАШ_КЛЮЧ_ПРОКСИ" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gpt-5.5",
    "messages": [{"role": "user", "content": "Привет!"}],
    "stream": true
  }'
```

### Anthropic-совместимый

```bash
curl http://localhost:8080/v1/messages \
  -H "x-api-key: ВАШ_КЛЮЧ_ПРОКСИ" \
  -H "Content-Type: application/json" \
  -H "anthropic-version: 2023-06-01" \
  -d '{
    "model": "gpt-5.5",
    "max_tokens": 1024,
    "messages": [{"role": "user", "content": "Привет!"}],
    "stream": true
  }'
```

## Конфигурация

### config.json

| Поле | Описание |
|------|----------|
| `agentrouter.apiKey` | API-ключ для AgentRouter upstream |
| `agentrouter.upstream` | Базовый URL AgentRouter (по умолчанию: `https://agentrouter.org`) |
| `agentrouter.timeout` | Таймаут запроса в мс (по умолчанию: `120000`) |
| `agentrouter.fetchUpstreamModels` | Получать живой список моделей от upstream (по умолчанию: `false`) |
| `agentrouter.models[]` | Статический каталог моделей для AgentRouter |
| `codebuddy.baseUrl` | Базовый URL CodeBuddy (по умолчанию: `https://www.codebuddy.ai`) |
| `codebuddy.upstream` | Эндпоинт chat completions CodeBuddy |
| `codebuddy.models[]` | Каталог моделей с ценами в кредитах |

### Переменные окружения

| Переменная | По умолчанию | Описание |
|------------|-------------|----------|
| `PROXY_HOST` | `0.0.0.0` | Адрес привязки |
| `PROXY_PORT` | `8080` | Порт привязки |
| `PROXY_API_KEY` | *(авто)* | Пользовательский API-ключ прокси |
| `PROXY_REFRESH_INTERVAL` | `600` | Интервал обновления кредитов (секунды) |
| `PROXY_MIN_CREDITS` | `0.5` | Минимум кредитов для использования аккаунта |
| `PROXY_DEBUG` | `false` | Включить отладочное логирование |
| `HTTPS_PROXY` / `HTTP_PROXY` | — | HTTP-прокси для upstream-запросов |
| `BATCHER_PROXY_URL` | — | SOCKS/HTTP прокси (переопределение) |

## Принцип маршрутизации

```
Запрос клиента (model: "claude-opus-4.6")
    │
    ▼
┌─────────────────────┐
│   Unified Proxy     │
│   (proxy.py)        │
│                     │
│  Каталог моделей:   │
│  ┌───────────────┐  │
│  │ claude-opus-4.6│──┼──► Агент: AgentRouter (UA: Kilo-Code)
│  │ gpt-5.5       │──┼──► Агент: CodeBuddy   (UA: CodeBuddy CLI)
│  │ gemini-3.1-pro│──┼──► Агент: CodeBuddy   (UA: CodeBuddy CLI)
│  └───────────────┘  │
└─────────────────────┘
    │                     │
    ▼                     ▼
┌──────────────┐  ┌──────────────┐
│ AgentRouter  │  │  CodeBuddy   │
│ agentrouter  │  │ codebuddy.ai │
│ .org         │  │              │
│ Ключ: sk-... │  │ Ключ: ck_... │
└──────────────┘  └──────────────┘
```

## Лицензия

MIT
