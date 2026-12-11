import dataclasses

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from relaygate import telemetry
from relaygate.gateway import build_gateway
from relaygate.schemas import ChatRequest
from relaygate.util import FakeClock

_EXPORTER = InMemorySpanExporter()
telemetry.add_exporter(_EXPORTER)

KEYS = {"mediclinic": "rg-dev-mediclinic-7f3a", "northbank": "rg-dev-northbank-91c2",
        "shopfast": "rg-dev-shopfast-4d8e"}  # dev/test keys; only their hashes are in tenants.json


class RecordingSleep:
    """Replaces asyncio.sleep in retries: records delays instead of waiting."""

    def __init__(self):
        self.delays: list[float] = []

    async def __call__(self, s: float) -> None:
        self.delays.append(s)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def sleeps():
    return RecordingSleep()


@pytest.fixture
def gw(clock, sleeps):
    return build_gateway(clock, sleep=sleeps, call_timeout_s=0.5)


@pytest.fixture
def spans():
    _EXPORTER.clear()
    return _EXPORTER


def tenant(gw, tid, **overrides):
    t = gw.registry.tenants[tid]
    if overrides:
        t = dataclasses.replace(t, **overrides)
        gw.registry.tenants[tid] = t
    return t


def req(text="What is your return policy?", temperature=0.0, **kw) -> ChatRequest:
    return ChatRequest(messages=[{"role": "user", "content": text}], temperature=temperature, **kw)
