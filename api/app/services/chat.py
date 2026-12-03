from __future__ import annotations

import httpx
from openai import OpenAI

from app.config import settings
from app.services import llm_budget
from app.services.llm_keys import ChatCredential


def complete(prompt: str, credential: ChatCredential) -> str:
    max_tokens = settings.OPENAI_MAX_TOKENS
    llm_budget.reserve(credential.user_id, max_tokens)
    if credential.provider == "anthropic":
        return _anthropic(prompt, credential.key, credential.model, max_tokens)
    if credential.provider == "xai":
        client = OpenAI(
            api_key=credential.key,
            base_url=settings.XAI_BASE_URL,
            timeout=settings.OPENAI_TIMEOUT_SECONDS,
        )
        return _openai_chat(client, credential.model, prompt, max_tokens)
    client = OpenAI(api_key=credential.key, timeout=settings.OPENAI_TIMEOUT_SECONDS)
    return _openai_chat(client, credential.model, prompt, max_tokens)


def _openai_chat(client: OpenAI, model: str, prompt: str, max_tokens: int) -> str:
    response = client.chat.completions.create(
        model=model,
        temperature=settings.OPENAI_TEMPERATURE,
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": prompt}],
    )
    return response.choices[0].message.content or ""


def _anthropic(prompt: str, key: str, model: str, max_tokens: int) -> str:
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
                "messages": [{"role": "user", "content": prompt}],
            },
        )
        response.raise_for_status()
        data = response.json()
    blocks = data.get("content") or []
    texts = [block.get("text", "") for block in blocks if block.get("type") == "text"]
    return "".join(texts)
