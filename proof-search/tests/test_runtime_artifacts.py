from pathlib import Path

from main import setup_output_directory
from utils.scratch import ScratchProof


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
