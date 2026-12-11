"""Provider adapters behind one interface (Adapter pattern).

`MockProvider` is deterministic and offline, with fault injection (down / fail_next /
hang / break mid-stream) so resilience paths are testable. `AnthropicProvider` calls the
real Claude API through the official SDK (optional extra: pip install -e ".[llm]").
"""

import asyncio
import hashlib
import json
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol

from relaygate.catalog import ModelSpec
from relaygate.router import complexity
from relaygate.schemas import Message
from relaygate.util import estimate_tokens


class ProviderError(Exception):
    def __init__(self, message: str, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


@dataclass
class Completion:
    text: str
    input_tokens: int
    output_tokens: int


StreamEvent = tuple[str, object]  # ("delta", str) | ("done", Completion)


class Provider(Protocol):
    name: str

    async def complete(self, spec: ModelSpec, messages: list[Message], max_tokens: int,
                       json_mode: bool = False) -> Completion: ...

    def stream(self, spec: ModelSpec, messages: list[Message], max_tokens: int,
               json_mode: bool = False) -> AsyncIterator[StreamEvent]: ...


class MockProvider:
    """Simulated models. Small-tier models "struggle" (hedge) on prompts with
    complexity >= SMALL_STRUGGLES_AT, which is what exercises the escalation path."""

    SMALL_STRUGGLES_AT = 0.4

    def __init__(self, name: str, latency_s: float = 0.0):
        self.name = name
        self.latency_s = latency_s
        self.down = False
        self.fail_next = 0
        self.hang = False
        self.break_stream_after: int | None = None
        self.calls: Counter = Counter()
        self.last_messages: list[Message] | None = None

    def _answer(self, spec: ModelSpec, messages: list[Message], json_mode: bool) -> str:
        prompt = next((m.content for m in reversed(messages) if m.role == "user"), "")
        if spec.tier == "small" and complexity(prompt) >= self.SMALL_STRUGGLES_AT:
            return "I'm not sure about that."
        digest = hashlib.sha256(prompt.encode()).hexdigest()[:8]
        body = f"[{spec.name}] answer#{digest} to: {prompt[:60]}"
        if json_mode:
            return json.dumps({"answer": body, "model": spec.name})
        if spec.tier == "large":
            body += " " + "Here is the detailed reasoning." * 4
        return body

    async def complete(self, spec, messages, max_tokens, json_mode=False) -> Completion:
        self.calls[spec.name] += 1
        self.last_messages = messages
        if self.hang:
            await asyncio.sleep(3600)
        if self.latency_s:
            await asyncio.sleep(self.latency_s)
        if self.down:
            raise ProviderError(f"{self.name}: 503 service unavailable")
        if self.fail_next > 0:
            self.fail_next -= 1
            raise ProviderError(f"{self.name}: 529 overloaded")
        text = self._answer(spec, messages, json_mode)
        return Completion(text, sum(estimate_tokens(m.content) for m in messages),
                          min(max_tokens, estimate_tokens(text)))

    async def stream(self, spec, messages, max_tokens, json_mode=False) -> AsyncIterator[StreamEvent]:
        c = await self.complete(spec, messages, max_tokens, json_mode)
        for i, word in enumerate(c.text.split(" ")):
            if self.break_stream_after is not None and i == self.break_stream_after:
                raise ProviderError(f"{self.name}: connection reset mid-stream")
            yield ("delta", word if i == 0 else " " + word)
        yield ("done", c)


class AnthropicProvider:
    """Real Claude models via the official `anthropic` SDK.

    Auth: `ant auth login` (or ANTHROPIC_API_KEY) on the gateway host only; tenants
    authenticate to RelayGate with virtual keys and never see the provider key.
    """

    name = "anthropic"

    def __init__(self, client=None):
        if client is None:
            from anthropic import AsyncAnthropic
            client = AsyncAnthropic()
        self.client = client

    @staticmethod
    def _split(messages: list[Message]) -> tuple[str, list[dict]]:
        system = "\n".join(m.content for m in messages if m.role == "system")
        return system, [{"role": m.role, "content": m.content} for m in messages if m.role != "system"]

    @staticmethod
    def _wrap(e: Exception) -> ProviderError:
        status = getattr(e, "status_code", None)
        retryable = status is None or status in (408, 409, 429) or status >= 500
        return ProviderError(f"anthropic: {type(e).__name__} {status or ''}".strip(), retryable)

    def _kwargs(self, spec, messages, max_tokens):
        system, msgs = self._split(messages)
        kw = {"model": spec.name, "max_tokens": max_tokens, "messages": msgs}
        if system:
            kw["system"] = system
        return kw

    async def complete(self, spec, messages, max_tokens, json_mode=False) -> Completion:
        try:
            resp = await self.client.messages.create(**self._kwargs(spec, messages, max_tokens))
        except Exception as e:  # SDK errors -> our retryable/non-retryable taxonomy
            raise self._wrap(e) from e
        text = "".join(b.text for b in resp.content if b.type == "text")
        if resp.stop_reason == "refusal":
            text = ""  # fails the quality gate -> escalation / not cached
        return Completion(text, resp.usage.input_tokens, resp.usage.output_tokens)

    async def stream(self, spec, messages, max_tokens, json_mode=False) -> AsyncIterator[StreamEvent]:
        try:
            async with self.client.messages.stream(**self._kwargs(spec, messages, max_tokens)) as s:
                async for text in s.text_stream:
                    yield ("delta", text)
                final = await s.get_final_message()
        except Exception as e:
            raise self._wrap(e) from e
        yield ("done", Completion("".join(b.text for b in final.content if b.type == "text"),
                                  final.usage.input_tokens, final.usage.output_tokens))
