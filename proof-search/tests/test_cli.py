import json
import logging
import signal
import subprocess
import sys

import litellm
import pytest

import main as cli
from prover_backends.rocq.setup import clear_existing_proof
from agent import history_recorder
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
        "coq": {"timeout": 60, "max_steps": 2},
        "ablation": {"enable_recording": False},
    }))
    yield config
    for sig, handler in handlers.items():
        signal.signal(sig, handler)


def test_cli_proves_exports_and_preserves_source(cli_environment, tmp_path, monkeypatch):
    source = tmp_path / "proof.v"
    original = "Lemma target : True.\nProof. exact I. Qed.\n"
    source.write_text(original)
    output = tmp_path / "result"
    calls = []

    def completion(**kwargs):
        calls.append(kwargs)
        assert kwargs["model"] == "openai/gpt-6-luna"
        assert kwargs["max_tokens"] == 8192
        assert "Rocq" in kwargs["messages"][0]["content"]
        return litellm.ModelResponse(
            model=kwargs["model"],
            choices=[{"message": {"role": "assistant", "tool_calls": [{
                "id": "call_cli", "type": "function", "function": {
                    "name": "tactic", "arguments": json.dumps({"command": "exact I."}),
                },
            }]}, "finish_reason": "tool_calls"}],
            usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        )

    monkeypatch.setattr(litellm, "completion", completion)
    monkeypatch.setattr(sys, "argv", [
        "main.py", str(source), "--config", str(cli_environment),
        "--output-dir", str(output), "--model", "gpt-6-luna", "--max-tokens", "8192"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 0
    assert len(calls) == 1
    assert source.read_text() == original
    exported = output / source.name
    assert exported.is_file()
    assert list(output.glob("*proof_tree_final.json"))
    exported.write_text(exported.read_text() + "\nPrint Assumptions target.\n")
    result = subprocess.run(["coqc", str(exported)], cwd=output,
                            capture_output=True, text=True, timeout=60)
    assert "Closed under the global context" in result.stdout
    assert (tmp_path / "data" / "data" / "tactic_history.json").is_file()
    assert result.returncode == 0, result.stdout + result.stderr


def test_cli_rejects_a_non_positive_token_limit(cli_environment, tmp_path, monkeypatch):
    source = tmp_path / "proof.v"
    source.write_text("Lemma target : True.\nProof. Admitted.\n")
    monkeypatch.setattr(sys, "argv", ["main.py", str(source), "--config", str(cli_environment),
                                      "--max-tokens", "0"])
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
