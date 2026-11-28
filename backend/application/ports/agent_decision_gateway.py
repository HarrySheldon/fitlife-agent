from dataclasses import dataclass, field
from typing import Protocol
from typing import Any, Mapping
from types import MappingProxyType
from backend.agent.decision import AgentDecision


@dataclass(frozen=True)
class AgentDecisionRequest:
    instructions: str
    messages: tuple[dict, ...]
    tool_descriptions: tuple[dict, ...]
    max_output_tokens: int = 2048
    status_bar: Mapping[str, Any] | None = None
    prefix_fingerprint: str | None = None

    def __post_init__(self):
        if self.status_bar is not None:
            object.__setattr__(self, 'status_bar', MappingProxyType(dict(self.status_bar)))


@dataclass(frozen=True)
class AgentDecisionResult:
    decision: AgentDecision
    model: str
    usage: dict[str, int]
    provider: str | None = field(default=None, kw_only=True)
    fallback_used: bool = field(default=False, kw_only=True)


class AgentDecisionGateway(Protocol):
    model: str

    def decide(self, request: AgentDecisionRequest) -> AgentDecisionResult: ...
