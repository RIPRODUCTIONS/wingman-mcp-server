"""
LLM inference via LiteLLM proxy (localhost:4000) with Ollama fallback.

LiteLLM on :4000 is already running as a LaunchAgent and can route to
any Ollama model. We hit it first; if down, fall back to Ollama directly.

Returns: ChatCompletion-style response dict.
"""
import json

import httpx

from .. import config
from .errors import Refused, Unavailable

# The model service's way of saying the request itself is wrong: unknown model, malformed messages.
_REQUEST_REFUSED = (400, 404, 422)


def _failed(name: str, e: httpx.HTTPStatusError) -> Unavailable:
    code = "llm_refused" if e.response.status_code in _REQUEST_REFUSED else "llm_failed"
    return Unavailable(code, f"{name} error {e.response.status_code}: {e.response.text[:200]}")


def _plain(model: str) -> str:
    """The name without a provider prefix and with LiteLLM's "-" for Ollama's ":"."""
    return model.split("/")[-1].replace(":", "-")


def _offered(model: str | None) -> str:
    """The model to use for what the caller named, always one of the owner's list."""
    if not model:
        return config.DEFAULT_LLM_MODEL
    for name in config.CHAT_MODELS:
        if model == name:
            return name
    for name in config.CHAT_MODELS:
        if _plain(model) == _plain(name):  # the other spelling of the same model
            return name
    raise Refused("bad_model", f"model {model[:200]!r} is not in CHAT_MODELS", public=(
        f"This server does not offer that model. Leave `model` out, or use one of: {', '.join(config.CHAT_MODELS)}."))


def check_size(messages: list[dict]) -> None:
    """Raises Refused when a caller's messages are longer than the owner allows."""
    size = len(json.dumps(messages, ensure_ascii=False))
    if size > config.MAX_CHAT_CHARACTERS:
        raise Refused("messages_too_long", f"messages: {size} characters", public=(
            f"`messages` is {size} characters long as JSON; this server takes {config.MAX_CHAT_CHARACTERS}. "
            "Send fewer or shorter messages."))


async def chat(
    messages: list[dict],
    model: str | None = None,
    max_tokens: int = 1024,
) -> dict:
    """
    Send chat completion request.

    Args:
        messages:   List of {"role": ..., "content": ...} dicts
        model:      One of config.CHAT_MODELS. Defaults to DEFAULT_LLM_MODEL.
        max_tokens: Max output tokens.

    Returns:
        OpenAI-compatible response dict

    Raises:
        Refused: the model is not offered
        Unavailable: Neither LiteLLM nor Ollama gave an answer
    """
    model = _offered(model)

    # LiteLLM proxy uses model IDs without colons (e.g. "llama3.1-8b").
    # Ollama native API uses colons (e.g. "llama3.1:8b").
    payload = {
        "model":      _plain(model),
        "messages":   messages,
        "max_tokens": max_tokens,
        "stream":     False,
    }

    # Try LiteLLM proxy first
    try:
        async with httpx.AsyncClient(base_url=config.LITELLM_URL, timeout=60.0) as client:
            resp = await client.post("/v1/chat/completions", json=payload)
            resp.raise_for_status()
            return resp.json()
    except httpx.TransportError:
        pass  # fall through to Ollama
    except httpx.HTTPStatusError as e:
        if e.response.status_code not in (502, 503, 504):
            raise _failed("LiteLLM", e) from e
    except (httpx.HTTPError, ValueError) as e:  # a 200 that cannot be decompressed, or is not JSON
        raise Unavailable("llm_failed", f"LiteLLM sent an unreadable answer: {e}") from e

    # Fallback: Ollama native API, translate to OpenAI format
    try:
        ollama_payload = {
            "model":    model,
            "messages": messages,
            "stream":   False,
            "options":  {"num_predict": max_tokens},
        }
        async with httpx.AsyncClient(base_url=config.OLLAMA_URL, timeout=60.0) as client:
            resp = await client.post("/api/chat", json=ollama_payload)
            resp.raise_for_status()
            data = resp.json()

        # Translate Ollama response → OpenAI format
        return {
            "id":      "ollama-" + data.get("created_at", ""),
            "object":  "chat.completion",
            "model":   model,
            "choices": [{
                "index":         0,
                "message":       data.get("message", {"role": "assistant", "content": ""}),
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens":     data.get("prompt_eval_count", 0),
                "completion_tokens": data.get("eval_count", 0),
                "total_tokens":      data.get("prompt_eval_count", 0) + data.get("eval_count", 0),
            },
        }
    except httpx.ConnectError as e:
        raise Unavailable(
            "llm_down",
            f"Neither LiteLLM ({config.LITELLM_URL}) nor Ollama ({config.OLLAMA_URL}) is reachable",
        ) from e
    except httpx.HTTPStatusError as e:
        raise _failed("Ollama", e) from e
    except httpx.HTTPError as e:
        raise Unavailable("llm_failed", f"Ollama gave no answer: {e!r}") from e
    except ValueError as e:
        raise Unavailable("llm_failed", f"Ollama sent an unreadable answer: {e}") from e
