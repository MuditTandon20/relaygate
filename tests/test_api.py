"""HTTP contract tests, including an OpenAI-compatible SSE stream and the benchmark gate."""

import json

import pytest
from conftest import KEYS
from fastapi.testclient import TestClient

from relaygate.api import create_app
from relaygate.bench import GATES, MIN_SAVINGS_PCT, compare


@pytest.fixture
def client(gw):
    return TestClient(create_app(gw))


def auth(tid="shopfast"):
    return {"Authorization": f"Bearer {KEYS[tid]}"}


BODY = {"messages": [{"role": "user", "content": "What is your return policy?"}], "temperature": 0}


def test_auth_required(client):
    assert client.post("/v1/chat/completions", json=BODY).status_code == 401
    r = client.post("/v1/chat/completions", json=BODY, headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401 and r.json()["error"]["type"] == "invalid_api_key"


def test_openai_compatible_response_and_headers(client):
    r = client.post("/v1/chat/completions", json=BODY, headers=auth())
    assert r.status_code == 200
    j = r.json()
    assert j["object"] == "chat.completion" and j["choices"][0]["message"]["role"] == "assistant"
    assert j["usage"]["total_tokens"] == j["usage"]["prompt_tokens"] + j["usage"]["completion_tokens"]
    assert r.headers["x-relaygate-cache"] == "miss" and r.headers["x-request-id"].startswith("req_")
    r2 = client.post("/v1/chat/completions", json=BODY, headers=auth())
    assert r2.headers["x-relaygate-cache"] == "hit-exact" and r2.headers["x-relaygate-cost-micros"] == "0"


def test_validation_errors(client):
    assert client.post("/v1/chat/completions", json={"messages": []}, headers=auth()).status_code == 422
    bad_temp = {**BODY, "temperature": 5}
    assert client.post("/v1/chat/completions", json=bad_temp, headers=auth()).status_code == 422
    sys_only = {"messages": [{"role": "system", "content": "hi"}]}
    assert client.post("/v1/chat/completions", json=sys_only, headers=auth()).status_code == 400


def test_sse_stream(client):
    with client.stream("POST", "/v1/chat/completions", json={**BODY, "stream": True}, headers=auth()) as r:
        assert r.headers["content-type"].startswith("text/event-stream")
        lines = [ln for ln in r.iter_lines() if ln.startswith("data: ")]
    assert lines[-1] == "data: [DONE]"
    chunks = [json.loads(ln[6:]) for ln in lines[:-1]]
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
    assert text.startswith("[small-fast]") and chunks[-1]["choices"][0]["finish_reason"] == "stop"


def test_models_usage_invalidate_metrics_health(client):
    meds = {m["id"] for m in client.get("/v1/models", headers=auth("mediclinic")).json()["data"]}
    assert meds == {"auto", "local-small", "local-large"}
    body = {**BODY, "metadata": {"cache_tags": ["policies"]}}
    client.post("/v1/chat/completions", json=body, headers=auth())
    u = client.get("/v1/usage", headers=auth()).json()
    assert u["tenant"] == "shopfast" and u["spent_micros"] > 0 and u["cache"]["entries"] == 1
    assert client.post("/v1/cache/invalidate", json={"tag": "policies"}, headers=auth()).json()["removed"] == 1
    m = client.get("/metrics").text
    assert 'relaygate_requests_total{cache="miss",status="200",tenant="shopfast"} 1.0' in m
    assert "relaygate_cost_usd_micros_total" in m
    assert client.get("/healthz").json()["status"] == "ok"


def test_error_shape_for_policy_violation(client):
    r = client.post("/v1/chat/completions", json={**BODY, "model": "large-smart"}, headers=auth("mediclinic"))
    assert r.status_code == 403 and r.json()["error"]["type"] == "model_not_allowed"


def test_chaos_endpoint_only_when_enabled(gw, monkeypatch):
    assert TestClient(create_app(gw)).post("/admin/chaos", json={"provider": "acme"}).status_code == 404
    monkeypatch.setenv("RELAYGATE_ENABLE_CHAOS", "1")
    c = TestClient(create_app(gw))
    assert c.post("/admin/chaos", json={"provider": "acme", "down": True}).json()["down"] is True
    r = c.post("/v1/chat/completions", json=BODY, headers=auth())
    assert r.headers["x-relaygate-model"] == "small-alt"


async def test_benchmark_gates():
    res = await compare(n=200, seed=3)
    rg = res["relaygate"]
    for k, limit in GATES.items():
        assert rg[k] <= limit, (k, rg[k])
    assert rg["savings_pct"] >= MIN_SAVINGS_PCT
    assert res["no_entity_guard"]["false_hits"] > 0  # proves the guard is doing real work
