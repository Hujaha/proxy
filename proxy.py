#!/usr/bin/env python3
"""
proxy.py — Unified OpenAI-compatible proxy with dual User-Agent routing.

Two upstream agents:
  1) AgentRouter  (Kilo-Code UA)  → Claude models via agentrouter.org
  2) CodeBuddy    (CodeBuddy UA)  → GPT / other models via codebuddy.ai

Configuration is read from config.json (see config.example.json).

Usage:
  python proxy.py                          start proxy server
  python proxy.py import [accounts.txt]    import CodeBuddy accounts (email|api_key)

Environment overrides:
  PROXY_HOST / PROXY_PORT          bind address (default 0.0.0.0:8080)
  PROXY_API_KEY                    custom proxy key (otherwise auto-generated)
  PROXY_REFRESH_INTERVAL           seconds between background credit refresh (default 600)
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import secrets
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp
from aiohttp import ClientSession, ClientTimeout, web

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "config.json"
ACCOUNTS_FILE = ROOT / "accounts.json"
ACCOUNTS_TXT_DEFAULT = ROOT / "accounts.txt"
KEY_FILE = ROOT / ".proxy_key"
COOKIES_DIR = ROOT / "cookies"
COOKIES_DIR.mkdir(exist_ok=True)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def _log(level: str, msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] [{level:5s}] {msg}", flush=True)

def info(msg: str) -> None:  _log("INFO", msg)
def warn(msg: str) -> None:  _log("WARN", msg)
def err(msg: str)  -> None:  _log("ERROR", msg)
def dbg(msg: str)  -> None:
    if os.getenv("PROXY_DEBUG", "false").lower() == "true":
        _log("DEBUG", msg)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        err(f"Config not found: {CONFIG_PATH}")
        err("Create config.json — see config.example.json for reference.")
        sys.exit(1)
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        err(f"Failed to parse config.json: {e}")
        sys.exit(1)


CONFIG = load_config()

# ---------------------------------------------------------------------------
# Agent definitions (two upstream providers)
# ---------------------------------------------------------------------------

AGENTROUTER_CFG = CONFIG.get("agentrouter", {})
CODEBUDDY_CFG = CONFIG.get("codebuddy", {})

# AgentRouter (Kilo-Code identity)
AR_API_KEY = AGENTROUTER_CFG.get("apiKey", "")
AR_UPSTREAM = AGENTROUTER_CFG.get("upstream", "https://agentrouter.org")
AR_TIMEOUT = AGENTROUTER_CFG.get("timeout", 120000)

AR_IDENTITY_HEADERS = {
    "User-Agent": "Kilo-Code/4.99.1",
    "HTTP-Referer": "https://kilocode.ai",
    "X-Title": "Kilo Code",
    "X-KiloCode-Version": "4.99.1",
    "X-Stainless-Lang": "js",
    "X-Stainless-Runtime": "node",
    "X-Stainless-Package-Version": "5.12.2",
    "X-Stainless-OS": {"darwin": "MacOS", "win32": "Windows"}.get(sys.platform, "Linux"),
    "X-Stainless-Arch": platform.machine(),
}

# CodeBuddy identity
CB_BASE_URL = CODEBUDDY_CFG.get("baseUrl", "https://www.codebuddy.ai")
CB_UPSTREAM = CODEBUDDY_CFG.get("upstream", f"{CB_BASE_URL}/v2/chat/completions")
CB_USER_RESOURCE_ENDPOINT = f"{CB_BASE_URL}/billing/meter/get-user-resource"
CB_USER_RESOURCE_V2_ENDPOINT = f"{CB_BASE_URL}/v2/billing/meter/get-user-resource"

CB_IDENTITY_HEADERS = {
    "User-Agent": "CLI/1.0.7 CodeBuddy/1.0.7",
    "X-IDE-Type": "CLI",
    "X-IDE-Name": "CLI",
    "X-IDE-Version": "1.0.7",
    "X-Product": "SaaS",
    "X-Domain": urlparse(CB_BASE_URL).netloc,
}

CB_WEB_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "X-Requested-With": "XMLHttpRequest",
    "X-Domain": urlparse(CB_BASE_URL).netloc,
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
    ),
}

# ---------------------------------------------------------------------------
# Model catalog  — agent="agentrouter" or agent="codebuddy"
# ---------------------------------------------------------------------------

_AR_MODELS_RAW = AGENTROUTER_CFG.get("models", [])
_CB_MODELS_RAW = CODEBUDDY_CFG.get("models", [])

# Build final model list
MODELS: list[dict[str, Any]] = []
for m in _AR_MODELS_RAW:
    MODELS.append({**m, "agent": "agentrouter"})
for m in _CB_MODELS_RAW:
    MODELS.append({**m, "agent": "codebuddy"})

MODELS_BY_ID: dict[str, dict[str, Any]] = {m["id"]: m for m in MODELS}

# AgentRouter models cache (fetched from upstream /v1/models)
_ar_models_cache: dict[str, Any] | None = None
_ar_models_cache_time: float = 0
_AR_MODELS_TTL = 300  # 5 min

REFRESH_INTERVAL = float(os.getenv("PROXY_REFRESH_INTERVAL", "600"))
MIN_CREDITS_TO_USE = float(os.getenv("PROXY_MIN_CREDITS", "0.5"))
KEY_PREFIX = "pr-"
KEY_BODY_LEN = 40

# ---------------------------------------------------------------------------
# Proxy key management
# ---------------------------------------------------------------------------

def _generate_key() -> str:
    raw = secrets.token_urlsafe(48)
    body = "".join(c for c in raw if c.isalnum())[:KEY_BODY_LEN]
    return KEY_PREFIX + body


def get_or_create_proxy_key() -> str:
    forced = os.getenv("PROXY_API_KEY", "").strip()
    if forced:
        return forced
    if KEY_FILE.exists():
        cached = KEY_FILE.read_text(encoding="utf-8").strip()
        if cached.startswith(KEY_PREFIX) and len(cached) >= len(KEY_PREFIX) + 16:
            return cached
    key = _generate_key()
    KEY_FILE.write_text(key, encoding="utf-8")
    try:
        os.chmod(KEY_FILE, 0o600)
    except OSError:
        pass
    return key

# ---------------------------------------------------------------------------
# Auth check
# ---------------------------------------------------------------------------

def _check_auth(request: web.Request, proxy_key: str) -> tuple[bool, str]:
    auth = request.headers.get("Authorization", "").strip()
    api_key_header = request.headers.get("x-api-key", "").strip()
    token = ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    elif api_key_header:
        token = api_key_header
    if not token:
        return False, "missing Authorization header"
    if token != proxy_key:
        return False, "invalid api key"
    return True, ""


def _unauth(reason: str) -> web.Response:
    return web.json_response(
        {"error": {"message": reason, "type": "invalid_request_error", "code": "invalid_api_key"}},
        status=401,
    )

# ---------------------------------------------------------------------------
# CodeBuddy accounts
# ---------------------------------------------------------------------------

def load_accounts() -> list[dict[str, Any]]:
    if not ACCOUNTS_FILE.exists():
        return []
    try:
        data = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
    except Exception as exc:
        warn(f"accounts.json corrupted ({exc}), starting empty")
        return []
    if isinstance(data, list):
        return data
    return list(data.get("accounts") or [])


def save_accounts(accounts: list[dict[str, Any]]) -> None:
    payload = {"updated_at": int(time.time()), "accounts": accounts}
    tmp = ACCOUNTS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(ACCOUNTS_FILE)


def _pick_account(accounts: list[dict[str, Any]], cost: float) -> dict[str, Any] | None:
    threshold = max(MIN_CREDITS_TO_USE, cost)
    candidates = [
        a for a in accounts
        if a.get("status") == "ok"
        and a.get("api_key")
        and float(a.get("credits_remaining") or 0) >= threshold
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda a: -float(a.get("credits_remaining") or 0))
    return candidates[0]

# ---------------------------------------------------------------------------
# Cookie helpers (CodeBuddy)
# ---------------------------------------------------------------------------

def _get_cookie_file_path(email: str) -> Path:
    email_hash = hashlib.sha256(email.encode()).hexdigest()[:16]
    return COOKIES_DIR / f"{email_hash}.json"


def _build_cookie_header_from_dict(cookies: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for cookie in cookies:
        name = str(cookie.get("name") or "").strip()
        value = str(cookie.get("value") or "").strip()
        if name and value:
            parts.append(f"{name}={value}")
    return "; ".join(parts)


def _load_cookies_for_email(email: str) -> tuple[list[dict[str, Any]], str]:
    path = _get_cookie_file_path(email)
    if not path.exists():
        return [], ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return [], ""
    cookies = data.get("cookies") or []
    if not cookies:
        return [], ""
    return cookies, _build_cookie_header_from_dict(cookies)

# ---------------------------------------------------------------------------
# Credit helpers
# ---------------------------------------------------------------------------

def _credit_from_resource_payload(resource_payload: dict[str, Any]) -> dict[str, float] | None:
    if resource_payload.get("code") != 0:
        return None
    response_data = ((resource_payload.get("data") or {}).get("Response") or {}).get("Data") or {}
    total_dosage = float(response_data.get("TotalDosage") or 0)
    accounts_list = response_data.get("Accounts") or []
    summary: dict[str, float] = {"credit_total_dosage": total_dosage}
    if not accounts_list:
        return summary

    def _f(value: Any) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0

    total_remain = total_used = total_size = 0.0
    for acct in accounts_list:
        total_remain += _f(acct.get("CapacityRemainPrecise") or acct.get("CapacityRemain"))
        total_used += _f(acct.get("CapacityUsedPrecise") or acct.get("CapacityUsed"))
        total_size += _f(acct.get("CapacitySizePrecise") or acct.get("CapacitySize"))
    summary["credit_capacity_remain"] = total_dosage if total_dosage > total_remain else total_remain
    summary["credit_capacity_used"] = total_used
    summary["credit_capacity_size"] = total_dosage if total_dosage > total_size else total_size
    return summary


def _coerce_credits(quota: dict[str, Any] | None) -> tuple[float, float]:
    if not quota:
        return 0.0, 0.0
    total = quota.get("credit_capacity_size") or quota.get("total_credits") or quota.get("limit") or 0
    remain = quota.get("credit_capacity_remain") or quota.get("remaining_credits") or quota.get("remaining") or 0
    try:
        return float(remain), float(total)
    except (TypeError, ValueError):
        return 0.0, 0.0


def _get_proxy_url() -> str | None:
    return os.getenv("BATCHER_PROXY_URL") or os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY") or None


def _make_session(timeout: Any, headers: dict[str, str]) -> ClientSession:
    proxy_url = _get_proxy_url()
    connector = None
    if proxy_url and proxy_url.startswith("socks"):
        try:
            from aiohttp_socks import ProxyConnector  # type: ignore
            connector = ProxyConnector.from_url(proxy_url)
        except ImportError:
            connector = None
    kwargs: dict[str, Any] = {"timeout": timeout, "headers": headers}
    if connector:
        kwargs["connector"] = connector
    return ClientSession(**kwargs)


def _resource_payload_body() -> dict[str, Any]:
    from datetime import timezone
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return {
        "PageNumber": 1,
        "PageSize": 100,
        "ProductCode": "p_tcaca",
        "Status": [0, 3],
        "PackageEndTimeRangeBegin": now.strftime("%Y-%m-%d %H:%M:%S"),
        "PackageEndTimeRangeEnd": (now + timedelta(days=365 * 20)).strftime("%Y-%m-%d %H:%M:%S"),
    }


async def _refresh_credits_via_cookie(cookie_header: str) -> dict[str, float] | None:
    if not cookie_header.strip():
        return None
    timeout = ClientTimeout(total=20)
    headers = {
        **CB_WEB_HEADERS,
        "Cookie": cookie_header,
        "Content-Type": "application/json",
        "Referer": f"{CB_BASE_URL}/profile/usage",
        "Origin": CB_BASE_URL,
    }
    try:
        async with _make_session(timeout, headers) as client:
            async with client.post(CB_USER_RESOURCE_ENDPOINT, data=json.dumps(_resource_payload_body()).encode()) as resp:
                if resp.status != 200:
                    return None
                return _credit_from_resource_payload(await resp.json())
    except Exception as exc:
        dbg(f"refresh credit (cookie) error: {exc}")
        return None


async def _refresh_credits_via_apikey(api_key: str) -> dict[str, float] | None:
    if not api_key.strip():
        return None
    timeout = ClientTimeout(total=20)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        **CB_IDENTITY_HEADERS,
    }
    try:
        async with _make_session(timeout, headers) as client:
            async with client.post(CB_USER_RESOURCE_V2_ENDPOINT, data=json.dumps(_resource_payload_body()).encode()) as resp:
                if resp.status != 200:
                    return None
                return _credit_from_resource_payload(await resp.json())
    except Exception as exc:
        dbg(f"refresh credit (apikey) error: {exc}")
        return None

# ---------------------------------------------------------------------------
# Import command (CodeBuddy accounts)
# ---------------------------------------------------------------------------

_API_KEY_PREFIXES: tuple[str, ...] = ("ck_", "pr-", "sk-")

def _looks_like_api_key(secret: str) -> bool:
    s = secret.strip()
    if any(s.startswith(p) for p in _API_KEY_PREFIXES):
        return True
    if len(s) >= 40 and "." in s and " " not in s:
        return True
    return False


def _parse_account_line(line: str) -> tuple[str, str] | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    sep = "|" if "|" in line else (":" if ":" in line else None)
    if not sep:
        return None
    email, password = line.split(sep, 1)
    email, password = email.strip(), password.strip()
    if not email or not password:
        return None
    return email, password


async def _import_apikey_only(email: str, api_key: str) -> dict[str, Any]:
    info(f"apikey-import: {email}")
    api_key = api_key.strip()
    summary = await _refresh_credits_via_apikey(api_key)
    remain = total = 0.0
    quota: dict[str, Any] = {}
    if summary:
        remain, total = _coerce_credits(summary)
        quota = summary
        info(f"  -> credits {remain:.2f}/{total:.2f}")
    else:
        remain = total = 250.0
        warn("  -> apikey resource refresh failed, fallback to placeholder 250")
    return {
        "email": email, "password": "", "imported_at": int(time.time()),
        "user_id": str(uuid.uuid4()), "status": "ok", "api_key": api_key,
        "state": "", "tokens": {"api_key": api_key}, "quota": quota,
        "credits_remaining": remain, "credits_total": total or 250.0,
        "credits_refreshed_at": int(time.time()) if summary else 0,
        "tokens_used_total": 0, "requests_total": 0,
        "cookies_file": "", "web_cookie": "", "source": "apikey",
    }


async def cmd_import(path: str, skip_existing: bool = False) -> None:
    txt_path = Path(path)
    if not txt_path.is_absolute():
        txt_path = (Path.cwd() / txt_path).resolve()
    if not txt_path.exists():
        err(f"file not found: {txt_path}")
        sys.exit(1)

    parsed: list[tuple[str, str]] = []
    seen_emails: set[str] = set()
    for raw in txt_path.read_text(encoding="utf-8").splitlines():
        pair = _parse_account_line(raw)
        if pair is None:
            continue
        email_l = pair[0].strip().lower()
        if email_l in seen_emails:
            warn(f"duplicate email: {pair[0]}")
        seen_emails.add(email_l)
        parsed.append(pair)

    if not parsed:
        err("no accounts to import")
        sys.exit(1)

    if len(parsed) != len(seen_emails):
        dedup: dict[str, tuple[str, str]] = {}
        for email, password in parsed:
            dedup[email.strip().lower()] = (email, password)
        parsed = list(dedup.values())

    info(f"importing {len(parsed)} account(s) from {txt_path}")
    existing = {a.get("email"): a for a in load_accounts() if a.get("email")}
    skipped = 0
    for email, password in parsed:
        prev = existing.get(email) or {}
        if skip_existing and prev.get("status") == "ok" and prev.get("api_key") == password.strip():
            info(f"skip-existing: {email}")
            skipped += 1
            continue
        if _looks_like_api_key(password):
            record = await _import_apikey_only(email, password)
        else:
            err(f"{email}: login-import requires enowxai-auth project. Use api-key import (email:ck_...)")
            continue
        for k in ("tokens_used_total", "requests_total", "last_used_at", "last_usage", "user_id"):
            if prev.get(k) and not record.get(k):
                record[k] = prev[k]
        existing[record["email"]] = record
        save_accounts(list(existing.values()))

    ok_count = sum(1 for a in existing.values() if a.get("status") == "ok")
    suffix = f" (skipped {skipped} unchanged)" if skipped else ""
    info(f"saved {len(existing)} account(s) ({ok_count} ok){suffix} -> {ACCOUNTS_FILE}")

# ---------------------------------------------------------------------------
# SSE Usage Tracker (shared by both agents)
# ---------------------------------------------------------------------------

class _SSEUsageTracker:
    def __init__(self) -> None:
        self._buf = b""
        self.last_usage: dict[str, Any] | None = None
        self.events_seen = 0
        self.first_chunk_meta: dict[str, Any] = {}
        self.role: str | None = None
        self.content_parts: list[str] = []
        self.reasoning_parts: list[str] = []
        self.tool_calls: dict[int, dict[str, Any]] = {}
        self.finish_reason: str | None = None

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._buf += chunk
        while b"\n\n" in self._buf:
            event, self._buf = self._buf.split(b"\n\n", 1)
            self._consume_event(event)

    def finalize(self) -> None:
        if self._buf.strip():
            self._consume_event(self._buf)
            self._buf = b""

    def _consume_event(self, raw: bytes) -> None:
        for line in raw.splitlines():
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == b"[DONE]":
                continue
            try:
                obj = json.loads(payload.decode("utf-8", errors="ignore"))
            except Exception:
                continue
            self.events_seen += 1
            usage = obj.get("usage")
            if isinstance(usage, dict):
                self.last_usage = usage
            if not self.first_chunk_meta:
                for k in ("id", "object", "created", "model", "system_fingerprint"):
                    if k in obj:
                        self.first_chunk_meta[k] = obj[k]
            choices = obj.get("choices") or []
            if choices:
                ch0 = choices[0]
                delta = ch0.get("delta") or {}
                if not self.role and delta.get("role"):
                    self.role = str(delta["role"])
                if delta.get("content"):
                    self.content_parts.append(str(delta["content"]))
                if delta.get("reasoning_content"):
                    self.reasoning_parts.append(str(delta["reasoning_content"]))
                tcs = delta.get("tool_calls")
                if isinstance(tcs, list):
                    for tc in tcs:
                        if not isinstance(tc, dict):
                            continue
                        idx = int(tc.get("index", 0))
                        slot = self.tool_calls.setdefault(
                            idx, {"index": idx, "type": "function", "function": {"name": "", "arguments": ""}},
                        )
                        if tc.get("id"):
                            slot["id"] = tc["id"]
                        if tc.get("type"):
                            slot["type"] = tc["type"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            slot["function"]["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            slot["function"]["arguments"] += str(fn["arguments"])
                if ch0.get("finish_reason"):
                    self.finish_reason = str(ch0["finish_reason"])

    def credit_charged(self) -> float | None:
        if not self.last_usage:
            return None
        v = self.last_usage.get("credit")
        if v is None:
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def total_tokens(self) -> int:
        if not self.last_usage:
            return 0
        try:
            return int(self.last_usage.get("total_tokens") or 0)
        except (TypeError, ValueError):
            return 0

    def build_non_stream_response(self, requested_model: str) -> dict[str, Any]:
        meta = self.first_chunk_meta
        message: dict[str, Any] = {
            "role": self.role or "assistant",
            "content": "".join(self.content_parts) if self.content_parts else None,
        }
        if self.tool_calls:
            message["tool_calls"] = [self.tool_calls[i] for i in sorted(self.tool_calls)]
            if not self.content_parts:
                message["content"] = None
        if self.reasoning_parts:
            message["reasoning_content"] = "".join(self.reasoning_parts)
        usage = self.last_usage or {}
        clean_usage = {
            k: v for k, v in usage.items()
            if k in ("prompt_tokens", "completion_tokens", "total_tokens",
                     "prompt_tokens_details", "completion_tokens_details")
        }
        return {
            "id": meta.get("id") or f"chatcmpl-{uuid.uuid4().hex}",
            "object": "chat.completion",
            "created": meta.get("created") or int(time.time()),
            "model": requested_model,
            "system_fingerprint": meta.get("system_fingerprint"),
            "choices": [{"index": 0, "message": message, "finish_reason": self.finish_reason or "stop"}],
            "usage": clean_usage,
        }

# ---------------------------------------------------------------------------
# Anthropic SSE converter
# ---------------------------------------------------------------------------

def _finish_reason_openai_to_anthropic(reason: str | None) -> str:
    return {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use",
            "content_filter": "stop_sequence"}.get(reason or "", "end_turn")


def _anthropic_content_to_openai_messages(
    messages: list[dict[str, Any]],
    system: str | list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    openai_msgs: list[dict[str, Any]] = []
    if system is not None:
        if isinstance(system, str):
            openai_msgs.append({"role": "system", "content": system})
        elif isinstance(system, list):
            parts = []
            for block in system:
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        parts.append(block.get("text", ""))
                    else:
                        parts.append(str(block.get("text", block)))
                else:
                    parts.append(str(block))
            openai_msgs.append({"role": "system", "content": "\n".join(parts)})

    for msg in messages:
        role = msg.get("role", "")
        content = msg.get("content", "")
        if role == "user":
            if isinstance(content, list):
                text_parts = []
                for block in content:
                    if isinstance(block, dict):
                        if block.get("type") == "text":
                            text_parts.append(block.get("text", ""))
                        elif block.get("type") == "tool_result":
                            tool_content = block.get("content", "")
                            if isinstance(tool_content, list):
                                tc_texts = [
                                    tb.get("text", "") if isinstance(tb, dict) and tb.get("type") == "text" else str(tb)
                                    for tb in tool_content
                                ]
                                text_parts.append(f"[Tool result {block.get('tool_use_id', '')}: {''.join(tc_texts)}]")
                            else:
                                text_parts.append(f"[Tool result {block.get('tool_use_id', '')}: {tool_content}]")
                        elif block.get("type") == "image":
                            text_parts.append("[Image]")
                        else:
                            text_parts.append(str(block.get("text", block)))
                    else:
                        text_parts.append(str(block))
                openai_msgs.append({"role": "user", "content": "\n".join(text_parts)})
            else:
                openai_msgs.append({"role": "user", "content": content})
        elif role == "assistant":
            if isinstance(content, list):
                text_parts = []
                tool_calls = []
                thinking_parts = []
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type", "")
                    if btype == "text":
                        text_parts.append(block.get("text", ""))
                    elif btype == "tool_use":
                        tool_calls.append({
                            "id": block.get("id", ""), "type": "function",
                            "function": {"name": block.get("name", ""), "arguments": json.dumps(block.get("input", {}))},
                        })
                    elif btype == "thinking":
                        thinking_parts.append(block.get("thinking", ""))
                assistant_msg: dict[str, Any] = {"role": "assistant"}
                if text_parts:
                    assistant_msg["content"] = "\n".join(text_parts)
                if thinking_parts:
                    assistant_msg["reasoning_content"] = "\n".join(thinking_parts)
                if tool_calls:
                    assistant_msg["tool_calls"] = tool_calls
                openai_msgs.append(assistant_msg)
            else:
                openai_msgs.append({"role": "assistant", "content": content})
    return openai_msgs


class _AnthropicSSEConverter:
    def __init__(self, requested_model: str, msg_id: str) -> None:
        self.requested_model = requested_model
        self.msg_id = msg_id
        self._buf = b""
        self.first_chunk_meta: dict[str, Any] = {}
        self.content_parts: list[str] = []
        self.reasoning_parts: list[str] = []
        self.tool_calls: dict[int, dict[str, Any]] = {}
        self.finish_reason: str | None = None
        self.last_usage: dict[str, Any] | None = None
        self.events_seen = 0
        self._started = False
        self._tool_call_index_seen: set[int] = set()

    def feed(self, chunk: bytes) -> list[str]:
        if not chunk:
            return []
        self._buf += chunk
        events: list[str] = []
        while b"\n\n" in self._buf:
            event, self._buf = self._buf.split(b"\n\n", 1)
            events.extend(self._convert_event(event))
        return events

    def finalize(self) -> list[str]:
        events: list[str] = []
        if self._buf.strip():
            events.extend(self._convert_event(self._buf))
            self._buf = b""
        return events

    def _convert_event(self, raw: bytes) -> list[str]:
        events: list[str] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == b"[DONE]":
                continue
            try:
                obj = json.loads(payload.decode("utf-8", errors="ignore"))
            except Exception:
                continue
            self.events_seen += 1
            usage = obj.get("usage")
            if isinstance(usage, dict):
                self.last_usage = usage
            if not self.first_chunk_meta:
                for k in ("id", "object", "created", "model", "system_fingerprint"):
                    if k in obj:
                        self.first_chunk_meta[k] = obj[k]
            choices = obj.get("choices") or []
            if not choices:
                continue
            ch0 = choices[0]
            delta = ch0.get("delta") or {}

            if not self._started:
                self._started = True
                input_tokens = int((usage or {}).get("prompt_tokens") or 0)
                event_data = json.dumps({
                    "type": "message_start",
                    "message": {
                        "id": self.msg_id, "type": "message", "role": "assistant",
                        "content": [], "model": self.requested_model,
                        "stop_reason": None, "stop_sequence": None,
                        "usage": {"input_tokens": input_tokens, "output_tokens": 1},
                    },
                })
                events.append(f"event: message_start\ndata: {event_data}\n\n")
                content_block_start = json.dumps({
                    "type": "content_block_start", "index": 0,
                    "content_block": {"type": "text", "text": ""},
                })
                events.append(f"event: content_block_start\ndata: {content_block_start}\n\n")

            if delta.get("content"):
                text = str(delta["content"])
                self.content_parts.append(text)
                delta_data = json.dumps({
                    "type": "content_block_delta", "index": 0,
                    "delta": {"type": "text_delta", "text": text},
                })
                events.append(f"event: content_block_delta\ndata: {delta_data}\n\n")

            if delta.get("reasoning_content"):
                thinking = str(delta["reasoning_content"])
                self.reasoning_parts.append(thinking)
                delta_data = json.dumps({
                    "type": "content_block_delta", "index": 0,
                    "delta": {"type": "thinking_delta", "thinking": thinking, "signature": ""},
                })
                events.append(f"event: content_block_delta\ndata: {delta_data}\n\n")

            tcs = delta.get("tool_calls")
            if isinstance(tcs, list):
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    idx = int(tc.get("index", 0))
                    slot = self.tool_calls.setdefault(idx, {"id": tc.get("id", ""), "name": "", "arguments": ""})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["name"] += str(fn["name"])
                    if fn.get("arguments"):
                        slot["arguments"] += str(fn["arguments"])
                    if idx not in self._tool_call_index_seen:
                        self._tool_call_index_seen.add(idx)
                        tc_start = json.dumps({
                            "type": "content_block_start", "index": 1 + idx,
                            "content_block": {"type": "tool_use", "id": slot.get("id", f"toolu_{secrets.token_hex(8)}"), "name": "", "input": {}},
                        })
                        events.append(f"event: content_block_start\ndata: {tc_start}\n\n")
                    if fn.get("name") or fn.get("arguments"):
                        input_delta = json.dumps({
                            "type": "content_block_delta", "index": 1 + idx,
                            "delta": {"type": "input_json_delta", "partial_json": str(fn.get("arguments", ""))},
                        })
                        events.append(f"event: content_block_delta\ndata: {input_delta}\n\n")

            if ch0.get("finish_reason"):
                self.finish_reason = str(ch0["finish_reason"])
        return events

    def build_final_events(self) -> list[str]:
        events: list[str] = []
        if self.tool_calls:
            for idx in sorted(self.tool_calls):
                events.append(f"event: content_block_stop\ndata: {json.dumps({'type': 'content_block_stop', 'index': 1 + idx})}\n\n")
        elif self.content_parts or self.reasoning_parts:
            events.append(f"event: content_block_stop\ndata: {json.dumps({'type': 'content_block_stop', 'index': 0})}\n\n")
        total_tokens = int((self.last_usage or {}).get("total_tokens") or 0)
        input_tokens = int((self.last_usage or {}).get("prompt_tokens") or 0)
        output_tokens = total_tokens - input_tokens
        anthropic_finish = _finish_reason_openai_to_anthropic(self.finish_reason)
        delta_data = json.dumps({
            "type": "message_delta",
            "delta": {"stop_reason": anthropic_finish, "stop_sequence": None},
            "usage": {"output_tokens": max(output_tokens, 1)},
        })
        events.append(f"event: message_delta\ndata: {delta_data}\n\n")
        events.append("event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n")
        return events

    def credit_charged(self) -> float | None:
        if not self.last_usage:
            return None
        v = self.last_usage.get("credit")
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    def total_tokens(self) -> int:
        if not self.last_usage:
            return 0
        try:
            return int(self.last_usage.get("total_tokens") or 0)
        except (TypeError, ValueError):
            return 0

    def build_non_stream_response(self, requested_model: str) -> dict[str, Any]:
        content_blocks: list[dict[str, Any]] = []
        if self.content_parts:
            content_blocks.append({"type": "text", "text": "".join(self.content_parts)})
        if self.reasoning_parts:
            content_blocks.append({"type": "thinking", "thinking": "".join(self.reasoning_parts), "signature": ""})
        if self.tool_calls:
            for idx in sorted(self.tool_calls):
                tc = self.tool_calls[idx]
                try:
                    input_obj = json.loads(tc["arguments"]) if tc["arguments"] else {}
                except Exception:
                    input_obj = {}
                content_blocks.append({
                    "type": "tool_use", "id": tc.get("id", f"toolu_{secrets.token_hex(8)}"),
                    "name": tc.get("name", ""), "input": input_obj,
                })
        if not content_blocks:
            content_blocks.append({"type": "text", "text": ""})
        usage = self.last_usage or {}
        return {
            "id": self.msg_id, "type": "message", "role": "assistant",
            "model": requested_model, "content": content_blocks,
            "stop_reason": _finish_reason_openai_to_anthropic(self.finish_reason),
            "stop_sequence": None,
            "usage": {"input_tokens": int(usage.get("prompt_tokens") or 0), "output_tokens": int(usage.get("completion_tokens") or 0)},
        }

# ---------------------------------------------------------------------------
# AgentRouter upstream helpers
# ---------------------------------------------------------------------------

def _build_agentrouter_headers(api_key: str, is_stream: bool) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if is_stream else "application/json",
        "Authorization": f"Bearer {api_key}",
        **AR_IDENTITY_HEADERS,
    }


async def _fetch_ar_models() -> dict[str, Any]:
    global _ar_models_cache, _ar_models_cache_time
    now = time.time()
    if _ar_models_cache and now - _ar_models_cache_time < _AR_MODELS_TTL:
        return _ar_models_cache
    timeout = ClientTimeout(total=30)
    headers = {"Accept": "application/json", "Authorization": f"Bearer {AR_API_KEY}", **AR_IDENTITY_HEADERS}
    try:
        async with ClientSession(timeout=timeout) as client:
            async with client.get(f"{AR_UPSTREAM}/v1/models", headers=headers) as resp:
                body = await resp.json()
                if body.get("data") and isinstance(body["data"], list):
                    _ar_models_cache = body
                    _ar_models_cache_time = now
                    return body
    except Exception as exc:
        dbg(f"fetch AR models error: {exc}")
    if _ar_models_cache:
        return _ar_models_cache
    return {"object": "list", "data": []}

# ---------------------------------------------------------------------------
# CodeBuddy upstream helpers
# ---------------------------------------------------------------------------

def _build_codebuddy_headers(
    api_key: str, user_id: str, *,
    conversation_id: str | None = None,
    conversation_request_id: str | None = None,
    conversation_message_id: str | None = None,
    request_id: str | None = None,
) -> dict[str, str]:
    return {
        "Host": urlparse(CB_BASE_URL).netloc,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        "x-stainless-arch": "x64",
        "x-stainless-lang": "js",
        "x-stainless-os": "Windows",
        "x-stainless-package-version": "5.10.1",
        "x-stainless-retry-count": "0",
        "x-stainless-runtime": "node",
        "x-stainless-runtime-version": "v22.13.1",
        "X-Conversation-ID": conversation_id or str(uuid.uuid4()),
        "X-Conversation-Request-ID": conversation_request_id or secrets.token_hex(16),
        "X-Conversation-Message-ID": conversation_message_id or uuid.uuid4().hex,
        "X-Request-ID": request_id or uuid.uuid4().hex,
        "X-Agent-Intent": "craft",
        "Authorization": f"Bearer {api_key}",
        **CB_IDENTITY_HEADERS,
        "X-User-Id": user_id,
    }


def _ensure_min_messages(payload: dict[str, Any]) -> None:
    msgs = payload.get("messages") or []
    if len(msgs) == 1 and msgs[0].get("role") == "user":
        payload["messages"] = [{"role": "system", "content": "You are a helpful assistant."}, *msgs]

# ---------------------------------------------------------------------------
# Route: /
# ---------------------------------------------------------------------------

async def handle_root(request: web.Request) -> web.Response:
    return web.json_response({
        "service": "unified-proxy",
        "version": "1.0",
        "agents": ["agentrouter (Kilo-Code)", "codebuddy"],
        "endpoints": ["/v1/models", "/v1/chat/completions", "/v1/messages", "/v1/completions", "/v1/embeddings", "/health"],
    })

# ---------------------------------------------------------------------------
# Route: /health
# ---------------------------------------------------------------------------

async def handle_health(request: web.Request) -> web.Response:
    return web.json_response({
        "status": "ok",
        "agents": {
            "agentrouter": {"upstream": AR_UPSTREAM, "configured": bool(AR_API_KEY)},
            "codebuddy": {"upstream": CB_UPSTREAM, "configured": bool(CODEBUDDY_CFG)},
        },
    })

# ---------------------------------------------------------------------------
# Route: GET /v1/models
# ---------------------------------------------------------------------------

async def handle_models(request: web.Request) -> web.Response:
    proxy_key = request.app["proxy_key"]
    ok, reason = _check_auth(request, proxy_key)
    if not ok:
        return _unauth(reason)

    now = int(time.time())
    data = []

    # Static catalog models
    for m in MODELS:
        data.append({
            "id": m["id"], "object": "model", "created": now,
            "owned_by": m.get("owned_by", "unknown"),
            "agent": m["agent"],
        })

    # Optionally fetch live AgentRouter models
    if AR_API_KEY and AGENTROUTER_CFG.get("fetchUpstreamModels", False):
        try:
            ar_models = await _fetch_ar_models()
            existing_ids = {d["id"] for d in data}
            for m in ar_models.get("data", []):
                if m.get("id") not in existing_ids:
                    data.append({**m, "agent": "agentrouter"})
        except Exception:
            pass

    info(f"GET /v1/models 200 ({len(data)} models)")
    return web.json_response({"object": "list", "data": data})

# ---------------------------------------------------------------------------
# Route: POST /v1/chat/completions
# ---------------------------------------------------------------------------

async def handle_chat(request: web.Request) -> web.StreamResponse:
    proxy_key = request.app["proxy_key"]
    ok, reason = _check_auth(request, proxy_key)
    if not ok:
        return _unauth(reason)

    try:
        body = await request.json()
    except Exception:
        return web.json_response(
            {"error": {"message": "invalid JSON body", "type": "invalid_request_error"}}, status=400,
        )

    model = body.get("model", "")
    model_meta = MODELS_BY_ID.get(model)

    if not model_meta:
        return web.json_response(
            {"error": {"message": f"model '{model}' not found in proxy catalog. Use GET /v1/models to see available models.", "type": "invalid_request_error"}},
            status=400,
        )

    agent = model_meta["agent"]

    if agent == "agentrouter":
        return await _proxy_agentrouter_chat(request, body, model, model_meta)
    else:
        return await _proxy_codebuddy_chat(request, body, model, model_meta)


async def _proxy_agentrouter_chat(
    request: web.Request, body: dict[str, Any], model: str, model_meta: dict[str, Any],
) -> web.StreamResponse:
    is_stream = body.get("stream", False)
    upstream_model = model_meta.get("upstream_id", model)
    body["model"] = upstream_model

    headers = _build_agentrouter_headers(AR_API_KEY, is_stream)
    upstream_url = f"{AR_UPSTREAM}/v1/chat/completions"
    timeout_ms = AR_TIMEOUT
    timeout = ClientTimeout(total=timeout_ms / 1000, connect=30)

    info(f"POST /v1/chat/completions [AgentRouter] model={model} upstream={upstream_model} -> {upstream_url}")

    try:
        async with ClientSession(timeout=timeout) as client:
            async with client.post(upstream_url, headers=headers, data=json.dumps(body).encode()) as resp:
                if is_stream:
                    response = web.StreamResponse(
                        status=resp.status,
                        headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache", "Connection": "keep-alive", "Access-Control-Allow-Origin": "*"},
                    )
                    await response.prepare(request)
                    async for chunk in resp.content.iter_chunked(4096):
                        await response.write(chunk)
                    await response.write_eof()
                    info(f"  AgentRouter stream complete, status={resp.status}")
                    return response
                else:
                    response_body = await resp.read()
                    return web.Response(
                        status=resp.status, body=response_body,
                        content_type=resp.headers.get("Content-Type", "application/json"),
                        headers={"Access-Control-Allow-Origin": "*"},
                    )
    except asyncio.TimeoutError:
        err("AgentRouter upstream timeout")
        return web.json_response({"error": {"message": "upstream timeout", "type": "upstream_error"}}, status=504)
    except Exception as exc:
        err(f"AgentRouter upstream error: {exc}")
        return web.json_response({"error": {"message": f"upstream error: {exc}", "type": "upstream_error"}}, status=502)


async def _proxy_codebuddy_chat(
    request: web.Request, body: dict[str, Any], model: str, model_meta: dict[str, Any],
) -> web.StreamResponse:
    cost = float(model_meta.get("credit_cost", 1.0))
    accounts = load_accounts()
    acc = _pick_account(accounts, cost)
    if acc is None:
        warn(f"no accounts with >= {cost} credits for model {model}")
        return web.json_response(
            {"error": {"message": "no accounts with sufficient credits available", "type": "insufficient_quota"}},
            status=503,
        )

    upstream_model = model_meta.get("upstream_id", model)
    body["model"] = upstream_model

    client_wants_stream = bool(body.get("stream", False))
    body["stream"] = True
    _ensure_min_messages(body)

    user_id = str(acc.get("user_id") or "").strip() or str(uuid.uuid4())
    upstream_url = CB_UPSTREAM
    headers = _build_codebuddy_headers(
        api_key=acc["api_key"], user_id=user_id,
        conversation_id=request.headers.get("X-Conversation-ID"),
        conversation_request_id=request.headers.get("X-Conversation-Request-ID"),
        conversation_message_id=request.headers.get("X-Conversation-Message-ID"),
        request_id=request.headers.get("X-Request-ID"),
    )

    info(f"POST /v1/chat/completions [CodeBuddy] model={model} upstream={upstream_model} account={acc['email']} credits={float(acc.get('credits_remaining') or 0):.2f}")

    timeout = ClientTimeout(total=300, connect=30, sock_read=300)
    proxy_url = _get_proxy_url()
    proxy_for_post: str | None = None
    connector = None
    if proxy_url:
        if proxy_url.startswith("socks"):
            try:
                from aiohttp_socks import ProxyConnector  # type: ignore
                connector = ProxyConnector.from_url(proxy_url)
            except ImportError:
                return web.json_response({"error": {"message": "aiohttp_socks not installed", "type": "bad_gateway"}}, status=502)
        else:
            proxy_for_post = proxy_url

    try:
        session_kwargs: dict[str, Any] = {"timeout": timeout}
        if connector is not None:
            session_kwargs["connector"] = connector
        async with ClientSession(**session_kwargs) as client:
            post_kwargs: dict[str, Any] = {"headers": headers, "data": json.dumps(body).encode()}
            if proxy_for_post:
                post_kwargs["proxy"] = proxy_for_post
            async with client.post(upstream_url, **post_kwargs) as resp:
                tracker = _SSEUsageTracker()
                bytes_streamed = 0
                response: web.StreamResponse | None = None

                if client_wants_stream:
                    response = web.StreamResponse(
                        status=resp.status,
                        headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
                    )
                    await response.prepare(request)
                    async for chunk in resp.content.iter_chunked(4096):
                        bytes_streamed += len(chunk)
                        tracker.feed(chunk)
                        await response.write(chunk)
                    tracker.finalize()
                    await response.write_eof()
                else:
                    async for chunk in resp.content.iter_chunked(4096):
                        bytes_streamed += len(chunk)
                        tracker.feed(chunk)
                    tracker.finalize()

                if 200 <= resp.status < 300:
                    real_charge = tracker.credit_charged()
                    used_charge = real_charge if real_charge is not None else cost
                    new_remain = max(0.0, float(acc.get("credits_remaining") or 0) - used_charge)
                    tokens = tracker.total_tokens()
                    acc["credits_remaining"] = round(new_remain, 4)
                    acc["tokens_used_total"] = int(acc.get("tokens_used_total") or 0) + tokens
                    acc["requests_total"] = int(acc.get("requests_total") or 0) + 1
                    acc["last_used_at"] = int(time.time())
                    acc["last_usage"] = tracker.last_usage or {}
                    save_accounts(accounts)
                    src = "real" if real_charge is not None else "local"
                    info(f"  upstream {resp.status} ok tokens={tokens} charged={used_charge:.4f}({src}) {acc['email']} credits {new_remain:.4f}")

                if client_wants_stream:
                    return response  # type: ignore[return-value]
                if not (200 <= resp.status < 300):
                    return web.json_response({"error": {"message": f"upstream error: {resp.status}", "type": "upstream_error"}}, status=resp.status)
                return web.json_response(tracker.build_non_stream_response(model))
    except asyncio.TimeoutError:
        err("CodeBuddy upstream timeout")
        return web.json_response({"error": {"message": "upstream timeout", "type": "upstream_error"}}, status=504)
    except Exception as exc:
        err(f"CodeBuddy upstream error: {exc}")
        return web.json_response({"error": {"message": f"upstream error: {exc}", "type": "upstream_error"}}, status=502)

# ---------------------------------------------------------------------------
# Route: POST /v1/messages (Anthropic-compatible)
# ---------------------------------------------------------------------------

async def handle_messages(request: web.Request) -> web.StreamResponse:
    proxy_key = request.app["proxy_key"]
    ok, reason = _check_auth(request, proxy_key)
    if not ok:
        return _unauth(reason)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": {"type": "invalid_request_error", "message": "invalid JSON body"}}, status=400)

    model = body.get("model", "")
    model_meta = MODELS_BY_ID.get(model)
    if not model_meta:
        return web.json_response({"error": {"type": "invalid_request_error", "message": f"model '{model}' not found"}}, status=400)

    max_tokens = body.get("max_tokens")
    if not max_tokens:
        return web.json_response({"error": {"type": "invalid_request_error", "message": "max_tokens is required"}}, status=400)

    agent = model_meta["agent"]

    # Convert Anthropic messages to OpenAI format for upstream
    anthropic_messages = body.get("messages") or []
    system_prompt = body.get("system")
    openai_messages = _anthropic_content_to_openai_messages(anthropic_messages, system_prompt)

    upstream_model = model_meta.get("upstream_id", model)
    client_wants_stream = bool(body.get("stream", False))

    cb_body: dict[str, Any] = {
        "model": upstream_model, "messages": openai_messages, "stream": True, "max_tokens": max_tokens,
    }
    if "temperature" in body:
        cb_body["temperature"] = body["temperature"]
    if "top_p" in body:
        cb_body["top_p"] = body["top_p"]
    if "stop_sequences" in body and body["stop_sequences"]:
        cb_body["stop"] = body["stop_sequences"]
    _ensure_min_messages(cb_body)

    if agent == "agentrouter":
        return await _proxy_messages_via_agent(request, cb_body, model, model_meta, client_wants_stream, "agentrouter")
    else:
        return await _proxy_messages_via_agent(request, cb_body, model, model_meta, client_wants_stream, "codebuddy")


async def _proxy_messages_via_agent(
    request: web.Request, cb_body: dict[str, Any], model: str,
    model_meta: dict[str, Any], client_wants_stream: bool, agent: str,
) -> web.StreamResponse:
    if agent == "agentrouter":
        upstream_url = f"{AR_UPSTREAM}/v1/chat/completions"
        headers = _build_agentrouter_headers(AR_API_KEY, True)
        timeout = ClientTimeout(total=AR_TIMEOUT / 1000, connect=30)
        acc = None
        accounts: list[dict[str, Any]] = []
        cost = 0.0
    else:
        upstream_url = CB_UPSTREAM
        cost = float(model_meta.get("credit_cost", 1.0))
        accounts = load_accounts()
        acc = _pick_account(accounts, cost)
        if acc is None:
            return web.json_response({"error": {"message": "no accounts with sufficient credits", "type": "insufficient_quota"}}, status=503)
        user_id = str(acc.get("user_id") or "").strip() or str(uuid.uuid4())
        headers = _build_codebuddy_headers(
            api_key=acc["api_key"], user_id=user_id,
            conversation_id=request.headers.get("X-Conversation-ID"),
        )
        timeout = ClientTimeout(total=300, connect=30, sock_read=300)

    msg_id = f"msg_{secrets.token_hex(12)}"
    info(f"POST /v1/messages [{agent}] model={model} -> {upstream_url}")

    proxy_url = _get_proxy_url()
    proxy_for_post: str | None = None
    connector = None
    if proxy_url:
        if proxy_url.startswith("socks"):
            try:
                from aiohttp_socks import ProxyConnector  # type: ignore
                connector = ProxyConnector.from_url(proxy_url)
            except ImportError:
                return web.json_response({"error": {"message": "aiohttp_socks not installed"}}, status=502)
        else:
            proxy_for_post = proxy_url

    try:
        session_kwargs: dict[str, Any] = {"timeout": timeout}
        if connector is not None:
            session_kwargs["connector"] = connector
        async with ClientSession(**session_kwargs) as client:
            post_kwargs: dict[str, Any] = {"headers": headers, "data": json.dumps(cb_body).encode()}
            if proxy_for_post:
                post_kwargs["proxy"] = proxy_for_post
            async with client.post(upstream_url, **post_kwargs) as resp:
                converter = _AnthropicSSEConverter(requested_model=model, msg_id=msg_id)
                bytes_streamed = 0

                if client_wants_stream:
                    response = web.StreamResponse(
                        status=resp.status,
                        headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
                    )
                    await response.prepare(request)
                    async for chunk in resp.content.iter_chunked(4096):
                        bytes_streamed += len(chunk)
                        anthropic_events = converter.feed(chunk)
                        for event in anthropic_events:
                            await response.write(event.encode("utf-8"))
                    for event in converter.finalize():
                        await response.write(event.encode("utf-8"))
                    for event in converter.build_final_events():
                        await response.write(event.encode("utf-8"))
                    await response.write_eof()
                else:
                    async for chunk in resp.content.iter_chunked(4096):
                        bytes_streamed += len(chunk)
                        converter.feed(chunk)
                    converter.finalize()

                if 200 <= resp.status < 300 and acc is not None:
                    real_charge = converter.credit_charged()
                    used_charge = real_charge if real_charge is not None else cost
                    new_remain = max(0.0, float(acc.get("credits_remaining") or 0) - used_charge)
                    tokens = converter.total_tokens()
                    acc["credits_remaining"] = round(new_remain, 4)
                    acc["tokens_used_total"] = int(acc.get("tokens_used_total") or 0) + tokens
                    acc["requests_total"] = int(acc.get("requests_total") or 0) + 1
                    acc["last_used_at"] = int(time.time())
                    acc["last_usage"] = converter.last_usage or {}
                    save_accounts(accounts)

                if client_wants_stream:
                    return response  # type: ignore[return-value]
                if not (200 <= resp.status < 300):
                    return web.json_response({"error": {"message": f"upstream error: {resp.status}"}}, status=resp.status)
                return web.json_response(converter.build_non_stream_response(model))
    except asyncio.TimeoutError:
        return web.json_response({"error": {"message": "upstream timeout"}}, status=504)
    except Exception as exc:
        err(f"upstream error: {exc}")
        return web.json_response({"error": {"message": f"upstream error: {exc}"}}, status=502)

# ---------------------------------------------------------------------------
# Route: POST /v1/completions, /v1/embeddings (AgentRouter passthrough)
# ---------------------------------------------------------------------------

async def handle_completions(request: web.Request) -> web.StreamResponse:
    proxy_key = request.app["proxy_key"]
    ok, reason = _check_auth(request, proxy_key)
    if not ok:
        return _unauth(reason)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": {"message": "invalid JSON body"}}, status=400)

    is_stream = body.get("stream", False)
    headers = _build_agentrouter_headers(AR_API_KEY, is_stream)
    upstream_url = f"{AR_UPSTREAM}/v1/completions"
    timeout = ClientTimeout(total=AR_TIMEOUT / 1000, connect=30)

    info(f"POST /v1/completions [AgentRouter] -> {upstream_url}")
    try:
        async with ClientSession(timeout=timeout) as client:
            async with client.post(upstream_url, headers=headers, data=json.dumps(body).encode()) as resp:
                if is_stream:
                    response = web.StreamResponse(status=resp.status, headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
                    await response.prepare(request)
                    async for chunk in resp.content.iter_chunked(4096):
                        await response.write(chunk)
                    await response.write_eof()
                    return response
                else:
                    return web.Response(status=resp.status, body=await resp.read(), content_type="application/json")
    except Exception as exc:
        return web.json_response({"error": {"message": f"upstream error: {exc}"}}, status=502)


async def handle_embeddings(request: web.Request) -> web.Response:
    proxy_key = request.app["proxy_key"]
    ok, reason = _check_auth(request, proxy_key)
    if not ok:
        return _unauth(reason)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": {"message": "invalid JSON body"}}, status=400)

    headers = _build_agentrouter_headers(AR_API_KEY, False)
    upstream_url = f"{AR_UPSTREAM}/v1/embeddings"
    timeout = ClientTimeout(total=AR_TIMEOUT / 1000, connect=30)

    info(f"POST /v1/embeddings [AgentRouter] -> {upstream_url}")
    try:
        async with ClientSession(timeout=timeout) as client:
            async with client.post(upstream_url, headers=headers, data=json.dumps(body).encode()) as resp:
                return web.Response(status=resp.status, body=await resp.read(), content_type="application/json")
    except Exception as exc:
        return web.json_response({"error": {"message": f"upstream error: {exc}"}}, status=502)

# ---------------------------------------------------------------------------
# Background credit refresher (CodeBuddy accounts)
# ---------------------------------------------------------------------------

async def _credit_refresher() -> None:
    if REFRESH_INTERVAL <= 0:
        return
    await asyncio.sleep(5.0)
    while True:
        try:
            accounts = load_accounts()
            updated = False
            for acc in accounts:
                if acc.get("status") != "ok":
                    continue
                summary: dict[str, float] | None = None
                cookie_header = str(acc.get("web_cookie") or "").strip()
                if not cookie_header:
                    _, cookie_header = _load_cookies_for_email(acc.get("email", ""))
                    if cookie_header:
                        acc["web_cookie"] = cookie_header
                        updated = True
                if cookie_header:
                    summary = await _refresh_credits_via_cookie(cookie_header)
                if summary is None:
                    api_key = str(acc.get("api_key") or "").strip()
                    if api_key:
                        summary = await _refresh_credits_via_apikey(api_key)
                if not summary:
                    continue
                remain, total = _coerce_credits(summary)
                if remain != float(acc.get("credits_remaining") or 0):
                    acc["credits_remaining"] = remain
                    acc["credits_total"] = total or float(acc.get("credits_total") or 0)
                    acc["quota"] = summary
                    acc["credits_refreshed_at"] = int(time.time())
                    info(f"refresh: {acc['email']} credits={remain:.2f}/{total:.2f}")
                    updated = True
            if updated:
                save_accounts(accounts)
        except Exception as exc:
            dbg(f"refresher error: {exc}")
        await asyncio.sleep(REFRESH_INTERVAL)

# ---------------------------------------------------------------------------
# CORS middleware
# ---------------------------------------------------------------------------

@web.middleware
async def cors_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    if request.method == "OPTIONS":
        return web.Response(
            status=204,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, Authorization, x-api-key, anthropic-version, HTTP-Referer, X-Title, X-Request-Id, X-Conversation-ID",
                "Access-Control-Max-Age": "86400",
            },
        )
    resp = await handler(request)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp

# ---------------------------------------------------------------------------
# Banner
# ---------------------------------------------------------------------------

def _print_banner(host: str, port: int, proxy_key: str) -> None:
    accounts = load_accounts()
    ok = [a for a in accounts if a.get("status") == "ok"]
    total_remain = sum(float(a.get("credits_remaining") or 0) for a in ok)

    ar_models = [m for m in MODELS if m["agent"] == "agentrouter"]
    cb_models = [m for m in MODELS if m["agent"] == "codebuddy"]

    bar = "=" * 78
    print()
    print(bar)
    print("  Unified Proxy — Dual User-Agent Router")
    print(bar)
    print(f"  URL          : http://{host}:{port}")
    print(f"  API key      : {proxy_key}")
    print()
    print(f"  Agent 1 — AgentRouter (Kilo-Code UA)")
    print(f"    Upstream   : {AR_UPSTREAM}")
    print(f"    API key    : {'configured' if AR_API_KEY else 'NOT SET'}")
    print(f"    Models     : {', '.join(m['id'] for m in ar_models) or '(none)'}")
    print()
    print(f"  Agent 2 — CodeBuddy")
    print(f"    Upstream   : {CB_UPSTREAM}")
    print(f"    Accounts   : {len(ok)} ok")
    print(f"    Credits    : {total_remain:.2f}")
    print(f"    Models     : {', '.join(m['id'] for m in cb_models) or '(none)'}")
    print()
    print("  Endpoints:")
    print("    GET  /v1/models")
    print("    POST /v1/chat/completions")
    print("    POST /v1/messages          (Anthropic-compatible)")
    print("    POST /v1/completions       (AgentRouter passthrough)")
    print("    POST /v1/embeddings        (AgentRouter passthrough)")
    print("    GET  /health")
    print(bar)
    print()

# ---------------------------------------------------------------------------
# App lifecycle
# ---------------------------------------------------------------------------

async def _on_startup(app: web.Application) -> None:
    app["refresher_task"] = asyncio.create_task(_credit_refresher())


async def _on_cleanup(app: web.Application) -> None:
    task = app.get("refresher_task")
    if task is not None:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


def cmd_serve(host: str, port: int) -> None:
    proxy_key = get_or_create_proxy_key()

    app = web.Application(middlewares=[cors_middleware])
    app["proxy_key"] = proxy_key
    app.router.add_get("/", handle_root)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/v1/models", handle_models)
    app.router.add_post("/v1/chat/completions", handle_chat)
    app.router.add_post("/v1/messages", handle_messages)
    app.router.add_post("/v1/completions", handle_completions)
    app.router.add_post("/v1/embeddings", handle_embeddings)
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)

    _print_banner(host, port, proxy_key)
    info(f"serving on http://{host}:{port}")
    web.run_app(app, host=host, port=port, print=lambda *a, **k: None)

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    # Windows event loop fix
    if sys.platform == "win32":
        try:
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        except Exception:
            pass

    argv = sys.argv[1:]

    if argv and argv[0] == "import":
        rest = argv[1:]
        skip_existing = "--skip-existing" in rest
        positional = [a for a in rest if not a.startswith("--")]
        path = positional[0] if positional else str(ACCOUNTS_TXT_DEFAULT)
        asyncio.run(cmd_import(path, skip_existing=skip_existing))
        return

    parser = argparse.ArgumentParser(
        prog="proxy.py",
        description="Unified Proxy — Dual User-Agent Router (AgentRouter + CodeBuddy)",
    )
    parser.add_argument("--host", default=os.getenv("PROXY_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("PROXY_PORT", "8080")))
    args = parser.parse_args(argv)
    cmd_serve(args.host, args.port)


if __name__ == "__main__":
    main()
