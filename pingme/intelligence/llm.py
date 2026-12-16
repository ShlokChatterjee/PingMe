"""Thin wrapper around the Claude API (KTD-6, KTD-12).

Two operations:
- `complete_json`: one request whose reply must match a JSON schema
  (`output_config.format`; forced tool choice is rejected by current models).
- `chat`: one turn of a tool-use conversation; the caller runs the loop.

Everything else depends on the `LLMClient` protocol, so tests use a fake.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger(__name__)

PROMPTS_DIR = Path(__file__).with_name("prompts")

# Models that accept server-side refusal fallbacks; a refused request is re-run on
# a fallback model inside the same call.
FALLBACK_MODELS = {"claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2"}
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LLMError(Exception):
    """The model call failed, timed out, refused, or returned unusable output."""


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class ChatTurn:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    stop_reason: str | None = None
    # Exactly what to append as the assistant message before sending tool results.
    assistant_content: list[Any] = field(default_factory=list)


class LLMClient(Protocol):
    def complete_json(
        self,
        *,
        model: str,
        system: str,
        prompt: str,
        schema: dict[str, Any],
        max_tokens: int = 8000,
        effort: str = "low",
    ) -> dict[str, Any]: ...

    def chat(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 4000,
        effort: str = "low",
    ) -> ChatTurn: ...


def load_prompt(name: str) -> str:
    return (PROMPTS_DIR / name).read_text(encoding="utf-8")


class AnthropicLLM:
    def __init__(self, api_key: str, timeout: float = 20, max_retries: int = 1):
        import anthropic

        self._anthropic = anthropic
        self._client = anthropic.Anthropic(
            api_key=api_key, timeout=timeout, max_retries=max_retries
        )

    def _create(self, model: str, **params: Any) -> Any:
        a = self._anthropic
        try:
            if model in FALLBACK_MODELS:
                response = self._client.beta.messages.create(
                    model=model, betas=[FALLBACK_BETA], fallbacks="default", **params
                )
            else:
                response = self._client.messages.create(model=model, **params)
        except a.APITimeoutError:
            raise LLMError("the Claude API timed out") from None
        except a.APIConnectionError:
            raise LLMError("could not reach the Claude API") from None
        except a.APIStatusError as exc:
            raise LLMError(f"the Claude API returned HTTP {exc.status_code}") from None
        if response.stop_reason == "refusal":
            raise LLMError("the model declined this request")
        if response.stop_reason == "max_tokens":
            raise LLMError("the reply was cut off (max_tokens)")
        return response

    def complete_json(
        self,
        *,
        model: str,
        system: str,
        prompt: str,
        schema: dict[str, Any],
        max_tokens: int = 8000,
        effort: str = "low",
    ) -> dict[str, Any]:
        response = self._create(
            model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        )
        text = next((b.text for b in response.content if b.type == "text"), "")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise LLMError("the reply was not valid JSON") from None
        if not isinstance(data, dict):
            raise LLMError("the reply was not a JSON object")
        return data

    def chat(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 4000,
        effort: str = "low",
    ) -> ChatTurn:
        response = self._create(
            model,
            max_tokens=max_tokens,
            system=system,
            messages=messages,
            tools=tools,
            output_config={"effort": effort},
        )
        text = "".join(b.text for b in response.content if b.type == "text")
        calls = [
            ToolCall(id=b.id, name=b.name, input=dict(b.input))
            for b in response.content
            if b.type == "tool_use"
        ]
        return ChatTurn(
            text=text.strip(),
            tool_calls=calls,
            stop_reason=response.stop_reason,
            assistant_content=list(response.content),
        )
