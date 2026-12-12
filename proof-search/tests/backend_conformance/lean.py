import subprocess

from prover_backends.lean.backend import LeanBackend
from prover_backends.lean.interface import LeanInterface, LeanSessionDesync
from tests.backend_conformance import BackendCase, SharedWitnessCase


GOAL_TACTICS = """elab "defer_first" : tactic => do
  Lean.Elab.Tactic.setGoals ((← Lean.Elab.Tactic.getGoals).drop 1)
elab "retain_first" : tactic => do
  Lean.Elab.Tactic.setGoals ((← Lean.Elab.Tactic.getGoals).take 1)
"""


def create_case(directory, scenario):
    statements = {
        "branch": "∀ P : Prop, P → P ∧ P",
        "shared_witness": "∃ n : Nat, n = 2 ∧ n + 0 = 2",
    }
    source = directory / "contract.lean"
    source.write_text(f"import Lean\n{GOAL_TACTICS}theorem contract : {statements[scenario]} := sorry\n")
    interface = LeanInterface(source)
    backend = LeanBackend(interface)

    def verify_export(content):
        result = subprocess.run(
            ["lean", "--stdin"], input=content + "\n#print axioms contract\n",
            capture_output=True, text=True, timeout=30, cwd=interface.project_path,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "contract" in result.stdout and "sorryAx" not in result.stdout

    if scenario == "shared_witness":
        return SharedWitnessCase(backend, interface, source,
                                 "apply Exists.intro\nretain_first",
                                 "constructor", "exact Eq.refl 2", verify_export)

    return BackendCase(
        backend=backend, interface=interface, source=source,
        introduce="intro P hp", branch="constructor",
        change_hypotheses="have extra := hp", focus_second="rotate_left 1",
        solve_one="assumption", solve_second="case right => assumption",
        solve_all="all_goals assumption",
        name_goals="constructor", solve_named="case right => assumption",
        rejected={
            "unknown": "exact missing_contract_term",
            "partial_failure": 'have extra := hp; fail "reject"',
            "admission": "sorry", "nested_admission": "constructor <;> sorry",
            "abort": "abort",
            "hidden_goal": "defer_first",
        },
        query="#check And", invalid_query="#check missing_contract_term",
        queries={"check": "#check And", "search": "search And", "print": "#print And",
                 "print_assumptions": "#print axioms And"},
        query_fragments={
            None: ("And", "Prop"), "check": ("And", "Prop"),
            "search": ("And.intro",), "print": ("And", "intro"),
            "print_assumptions": ("And",),
        },
        empty_search="search no_contract_lemma_has_this_name_781",
        broad_search="search add",
        empty_result="No results found.", checkpoint_error=LeanSessionDesync,
        verify_export=verify_export,
    )
