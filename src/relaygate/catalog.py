"""Model catalog: which models exist, where they run, and what they cost.

Money is integer micro-dollars (1 USD = 1_000_000 micros). LLM calls cost fractions of
a cent, so cents are too coarse; floats would drift when summed over millions of calls.
"""

import json
import os
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

MICROS_PER_USD = 1_000_000


@dataclass(frozen=True)
class ModelSpec:
    name: str
    provider: str
    tier: str  # "small" | "large"
    location: str  # "external" (third-party API) | "local" (self-hosted, data stays inside)
    priority: int  # lower = preferred within a tier
    in_micros_per_mtok: int  # micro-dollars per 1M input tokens
    out_micros_per_mtok: int

    def cost_micros(self, input_tokens: int, output_tokens: int) -> int:
        total = input_tokens * self.in_micros_per_mtok + output_tokens * self.out_micros_per_mtok
        return -(-total // 1_000_000)  # ceil: rounding never under-bills


class Catalog:
    def __init__(self, specs: list[ModelSpec]):
        self.models = {s.name: s for s in specs}

    def get(self, name: str) -> ModelSpec | None:
        return self.models.get(name)

    def for_tier(self, tier: str, locations: set[str]) -> list[ModelSpec]:
        return sorted((m for m in self.models.values() if m.tier == tier and m.location in locations),
                      key=lambda m: (m.priority, m.name))

    @classmethod
    def load(cls, path: str | os.PathLike | None = None) -> "Catalog":
        path = path or os.environ.get("RELAYGATE_MODELS_FILE")
        raw = Path(path).read_text("utf-8") if path else \
            resources.files("relaygate").joinpath("data/models.json").read_text("utf-8")
        specs = []
        for m in json.loads(raw)["models"]:
            if not m.get("enabled", True):
                continue
            if m["usd_per_mtok_in"] is None or m["usd_per_mtok_out"] is None:
                raise ValueError(f"model {m['name']} is enabled but has no price; refusing to serve unpriced models")
            specs.append(ModelSpec(m["name"], m["provider"], m["tier"], m["location"], m["priority"],
                                   round(m["usd_per_mtok_in"] * MICROS_PER_USD),
                                   round(m["usd_per_mtok_out"] * MICROS_PER_USD)))
        return cls(specs)
