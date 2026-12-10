import pytest

from prover_backends.rocq.interface import RocqSessionDesync
from prover_backends.rocq.backend import RocqBackend
from tests.test_utils import create_coq_interface


@pytest.fixture
def backend(tmp_path):
    source = tmp_path / "adapter.v"
    source.write_text("Theorem t : True.\nProof.\nAdmitted.\n")
    interface = create_coq_interface(source)
    yield RocqBackend(interface)
    interface.close()


def test_unavailable_goals_raise_instead_of_appearing_solved(backend, monkeypatch):
    checkpoint = backend.checkpoint()
    with monkeypatch.context() as patch:
        patch.setattr(backend._interface, "_get_current_goals_cached", lambda: None)
        with pytest.raises(RocqSessionDesync, match="unavailable"):
            backend.get_goals()
        with pytest.raises(RocqSessionDesync, match="unavailable"):
            backend.apply_tactic("exact I.")
        assert not backend.completion_status().finalized
    assert backend.matches_checkpoint(checkpoint)
    assert backend.get_goals()[0].conclusion == "True"


def test_lost_goal_response_after_command_restores_prior_state(backend, monkeypatch):
    checkpoint = backend.checkpoint()
    before = backend.get_goals(), backend.get_proof_file_content()
    native_apply = backend._interface.apply_tactic
    with monkeypatch.context() as patch:
        def lose_response(command):
            result = native_apply(command)
            patch.setattr(backend._interface, "_get_current_goals_cached", lambda: None)
            return result

        patch.setattr(backend._interface, "apply_tactic", lose_response)
        with pytest.raises(RocqSessionDesync, match="unavailable"):
            backend.apply_tactic("idtac.")
    assert backend.matches_checkpoint(checkpoint)
    assert (backend.get_goals(), backend.get_proof_file_content()) == before


def test_failed_native_undo_raises_instead_of_claiming_restoration(backend, monkeypatch):
    initial = backend.checkpoint()
    assert backend.apply_tactic("pose proof I.")
    current = backend.checkpoint()
    before = backend.get_goals(), backend.get_proof_file_content()
    with monkeypatch.context() as patch:
        patch.setattr(backend._interface.proof_file, "pop_step", lambda proof: None)
        with pytest.raises(RocqSessionDesync, match="did not remove"):
            backend.restore(initial)
    assert backend.matches_checkpoint(current)
    assert (backend.get_goals(), backend.get_proof_file_content()) == before
    backend.restore(initial)
    assert backend.matches_checkpoint(initial)


@pytest.mark.parametrize("restart", [False, True])
def test_replayed_commands_do_not_revive_abandoned_checkpoints(backend, restart):
    initial = backend.checkpoint()
    assert backend.apply_tactic("idtac.")
    abandoned = backend.checkpoint()
    backend.restore(initial)
    assert backend.apply_tactic("idtac.")
    assert not backend.matches_checkpoint(abandoned)
    assert backend.apply_tactic("pose proof I.")
    current = backend.checkpoint()
    before = backend.get_goals(), backend.get_proof_file_content(), backend.get_step_count()
    if restart:
        assert backend.restart()
        assert backend.matches_checkpoint(current)
        assert backend.load(), backend.get_last_error()
    with pytest.raises(RocqSessionDesync, match="ancestor|abandoned"):
        backend.restore(abandoned)
    assert backend.matches_checkpoint(current)
    assert (backend.get_goals(), backend.get_proof_file_content(), backend.get_step_count()) == before
    backend.restore(initial)
    assert backend.matches_checkpoint(initial)


def test_fresh_load_invalidates_checkpoints_with_identical_text(backend):
    old = backend.checkpoint()
    assert backend.load()
    assert not backend.matches_checkpoint(old)
    with pytest.raises(RocqSessionDesync, match="ancestor|abandoned"):
        backend.restore(old)


def test_checkpoint_inspection_does_not_scan_native_commands(backend, monkeypatch):
    class CountOnlySteps:
        def __len__(self):
            return 1

        def __iter__(self):
            raise AssertionError("Checkpoint inspection walked native commands")

    current = backend.checkpoint()
    with monkeypatch.context() as patch:
        patch.setattr(backend._interface.proof, "steps", CountOnlySteps())
        assert backend.checkpoint() is current
        assert backend.matches_checkpoint(current)


@pytest.mark.parametrize("operation", ["restart", "load"])
def test_restart_rejects_changed_command_history(backend, operation):
    from pathlib import Path

    assert backend.apply_tactic("idtac.")
    checkpoint = backend.checkpoint()
    if operation == "load":
        assert backend.restart()
    scratch = Path(backend.file_path)
    scratch.write_text(scratch.read_text().replace("idtac.", "pose proof I."))
    assert not getattr(backend, operation)()
    assert "history changed" in backend.get_last_error()
    assert backend.load(), backend.get_last_error()
    with pytest.raises(RocqSessionDesync, match="abandoned"):
        backend.restore(checkpoint)


def test_relocated_interactor_and_cache_need_no_top_level_package(tmp_path, monkeypatch):
    import subprocess
    import sys
    from pathlib import Path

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
from prover_backends.rocq.backend import RocqBackend
from prover_backends.rocq.interface import RocqInterface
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


def test_an_unreadable_goal_answer_raises_instead_of_looking_solved(backend, monkeypatch):
    from types import SimpleNamespace

    interface = backend._interface
    broken = SimpleNamespace(goals=SimpleNamespace(goals=[], stack=[None], shelf=[], given_up=[]))
    monkeypatch.setattr(interface, "_get_current_goals_cached", lambda: broken)
    with pytest.raises(TypeError):
        interface.get_goal_state()


def test_a_failed_undo_of_a_rejected_tactic_is_reported_once(tmp_path, monkeypatch):
    source = tmp_path / "pair.v"
    source.write_text("Theorem t : True /\\ True.\nProof.\nAdmitted.\n")
    interface = create_coq_interface(source)
    backend = RocqBackend(interface)
    try:
        attempts = []

        def failing_restore(checkpoint):
            attempts.append(checkpoint)
            raise RuntimeError("undo failed")

        monkeypatch.setattr(interface, "restore", failing_restore)
        with pytest.raises(RuntimeError, match="undo failed"):
            backend.apply_tactic("split; admit.")
        assert len(attempts) == 1
    finally:
        monkeypatch.undo()
        interface.close()


def test_a_rejected_tactic_does_not_refetch_unchanged_goals(backend, monkeypatch):
    proof_file_type = type(backend._interface.proof_file)
    fetch = proof_file_type.current_goals.fget
    fetches = []
    monkeypatch.setattr(proof_file_type, "current_goals",
                        property(lambda self: fetches.append(1) or fetch(self)))
    goals = backend.get_goals()
    fetched = len(fetches)
    assert not backend.apply_tactic("exact missing_term.")
    assert backend.get_goals() == goals
    assert len(fetches) == fetched, "unchanged goals were requested from coq-lsp again"
