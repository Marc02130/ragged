from __future__ import annotations

import httpx
from openai import OpenAI

from app.config import settings
from app.services import llm_budget
from app.services.llm_keys import ChatCredential

Message = dict[str, str]


def complete(messages: list[Message], credential: ChatCredential) -> str:
    max_tokens = settings.OPENAI_MAX_TOKENS
    llm_budget.reserve(credential.user_id, max_tokens)
    if credential.provider == "anthropic":
        return _anthropic(messages, credential.key, credential.model, max_tokens)
    if credential.provider == "xai":
        client = OpenAI(
            api_key=credential.key,
            base_url=settings.XAI_BASE_URL,
            timeout=settings.OPENAI_TIMEOUT_SECONDS,
        )
        return _openai_chat(client, credential.model, messages, max_tokens)
    client = OpenAI(api_key=credential.key, timeout=settings.OPENAI_TIMEOUT_SECONDS)
    return _openai_chat(client, credential.model, messages, max_tokens)


def _openai_chat(client: OpenAI, model: str, messages: list[Message], max_tokens: int) -> str:
    response = client.chat.completions.create(
        model=model,
        temperature=settings.OPENAI_TEMPERATURE,
        max_tokens=max_tokens,
        messages=[{"role": m["role"], "content": m["content"]} for m in messages],
    )
    return response.choices[0].message.content or ""


def _anthropic_messages(messages: list[Message]) -> list[Message]:
    # The Messages API has no system role inside `messages`; each entry stays its own turn.
    return [
        {"role": "assistant" if m["role"] == "assistant" else "user", "content": m["content"]}
        for m in messages
    ]


def _anthropic(messages: list[Message], key: str, model: str, max_tokens: int) -> str:
    with httpx.Client(timeout=settings.OPENAI_TIMEOUT_SECONDS) as client:
        response = client.post(
            settings.ANTHROPIC_API_URL,
            headers={
                "x-api-key": key,
                "anthropic-version": settings.ANTHROPIC_VERSION,
                "content-type": "application/json",
            },
            json={
                "model": model,
                "max_tokens": max_tokens,
                "messages": _anthropic_messages(messages),
            },
        )
        response.raise_for_status()
        data = response.json()
    blocks = data.get("content") or []
    texts = [block.get("text", "") for block in blocks if block.get("type") == "text"]
    return "".join(texts)
