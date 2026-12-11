"""HTTP layer: an OpenAI-compatible surface plus gateway-specific endpoints."""

import json
import os
import time

from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel

from relaygate import __version__
from relaygate.gateway import Gateway, GatewayError, StreamHandle, build_gateway
from relaygate.schemas import ChatRequest
from relaygate.tenants import TenantPolicy


class InvalidateIn(BaseModel):
    tag: str


class ChaosIn(BaseModel):
    provider: str
    down: bool = True


def create_app(gateway: Gateway | None = None) -> FastAPI:
    gw = gateway or build_gateway()
    app = FastAPI(title="RelayGate", version=__version__,
                  description="Multi-tenant LLM gateway (OpenAI-compatible).")
    app.state.gateway = gw

    @app.exception_handler(GatewayError)
    async def gateway_error(_: Request, e: GatewayError):
        return JSONResponse({"error": {"type": e.code, "message": e.message}}, status_code=e.status,
                            headers=e.headers)

    def tenant(authorization: str | None = Header(None)) -> TenantPolicy:
        return gw.authenticate(authorization)

    @app.post("/v1/chat/completions")
    async def chat(req: ChatRequest, t: TenantPolicy = Depends(tenant)):
        if req.stream:
            handle = await gw.open_stream(t, req)
            return StreamingResponse(_sse(handle), media_type="text/event-stream", headers=handle.headers)
        res = await gw.chat(t, req)
        return JSONResponse(res.to_openai(), headers=res.headers())

    @app.get("/v1/models")
    def models(t: TenantPolicy = Depends(tenant)):
        allowed = [m for m in gw.catalog.models.values() if m.location in t.allowed_locations]
        return {"object": "list", "data": [{"id": "auto", "object": "model", "owned_by": "relaygate"}] +
                [{"id": m.name, "object": "model", "owned_by": m.provider, "tier": m.tier, "location": m.location}
                 for m in allowed]}

    @app.get("/v1/usage")
    def usage(t: TenantPolicy = Depends(tenant)):
        u = gw.ledger.usage(t)
        return {"tenant": t.id, **u, "spent_usd": u["spent_micros"] / 1e6, "cache": gw.cache.tenant_stats(t.id)}

    @app.post("/v1/cache/invalidate")
    def invalidate(body: InvalidateIn, t: TenantPolicy = Depends(tenant)):
        return {"tenant": t.id, "tag": body.tag, "removed": gw.cache.invalidate(t.id, body.tag)}

    @app.get("/metrics")
    def metrics():
        return Response(generate_latest(gw.metrics.registry), media_type=CONTENT_TYPE_LATEST)

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "version": __version__,
                "circuits": {name: b.state for name, b in gw.breakers.items()}}

    if os.environ.get("RELAYGATE_ENABLE_CHAOS") == "1":  # dev/demo only: never enable in production
        @app.post("/admin/chaos")
        def chaos(body: ChaosIn):
            p = gw.providers.get(body.provider)
            if p is None or not hasattr(p, "down"):
                raise GatewayError(404, "not_found", "unknown mock provider")
            p.down = body.down
            return {"provider": body.provider, "down": body.down}

    return app


async def _sse(handle: StreamHandle):
    """Server-Sent Events in the OpenAI chunk format, terminated by `data: [DONE]`."""
    created = int(time.time())

    def chunk(delta: dict, finish=None) -> str:
        return "data: " + json.dumps({"object": "chat.completion.chunk", "created": created, "model": handle.model,
                                      "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}) + "\n\n"

    async for kind, val in handle.events:
        if kind == "delta":
            yield chunk({"content": val})
        else:
            yield "data: " + json.dumps({"error": {"type": "upstream_interrupted", "message": val}}) + "\n\n"
    yield chunk({}, "stop")
    yield "data: [DONE]\n\n"
