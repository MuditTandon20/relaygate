"""Metrics (Prometheus) and traces (OpenTelemetry).

Metrics answer "how much / how often" across all traffic (dashboards, alerts: cache hit
rate, spend per tenant, p95 latency). Traces answer "what happened to THIS request"
(which model, how many retries, where the time went). You need both.

Label rule: only bounded-cardinality labels (tenant, model, status). Never put a user
id or request id in a metric label: every distinct value creates a new time series.
"""

import os
from contextlib import contextmanager

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

_provider = TracerProvider(resource=Resource.create({"service.name": "relaygate"}))
if os.environ.get("RELAYGATE_TRACE_CONSOLE") == "1":
    _provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
tracer = _provider.get_tracer("relaygate")


def add_exporter(exporter) -> None:
    _provider.add_span_processor(SimpleSpanProcessor(exporter))


@contextmanager
def span(name: str, **attrs):
    with tracer.start_as_current_span(name) as s:
        for k, v in attrs.items():
            if v is not None:
                s.set_attribute(k, v)
        yield s


class Metrics:
    """One registry per gateway instance, so tests don't collide on global state."""

    def __init__(self):
        r = self.registry = CollectorRegistry()
        self.requests = Counter("relaygate_requests", "Requests by outcome", ["tenant", "status", "cache"], registry=r)
        self.latency = Histogram("relaygate_request_seconds", "End-to-end gateway latency", ["tenant", "cache"],
                                 registry=r, buckets=(.005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10, 30))
        self.cost = Counter("relaygate_cost_usd_micros", "Spend in micro-dollars", ["tenant", "model"], registry=r)
        self.tokens = Counter("relaygate_tokens", "Tokens", ["tenant", "model", "direction"], registry=r)
        self.escalations = Counter("relaygate_escalations", "Small->large escalations", ["tenant"], registry=r)
        self.fallbacks = Counter("relaygate_fallbacks", "Model fallbacks after failure", ["tenant", "from_model"],
                                 registry=r)
        self.circuit_open = Gauge("relaygate_circuit_open", "1 if the provider circuit is open", ["provider"],
                                  registry=r)
