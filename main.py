import asyncio
import base64
import io
import logging
import os
import re
import sys
import time
from urllib.parse import parse_qs, urlparse
from typing import Any, Awaitable, Callable

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from pypdf import PdfReader

import config
from html_pages import build_response_document, clean_rich_html, html_preview
from ollama_client import OllamaStreamError, stream_ollama
from pdf_renderer import HtmlToPdfError, render_html_to_pdf
from response_formatter import response_to_html
from redis_client import (
    clear_pending_attachment,
    clear_context,
    clear_last_response_page,
    consume_pending_attachment,
    create_session,
    enqueue_message_job,
    blocking_pop_message_job,
    get_context,
    get_current_session,
    get_generation_options,
    get_last_response_page_id,
    get_model,
    get_queue_length,
    get_last_response_html,
    get_response_page,
    get_repeat_penalty,
    get_temperature,
    get_thinking,
    save_context,
    save_response_page,
    set_pending_attachment,
    set_model,
    set_repeat_penalty,
    set_temperature,
    set_thinking,
)
from telegram_client import (
    TelegramAPIError,
    download_file_bytes,
    edit_message,
    get_file,
    send_document,
    send_message,
)
from telegram_html import sanitize_telegram_html

logging.basicConfig(
    stream=sys.stdout,
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger(__name__)
sys.stdout.reconfigure(encoding="utf-8")

MAX_MSG_LEN = 4000
STREAM_CHUNK = 120
STREAM_TICK = 0.6
EDIT_DEBOUNCE = 2.5
MIN_THINKING_DELTA = 120
CONTEXT_WINDOW = 6
MAX_ATTACHMENT_TEXT = 12000
TELEGRAM_DOWNLOAD_LIMIT_BYTES = 20 * 1024 * 1024
DEFAULT_NO_TRACE_TEXT = "(model did not provide a thinking trace)"
ROUTER_OPTIONS = {"temperature": 0.0, "repeat_penalty": 1.0}
HTML_RESPONSE_SYSTEM = (
    "Choose the response format based on the user's need. For simple greetings, short facts, "
    "or simple plain explanations, answer in plain text without HTML tags. Only use a rich "
    "HTML fragment when the answer is long or benefits from structure such as headings, bullet "
    "points, numbered steps, tables, code blocks, diagrams, or charts. When rich HTML is useful, "
    "use semantic tags such as <h2>, <h3>, <p>, <ul>, <ol>, <li>, <table>, <thead>, <tbody>, "
    "<tr>, <th>, <td>, <blockquote>, <pre>, <code>, <strong>, and <em>. Use simple inline SVG "
    "or pure HTML/CSS blocks for charts and diagrams when it improves the answer. Do not use "
    "Mermaid syntax, JavaScript, external CSS, external images, or fenced code blocks around "
    "the HTML. Do not return <html>, <head>, or <body> tags."
)
RICH_RESPONSE_LENGTH = 1200
RICH_HTML_TAG_RE = re.compile(
    r"</?(h[1-6]|table|thead|tbody|tr|th|td|ul|ol|li|pre|code|blockquote|svg|figure)\b",
    re.IGNORECASE,
)
MARKDOWN_TABLE_RE = re.compile(r"^\s*\|.+\|\s*$", re.MULTILINE)
MARKDOWN_HEADING_RE = re.compile(r"^\s*#{1,6}\s+", re.MULTILINE)
LIST_LINE_RE = re.compile(r"^\s*(?:[-*•]\s+|\d+[.)]\s+)", re.MULTILINE)
RICH_REQUEST_WORDS = frozenset(
    {
        "table",
        "chart",
        "graph",
        "diagram",
        "flowchart",
        "code",
        "steps",
        "points",
        "pointers",
        "comparison",
        "compare",
        "report",
        "resume",
        "analysis",
        "explain in detail",
    }
)
TEXT_EXTENSIONS = {
    ".pdf",
    ".txt",
    ".md",
    ".csv",
    ".json",
    ".log",
    ".xml",
    ".yaml",
    ".yml",
    ".ini",
    ".cfg",
    ".py",
    ".js",
    ".ts",
    ".html",
    ".css",
    ".sql",
}

app = FastAPI()
active_tasks: dict[int, asyncio.Task] = {}
queue_worker_task: asyncio.Task | None = None


def split_text(text: str, max_len: int = MAX_MSG_LEN) -> list[str]:
    parts: list[str] = []
    while text:
        chunk = text[:max_len]
        if len(text) > max_len:
            cut = chunk.rfind("\n")
            if cut != -1:
                chunk = chunk[:cut]
        parts.append(chunk)
        text = text[len(chunk):]
    return parts or [""]


async def send_long_message(chat_id: int, text: str, prefix: str = "") -> None:
    for i, part in enumerate(split_text(text)):
        header = prefix if i == 0 else f"(cont. {i + 1})\n"
        await send_message(chat_id, header + part)


# cloudflared exposes the current quick-tunnel hostname on its metrics server.
# Keep the port in sync with --metrics in ecosystem.config.js.
CF_QUICKTUNNEL_URL = os.getenv(
    "CF_QUICKTUNNEL_URL",
    getattr(config, "CF_QUICKTUNNEL_URL", "http://127.0.0.1:20245/quicktunnel"),
)
TUNNEL_URL_TTL = 10.0
_tunnel_cache: dict[str, float | str] = {"base_url": "", "expires": 0.0}


def get_static_base_url() -> str:
    """Fallback base URL from env / config (may be stale if the tunnel rotated)."""
    configured = os.getenv("PUBLIC_BASE_URL") or getattr(config, "PUBLIC_BASE_URL", "")
    if configured:
        return configured.rstrip("/")

    webhook_url = getattr(config, "webshookurl", "")
    try:
        target = parse_qs(urlparse(webhook_url).query).get("url", [""])[0]
        parsed = urlparse(target)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    except Exception as exc:
        log.debug("Could not derive public base URL from webhook config: %s", exc)
    return ""


async def get_live_base_url() -> str:
    """Current tunnel base URL, queried live from cloudflared (short-cached).

    This makes shared page links always point at the tunnel's *current*
    hostname, so they keep working after cloudflared hands out a new URL.
    Falls back to the static config value if cloudflared is unreachable.
    """
    now = time.time()
    cached = _tunnel_cache["base_url"]
    if cached and now < float(_tunnel_cache["expires"]):
        return str(cached)

    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            res = await client.get(CF_QUICKTUNNEL_URL)
        if res.status_code == 200:
            hostname = res.json().get("hostname")
            if hostname:
                base_url = f"https://{hostname}"
                _tunnel_cache["base_url"] = base_url
                _tunnel_cache["expires"] = now + TUNNEL_URL_TTL
                return base_url
    except Exception as exc:
        log.debug("Could not fetch live tunnel URL from %s: %s", CF_QUICKTUNNEL_URL, exc)

    return get_static_base_url()


async def response_page_url(page_id: str) -> str:
    base_url = await get_live_base_url()
    return f"{base_url}/responses/{page_id}" if base_url else ""


def build_response_title(user_text: str) -> str:
    clean = " ".join((user_text or "Telegram Bot Response").split())
    if len(clean) > 70:
        clean = clean[:67].rstrip() + "..."
    return clean or "Telegram Bot Response"


def should_create_rich_response(user_text: str, response_text: str) -> bool:
    text = (response_text or "").strip()
    lower_user_text = (user_text or "").lower()
    if len(text) >= RICH_RESPONSE_LENGTH:
        return True
    if RICH_HTML_TAG_RE.search(text):
        return True
    if "```" in text:
        return True
    if MARKDOWN_TABLE_RE.search(text) and "---" in text:
        return True
    list_count = len(LIST_LINE_RE.findall(text))
    if list_count >= 3:
        return True
    if MARKDOWN_HEADING_RE.search(text) and list_count >= 2:
        return True
    return any(word in lower_user_text for word in RICH_REQUEST_WORDS) and len(text) > 500


class PaginatedLiveEditor:
    _LIVE_SUFFIX = "...\n\n"
    _DONE_SUFFIX = ":\n\n"

    def __init__(self, chat_id: int, msg_id: int, header: str) -> None:
        self._chat_id = chat_id
        self._msg_id = msg_id
        self._header = header
        self._page = 1
        self._committed = 0

    @classmethod
    async def create(cls, chat_id: int, header: str) -> "PaginatedLiveEditor":
        msg = await send_message(chat_id, header + cls._LIVE_SUFFIX)
        return cls(chat_id, msg["result"]["message_id"], header)

    def _full_header(self, *, done: bool = False) -> str:
        suffix = self._DONE_SUFFIX if done else self._LIVE_SUFFIX
        page_tag = f" (cont. {self._page})" if self._page > 1 else ""
        return f"{self._header}{page_tag}{suffix}"

    def _capacity(self, *, done: bool = False) -> int:
        return MAX_MSG_LEN - len(self._full_header(done=done))

    async def update(self, full_text: str) -> None:
        remaining = full_text[self._committed:]

        while len(remaining) > self._capacity():
            chunk = remaining[: self._capacity()]
            cut = chunk.rfind("\n")
            if cut > len(chunk) // 2:
                chunk = chunk[:cut]

            try:
                await edit_message(self._chat_id, self._msg_id, self._full_header() + chunk)
            except Exception as exc:
                log.debug("Seal page %d edit failed: %s", self._page, exc)

            self._committed += len(chunk)
            remaining = full_text[self._committed:]

            self._page += 1
            msg = await send_message(self._chat_id, self._full_header() + remaining)
            self._msg_id = msg["result"]["message_id"]

        try:
            await edit_message(self._chat_id, self._msg_id, self._full_header() + remaining)
        except Exception as exc:
            log.debug("Live edit page %d failed: %s", self._page, exc)

    async def finalize_with_text(self, full_text: str, done_header: str) -> None:
        self._header = done_header
        remaining = full_text[self._committed:]
        try:
            await edit_message(
                self._chat_id,
                self._msg_id,
                self._full_header(done=True) + remaining,
            )
        except Exception as exc:
            log.debug("Finalize edit failed: %s", exc)


async def send_response_page_message(
    chat_id: int,
    page_url: str,
    response_html: str,
) -> None:
    preview = sanitize_telegram_html(html_preview(response_html))
    message = (
        "<b>Answer ready</b>\n"
        "Open the full HTML page for tables, charts, and clean formatting.\n\n"
        f"{preview}\n\n"
        "<i>Say \"give me in pdf\" to export this answer.</i>"
    )
    if not page_url:
        await send_long_message(chat_id, response_html, prefix="Answer:\n")
        return

    mini_app_markup = {
        "inline_keyboard": [
            [{"text": "Open HTML Page", "web_app": {"url": page_url}}],
            [{"text": "Open Link", "url": page_url}],
        ]
    }
    try:
        await send_message(chat_id, message, reply_markup=mini_app_markup)
    except TelegramAPIError as exc:
        log.warning("Mini App button failed, falling back to URL button: %s", exc)
        await send_message(
            chat_id,
            message,
            reply_markup={"inline_keyboard": [[{"text": "Open HTML Page", "url": page_url}]]},
        )


_QUICK_CONTEXT_WORDS = frozenset(
    {
        "this",
        "that",
        "it",
        "he",
        "she",
        "they",
        "previous",
        "above",
        "earlier",
        "continue",
        "what about",
        "same",
    }
)


def needs_context_fast(text: str) -> bool:
    lower = text.lower()
    return any(kw in lower for kw in _QUICK_CONTEXT_WORDS)


def with_html_response_instruction(messages: list[dict]) -> list[dict]:
    if messages and messages[0].get("role") == "system" and isinstance(messages[0].get("content"), str):
        first = dict(messages[0])
        first["content"] = f"{first['content']}\n\n{HTML_RESPONSE_SYSTEM}"
        return [first, *messages[1:]]
    return [{"role": "system", "content": HTML_RESPONSE_SYSTEM}, *messages]


def _format_generation_options(options: dict[str, float]) -> str:
    return (
        f"Temperature: `{options['temperature']}`\n"
        f"Repeat penalty: `{options['repeat_penalty']}`"
    )


def _parse_float_arg(text: str, command_name: str) -> float:
    parts = text.split()
    if len(parts) < 2:
        raise ValueError(f"Usage: /{command_name} <number>")
    try:
        return float(parts[1])
    except ValueError as exc:
        raise ValueError(f"Usage: /{command_name} <number>") from exc


def _truncate_text(text: str, limit: int = MAX_ATTACHMENT_TEXT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n\n[truncated]"


def _decode_text_file(raw: bytes) -> str | None:
    for encoding in ("utf-8", "utf-8-sig", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return None


def _extract_pdf_text(raw: bytes) -> str:
    reader = PdfReader(io.BytesIO(raw))
    parts: list[str] = []
    for page in reader.pages:
        parts.append(page.extract_text() or "")
    return "\n\n".join(part for part in parts if part).strip()


def _is_text_document(file_name: str, mime_type: str | None) -> bool:
    ext = os.path.splitext(file_name or "")[1].lower()
    if ext in TEXT_EXTENSIONS:
        return True
    if mime_type and (
        mime_type.startswith("text/")
        or mime_type in {"application/json", "application/xml", "text/csv"}
    ):
        return True
    return False


def _default_attachment_prompt(kind: str) -> str:
    if kind == "image":
        return "Please describe the attached image and answer based on it."
    return "Please read the attached file and answer based on its contents."


def _pending_attachment_notice(attachment: dict[str, Any]) -> str:
    file_name = attachment.get("file_name", "uploaded file")
    # kind = attachment.get("kind")
    # if kind == "image":
    #     return (
    #         f"I received `{file_name}` and I can use this image.\n"
    #         "How can I help with this file?"
    #     )

    # text = (attachment.get("text") or "").strip()
    # if text:
    #     preview = _truncate_text(text, 500)
    #     return (
    #         f"I received `{file_name}` and read its content.\n"
    #         "How can I help with this file?\n\n"
    #         f"Preview:\n{preview}"
    #     )

    return (
        f"Received `{file_name}`.\n"
        "Now send your question in the next message, and I will answer from that file."
        # f"I received `{file_name}`.\n"
        # "How can I help with this file?"
    )


def _build_attachment_messages(
    user_text: str,
    attachment: dict[str, Any],
) -> list[dict[str, Any]]:
    prompt = user_text or _default_attachment_prompt(attachment["kind"])

    if attachment["kind"] == "image":
        return [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/jpeg;base64,{attachment['image_base64']}",
                        },
                    },
                ],
            }
        ]

    file_name = attachment.get("file_name", "uploaded file")
    file_text = attachment.get("text", "")
    file_content = _truncate_text(file_text)
    content = (
        f"{prompt}\n\n"
        f"Attached file name: {file_name}\n"
        "Attached file content:\n"
        f"{file_content}"
    )
    return [{"role": "user", "content": content}]


def _build_context_label(user_text: str, attachment: dict[str, Any]) -> str:
    prompt = user_text or _default_attachment_prompt(attachment["kind"])
    file_name = attachment.get("file_name")
    if file_name:
        return f"{prompt} [attachment: {file_name}]"
    return f"{prompt} [attachment: image]"


async def collect_text_response(
    messages: list[dict],
    model: str,
    options: dict[str, float] | None = None,
) -> str:
    result = ""
    async for chunk in stream_ollama(messages, model=model, options=options, think=False):
        result += chunk.get("content", "")
    return result.strip()


async def should_use_context(
    user_text: str,
    summary: str,
    recent: list[str],
    model: str,
) -> bool:
    recent_block = "\n".join(recent) if recent else "(none)"
    messages = [
        {
            "role": "system",
            "content": (
                "You are a routing classifier. "
                "Reply with exactly one word: YES or NO.\n"
                "Does the user message require the conversation history shown below "
                "to answer correctly?"
            ),
        },
        {
            "role": "user",
            "content": (
                f"Summary:\n{summary or '(none)'}\n\n"
                f"Recent turns:\n{recent_block}\n\n"
                f"User message: {user_text}"
            ),
        },
    ]
    result = await collect_text_response(messages, model, ROUTER_OPTIONS)
    return "YES" in result.upper()


def build_messages(summary: str, recent: list[str]) -> list[dict]:
    messages: list[dict] = [
        {
            "role": "system",
            "content": (
                "You are a helpful AI assistant.\n"
                + (f"Conversation summary so far:\n{summary}" if summary else "")
            ),
        }
    ]
    for line in recent:
        if line.startswith("User: "):
            messages.append({"role": "user", "content": line[len("User: "):]})
        elif line.startswith("Assistant: "):
            messages.append({"role": "assistant", "content": line[len("Assistant: "):]})
        else:
            log.warning("Unrecognized context line, skipping: %r", line[:60])
    return messages


async def update_summary(old_summary: str, recent: list[str], model: str) -> str:
    messages = [
        {
            "role": "system",
            "content": (
                "Produce a concise 3-5 sentence summary of the conversation below. "
                "Preserve names, decisions, and key facts. "
                "Reply with the summary only."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Previous summary:\n{old_summary or '(none)'}\n\n"
                f"New turns:\n" + "\n".join(recent)
            ),
        },
    ]
    return await collect_text_response(messages, model, ROUTER_OPTIONS)


def drop_last_n_interactions(session_id: str, n: int = 1) -> None:
    summary, recent = get_context(session_id)
    cutoff = n * 2
    recent = recent[:-cutoff] if len(recent) >= cutoff else []
    save_context(session_id, summary, recent)


async def extract_attachment(message: dict[str, Any]) -> dict[str, Any] | None:
    document = message.get("document")
    if document:
        file_name = document.get("file_name", "uploaded-file")
        mime_type = document.get("mime_type")
        ext = os.path.splitext(file_name)[1].lower()
        file_size = int(document.get("file_size") or 0)
        if not _is_text_document(file_name, mime_type):
            return {
                "kind": "unsupported",
                "reason": (
                    "This file type is not supported yet. "
                    "Right now I can reliably read text-like files and images."
                ),
            }
        if file_size and file_size > TELEGRAM_DOWNLOAD_LIMIT_BYTES:
            size_mb = round(file_size / (1024 * 1024), 1)
            return {
                "kind": "unsupported",
                "reason": (
                    f"`{file_name}` is {size_mb} MB. "
                    "Telegram Bot API getFile can only download files up to 20 MB."
                ),
            }

        try:
            file_meta = await get_file(document["file_id"])
            raw = await download_file_bytes(file_meta["file_path"])
        except TelegramAPIError as exc:
            description = exc.data.get("description", "")
            log.warning("Telegram getFile failed for %s: %s", file_name, description)
            if "file is too big" in description.lower():
                return {
                    "kind": "unsupported",
                    "reason": (
                        f"`{file_name}` is too large for Telegram Bot API download. "
                        "The current cloud getFile limit is 20 MB."
                    ),
                }
            return {
                "kind": "unsupported",
                "reason": (
                    f"I could not fetch `{file_name}` from Telegram.\n"
                    f"Details: {description or str(exc)}"
                ),
            }
        if ext == ".pdf" or mime_type == "application/pdf":
            try:
                decoded = _extract_pdf_text(raw)
            except Exception:
                log.exception("Failed to extract PDF text from %s", file_name)
                return {
                    "kind": "unsupported",
                    "reason": "I could not read text from that PDF.",
                }
        else:
            decoded = _decode_text_file(raw)

        if not decoded:
            return {
                "kind": "unsupported",
                "reason": "I could not read text from that file.",
            }

        return {
            "kind": "document",
            "file_name": file_name,
            "text": decoded,
        }

    photos = message.get("photo") or []
    if photos:
        largest = photos[-1]
        try:
            file_meta = await get_file(largest["file_id"])
            raw = await download_file_bytes(file_meta["file_path"])
        except TelegramAPIError as exc:
            description = exc.data.get("description", "")
            log.warning("Telegram getFile failed for photo: %s", description)
            return {
                "kind": "unsupported",
                "reason": (
                    "I could not fetch that photo from Telegram.\n"
                    f"Details: {description or str(exc)}"
                ),
            }
        return {
            "kind": "image",
            "file_name": "telegram-photo.jpg",
            "image_base64": base64.b64encode(raw).decode("ascii"),
        }

    return None


async def process_message(
    chat_id: int,
    user_text: str,
    attachment: dict[str, Any] | None = None,
) -> None:
    task = asyncio.current_task()
    active_tasks[chat_id] = task
    try:
        await _process(chat_id, user_text, attachment)
    finally:
        active_tasks.pop(chat_id, None)


async def queue_worker_loop() -> None:
    log.info("Redis queue worker started")
    while True:
        try:
            job = await asyncio.to_thread(blocking_pop_message_job, 1)
            if not job:
                await asyncio.sleep(0.1)
                continue

            queued_at = job.get("created_at")
            if queued_at:
                log.info(
                    "Dequeued chat_id=%s after %.2fs in Redis queue",
                    job.get("chat_id"),
                    max(0.0, time.time() - float(queued_at)),
                )

            await process_message(
                int(job["chat_id"]),
                job.get("text", ""),
                job.get("attachment"),
            )
        except asyncio.CancelledError:
            log.info("Redis queue worker stopped")
            raise
        except Exception:
            log.exception("Queue worker failed while processing a job")


async def _process(
    chat_id: int,
    user_text: str,
    attachment: dict[str, Any] | None = None,
) -> None:
    session_id = get_current_session(chat_id)
    show_thinking = get_thinking(session_id)
    model = get_model(session_id)
    generation_options = get_generation_options(session_id)
    summary, recent = get_context(session_id)
    log.info(
        "Processing chat_id=%s session=%s model=%s options=%s attachment=%s",
        chat_id,
        session_id[:8],
        model,
        generation_options,
        attachment["kind"] if attachment else "none",
    )

    if attachment and attachment.get("kind") == "unsupported":
        await send_message(chat_id, attachment["reason"])
        return

    if attachment and not user_text:
        set_pending_attachment(session_id, attachment)
        await send_message(chat_id, _pending_attachment_notice(attachment))
        return

    use_context = False
    if not attachment and bool(summary or recent):
        use_context = needs_context_fast(user_text)

    if attachment:
        effective_user_text = _build_context_label(user_text, attachment)
        messages = _build_attachment_messages(user_text, attachment)
    elif use_context:
        recent.append(f"User: {user_text}")
        recent = recent[-CONTEXT_WINDOW:]
        messages = build_messages(summary, recent)
        effective_user_text = user_text
    else:
        messages = [{"role": "user", "content": user_text}]
        effective_user_text = user_text

    messages = with_html_response_instruction(messages)

    thinking_editor: PaginatedLiveEditor | None = None
    if show_thinking:
        thinking_editor = await PaginatedLiveEditor.create(chat_id, "Thinking")

    response_text = ""
    thinking_text = ""
    last_edit = time.time()
    last_thinking_len = 0
    saw_stream_chunk = False

    try:
        async for chunk in stream_ollama(
            messages,
            model=model,
            options=generation_options,
            think=show_thinking,
        ):
            saw_stream_chunk = True

            chunk_thinking = chunk.get("thinking", "")
            chunk_content = chunk.get("content", "")

            if chunk_thinking:
                thinking_text += chunk_thinking
            if chunk_content:
                response_text += chunk_content

            should_push_thinking = (
                thinking_editor
                and thinking_text
                and len(thinking_text) - last_thinking_len >= MIN_THINKING_DELTA
                and time.time() - last_edit >= EDIT_DEBOUNCE
            )
            if should_push_thinking:
                await thinking_editor.update(thinking_text)
                last_edit = time.time()
                last_thinking_len = len(thinking_text)

    except asyncio.CancelledError:
        await send_message(chat_id, "Generation stopped.")
        return
    except OllamaStreamError as exc:
        log.exception("Ollama stream failed for chat_id=%s", chat_id)
        response_text = (
            "The model request failed before it could answer.\n"
            f"Details: {exc}"
        )
    except Exception:
        log.exception("Unexpected generation failure for chat_id=%s", chat_id)
        response_text = "The bot hit an unexpected error while generating a reply."

    if not response_text:
        if saw_stream_chunk:
            response_text = "The model finished streaming but did not return any answer text."
        else:
            response_text = "The model did not return any stream data."

    recent.append(f"User: {effective_user_text}")
    recent.append(f"Assistant: {response_text}")
    recent = recent[-CONTEXT_WINDOW:]
    if len(recent) >= CONTEXT_WINDOW:
        summary = await update_summary(summary, recent, model)
        recent = []
    save_context(session_id, summary, recent)

    if thinking_editor:
        final_thinking = thinking_text or DEFAULT_NO_TRACE_TEXT
        await thinking_editor.finalize_with_text(final_thinking, "Thinking")

    clear_pending_attachment(session_id)
    if should_create_rich_response(effective_user_text, response_text):
        response_html = response_to_html(response_text)
        response_title = build_response_title(effective_user_text)
        page_id = save_response_page(session_id, response_title, response_html)
        page_url = await response_page_url(page_id)
        await send_response_page_message(chat_id, page_url, response_html)
    else:
        clear_last_response_page(session_id)
        await send_long_message(chat_id, response_to_html(response_text), prefix="Answer:\n")


HELP_TEXT = """
Bot Commands

/help - Show this message
/newsession - Start a fresh session
/clearcontext - Wipe conversation memory
/clearfile - Forget the last uploaded file waiting for a question
/deletelast - Undo last exchange
/undo N - Undo last N exchanges
/history - Show current context
/model <name> - Switch model (e.g. `/model llama3:8b`)
/temperature <value> - Set creativity level (good range: 0.1 to 0.7)
/repeatpenalty <value> - Reduce repetition (good range: 1.0 to 1.3)
/settings - Show current model and generation settings
/stop - Cancel active generation
/thinking on|off - Toggle live thinking display
/pdf [title] - Export the last answer as a PDF generated from HTML
You can also say "give me in pdf" after any answer.
""".strip()

CommandHandler = Callable[[int, str], Awaitable[str | None]]
COMMANDS: dict[str, CommandHandler] = {}


def command(prefix: str):
    def decorator(fn: CommandHandler):
        COMMANDS[prefix] = fn
        return fn

    return decorator


@command("/help")
async def cmd_help(chat_id: int, text: str) -> str:
    return HELP_TEXT


@command("/newsession")
async def cmd_newsession(chat_id: int, text: str) -> str:
    session_id = create_session(chat_id)
    return f"New session started.\nID: `{session_id[:8]}...`"


@command("/clearcontext")
async def cmd_clearcontext(chat_id: int, text: str) -> str:
    session_id = get_current_session(chat_id)
    clear_context(session_id)
    return "Context cleared."


@command("/clearfile")
async def cmd_clearfile(chat_id: int, text: str) -> str:
    session_id = get_current_session(chat_id)
    clear_pending_attachment(session_id)
    return "Pending uploaded file cleared."


@command("/deletelast")
async def cmd_deletelast(chat_id: int, text: str) -> str:
    session_id = get_current_session(chat_id)
    drop_last_n_interactions(session_id, 1)
    return "Last exchange removed."


@command("/undo")
async def cmd_undo(chat_id: int, text: str) -> str:
    session_id = get_current_session(chat_id)
    parts = text.split()
    try:
        n = int(parts[1]) if len(parts) > 1 else 1
        if n < 1:
            raise ValueError
    except ValueError:
        return "Usage: /undo N  (N must be a positive integer)"
    drop_last_n_interactions(session_id, n)
    return f"Removed last {n} exchange(s)."


@command("/history")
async def cmd_history(chat_id: int, text: str) -> None:
    session_id = get_current_session(chat_id)
    summary, recent = get_context(session_id)
    body = f"Summary:\n{summary or '(empty)'}\n\nRecent:\n" + (
        "\n".join(recent) if recent else "(empty)"
    )
    await send_long_message(chat_id, body)
    return None


@command("/model")
async def cmd_model(chat_id: int, text: str) -> str:
    session_id = get_current_session(chat_id)
    parts = text.split()
    if len(parts) < 2:
        current = get_model(session_id)
        return f"Current model: `{current}`"
    name = parts[1]
    set_model(session_id, name)
    return f"Model switched to `{name}`."


@command("/temperature")
async def cmd_temperature(chat_id: int, text: str) -> str:
    session_id = get_current_session(chat_id)
    parts = text.split()
    if len(parts) < 2:
        return f"Current temperature: `{get_temperature(session_id)}`"

    try:
        value = _parse_float_arg(text, "temperature")
    except ValueError as exc:
        return str(exc)

    if not 0 <= value <= 2:
        return "Temperature must be between 0 and 2."

    set_temperature(session_id, value)
    return f"Temperature set to `{value}`."


@command("/repeatpenalty")
async def cmd_repeat_penalty(chat_id: int, text: str) -> str:
    session_id = get_current_session(chat_id)
    parts = text.split()
    if len(parts) < 2:
        return f"Current repeat penalty: `{get_repeat_penalty(session_id)}`"

    try:
        value = _parse_float_arg(text, "repeatpenalty")
    except ValueError as exc:
        return str(exc)

    if not 0.5 <= value <= 2.0:
        return "Repeat penalty must be between 0.5 and 2.0."

    set_repeat_penalty(session_id, value)
    return f"Repeat penalty set to `{value}`."


@command("/settings")
async def cmd_settings(chat_id: int, text: str) -> str:
    session_id = get_current_session(chat_id)
    model = get_model(session_id)
    options = get_generation_options(session_id)
    thinking = get_thinking(session_id)
    return (
        f"Model: `{model}`\n"
        f"{_format_generation_options(options)}\n"
        f"Thinking: `{'ON' if thinking else 'OFF'}`"
    )


@command("/stop")
async def cmd_stop(chat_id: int, text: str) -> str:
    task = active_tasks.get(chat_id)
    if task and not task.done():
        task.cancel()
        return "Stopping generation..."
    return "No active generation to stop."


@command("/thinking")
async def cmd_thinking(chat_id: int, text: str) -> str:
    session_id = get_current_session(chat_id)
    lower = text.lower()
    if "on" in lower:
        set_thinking(session_id, True)
        return "Thinking display: ON"
    if "off" in lower:
        set_thinking(session_id, False)
        return "Thinking display: OFF"
    current = get_thinking(session_id)
    return f"Thinking is currently {'ON' if current else 'OFF'}.\nUsage: /thinking on|off"


def is_pdf_export_request(text: str) -> bool:
    lower = text.lower().strip()
    if lower in {"pdf", "send it as pdf", "send as pdf"}:
        return True
    phrases = (
        "give me in pdf",
        "send pdf",
        "send me pdf",
        "make pdf",
        "create pdf",
        "export pdf",
        "download pdf",
        "convert to pdf",
        "pdf of this",
        "in pdf",
    )
    return any(phrase in lower for phrase in phrases)


async def export_last_response_pdf(
    chat_id: int,
    title_override: str | None = None,
) -> None | str:
    session_id = get_current_session(chat_id)
    page_id = get_last_response_page_id(session_id)
    page = get_response_page(page_id) if page_id else None
    response_html = page.get("html", "") if page else get_last_response_html(session_id)
    if not response_html:
        return "No previous answer is available to export yet."

    title = title_override or (page.get("title") if page else None) or "Telegram Bot Response"
    try:
        pdf_path = await asyncio.to_thread(render_html_to_pdf, response_html, title)
        await send_document(chat_id, pdf_path, caption=f"<b>{title}</b>")
    except HtmlToPdfError as exc:
        return f"PDF generation failed.\n{exc}"
    except TelegramAPIError as exc:
        log.exception("Failed to send generated PDF for chat_id=%s", chat_id)
        return f"PDF was generated but Telegram could not send it.\n{exc}"
    finally:
        if "pdf_path" in locals():
            try:
                os.remove(pdf_path)
            except OSError:
                log.debug("Could not remove generated PDF %s", pdf_path)
    return None


@command("/pdf")
async def cmd_pdf(chat_id: int, text: str) -> None | str:
    parts = text.split(maxsplit=1)
    title = parts[1].strip() if len(parts) > 1 else None
    return await export_last_response_pdf(chat_id, title)


def match_command(text: str) -> tuple[str, CommandHandler] | None:
    lower = text.lower().strip()
    for prefix, handler in COMMANDS.items():
        if lower == prefix or lower.startswith(prefix + " "):
            return prefix, handler
    return None


@app.post("/webhook")
async def telegram_webhook(req: Request):
    data = await req.json()

    if "message" not in data:
        return {"ok": True}

    message = data["message"]
    chat_id: int = message["chat"]["id"]
    session_id = get_current_session(chat_id)
    text: str = (message.get("text") or message.get("caption") or "").strip()
    attachment = await extract_attachment(message)

    if not text and not attachment:
        return {"ok": True}

    log.info(
        "chat_id=%s text=%r document=%s photo=%s",
        chat_id,
        text[:80],
        bool(message.get("document")),
        bool(message.get("photo")),
    )

    if text and not attachment and is_pdf_export_request(text):
        reply = await export_last_response_pdf(chat_id)
        if reply:
            await send_message(chat_id, reply)
        return {"ok": True}

    match = match_command(text) if text else None
    if match and not attachment:
        _, handler = match
        reply = await handler(chat_id, text)
        if reply:
            await send_message(chat_id, reply)
    elif attachment and not text:
        if attachment.get("kind") == "unsupported":
            await send_message(chat_id, attachment["reason"])
        else:
            set_pending_attachment(session_id, attachment)
            await send_message(chat_id, _pending_attachment_notice(attachment))
    else:
        effective_attachment = attachment or consume_pending_attachment(session_id)
        queue_size = enqueue_message_job(
            {
                "chat_id": chat_id,
                "text": text,
                "attachment": effective_attachment,
                "created_at": time.time(),
            }
        )
        log.info("Queued chat_id=%s queue_size=%s", chat_id, queue_size)

    return {"ok": True}


@app.on_event("startup")
async def startup_event():
    global queue_worker_task
    if queue_worker_task is None or queue_worker_task.done():
        queue_worker_task = asyncio.create_task(queue_worker_loop())


@app.on_event("shutdown")
async def shutdown_event():
    global queue_worker_task
    if queue_worker_task and not queue_worker_task.done():
        queue_worker_task.cancel()
        try:
            await queue_worker_task
        except asyncio.CancelledError:
            pass
    queue_worker_task = None


@app.get("/responses/{page_id}", response_class=HTMLResponse)
async def response_page(page_id: str):
    page = get_response_page(page_id)
    if not page:
        return HTMLResponse(
            build_response_document("<p>This response page has expired.</p>", "Response expired"),
            status_code=404,
        )
    return HTMLResponse(build_response_document(page.get("html", ""), page.get("title", "AI Response")))


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "active_tasks": len(active_tasks),
        "queued_jobs": get_queue_length(),
        "worker_running": bool(queue_worker_task and not queue_worker_task.done()),
    }
