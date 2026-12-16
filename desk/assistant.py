"""Interface for future proposals. The shipped implementation has no network transport."""
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class SuggestionContext:
    family: str
    missing: tuple[str, ...]


@dataclass(frozen=True)
class ProposedFact:
    field: str
    value: str
    source: str


@dataclass(frozen=True)
class SuggestionResult:
    available: bool
    proposals: tuple[ProposedFact, ...]


class Assistant(Protocol):
    def suggest(self, context: SuggestionContext) -> SuggestionResult: ...


class OfflineAssistant:
    def suggest(self, context: SuggestionContext) -> SuggestionResult:
        return SuggestionResult(available=False, proposals=())

