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


@pytest.mark.parametrize("recover", [False, True])
def test_replayed_commands_do_not_revive_abandoned_checkpoints(backend, recover):
    initial = backend.checkpoint()
    assert backend.apply_tactic("idtac.")
    abandoned = backend.checkpoint()
    backend.restore(initial)
    assert backend.apply_tactic("idtac.")
    assert not backend.matches_checkpoint(abandoned)
    assert backend.apply_tactic("pose proof I.")
    current = backend.checkpoint()
    before = backend.get_goals(), backend.get_proof_file_content(), backend.get_step_count()
    if recover:
        interface = backend._interface
        interface._recover(interface.get_proof_file_content(), current)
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


def test_recovery_rejects_changed_command_history(backend):
    interface = backend._interface
    assert backend.apply_tactic("idtac.")
    checkpoint = backend.checkpoint()
    changed = interface.get_proof_file_content().replace("idtac.", "pose proof I.")
    with pytest.raises(RocqSessionDesync, match="Cannot restore"):
        interface._recover(changed, checkpoint)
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


def test_failed_load_reports_the_rocq_error_behind_the_crash(tmp_path):
    source = tmp_path / "broken_import.v"
    source.write_text("Require Import NoSuchLibrary.\nTheorem t : True.\nProof.\nAdmitted.\n")
    interface = create_coq_interface(source, load=False)
    try:
        assert not interface.load()
        error = interface.get_last_error()
        assert "line 1:" in error and "NoSuchLibrary" in error, error
    finally:
        interface.close()


def test_named_goal_focus_is_a_complete_sentence(tmp_path):
    source = tmp_path / "named_focus.v"
    source.write_text("Theorem t : True /\\ True.\nProof.\nAdmitted.\n")
    backend = RocqBackend(create_coq_interface(source))
    try:
        for tactic in ("refine (conj ?[left] ?[right]).", "[right]: {", "exact I.", "}", "exact I."):
            assert backend.apply_tactic(backend.normalize_tactic(tactic)), (tactic, backend.get_last_error())
        assert backend.get_goals() == []
    finally:
        backend.close()


def test_locate_is_a_query_not_a_proof_step():
    assert RocqBackend.classify_command("Locate le.") == "query"


def test_a_tactic_that_never_finishes_times_out_and_the_proof_continues(tmp_path):
    source = tmp_path / "loop.v"
    source.write_text("Theorem t : True /\\ True.\nProof.\nAdmitted.\n")
    backend = RocqBackend(create_coq_interface(source, timeout=5))
    try:
        assert backend.apply_tactic("split."), backend.get_last_error()
        stuck = backend._interface.proof_file.coq_lsp_client.proc
        assert not backend.apply_tactic("repeat assert True by exact I.")
        assert "timed out" in backend.get_last_error()
        assert stuck.returncode is not None, "the stuck coq-lsp was left running"
        assert backend.get_step_count() == 1
        # repeat (...) is an ordinary tactic, not something to refuse up front.
        assert backend.apply_tactic("repeat (exact I)."), backend.get_last_error()
        assert len(backend.get_goals()) == 1
    finally:
        backend.close()


def test_an_unfinished_proof_is_exported_so_that_it_compiles(tmp_path):
    import subprocess

    source = tmp_path / "half.v"
    source.write_text("Theorem t : True /\\ True.\nProof.\nAdmitted.\n\nLemma u : True.\nProof. exact I. Qed.\n")
    backend = RocqBackend(create_coq_interface(source))
    try:
        assert backend.apply_tactic("split."), backend.get_last_error()
        exported = tmp_path / "exported.v"
        exported.write_text(backend.get_proof_file_content())
        result = subprocess.run(["coqc", str(exported)], cwd=tmp_path,
                                capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "split.\nAdmitted." in exported.read_text()
    finally:
        backend.close()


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


def test_a_finished_proof_is_not_followed_by_admitted_when_later_lemmas_are_open(tmp_path):
    source = tmp_path / "two.v"
    source.write_text("Lemma a : True.\nProof.\nAdmitted.\n\nLemma b : True.\nProof.\nAdmitted.\n")
    interface = create_coq_interface(source)
    try:
        backend = RocqBackend(interface)
        assert backend.apply_tactic("exact I.")
        assert backend.finalize(), backend.get_last_error()
        content = backend.get_proof_file_content()
        assert "Qed.\nAdmitted." not in content
        assert content.count("Admitted.") == 1
    finally:
        interface.close()


def test_an_unreadable_proof_file_raises_instead_of_returning_error_text(backend, monkeypatch):
    monkeypatch.setattr(backend._interface, "file_path", "/nonexistent/proof.v")
    with pytest.raises(FileNotFoundError):
        backend.get_proof_file_content()
