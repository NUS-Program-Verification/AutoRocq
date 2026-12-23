from pathlib import Path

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
