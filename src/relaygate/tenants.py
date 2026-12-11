"""Tenants, their policies, and API-key authentication."""

import hashlib
import json
import os
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from relaygate.catalog import MICROS_PER_USD


@dataclass(frozen=True)
class TenantPolicy:
    id: str
    name: str
    industry: str
    allowed_locations: frozenset[str]
    pii_mode: str  # "allow" | "redact" (before external models) | "local_only" (PII pins request to local)
    cache_enabled: bool
    cache_ttl_s: int
    cache_threshold: float
    rpm: int
    tpm: int
    monthly_budget_micros: int
    routing: str  # "cost" (small first, escalate) | "quality" (always large)
    escalation: bool


def hash_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode()).hexdigest()


class TenantRegistry:
    """Virtual API keys -> tenant. Only SHA-256 hashes are stored, so a leaked config
    or database dump does not leak usable keys. Provider keys never reach clients."""

    def __init__(self, tenants: list[TenantPolicy], key_hashes: dict[str, str]):
        self.tenants = {t.id: t for t in tenants}
        self._by_hash = key_hashes  # sha256 -> tenant id

    def authenticate(self, api_key: str | None) -> TenantPolicy | None:
        if not api_key:
            return None
        tid = self._by_hash.get(hash_key(api_key))
        return self.tenants.get(tid) if tid else None

    @classmethod
    def load(cls, path: str | os.PathLike | None = None) -> "TenantRegistry":
        path = path or os.environ.get("RELAYGATE_TENANTS_FILE")
        raw = Path(path).read_text("utf-8") if path else \
            resources.files("relaygate").joinpath("data/tenants.json").read_text("utf-8")
        tenants, hashes = [], {}
        for t in json.loads(raw)["tenants"]:
            tenants.append(TenantPolicy(
                id=t["id"], name=t["name"], industry=t["industry"],
                allowed_locations=frozenset(t["allowed_locations"]), pii_mode=t["pii_mode"],
                cache_enabled=t["cache_enabled"], cache_ttl_s=t["cache_ttl_s"], cache_threshold=t["cache_threshold"],
                rpm=t["rpm"], tpm=t["tpm"], monthly_budget_micros=round(t["monthly_budget_usd"] * MICROS_PER_USD),
                routing=t["routing"], escalation=t["escalation"]))
            for h in t["key_sha256"]:
                hashes[h] = t["id"]
        return cls(tenants, hashes)
