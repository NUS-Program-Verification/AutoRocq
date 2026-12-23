"""coqpyt's append_step/pop_step contract, driven straight through ProofFile."""

from pathlib import Path

import pytest


from prover_backends.rocq.coqpyt.coq.exceptions import InvalidChangeException
from tests.test_utils import temp_example_copy, create_proof_file

# `reflexivity.` alone closes example.v's goal; this route goes through both
# destruct branches, so the intermediate goal counts below are worth asserting.
CORRECT_PROOF = [
    "  intros b.",
    "  destruct b.",
    "  simpl.",
    "  reflexivity.",
    "  simpl.",
    "  reflexivity.",
]

# Open goals after each step of CORRECT_PROOF: destruct splits, and each
# reflexivity closes one branch.
EXPECTED_OPEN_GOALS = [1, 2, 2, 1, 1, 0]


def open_goals(proof_file):
    """The goals left to prove.

    `current_goals` is a GoalAnswer: always truthy, and str() of it is
    "No more goals." rather than "", so neither can stand in for "is the
    proof done yet".
    """
    return proof_file.current_goals.goals.goals


def clean_proof_file(file_path):
    """Cut the file back to its first `Proof.`, leaving the proof open."""
    content = Path(file_path).read_text(encoding="utf-8")
    proof_pos = content.find("Proof.")
    assert proof_pos != -1, f"no 'Proof.' in {file_path}"
    Path(file_path).write_text(
        content[: proof_pos + len("Proof.")] + "\n", encoding="utf-8"
    )


@pytest.fixture
def proof_file():
    """An open ProofFile on a throwaway copy of example.v.

    use_disk_cache is what CoqInterface passes, and it is the difference
    between a 4-second session and a 100-second one.
    """
    file_path = temp_example_copy("example.v")
    clean_proof_file(file_path)
    with create_proof_file(str(file_path), use_disk_cache=True) as pf:
        yield pf


def test_a_valid_proof_is_accepted_step_by_step_and_closes(proof_file):
    """Each step has to land, move the goal as expected, and end proven."""
    assert proof_file.unproven_proofs, "the cleaned file has no open proof"
    unproven = proof_file.unproven_proofs[0]
    assert [s.text.strip() for s in unproven.steps] == ["Proof."]
    assert len(open_goals(proof_file)) == 1

    for i, (step, expected_open) in enumerate(
        zip(CORRECT_PROOF, EXPECTED_OPEN_GOALS), start=1
    ):
        proof_file.append_step(unproven, step)
        assert len(unproven.steps) == i + 1, f"{step.strip()!r} added no step"
        assert len(open_goals(proof_file)) == expected_open, (
            f"after {step.strip()!r}: {len(open_goals(proof_file))} open goals, "
            f"expected {expected_open}"
        )

    proof_file.append_step(unproven, "  Qed.")
    assert [s.text.strip() for s in unproven.steps][-1] == "Qed."
    assert proof_file.unproven_proofs == [], "the proof is still listed as unproven"


def test_an_invalid_step_is_rejected_and_pop_rewinds(proof_file):
    """The reject-and-rollback path the agent depends on."""
    unproven = proof_file.unproven_proofs[0]
    steps_before = len(unproven.steps)
    goals_before = str(proof_file.current_goals)

    # Nothing in scope has this shape, so coqpyt must refuse the change.
    with pytest.raises(InvalidChangeException):
        proof_file.append_step(unproven, "  apply Z.abs_nonneg.")

    assert len(unproven.steps) == steps_before, "a rejected step was kept"
    assert str(proof_file.current_goals) == goals_before, "a rejected step moved the goal"

    # Accepted steps then pop back off cleanly, restoring the original state.
    proof_file.append_step(unproven, "  intros b.")
    proof_file.append_step(unproven, "  destruct b.")
    assert len(unproven.steps) == steps_before + 2
    assert len(open_goals(proof_file)) == 2

    proof_file.pop_step(unproven)
    proof_file.pop_step(unproven)

    assert len(unproven.steps) == steps_before
    assert len(open_goals(proof_file)) == 1
    assert str(proof_file.current_goals) == goals_before, (
        "popping both steps did not restore the original goal"
    )

    # And the proof still completes afterwards.
    for step in CORRECT_PROOF + ["  Qed."]:
        proof_file.append_step(unproven, step)
    assert proof_file.unproven_proofs == []


def test_relocated_client_and_cache_need_no_top_level_package(tmp_path, monkeypatch):
    import subprocess
    import sys

    from prover_backends.rocq.coqpyt.coq.proof_file import _AuxFile
    from prover_backends.rocq.coqpyt.coq.structs import Step, Term, TermType

    cache_path = tmp_path / _AuxFile.CACHE_NAME
    legacy_path = tmp_path / 'coqpyt_cache'
    legacy_path.mkdir()
    (legacy_path / 'library').write_bytes(b'incompatible legacy pickle')
    monkeypatch.setattr(_AuxFile, 'get_coqpyt_disk_cache_loc', classmethod(lambda cls: str(cache_path)))
    assert _AuxFile.get_from_disk_cache('library') is None
    term = Term(Step('Lemma t : True.', 't', None), TermType.LEMMA, 'proof.v', [])
    _AuxFile.to_disk_cache('library', {'t': term})

    script = '''
import importlib.abc
import sys
class RejectLegacy(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, *args):
        if fullname == "coqpyt" or fullname.startswith("coqpyt."):
            raise AssertionError("Top-level CoqPyt import: " + fullname)
sys.meta_path.insert(0, RejectLegacy())
from backend.coq_interface import CoqInterface
from prover_backends.rocq.coqpyt.coq.proof_file import _AuxFile
from prover_backends.rocq.coqpyt.coq.structs import Term, TermType
_AuxFile.get_coqpyt_disk_cache_loc = classmethod(lambda cls: sys.argv[1])
term = _AuxFile.get_from_disk_cache('library')['t']
assert isinstance(term, Term) and term.type is TermType.LEMMA and term.text == 't'
assert 'coqpyt' not in sys.modules
'''
    result = subprocess.run([sys.executable, '-c', script, str(cache_path)],
                            cwd=Path(__file__).resolve().parents[1],
                            text=True, capture_output=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert (legacy_path / 'library').read_bytes() == b'incompatible legacy pickle'
