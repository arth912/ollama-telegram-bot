"""
redis_client.py - all Redis I/O for the Telegram bot.

Key layout
----------
user:{chat_id}:current_session      -> session UUID
session:{sid}:summary               -> str
session:{sid}:recent                -> JSON list[str]
session:{sid}:thinking              -> "0" | "1"
session:{sid}:model                 -> model name str
session:{sid}:temperature           -> float str
session:{sid}:repeat_penalty        -> float str
session:{sid}:pending_attachment    -> JSON object
queue:message_jobs                  -> Redis list of pending generation jobs

All session keys share the same TTL so every setting is scoped to the
active session and expires together with it.
"""

import json
import logging
import uuid

import redis
from redis.backoff import ExponentialBackoff
from redis.retry import Retry

import config

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
SESSION_TTL: int = getattr(config, "SESSION_TTL", 86_400)
DEFAULT_MODEL: str = getattr(config, "DEFAULT_MODEL", config.MODEL)
DEFAULT_THINKING: bool = getattr(config, "DEFAULT_THINKING", True)
DEFAULT_TEMPERATURE: float = getattr(config, "DEFAULT_TEMPERATURE", 0.3)
DEFAULT_REPEAT_PENALTY: float = getattr(config, "DEFAULT_REPEAT_PENALTY", 1.1)

# ---------------------------------------------------------------------------
# Connection pool
# ---------------------------------------------------------------------------
_pool = redis.ConnectionPool(
    host=config.REDIS_HOST,
    port=config.REDIS_PORT,
    password=config.REDIS_PASSWORD,
    decode_responses=True,
    max_connections=20,
)

_retry = Retry(ExponentialBackoff(cap=2, base=0.1), retries=3)
_r = redis.Redis(
    connection_pool=_pool,
    retry=_retry,
    retry_on_error=[redis.exceptions.ConnectionError, redis.exceptions.TimeoutError],
)

MESSAGE_QUEUE_KEY = "queue:message_jobs"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------
def _session_keys(sid: str) -> tuple[str, str]:
    return f"session:{sid}:summary", f"session:{sid}:recent"


def _setting_key(sid: str, name: str) -> str:
    return f"session:{sid}:{name}"


def _get_float_setting(session_id: str, name: str, default: float) -> float:
    raw = _r.get(_setting_key(session_id, name))
    if raw is None:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        log.warning("Invalid float setting %s for session %s: %r", name, session_id[:8], raw)
        return default


def _set_float_setting(session_id: str, name: str, value: float) -> None:
    _r.set(_setting_key(session_id, name), value, ex=SESSION_TTL)


# ---------------------------------------------------------------------------
# Session management
# ---------------------------------------------------------------------------
def create_session(chat_id: int) -> str:
    sid = str(uuid.uuid4())
    summary_key, recent_key = _session_keys(sid)

    with _r.pipeline() as pipe:
        pipe.set(f"user:{chat_id}:current_session", sid)
        pipe.set(summary_key, "", ex=SESSION_TTL)
        pipe.set(recent_key, json.dumps([]), ex=SESSION_TTL)
        pipe.set(_setting_key(sid, "thinking"), int(DEFAULT_THINKING), ex=SESSION_TTL)
        pipe.set(_setting_key(sid, "model"), DEFAULT_MODEL, ex=SESSION_TTL)
        pipe.set(_setting_key(sid, "temperature"), DEFAULT_TEMPERATURE, ex=SESSION_TTL)
        pipe.set(_setting_key(sid, "repeat_penalty"), DEFAULT_REPEAT_PENALTY, ex=SESSION_TTL)
        pipe.execute()

    log.info("New session %s for chat_id=%s", sid[:8], chat_id)
    return sid


def get_current_session(chat_id: int) -> str:
    sid = _r.get(f"user:{chat_id}:current_session")
    if not sid:
        sid = create_session(chat_id)
    return sid


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------
def get_context(session_id: str) -> tuple[str, list[str]]:
    summary_key, recent_key = _session_keys(session_id)

    with _r.pipeline() as pipe:
        pipe.get(summary_key)
        pipe.get(recent_key)
        summary_raw, recent_raw = pipe.execute()

    summary = summary_raw or ""
    try:
        recent: list[str] = json.loads(recent_raw) if recent_raw else []
    except json.JSONDecodeError:
        log.warning("Corrupt recent context for session %s - resetting.", session_id[:8])
        recent = []

    return summary, recent


def save_context(session_id: str, summary: str, recent: list[str]) -> None:
    summary_key, recent_key = _session_keys(session_id)

    with _r.pipeline() as pipe:
        pipe.set(summary_key, summary, ex=SESSION_TTL)
        pipe.set(recent_key, json.dumps(recent), ex=SESSION_TTL)
        pipe.execute()


def clear_context(session_id: str) -> None:
    summary_key, recent_key = _session_keys(session_id)

    with _r.pipeline() as pipe:
        pipe.set(summary_key, "", ex=SESSION_TTL)
        pipe.set(recent_key, json.dumps([]), ex=SESSION_TTL)
        pipe.execute()


# ---------------------------------------------------------------------------
# Per-session settings
# ---------------------------------------------------------------------------
def set_thinking(session_id: str, value: bool) -> None:
    _r.set(_setting_key(session_id, "thinking"), int(value), ex=SESSION_TTL)


def get_thinking(session_id: str) -> bool:
    val = _r.get(_setting_key(session_id, "thinking"))
    if val is None:
        return DEFAULT_THINKING
    return val == "1"


def set_model(session_id: str, model_name: str) -> None:
    _r.set(_setting_key(session_id, "model"), model_name, ex=SESSION_TTL)


def get_model(session_id: str) -> str:
    return _r.get(_setting_key(session_id, "model")) or DEFAULT_MODEL


def set_temperature(session_id: str, value: float) -> None:
    _set_float_setting(session_id, "temperature", value)


def get_temperature(session_id: str) -> float:
    return _get_float_setting(session_id, "temperature", DEFAULT_TEMPERATURE)


def set_repeat_penalty(session_id: str, value: float) -> None:
    _set_float_setting(session_id, "repeat_penalty", value)


def get_repeat_penalty(session_id: str) -> float:
    return _get_float_setting(session_id, "repeat_penalty", DEFAULT_REPEAT_PENALTY)


def get_generation_options(session_id: str) -> dict[str, float]:
    return {
        "temperature": get_temperature(session_id),
        "repeat_penalty": get_repeat_penalty(session_id),
    }


def set_last_response_html(session_id: str, html: str) -> None:
    _r.set(_setting_key(session_id, "last_response_html"), html, ex=SESSION_TTL)


def get_last_response_html(session_id: str) -> str:
    return _r.get(_setting_key(session_id, "last_response_html")) or ""


def set_last_response_page_id(session_id: str, page_id: str) -> None:
    _r.set(_setting_key(session_id, "last_response_page_id"), page_id, ex=SESSION_TTL)


def get_last_response_page_id(session_id: str) -> str:
    return _r.get(_setting_key(session_id, "last_response_page_id")) or ""


def clear_last_response_page(session_id: str) -> None:
    page_id = get_last_response_page_id(session_id)
    with _r.pipeline() as pipe:
        pipe.delete(_setting_key(session_id, "last_response_page_id"))
        pipe.delete(_setting_key(session_id, "last_response_html"))
        if page_id:
            pipe.delete(f"response_page:{page_id}")
        pipe.execute()


def save_response_page(session_id: str, title: str, html: str) -> str:
    page_id = uuid.uuid4().hex
    payload = {
        "session_id": session_id,
        "title": title,
        "html": html,
    }
    _r.set(f"response_page:{page_id}", json.dumps(payload), ex=SESSION_TTL)
    set_last_response_page_id(session_id, page_id)
    set_last_response_html(session_id, html)
    return page_id


def get_response_page(page_id: str) -> dict | None:
    raw = _r.get(f"response_page:{page_id}")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        log.warning("Invalid response page payload for id %s", page_id)
        return None


def set_pending_attachment(session_id: str, attachment: dict) -> None:
    _r.set(_setting_key(session_id, "pending_attachment"), json.dumps(attachment), ex=SESSION_TTL)


def get_pending_attachment(session_id: str) -> dict | None:
    raw = _r.get(_setting_key(session_id, "pending_attachment"))
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        log.warning("Invalid pending attachment for session %s", session_id[:8])
        return None


def clear_pending_attachment(session_id: str) -> None:
    _r.delete(_setting_key(session_id, "pending_attachment"))


def consume_pending_attachment(session_id: str) -> dict | None:
    key = _setting_key(session_id, "pending_attachment")
    with _r.pipeline() as pipe:
        pipe.get(key)
        pipe.delete(key)
        raw, _ = pipe.execute()

    if not raw:
        return None

    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        log.warning("Invalid pending attachment for session %s", session_id[:8])
        return None


def enqueue_message_job(job: dict) -> int:
    return _r.rpush(MESSAGE_QUEUE_KEY, json.dumps(job))


def blocking_pop_message_job(timeout: int = 1) -> dict | None:
    result = _r.blpop(MESSAGE_QUEUE_KEY, timeout=timeout)
    if not result:
        return None

    _, raw = result
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        log.warning("Invalid queued job payload: %r", raw[:200])
        return None


def get_queue_length() -> int:
    return int(_r.llen(MESSAGE_QUEUE_KEY))
