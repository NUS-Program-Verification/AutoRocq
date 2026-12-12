from dataclasses import dataclass
from typing import Any, Dict, Literal, Hashable


@dataclass(frozen=True)
class Goal:
    """A proof goal whose ID is unique and stays the same while it remains open.

    name is the user-facing goal name that tactics can select, if the prover has one.
    """
    goal_id: Hashable
    conclusion: str
    hypotheses: str = ""
    name: str | None = None


def goal_index(goals: list[Goal], name: str) -> int:
    """Return the position of the goal called name, or 0 if none matches."""
    return next((i for i, goal in enumerate(goals) if goal.name == name), 0)


@dataclass
class GoalState:
    """Ordered active goals, deferred obligations, and abandoned obligations."""
    goals: list[Goal]
    shelved: list[Goal]
    given_up: list[Goal]


@dataclass(frozen=True)
class CompletionStatus:
    ready_to_finalize: bool
    finalized: bool


@dataclass
class SearchResult:
    """Represents a search result and how it was reduced."""
    content: str
    source: str
    metadata: Dict[str, Any] = None
    result_size: int = 0
    original_size: int = 0  # Track original size before reduction
    reduction_applied: str = None  # Track what reduction was applied


@dataclass(frozen=True)
class TacticEffect:
    """How a command affects the ordered goals.

    "single" selects target_index before the command.
    "focus" reorders goals.
    "all" applies to every goal, as required by the proof tree.
    """
    kind: Literal["single", "all", "focus"] = "single"
    target_index: int = 0
