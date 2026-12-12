from pathlib import Path
import subprocess
from textwrap import dedent

import pytest

from prover_backends.lean.backend import LeanBackend
from prover_backends.lean.interface import FIND_TIMEOUT, LeanInterface
from prover_backends.types import TacticEffect
from tests.test_ntp4vc import CORPUS, PROJECT, SMOKE_PROOFS, lean_build
from tests.backend_conformance.lean import GOAL_TACTICS

pytestmark = pytest.mark.lean


@pytest.fixture
def lean_factory(request, tmp_path):
    if not request.config.getoption("--runlean"):
        pytest.skip("need --runlean and a built Pantograph REPL")
    count = 0

    def create(content=None, source=None, project=None, timeout=60):
        nonlocal count
        if source is None:
            source = tmp_path / f"target{count}.lean"
            source.write_text(content)
            count += 1
        interface = LeanInterface(source, timeout=timeout,
                                  project_path=project or (PROJECT if source.is_relative_to(CORPUS) else None))
        request.addfinalizer(interface.close)
        return LeanBackend(interface), interface

    return create


def verify(interface, name):
    content = interface.get_proof_file_content()
    interface.close()
    result = subprocess.run(
        ["lake", "env", "lean", "--stdin"], cwd=interface.project_path,
        input=content + f"\n#print axioms {name}\n",
        text=True, capture_output=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert name in result.stdout
    assert "sorryAx" not in result.stdout


def test_parsed_hole_preserves_unicode_comments_namespace_and_suffix(lean_factory):
    source = (
        '/- 中文 λ := sorry /- nested sorry -/ -/\nimport Lean\n'
        'namespace Scoped\ntheorem earlier : True := True.intro\n'
        'theorem target : True := sorry -- 保留\n'
        'def trailing : String := "sorry"\nend Scoped\n'
    )
    backend, interface = lean_factory(source)
    assert backend.load(), backend.get_last_error()
    initial = backend.checkpoint()
    assert "Scoped.earlier" in backend.search("#check earlier").content
    assert backend.matches_checkpoint(initial)
    assert backend.apply_tactic("exact earlier"), backend.get_last_error()
    assert backend.finalize(), backend.get_last_error()
    exported = backend.get_proof_file_content()
    assert exported.startswith(source.split("theorem target")[0])
    assert exported.endswith(' -- 保留\ndef trailing : String := "sorry"\nend Scoped\n')
    context = backend.extract_proof_context(exported)
    assert "theorem earlier" in context and "theorem target" in context
    assert "def trailing" not in context
    verify(interface, "Scoped.target")
    assert Path(interface.source_path).read_text() == source


@pytest.mark.parametrize("proof", ["by\n  intro P hp\n  sorry", "by intro P hp; sorry"])
def test_partial_proof_starts_at_parsed_tactic_hole(lean_factory, proof):
    backend, interface = lean_factory(f"import Lean\ntheorem target : ∀ P : Prop, P → P ∧ P := {proof}\n")
    assert backend.load(), backend.get_last_error()
    assert backend.get_step_count() == 0
    assert backend.get_goals()[0].conclusion == "P ∧ P"
    assert "hp : P" in backend.get_hypothesis()
    assert backend.apply_tactic("constructor")
    assert backend.apply_tactic("all_goals assumption")
    assert backend.finalize(), backend.get_last_error()
    verify(interface, "target")


@pytest.mark.parametrize("source", [
    "theorem target : True := True.intro\n",
    "theorem target : True := sorry\ntheorem other : True := sorry\n",
    "theorem target : True ∧ True := ⟨sorry, sorry⟩\n",
    "theorem target : True := by exact missing_lean_term\n",
])
def test_invalid_or_ambiguous_input_fails_without_editing_source(lean_factory, source):
    backend, interface = lean_factory(source)
    assert not backend.load()
    assert backend.get_last_error()
    assert not interface.is_loaded()
    assert Path(interface.source_path).read_text() == source


@pytest.mark.parametrize("command", [
    "exact (by sorry)",
    "constructor\ndefer_first",
    "all_goals skip",
])
def test_rejects_nested_admission_new_hidden_goal_and_incomplete_all_goals(lean_factory, command):
    backend, _ = lean_factory(f"import Lean\n{GOAL_TACTICS}theorem target : True ∧ True := sorry\n")
    assert backend.load()
    checkpoint = backend.checkpoint()
    before = backend.get_proof_file_content(), backend.get_goals()
    assert not backend.apply_tactic(command)
    assert backend.get_last_error()
    assert backend.matches_checkpoint(checkpoint)
    assert (backend.get_proof_file_content(), backend.get_goals()) == before
    assert backend.apply_tactic("exact ⟨True.intro, True.intro⟩")
    assert backend.finalize(), backend.get_last_error()


def test_queries_cannot_supply_proof_dependencies(lean_factory):
    backend, _ = lean_factory("import Lean\ntheorem target : True := sorry\n")
    assert backend.load()
    checkpoint = backend.checkpoint()
    backend.search("#check True\naxiom injected : True")
    assert backend.matches_checkpoint(checkpoint)
    assert not backend.apply_tactic("exact injected")
    assert backend.apply_tactic("exact True.intro")
    assert backend.finalize(), backend.get_last_error()


def test_dead_process_recovers_accepted_work(lean_factory):
    backend, interface = lean_factory("import Lean\ntheorem target : True ∧ True := sorry\n")
    assert backend.load()
    assert backend.apply_tactic("constructor")
    checkpoint, before = backend.checkpoint(), backend.get_goals()
    interface._process.kill()
    assert not backend.apply_tactic("trivial")
    assert backend.matches_checkpoint(checkpoint)
    assert backend.get_goals() == before
    assert backend.apply_tactic("all_goals trivial")
    assert backend.finalize(), backend.get_last_error()


@pytest.mark.parametrize("target,proof", SMOKE_PROOFS.items())
def test_ntp4vc_backend_load_prove_finalize_and_verify(lean_factory, lean_build, target, proof):
    lean_build(target)
    source = CORPUS / target
    original = source.read_bytes()
    backend, interface = lean_factory(source=source)
    assert backend.load(), backend.get_last_error()
    assert len(backend.get_goals()) == 1
    query = backend.search("#check Int.add")
    assert "Int.add" in query.content and not (query.metadata or {}).get("error")
    assert not backend.apply_tactic("exact missing_lean_term")
    assert backend.apply_tactic(dedent(proof.removeprefix("by")).strip()), backend.get_last_error()
    assert backend.completion_status().ready_to_finalize
    assert backend.finalize(), backend.get_last_error()
    name = source.stem + "." + source.read_text().split("theorem ")[1].split()[0]
    verify(interface, name)
    assert source.read_bytes() == original


def test_name_search_returns_usable_declaration_names(lean_factory):
    backend, interface = lean_factory("import Lean\ntheorem target : True := sorry\n")
    assert backend.load(), backend.get_last_error()
    names = interface.execute_query("search add_comm").splitlines()
    assert "Nat.add_comm" in names
    assert not any(part.startswith("_") for name in names for part in name.split("."))
    assert interface.execute_query("search dNat.add_comm") == "No results found."


def test_find_searches_lemma_statements_by_pattern(lean_factory):
    backend, interface = lean_factory(
        "import Mathlib.Tactic.Find\ntheorem target (a b : Nat) : a + b = b + a := sorry\n", project=PROJECT)
    assert backend.load(), backend.get_last_error()
    checkpoint, goals = backend.checkpoint(), backend.get_goals()
    assert backend.classify_command("#find _ + _ = _ + _") == "query"
    found = interface.execute_query("#find (_ : Nat) + _ = _ + _")
    assert found is not None, interface.get_last_error()
    assert "Nat.add_right_comm: " in found or "Nat.add_comm: " in found, found
    result = backend.search("#find (_ : Nat) + _ = _ + _", backend.get_goal_str())
    assert result.metadata["type"] == "search" and "error" not in result.metadata
    assert interface.execute_query("#find Nat.add _ 123456789 = Nat.mul 987654321 _") == "No results found."
    assert interface.execute_query("#find missing_find_constant") is None
    assert "missing_find_constant" in interface.get_last_error()
    assert backend.matches_checkpoint(checkpoint) and backend.get_goals() == goals
    assert interface._server.timeout == interface.timeout


def test_find_without_mathlib_says_what_to_use_instead(lean_factory):
    backend, interface = lean_factory("import Lean\ntheorem target : True := sorry\n")
    assert backend.load(), backend.get_last_error()
    result = backend.search("#find _ + _ = _ + _")
    assert "needs Mathlib" in result.metadata["error"] and "search <name fragment>" in result.content
    assert backend.apply_tactic("trivial"), backend.get_last_error()


def test_find_outlasts_the_prover_timeout_while_it_builds_its_index(lean_factory, monkeypatch):
    backend, interface = lean_factory(
        "import Mathlib.Tactic.Find\ntheorem target : True := sorry\n", project=PROJECT)
    assert backend.load(), backend.get_last_error()
    limits, run = [], interface._server.run
    monkeypatch.setattr(interface._server, "run", lambda *args: (
        limits.append(interface._server.timeout), run(*args))[1])
    interface.execute_query("#check True")
    interface.execute_query("#find True")
    assert limits == [interface.timeout, FIND_TIMEOUT]


def test_name_search_ranks_whole_name_matches_first(lean_factory):
    backend, _ = lean_factory("import Lean\ntheorem target : True := sorry\n")
    assert backend.load(), backend.get_last_error()
    result = backend.search("search And", "P → P ∧ P")
    assert result.reduction_applied == "summary"
    top = [line.split(". ", 1)[1] for line in result.content.splitlines() if line[:1].isdigit()]
    assert top[0] == "And" and "And.intro" in top


def test_a_goal_created_and_dropped_in_one_step_is_reported_as_given_up(lean_factory):
    _, interface = lean_factory(f"import Lean\n{GOAL_TACTICS}theorem target : True ∧ True := sorry\n")
    assert interface.load(), interface.get_last_error()
    assert interface.execute("constructor\ndefer_first"), interface.get_last_error()
    state = interface.get_goal_state()
    assert len(state.goals) == 1 and len(state.given_up) == 1 and state.shelved == []
    assert interface.execute("exact True.intro"), interface.get_last_error()
    assert len(interface.get_goal_state().given_up) == 1, "a given-up goal must not be reported twice"


def test_a_failed_undo_of_a_rejected_tactic_is_reported_once(lean_factory, monkeypatch):
    backend, interface = lean_factory("import Lean\ntheorem target : True ∧ True := sorry\n")
    assert backend.load(), backend.get_last_error()
    attempts = []

    def failing_restore(checkpoint):
        attempts.append(checkpoint)
        raise RuntimeError("undo failed")

    monkeypatch.setattr(interface, "restore", failing_restore)
    with pytest.raises(RuntimeError, match="undo failed"):
        backend.apply_tactic("constructor <;> sorry")
    assert len(attempts) == 1


@pytest.mark.parametrize("tactic, effect", [
    ("case inr h => exact Or.inl h", ("single", 1)),
    ("case inl x => exact Or.inr x", ("single", 0)),
    ("on_goal 2 => intro", ("single", 1)),
    ("on_goal -1 => intro", ("single", 1)),
    ("swap", ("focus",)),
    ("pick_goal 2", ("focus",)),
    ("any_goals simp", ("all",)),
])
def test_goal_selecting_tactics_name_the_goal_they_act_on(lean_factory, tactic, effect):
    backend, _ = lean_factory("theorem target (P Q : Prop) (h : P ∨ Q) : Q ∨ P := by sorry\n")
    assert backend.load(), backend.get_last_error()
    assert backend.apply_tactic("cases h"), backend.get_last_error()
    assert [goal.name for goal in backend.get_goals()] == ["inl", "inr"]
    assert backend.tactic_effect(tactic) == TacticEffect(*effect)


def test_a_broken_lake_project_reports_why_lake_failed(request, tmp_path):
    if not request.config.getoption("--runlean"):
        pytest.skip("need --runlean and lake on PATH")
    (tmp_path / "lakefile.toml").write_text("this is not toml [\n")
    source = tmp_path / "target.lean"
    source.write_text("theorem target : True := by sorry\n")
    interface = LeanInterface(source)
    request.addfinalizer(interface.close)
    assert not interface.load()
    assert "lake env" in interface.get_last_error()
