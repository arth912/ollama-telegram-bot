import asyncio
import logging
from pathlib import Path

import httpx

import config
from telegram_html import sanitize_telegram_html

log = logging.getLogger(__name__)

MAX_RETRIES = 4


class TelegramAPIError(RuntimeError):
    def __init__(self, method: str, status_code: int, data: dict):
        description = data.get("description") or "Telegram API request failed"
        super().__init__(f"{method} failed with HTTP {status_code}: {description}")
        self.method = method
        self.status_code = status_code
        self.data = data


def _extract_retry_after(data: dict) -> float:
    parameters = data.get("parameters", {})
    retry_after = parameters.get("retry_after", 1)
    try:
        return max(float(retry_after), 1.0)
    except (TypeError, ValueError):
        return 1.0


async def _telegram_request(method: str, payload: dict) -> dict:
    async with httpx.AsyncClient() as client:
        for attempt in range(MAX_RETRIES):
            res = await client.post(f"{config.TELEGRAM_API}/{method}", json=payload)
            data = res.json()

            if res.status_code == 429 and attempt < MAX_RETRIES - 1:
                wait_seconds = _extract_retry_after(data)
                log.warning(
                    "Telegram %s hit rate limit; retrying in %.1fs (attempt %s/%s)",
                    method,
                    wait_seconds,
                    attempt + 1,
                    MAX_RETRIES,
                )
                await asyncio.sleep(wait_seconds)
                continue

            if res.is_error:
                raise TelegramAPIError(method, res.status_code, data)
            if not data.get("ok"):
                raise TelegramAPIError(method, res.status_code, data)
            return data

    raise RuntimeError(f"Telegram {method} failed after {MAX_RETRIES} retries")


async def send_message(chat_id, text, reply_markup: dict | None = None):
    payload = {
        "chat_id": chat_id,
        "text": sanitize_telegram_html(text)[:4000],
        "parse_mode": "HTML",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return await _telegram_request(
        "sendMessage",
        payload,
    )


async def edit_message(chat_id, message_id, text):
    return await _telegram_request(
        "editMessageText",
        {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": sanitize_telegram_html(text)[:4000],
            "parse_mode": "HTML",
        },
    )


async def send_document(chat_id, file_path: str, caption: str | None = None):
    path = Path(file_path)
    data = {"chat_id": str(chat_id)}
    if caption:
        data["caption"] = sanitize_telegram_html(caption)[:1024]
        data["parse_mode"] = "HTML"

    async with httpx.AsyncClient() as client:
        for attempt in range(MAX_RETRIES):
            with path.open("rb") as handle:
                files = {
                    "document": (path.name, handle, "application/pdf"),
                }
                res = await client.post(
                    f"{config.TELEGRAM_API}/sendDocument",
                    data=data,
                    files=files,
                )
            data_json = res.json()

            if res.status_code == 429 and attempt < MAX_RETRIES - 1:
                wait_seconds = _extract_retry_after(data_json)
                log.warning(
                    "Telegram sendDocument hit rate limit; retrying in %.1fs (attempt %s/%s)",
                    wait_seconds,
                    attempt + 1,
                    MAX_RETRIES,
                )
                await asyncio.sleep(wait_seconds)
                continue

            if res.is_error:
                raise TelegramAPIError("sendDocument", res.status_code, data_json)
            if not data_json.get("ok"):
                raise TelegramAPIError("sendDocument", res.status_code, data_json)
            return data_json

    raise RuntimeError(f"Telegram sendDocument failed after {MAX_RETRIES} retries")


async def get_file(file_id: str) -> dict:
    data = await _telegram_request("getFile", {"file_id": file_id})
    return data["result"]


async def download_file_bytes(file_path: str) -> bytes:
    async with httpx.AsyncClient() as client:
        res = await client.get(f"https://api.telegram.org/file/bot{config.BOT_TOKEN}/{file_path}")
        res.raise_for_status()
        return res.content
