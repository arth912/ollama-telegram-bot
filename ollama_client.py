import logging

from openai import AsyncOpenAI

import config

log = logging.getLogger(__name__)


class OllamaStreamError(RuntimeError):
    """Raised when the chat API fails before yielding an answer."""


async def stream_ollama(
    messages,
    model=config.MODEL,
    options: dict | None = None,
    think: bool | None = None,
):
    """Stream chat completions from the NVIDIA API (OpenAI-compatible).

    Yields dicts with keys: content, thinking, done — same shape as before
    so that callers in main.py don't need changes.
    """
    client = AsyncOpenAI(
        base_url=config.NVIDIA_BASE_URL,
        api_key=config.NVIDIA_API_KEY,
    )

    temperature = (options or {}).get("temperature", config.DEFAULT_TEMPERATURE)
    top_p = (options or {}).get("top_p", 1)

    try:
        completion = await client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=temperature,
            top_p=top_p,
            max_tokens=4096,
            stream=True,
        )

        async for chunk in completion:
            if not getattr(chunk, "choices", None):
                continue

            delta = chunk.choices[0].delta
            reasoning = getattr(delta, "reasoning_content", None) or ""
            content = delta.content or ""

            # Detect stream end
            done = chunk.choices[0].finish_reason is not None

            yield {
                "content": content,
                "thinking": reasoning if think else "",
                "done": done,
            }

    except Exception as exc:
        raise OllamaStreamError(f"NVIDIA API request failed: {exc}") from exc
    finally:
        await client.close()
