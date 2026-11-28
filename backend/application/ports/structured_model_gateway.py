from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from typing import Protocol, TypeVar, runtime_checkable

from pydantic import BaseModel


StructuredOutput = TypeVar("StructuredOutput", bound=BaseModel)


@dataclass(frozen=True)
class StructuredModelResult:
    output: BaseModel
    model: str
    usage: dict[str, int]
    provider_continuation: Any = field(default=None, repr=False, compare=False, kw_only=True)
    provider: str | None = field(default=None, kw_only=True)
    fallback_used: bool = field(default=False, kw_only=True)


@runtime_checkable
class StructuredModelGateway(Protocol):
    model: str

    def parse_structured(
        self,
        *,
        instructions: str,
        input_text: str,
        response_model: type[StructuredOutput],
    ) -> StructuredModelResult: ...
