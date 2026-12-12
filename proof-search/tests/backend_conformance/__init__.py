"""Fixtures keep prover syntax out of the shared assertions."""

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from prover_backends.base import ProverBackend
from prover_backends.interface import ProverInterface


@dataclass(frozen=True)
class BackendCase:
    """Fixtures for proving that P implies P and P.

    The two branch goals must have identical text and different IDs.
    name_goals creates the same two goals named "left" and "right"; solve_named
    closes "right" by name.
    queries maps each query kind the prover offers to its command; query_fragments
    holds expected output per kind, with None for query.
    verify_export must use the prover to reject unfinished or admitted proofs.
    """

    backend: ProverBackend
    interface: ProverInterface
    source: Path
    introduce: str
    branch: str
    change_hypotheses: str
    focus_second: str
    solve_one: str
    solve_second: str
    solve_all: str
    name_goals: str
    solve_named: str
    rejected: dict[str, str]
    query: str
    invalid_query: str
    queries: dict[str, str]
    query_fragments: dict[str | None, tuple[str, ...]]
    empty_search: str
    broad_search: str
    empty_result: str
    checkpoint_error: type[Exception]
    verify_export: Callable[[str], None]


@dataclass(frozen=True)
class SharedWitnessCase:
    """Two branches constrain one unresolved witness; solving one updates both."""

    backend: ProverBackend
    interface: ProverInterface
    source: Path
    create_witness: str
    branch: str
    solve_one: str
    verify_export: Callable[[str], None]
