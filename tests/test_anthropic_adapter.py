"""The Claude adapter is tested against a FAKE client: no network, no key, no cost.
We verify the request shape we send and how responses/errors are mapped."""

from types import SimpleNamespace as NS

import pytest

from relaygate.catalog import ModelSpec
from relaygate.providers import AnthropicProvider, ProviderError
from relaygate.schemas import Message

SPEC = ModelSpec("claude-haiku-5-5", "anthropic", "small", "external", 0, 1, 1)
MSGS = [Message(role="system", content="Be brief."), Message(role="user", content="Hi")]


class APIStatusError(Exception):
    def __init__(self, status_code):
        super().__init__(status_code)
        self.status_code = status_code


class FakeStream:
    def __init__(self, chunks, final):
        self.chunks, self.final = chunks, final

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    @property
    def text_stream(self):
        async def gen():
            for c in self.chunks:
                yield c
        return gen()

    async def get_final_message(self):
        return self.final


class FakeMessages:
    def __init__(self, response=None, error=None):
        self.response, self.error, self.kwargs = response, error, None

    async def create(self, **kwargs):
        self.kwargs = kwargs
        if self.error:
            raise self.error
        return self.response

    def stream(self, **kwargs):
        self.kwargs = kwargs
        return FakeStream(["Hel", "lo"], self.response)


def _resp(text="Hello", stop="end_turn"):
    return NS(content=[NS(type="text", text=text)], stop_reason=stop, usage=NS(input_tokens=7, output_tokens=2))


async def test_request_shape_and_usage():
    fm = FakeMessages(_resp())
    c = await AnthropicProvider(NS(messages=fm)).complete(SPEC, MSGS, 100)
    assert fm.kwargs == {"model": "claude-haiku-5-5", "max_tokens": 100, "system": "Be brief.",
                         "messages": [{"role": "user", "content": "Hi"}]}
    assert (c.text, c.input_tokens, c.output_tokens) == ("Hello", 7, 2)


async def test_refusal_becomes_empty_text_so_quality_gate_catches_it():
    c = await AnthropicProvider(NS(messages=FakeMessages(_resp("no", "refusal")))).complete(SPEC, MSGS, 10)
    assert c.text == ""


@pytest.mark.parametrize("status,retryable", [(429, True), (529, True), (500, True), (400, False), (401, False)])
async def test_error_mapping(status, retryable):
    p = AnthropicProvider(NS(messages=FakeMessages(error=APIStatusError(status))))
    with pytest.raises(ProviderError) as e:
        await p.complete(SPEC, MSGS, 10)
    assert e.value.retryable is retryable


async def test_streaming_yields_deltas_then_usage():
    p = AnthropicProvider(NS(messages=FakeMessages(_resp("Hello"))))
    events = [e async for e in p.stream(SPEC, MSGS, 10)]
    assert events[:2] == [("delta", "Hel"), ("delta", "lo")]
    assert events[-1][0] == "done" and events[-1][1].output_tokens == 2
