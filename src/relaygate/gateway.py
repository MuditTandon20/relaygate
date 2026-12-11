"""The request pipeline. Every request walks the same ordered stages:

  authenticate -> validate -> PII scan -> route (policy) -> rate limit -> cache lookup
  -> budget RESERVE -> call model (retries, circuit breaker, fallback chain)
  -> quality gate -> escalate? -> budget SETTLE -> cache store -> metrics/trace

Ordering is a design decision: cheap rejections first (auth, policy, rate limit), the
cache before the budget (a hit costs nothing), the budget before any paid call.
"""

import asyncio
import math
import random
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from relaygate.budget import BudgetExceeded, BudgetLedger, Reservation
from relaygate.cache import SemanticCache
from relaygate.catalog import Catalog, ModelSpec
from relaygate.guard import redact, scan
from relaygate.providers import Completion, MockProvider, Provider, ProviderError
from relaygate.ratelimit import RateLimiter
from relaygate.resilience import OPEN, CircuitBreaker, with_retries
from relaygate.router import PolicyError, RoutePlan, assess_answer, plan_route
from relaygate.schemas import ChatRequest, Message
from relaygate.telemetry import Metrics, span
from relaygate.tenants import TenantPolicy, TenantRegistry
from relaygate.util import Clock, estimate_tokens

MAX_CACHE_TEMPERATURE = 0.3  # above this the caller asked for variety; don't replay one answer


class GatewayError(Exception):
    def __init__(self, status: int, code: str, message: str, headers: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.headers = status, code, message, headers or {}


class AllProvidersFailed(Exception):
    pass


class UpstreamRejected(Exception):
    """Non-retryable provider error (e.g. 400): another model won't fix a bad request."""


@dataclass
class Prepared:
    prompt: str
    system: str
    messages: list[Message]
    pii: dict[str, int]
    plan: RoutePlan
    est_in: int
    cache_bypass: str | None
    model_key: str
    t0: float = field(default_factory=time.perf_counter)


@dataclass
class GatewayResult:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_micros: int
    cache: str  # "hit-exact" | "hit-semantic" | "miss" | "bypass-<reason>"
    cache_entry: str | None
    escalated: bool
    route: str
    complexity: float
    attempts: list[str]
    request_id: str = field(default_factory=lambda: f"req_{uuid.uuid4().hex[:16]}")

    def headers(self) -> dict[str, str]:
        h = {"x-request-id": self.request_id, "x-relaygate-model": self.model, "x-relaygate-cache": self.cache,
             "x-relaygate-cost-micros": str(self.cost_micros), "x-relaygate-escalated": str(self.escalated).lower()}
        if self.cache_entry:
            h["x-relaygate-cache-entry"] = self.cache_entry
        return h

    def to_openai(self) -> dict:
        return {
            "id": self.request_id, "object": "chat.completion", "created": int(time.time()), "model": self.model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": self.text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": self.input_tokens, "completion_tokens": self.output_tokens,
                      "total_tokens": self.input_tokens + self.output_tokens},
            "relaygate": {"cache": self.cache, "cost_usd": self.cost_micros / 1_000_000, "escalated": self.escalated,
                          "route": self.route, "complexity": self.complexity, "attempts": self.attempts},
        }


@dataclass
class StreamHandle:
    headers: dict[str, str]
    model: str
    events: AsyncIterator[tuple[str, str]]  # ("delta", text) | ("error", message)


class Gateway:
    def __init__(self, registry: TenantRegistry, catalog: Catalog, providers: dict[str, Provider],
                 clock: Clock | None = None, cache: SemanticCache | None = None, *, retry_attempts: int = 2,
                 call_timeout_s: float = 30.0, breaker_threshold: int = 3, breaker_reset_s: float = 15.0,
                 sleep=asyncio.sleep, rng: random.Random | None = None):
        self.registry, self.catalog, self.providers = registry, catalog, providers
        self.clock = clock or Clock()
        self.cache = cache or SemanticCache(self.clock)
        self.limiter = RateLimiter(self.clock)
        self.ledger = BudgetLedger(self.clock)
        self.metrics = Metrics()
        self.retry_attempts, self.call_timeout_s = retry_attempts, call_timeout_s
        self._breaker_args = (breaker_threshold, breaker_reset_s)
        self.breakers: dict[str, CircuitBreaker] = {}
        self._sleep, self._rng = sleep, rng or random.Random(0)

    # ------------------------------------------------------------------ helpers
    def authenticate(self, authorization: str | None) -> TenantPolicy:
        key = authorization[7:] if authorization and authorization.startswith("Bearer ") else None
        tenant = self.registry.authenticate(key)
        if tenant is None:
            raise GatewayError(401, "invalid_api_key", "missing or invalid API key")
        return tenant

    def breaker(self, provider: str) -> CircuitBreaker:
        if provider not in self.breakers:
            self.breakers[provider] = CircuitBreaker(self.clock, *self._breaker_args)
        return self.breakers[provider]

    def _messages_for(self, tenant: TenantPolicy, spec: ModelSpec, p: Prepared) -> list[Message]:
        """Redact per call: external models get redacted text, local models the original."""
        if p.pii and spec.location == "external" and tenant.pii_mode == "redact":
            return [Message(role=m.role, content=redact(m.content)[0]) for m in p.messages]
        return p.messages

    def _prepare(self, tenant: TenantPolicy, req: ChatRequest) -> Prepared:
        users = [m for m in req.messages if m.role == "user"]
        if not users:
            raise GatewayError(400, "invalid_request", "at least one user message is required")
        pii: dict[str, int] = {}
        for m in req.messages:
            for k, v in scan(m.content).items():
                pii[k] = pii.get(k, 0) + v
        prompt = users[-1].content
        try:
            plan = plan_route(tenant, self.catalog, prompt, req.model, bool(pii))
        except PolicyError as e:
            raise GatewayError(e.status, e.code, str(e)) from e
        est_in = sum(estimate_tokens(m.content) for m in req.messages)
        wait = self.limiter.admit(tenant, est_in + req.max_tokens)
        if wait == math.inf:
            raise GatewayError(413, "request_too_large", "input + max_tokens exceeds your tokens-per-minute limit")
        if wait > 0:
            raise GatewayError(429, "rate_limited", f"rate limit exceeded; retry in {wait:.1f}s",
                               {"retry-after": str(math.ceil(wait))})
        bypass = None
        if not tenant.cache_enabled:
            bypass = "disabled"
        elif pii:
            bypass = "pii"  # never cache personal data, and never serve it to another user
        elif len(users) != 1 or any(m.role == "assistant" for m in req.messages):
            bypass = "multi_turn"
        elif req.temperature > MAX_CACHE_TEMPERATURE:
            bypass = "temperature"
        system = "\n".join(m.content for m in req.messages if m.role == "system")
        return Prepared(prompt, system, req.messages, pii, plan, est_in, bypass, req.model)

    def _reserve(self, tenant: TenantPolicy, p: Prepared, req: ChatRequest, streaming: bool) -> Reservation:
        worst = max(s.cost_micros(p.est_in, req.max_tokens) for s in p.plan.candidates)
        if p.plan.escalation and not streaming:
            worst += max(s.cost_micros(p.est_in, req.max_tokens) for s in p.plan.escalation)
        try:
            return self.ledger.reserve(tenant, worst)
        except BudgetExceeded as e:
            u = self.ledger.usage(tenant)
            raise GatewayError(402, "budget_exceeded",
                               f"monthly budget exhausted (remaining ${u['remaining_micros'] / 1e6:.6f}, "
                               f"this request may cost up to ${worst / 1e6:.6f})") from e

    def _meter(self, tenant: TenantPolicy, spec: ModelSpec, c: Completion) -> int:
        cost = spec.cost_micros(c.input_tokens, c.output_tokens)
        self.metrics.cost.labels(tenant.id, spec.name).inc(cost)
        self.metrics.tokens.labels(tenant.id, spec.name, "input").inc(c.input_tokens)
        self.metrics.tokens.labels(tenant.id, spec.name, "output").inc(c.output_tokens)
        return cost

    def _finish(self, tenant: TenantPolicy, p: Prepared, status: str, cache: str) -> None:
        self.metrics.requests.labels(tenant.id, status, cache).inc()
        self.metrics.latency.labels(tenant.id, cache.split("-")[0]).observe(time.perf_counter() - p.t0)
        for name, b in self.breakers.items():
            self.metrics.circuit_open.labels(name).set(1 if b.state == OPEN else 0)

    @staticmethod
    def _retryable(e: Exception) -> bool:
        return isinstance(e, asyncio.TimeoutError) or (isinstance(e, ProviderError) and e.retryable)

    async def _call_chain(self, tenant: TenantPolicy, p: Prepared, req: ChatRequest, specs: list[ModelSpec],
                          attempts: list[str]) -> tuple[Completion, ModelSpec]:
        for i, spec in enumerate(specs):
            provider = self.providers.get(spec.provider)
            breaker = self.breaker(spec.provider)
            if provider is None or not breaker.allow():
                attempts.append(f"{spec.name}:skipped({'circuit_open' if provider else 'no_provider'})")
                continue
            msgs = self._messages_for(tenant, spec, p)

            async def attempt(spec=spec, provider=provider, breaker=breaker, msgs=msgs):
                try:
                    c = await asyncio.wait_for(provider.complete(spec, msgs, req.max_tokens, req.json_mode),
                                               self.call_timeout_s)
                except Exception as e:
                    if self._retryable(e):
                        breaker.record_failure()
                    raise
                breaker.record_success()
                return c

            try:
                with span(f"chat {spec.name}", **{"gen_ai.operation.name": "chat", "gen_ai.provider.name":
                                                  spec.provider, "gen_ai.request.model": spec.name}) as s:
                    c = await with_retries(attempt, attempts=self.retry_attempts, is_retryable=self._retryable,
                                           sleep=self._sleep, rng=self._rng)
                    s.set_attribute("gen_ai.usage.input_tokens", c.input_tokens)
                    s.set_attribute("gen_ai.usage.output_tokens", c.output_tokens)
                attempts.append(f"{spec.name}:ok")
                return c, spec
            except Exception as e:
                if not self._retryable(e):
                    attempts.append(f"{spec.name}:rejected")
                    raise UpstreamRejected(str(e)) from e
                attempts.append(f"{spec.name}:failed({type(e).__name__})")
                if i + 1 < len(specs):
                    self.metrics.fallbacks.labels(tenant.id, spec.name).inc()
        raise AllProvidersFailed(attempts)

    # ------------------------------------------------------------------ non-streaming
    async def chat(self, tenant: TenantPolicy, req: ChatRequest) -> GatewayResult:
        with span("gateway.chat", **{"relaygate.tenant": tenant.id, "gen_ai.operation.name": "chat"}) as root:
            p = self._prepare(tenant, req)
            cache_state = "miss" if p.cache_bypass is None else f"bypass-{p.cache_bypass}"
            if p.cache_bypass is None:
                look = self.cache.lookup(tenant.id, p.model_key, p.system, p.prompt, tenant.cache_threshold)
                if look.entry:
                    e = look.entry
                    res = GatewayResult(e.text, e.model, p.est_in, e.output_tokens, 0, f"hit-{look.kind}", e.id,
                                        False, "cache", p.plan.complexity, [])
                    root.set_attribute("relaygate.cache", res.cache)
                    self._finish(tenant, p, "200", res.cache)
                    return res

            reservation = self._reserve(tenant, p, req, streaming=False)
            attempts: list[str] = []
            spent, escalated = 0, False
            try:
                comp, spec = await self._call_chain(tenant, p, req, p.plan.candidates, attempts)
                spent += self._meter(tenant, spec, comp)
                problems = assess_answer(comp.text, req.json_mode)
                if problems and p.plan.escalation:
                    attempts.append(f"escalate({','.join(problems)})")
                    try:
                        comp2, spec2 = await self._call_chain(tenant, p, req, p.plan.escalation, attempts)
                        spent += self._meter(tenant, spec2, comp2)
                        comp, spec, escalated = comp2, spec2, True
                        problems = assess_answer(comp.text, req.json_mode)
                        self.metrics.escalations.labels(tenant.id).inc()
                    except AllProvidersFailed:
                        attempts.append("escalation_unavailable:kept_small_answer")
            except AllProvidersFailed as e:
                self.ledger.settle(reservation, spent)
                self._finish(tenant, p, "503", cache_state)
                raise GatewayError(503, "upstream_unavailable", f"all models failed: {e.args[0]}",
                                   {"retry-after": "5"}) from e
            except UpstreamRejected as e:
                self.ledger.settle(reservation, spent)
                self._finish(tenant, p, "502", cache_state)
                raise GatewayError(502, "upstream_rejected", str(e)) from e
            self.ledger.settle(reservation, spent)

            entry_id = None
            if cache_state == "miss" and not problems:  # never cache an answer that failed the quality gate
                entry_id = self.cache.store(tenant.id, p.model_key, p.system, p.prompt, comp.text, spec.name,
                                            comp.output_tokens, tenant.cache_ttl_s, req.cache_tags).id
            res = GatewayResult(comp.text, spec.name, comp.input_tokens, comp.output_tokens, spent, cache_state,
                                entry_id, escalated, p.plan.reason, p.plan.complexity, attempts)
            root.set_attribute("relaygate.cache", cache_state)
            root.set_attribute("relaygate.cost_micros", spent)
            root.set_attribute("gen_ai.response.model", spec.name)
            self._finish(tenant, p, "200", cache_state)
            return res

    # ------------------------------------------------------------------ streaming
    async def open_stream(self, tenant: TenantPolicy, req: ChatRequest) -> StreamHandle:
        """Everything that can fail cleanly (auth, policy, limits, budget, provider down)
        happens BEFORE the first byte, so the client still gets a proper HTTP status.
        Fallback is only possible before the first token; there is no escalation in
        streaming mode, because tokens already sent to the user cannot be taken back."""
        p = self._prepare(tenant, req)
        cache_state = "miss" if p.cache_bypass is None else f"bypass-{p.cache_bypass}"
        if p.cache_bypass is None:
            look = self.cache.lookup(tenant.id, p.model_key, p.system, p.prompt, tenant.cache_threshold)
            if look.entry:
                e = look.entry

                async def replay():
                    for i, w in enumerate(e.text.split(" ")):
                        yield ("delta", w if i == 0 else " " + w)
                    self._finish(tenant, p, "200", f"hit-{look.kind}")

                return StreamHandle({"x-relaygate-cache": f"hit-{look.kind}", "x-relaygate-model": e.model,
                                     "x-relaygate-cache-entry": e.id}, e.model, replay())

        reservation = self._reserve(tenant, p, req, streaming=True)
        for spec in p.plan.candidates:
            provider, breaker = self.providers.get(spec.provider), self.breaker(spec.provider)
            if provider is None or not breaker.allow():
                continue
            agen = provider.stream(spec, self._messages_for(tenant, spec, p), req.max_tokens, req.json_mode)
            try:
                first = await asyncio.wait_for(agen.__anext__(), self.call_timeout_s)
            except (ProviderError, asyncio.TimeoutError, StopAsyncIteration):
                breaker.record_failure()
                await agen.aclose()
                self.metrics.fallbacks.labels(tenant.id, spec.name).inc()
                continue
            breaker.record_success()
            return StreamHandle({"x-relaygate-cache": cache_state, "x-relaygate-model": spec.name}, spec.name,
                                self._relay(tenant, p, req, spec, reservation, first, agen, cache_state))
        self.ledger.release(reservation)
        self._finish(tenant, p, "503", cache_state)
        raise GatewayError(503, "upstream_unavailable", "no model available to stream", {"retry-after": "5"})

    async def _relay(self, tenant, p: Prepared, req: ChatRequest, spec: ModelSpec, reservation: Reservation,
                     first, agen, cache_state: str):
        parts: list[str] = []
        done: Completion | None = None
        error: Exception | None = None
        settled = False

        def settle(status: str) -> None:
            text = "".join(parts)
            comp = done or Completion(text, p.est_in, estimate_tokens(text) if text else 0)
            self.ledger.settle(reservation, self._meter(tenant, spec, comp))
            if done and cache_state == "miss" and not assess_answer(text, req.json_mode):
                self.cache.store(tenant.id, p.model_key, p.system, p.prompt, text, spec.name, done.output_tokens,
                                 tenant.cache_ttl_s, req.cache_tags)
            self._finish(tenant, p, status, cache_state)

        try:
            try:
                event = first
                while True:
                    kind, val = event
                    if kind == "delta":
                        parts.append(val)
                        yield ("delta", val)
                    else:
                        done = val
                    event = await asyncio.wait_for(agen.__anext__(), self.call_timeout_s)
            except StopAsyncIteration:
                pass
            except (ProviderError, asyncio.TimeoutError) as e:
                error = e
                self.breaker(spec.provider).record_failure()
            settle("200" if error is None else "stream_error")
            settled = True
            if error is not None:
                yield ("error", f"upstream interrupted after {len(parts)} chunks: {error}")
        finally:
            if not settled:  # client disconnected: stop generation, still bill what was produced
                await agen.aclose()
                settle("client_closed")


def build_gateway(clock: Clock | None = None, *, latency_s: float = 0.0, **kwargs) -> Gateway:
    """Default wiring: mock providers for every catalog provider; real Claude when the
    catalog enables Anthropic models (see data/models.json)."""
    catalog = Catalog.load()
    providers: dict[str, Provider] = {}
    for spec in catalog.models.values():
        if spec.provider == "anthropic":
            from relaygate.providers import AnthropicProvider
            providers.setdefault("anthropic", AnthropicProvider())
        else:
            providers.setdefault(spec.provider, MockProvider(spec.provider, latency_s))
    return Gateway(TenantRegistry.load(), catalog, providers, clock, **kwargs)
