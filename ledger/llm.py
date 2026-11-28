"""Chat completions through the configured gateway."""

import json
import os
import threading
import urllib.error
import urllib.request

from .tokens import estimate_tokens

input_tokens = 0
_counter_lock = threading.Lock()


def reset_usage() -> None:
    global input_tokens
    with _counter_lock:
        input_tokens = 0


def chat_completion(messages, max_tokens: int = 500, temperature: float = 0.2, *,
                    tools=None, response_format=None, timeout: float = 25) -> dict:
    """Return the assistant message, including any tool calls."""
    payload = {
        "model": os.environ["MODEL"],
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if tools is not None:
        payload["tools"] = tools
    if response_format is not None:
        payload["response_format"] = response_format

    counted_input = {key: payload[key] for key in ("messages", "tools", "response_format") if key in payload}
    token_count = estimate_tokens(json.dumps(counted_input, ensure_ascii=False))
    request = urllib.request.Request(
        f"{os.environ['OPENAI_BASE_URL'].rstrip('/')}/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"},
        method="POST",
    )
    global input_tokens
    with _counter_lock:
        input_tokens += token_count
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())["choices"][0]["message"]
    except urllib.error.HTTPError as error:
        if error.code == 413:
            raise RuntimeError("LLM request exceeded the input token limit (HTTP 413)") from error
        if error.code == 429:
            raise RuntimeError("LLM request exceeded the gateway budget or rate limit (HTTP 429)") from error
        raise


def llm(messages, max_tokens: int = 500, temperature: float = 0.2, *,
        tools=None, response_format=None, timeout: float = 25) -> str:
    """Send a completion and return its text for existing callers."""
    message = chat_completion(messages, max_tokens, temperature, tools=tools,
                              response_format=response_format, timeout=timeout)
    return message.get('content') or ''
