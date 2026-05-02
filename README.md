# Unified Proxy — Dual User-Agent Router

OpenAI-compatible proxy server with **two upstream agents** and automatic model routing.

| Agent | User-Agent Identity | Upstream | Models |
|-------|-------------------|----------|--------|
| **AgentRouter** | Kilo-Code/4.99.1 | `agentrouter.org` | Claude Opus 4.6, Claude Sonnet 4, GPT-4o, etc. |
| **CodeBuddy** | CLI/1.0.7 CodeBuddy/1.0.7 | `codebuddy.ai` | GPT-5.5, GPT-5.4, Gemini 3.1 Pro, GLM-5.0, Kimi-K2.5 |

Each agent uses its own User-Agent headers and authentication when communicating with the upstream provider. The proxy automatically routes requests to the correct agent based on the requested model.

## Features

- **Dual User-Agent routing** — one proxy key, two upstream providers with different identities
- **OpenAI-compatible API** — `/v1/chat/completions`, `/v1/models`, `/v1/completions`, `/v1/embeddings`
- **Anthropic-compatible API** — `/v1/messages` with automatic OpenAI↔Anthropic format conversion
- **Streaming support** — SSE streaming for both agents
- **CodeBuddy account management** — multi-account rotation with credit tracking
- **Background credit refresh** — automatic periodic credit balance updates
- **CORS support** — works from browser-based clients
- **SOCKS/HTTP proxy support** — route through external proxies

## Quick Start

### 1. Install dependencies

```bash
pip install aiohttp
# Optional: for SOCKS proxy support
pip install aiohttp-socks
```

### 2. Create configuration

```bash
cp config.example.json config.json
```

Edit `config.json` and set your API keys:

```json
{
  "agentrouter": {
    "apiKey": "sk-YOUR-AGENTROUTER-KEY",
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

### 3. Import CodeBuddy accounts (optional)

Create `accounts.txt`:
```
user@example.com|ck_your_api_key_here
```

Import:
```bash
python proxy.py import accounts.txt
```

### 4. Start the server

```bash
python proxy.py
```

The proxy starts on `http://0.0.0.0:8080` by default and prints a generated API key.

## API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/` | Service info |
| `GET` | `/health` | Health check with agent status |
| `GET` | `/v1/models` | List all available models (both agents) |
| `POST` | `/v1/chat/completions` | OpenAI chat completions (auto-routed) |
| `POST` | `/v1/messages` | Anthropic messages API (auto-routed) |
| `POST` | `/v1/completions` | Legacy completions (AgentRouter) |
| `POST` | `/v1/embeddings` | Embeddings (AgentRouter) |

## Usage Examples

### OpenAI-compatible (Claude via AgentRouter)

```bash
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer YOUR_PROXY_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-opus-4.6",
    "messages": [{"role": "user", "content": "Hello!"}],
    "stream": true
  }'
```

### OpenAI-compatible (GPT via CodeBuddy)

```bash
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer YOUR_PROXY_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gpt-5.5",
    "messages": [{"role": "user", "content": "Hello!"}],
    "stream": true
  }'
```

### Anthropic-compatible

```bash
curl http://localhost:8080/v1/messages \
  -H "x-api-key: YOUR_PROXY_KEY" \
  -H "Content-Type: application/json" \
  -H "anthropic-version: 2023-06-01" \
  -d '{
    "model": "gpt-5.5",
    "max_tokens": 1024,
    "messages": [{"role": "user", "content": "Hello!"}],
    "stream": true
  }'
```

## Configuration

### config.json

| Field | Description |
|-------|-------------|
| `agentrouter.apiKey` | API key for AgentRouter upstream |
| `agentrouter.upstream` | AgentRouter base URL (default: `https://agentrouter.org`) |
| `agentrouter.timeout` | Request timeout in ms (default: `120000`) |
| `agentrouter.fetchUpstreamModels` | Fetch live model list from upstream (default: `false`) |
| `agentrouter.models[]` | Static model catalog for AgentRouter |
| `codebuddy.baseUrl` | CodeBuddy base URL (default: `https://www.codebuddy.ai`) |
| `codebuddy.upstream` | CodeBuddy chat completions endpoint |
| `codebuddy.models[]` | Model catalog with credit costs |

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `PROXY_HOST` | `0.0.0.0` | Bind host |
| `PROXY_PORT` | `8080` | Bind port |
| `PROXY_API_KEY` | *(auto-generated)* | Custom proxy API key |
| `PROXY_REFRESH_INTERVAL` | `600` | Credit refresh interval (seconds) |
| `PROXY_MIN_CREDITS` | `0.5` | Minimum credits to use an account |
| `PROXY_DEBUG` | `false` | Enable debug logging |
| `HTTPS_PROXY` / `HTTP_PROXY` | — | HTTP proxy for upstream requests |
| `BATCHER_PROXY_URL` | — | SOCKS/HTTP proxy override |

## How Routing Works

```
Client Request (model: "claude-opus-4.6")
    │
    ▼
┌─────────────────────┐
│   Unified Proxy     │
│   (proxy.py)        │
│                     │
│  Model Catalog:     │
│  ┌───────────────┐  │
│  │ claude-opus-4.6│──┼──► Agent: AgentRouter
│  │ gpt-5.5       │──┼──► Agent: CodeBuddy
│  │ gemini-3.1-pro│──┼──► Agent: CodeBuddy
│  └───────────────┘  │
└─────────────────────┘
    │                     │
    ▼                     ▼
┌──────────────┐  ┌──────────────┐
│ AgentRouter  │  │  CodeBuddy   │
│ (Kilo-Code)  │  │  (CLI UA)    │
│              │  │              │
│ UA: Kilo-Code│  │ UA: CodeBuddy│
│ Key: sk-...  │  │ Key: ck_...  │
└──────────────┘  └──────────────┘
```

## License

MIT
