"""OpenAI-compatible request schema: the de-facto industry interface, so any existing
SDK or tool can point its base_url at RelayGate with no code change."""

from typing import Any, Literal

from pydantic import BaseModel, Field


class Message(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    model: str = "auto"  # "auto" = let the router choose
    messages: list[Message] = Field(min_length=1)
    temperature: float = Field(1.0, ge=0, le=2)
    max_tokens: int = Field(512, ge=1, le=8192)
    stream: bool = False
    response_format: dict[str, Any] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)  # e.g. {"cache_tags": ["rates"]}

    @property
    def json_mode(self) -> bool:
        return bool(self.response_format and self.response_format.get("type") == "json_object")

    @property
    def cache_tags(self) -> frozenset[str]:
        tags = self.metadata.get("cache_tags", [])
        return frozenset(str(t) for t in tags) if isinstance(tags, list) else frozenset()
