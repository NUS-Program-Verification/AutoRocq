import json
import logging
from pathlib import Path
import signal
import subprocess
import sys

import litellm
import pytest

import main as cli
from prover_backends.rocq.setup import clear_existing_proof
from agent import history_recorder
from prover_backends.lean.pantograph.utils import _get_proc_cwd
from utils import logger as logger_module


@pytest.fixture
def cli_environment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(history_recorder, "__file__", str(tmp_path / "agent" / "history_recorder.py"))
    handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    for name in ("LOG_LEVEL", "LOG_FILE", "CONSOLE_OUTPUT"):
        monkeypatch.setattr(logger_module, name, getattr(logger_module, name))
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "llm": {"model": "openai/configured-model"},
        "prover": {"timeout": 60, "max_steps": 2},
        "ablation": {"enable_recording": False},
    }))
    yield config
    for sig, handler in handlers.items():
        signal.signal(sig, handler)


@pytest.mark.parametrize("backend", ["rocq", pytest.param("lean", marks=pytest.mark.lean)])
def test_cli_proves_exports_and_preserves_source(backend, cli_environment, tmp_path,
                                                monkeypatch, request):
    if backend == "lean" and not request.config.getoption("--runlean"):
        pytest.skip("need --runlean and a built Pantograph REPL")
    suffix = ".lean" if backend == "lean" else ".v"
    source = tmp_path / ("proof" + suffix)
    original = ("import Lean\ntheorem target : True := by sorry\n" if backend == "lean"
                else "Lemma target : True.\nProof. exact I. Qed.\n")
    source.write_text(original)
    output = tmp_path / "result"
    calls = []

    def completion(**kwargs):
        calls.append(kwargs)
        assert kwargs["model"] == "openai/gpt-6-luna"
        assert kwargs["max_tokens"] == 8192
        assert ("Lean" if backend == "lean" else "Rocq") in kwargs["messages"][0]["content"]
        return litellm.ModelResponse(
            model=kwargs["model"],
            choices=[{"message": {"role": "assistant", "tool_calls": [{
                "id": "call_cli", "type": "function", "function": {
                    "name": "tactic", "arguments": json.dumps({
                        "command": "trivial" if backend == "lean" else "exact I."
                    }),
                },
            }]}, "finish_reason": "tool_calls"}],
            usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        )

    monkeypatch.setattr(litellm, "completion", completion)
    args = ["main.py", str(source), "--config", str(cli_environment),
            "--output-dir", str(output), "--model", "gpt-6-luna", "--max-tokens", "8192"]
    if backend == "lean":
        args += ["--lean-project", str(_get_proc_cwd())]
    else:
        args += ["--backend", "rocq"]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 0
    assert len(calls) == 1
    assert source.read_text() == original
    exported = output / source.name
    assert exported.is_file()
    assert list(output.glob("*proof_tree_final.json"))
    if backend == "lean":
        result = subprocess.run(["lake", "env", "lean", "--stdin"],
                                input=exported.read_text() + "\n#print axioms target\n",
                                cwd=_get_proc_cwd(), capture_output=True, text=True, timeout=60)
        assert "sorryAx" not in result.stdout + result.stderr
        assert (tmp_path / "data" / "data" / "lean_tactic_history.json").is_file()
    else:
        exported.write_text(exported.read_text() + "\nPrint Assumptions target.\n")
        result = subprocess.run(["coqc", str(exported)], cwd=output,
                                capture_output=True, text=True, timeout=60)
        assert "Closed under the global context" in result.stdout
        assert (tmp_path / "data" / "data" / "tactic_history.json").is_file()
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.lean
def test_lean_cli_interactive_without_api_and_without_overwriting_source(
        cli_environment, tmp_path, request):
    if not request.config.getoption("--runlean"):
        pytest.skip("need --runlean and a built Pantograph REPL")
    source = tmp_path / "proof.lean"
    original = "import Lean\ntheorem target : True := by sorry\n"
    source.write_text(original)
    result = subprocess.run(
        [sys.executable, str(Path(cli.__file__)), str(source), "--backend", "lean",
         "--lean-project", str(_get_proc_cwd()), "--config", str(cli_environment),
         "--output-dir", str(tmp_path), "--interactive"],
        input="tactic trivial\n", cwd=tmp_path, text=True, capture_output=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert source.read_text() == original
    assert "trivial" in (tmp_path / "proof.1.lean").read_text()


@pytest.mark.parametrize("flags", [
    ["--backend", "rocq"],
    ["--workspace", "."],
    ["--lean-project", "/missing-lake-project"],
    ["--max-tokens", "0"],
])
def test_cli_rejects_incompatible_prover_options(flags, cli_environment, tmp_path, monkeypatch):
    source = tmp_path / "proof.lean"
    source.write_text("theorem target : True := sorry\n")
    monkeypatch.setattr(sys, "argv", ["main.py", str(source), "--config", str(cli_environment), *flags])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 1
    assert not list(tmp_path.glob("autorocq-*"))


class _ClearingInterface:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    def clear_unproven_proof_steps(self):
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def get_last_error(self):
        return "no Proof. step"


@pytest.mark.parametrize("result", [True, False, RuntimeError("lost session")])
def test_backup_clearing_uses_the_one_method_that_handles_finished_proofs(result):
    interface = _ClearingInterface(result)
    assert clear_existing_proof(interface, logging.getLogger(__name__)) is (result is True)
    assert interface.calls == 1


def test_backup_clearing_reopens_an_admitted_proof_whose_tactics_finish_it(tmp_path):
    from tests.test_utils import create_coq_interface

    source = tmp_path / "solved.v"
    source.write_text("Theorem t : True.\nProof.\n  exact I.\nAdmitted.\n")
    interface = create_coq_interface(source)
    try:
        assert interface.get_proof_completion_status()["is_complete"]
        assert clear_existing_proof(interface, logging.getLogger(__name__)), interface.get_last_error()
        assert not interface.get_proof_completion_status()["is_complete"]
        assert "True" in interface.get_goal_str()
    finally:
        interface.close()
