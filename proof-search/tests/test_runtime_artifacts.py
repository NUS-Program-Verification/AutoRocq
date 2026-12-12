import pytest

from main import setup_output_directory
from prover_backends.rocq.scratch import ScratchProof


def test_scratch_restores_coqproject_in_explicit_workspace(tmp_path):
    source_dir = tmp_path / "source"
    workspace = tmp_path / "workspace"
    source_dir.mkdir()
    workspace.mkdir()
    source = source_dir / "proof.v"
    source.write_text("Lemma x : True. Proof. exact I. Qed.\n")
    coqproject = workspace / "_CoqProject"
    coqproject.write_text("original\n")

    scratch = ScratchProof(source, workspace=workspace)
    scratch.open()
    coqproject.write_text("generated\n")
    scratch.close()

    assert source.read_text() == "Lemma x : True. Proof. exact I. Qed.\n"
    assert coqproject.read_text() == "original\n"
    assert not scratch.path.exists()


def test_scratch_removes_generated_workspace_coqproject(tmp_path):
    source_dir = tmp_path / "source"
    workspace = tmp_path / "workspace"
    source_dir.mkdir()
    workspace.mkdir()
    source = source_dir / "proof.v"
    source.write_text("Lemma x : True. Proof. exact I. Qed.\n")

    scratch = ScratchProof(source, workspace=workspace)
    scratch.open()
    (workspace / "_CoqProject").write_text("generated\n")
    scratch.close()

    assert not (workspace / "_CoqProject").exists()


def test_default_output_directory_uses_parsed_proof_path(tmp_path):
    proof = tmp_path / "nested" / "proof.v"
    proof.parent.mkdir()

    output = setup_output_directory(None, str(proof))

    assert output.parent == proof.parent
    assert output.name.startswith("autorocq-")
    assert output.is_dir()


def test_rollback_summary_totals_every_proof_with_rollbacks(tmp_path):
    from utils.recorder import ProofRecorder

    records = [{"proof_file": name, "success": True, "rollback_count": 1, "successful_tactics": 2,
                "failed_tactics": 1, "total_steps": 3, "steps_to_completion": 3,
                "proving_time_seconds": 1.0} for name in ("a.v", "b.v")]
    summary = ProofRecorder(str(tmp_path), auto_save=False)._generate_rollback_analysis(records)[-1]
    assert summary["success"] == "2/2 rollback proofs succeeded"
    assert (summary["successful_tactics"], summary["failed_tactics"], summary["total_steps"]) == (4, 2, 6)
    assert summary["proving_time_seconds"] == 2.0


def test_an_old_coq_config_section_is_reported_not_ignored(tmp_path):
    import json
    from utils.config import ProofAgentConfig

    old = tmp_path / "old.json"
    old.write_text(json.dumps({"llm": {}, "coq": {"timeout": 60}}))
    with pytest.raises(ValueError, match="'prover'.*'rocq'"):
        ProofAgentConfig.from_file(str(old))


def test_harvest_keeps_the_agents_progress_after_the_session_dies(tmp_path):
    import logging
    from main import _harvest_proof
    from tests.test_utils import create_coq_interface

    source = tmp_path / "harvest.v"
    source.write_text("Theorem t : True /\\ True.\nProof.\nAdmitted.\n")
    interface = create_coq_interface(source)
    session = interface.proof_file
    try:
        assert interface.apply_tactic("split.")
        interface.proof_file = None
        out = tmp_path / "out"
        out.mkdir()
        _harvest_proof({"interface": interface}, out, logging.getLogger("harvest"))
        assert "split." in (out / "harvest.v").read_text()
    finally:
        interface.proof_file = session
        interface.close()


def test_harvest_numbers_repeated_results_instead_of_overwriting(tmp_path):
    import logging
    from types import SimpleNamespace
    from main import _harvest_proof

    out = tmp_path / "out"
    out.mkdir()
    for text in ("first", "second", "third"):
        interface = SimpleNamespace(source_path=str(tmp_path / "a.v"), is_loaded=lambda: True,
                                    get_proof_file_content=lambda text=text: text)
        _harvest_proof({"interface": interface}, out, logging.getLogger("harvest"))
    assert [(out / name).read_text() for name in ("a.v", "a.1.v", "a.2.v")] == ["first", "second", "third"]
