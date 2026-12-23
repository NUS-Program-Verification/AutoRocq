from types import SimpleNamespace

import pytest

from agent.context_manager import CoqChatSession, ContextManager
from agent.proof_controller import ProofController
from tests.test_utils import create_coq_interface


@pytest.fixture
def live(tmp_path):
    """A controller on a one-lemma file whose model actions come from a script."""
    source = tmp_path / "settings.v"
    source.write_text("Theorem settings : True /\\ True.\nProof.\nAdmitted.\n")
    interface = create_coq_interface(str(source))
    context = ContextManager(interface, history_file=str(tmp_path / "history.json"),
                             enable_history_context=False, enable_context_search=False)

    def run(actions, **controller_options):
        controller = ProofController(interface, context, enable_recording=False,
                                     output_dir=str(tmp_path), **controller_options)
        assert controller._init_proof_session("settings")
        script, prompts = iter(actions), []

        def get_action(prompt, **kwargs):
            prompts.append(prompt)
            return {"type": "tactic", "content": next(script)}, "call"

        context.get_action = get_action
        return controller, controller.step_generator(), prompts

    yield interface, run
    interface.close()


@pytest.mark.parametrize("feedback", [True, False])
def test_error_feedback_switch_controls_what_the_model_sees(live, feedback):
    interface, run = live
    _, steps, prompts = run(["exact no_such_lemma_xyz.", "split."], enable_error_feedback=feedback)
    assert next(steps)["success"] is False
    next(steps)
    assert "Tactic application failed" in prompts[1]
    assert ("no_such_lemma_xyz" in prompts[1]) is feedback


def test_locate_sent_as_a_tactic_is_run_as_a_query(live):
    interface, run = live
    _, steps, prompts = run(["Locate nat.", "split."])
    assert next(steps)["tactic"] == "split."
    assert "Please call the 'query' tool instead" in prompts[1]
    assert [step.text.strip() for step in interface.proof.steps[1:]] == ["split."]


def test_finished_proof_history_keeps_who_applied_each_tactic():
    controller = ProofController.__new__(ProofController)
    controller.current_theorem_name = "t"
    sources = []
    controller.context_manager = SimpleNamespace(tactic_history=SimpleNamespace(
        add_successful_tactic=lambda **entry: sources.append(entry["source"])))
    step = {"tactic": "split.", "goals_before": "True /\\ True", "goals_after": "True",
            "hypotheses_before": "", "hypotheses_after": "", "step_number": 1}
    controller._record_successful_proof([{**step, "source": "user"}, step])
    assert sources == ["user", "agent"]


def test_llm_call_uses_the_configured_timeout(monkeypatch):
    import litellm

    session = CoqChatSession(model="openai/test-model", timeout=123)
    calls = []

    def completion(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("offline")

    monkeypatch.setattr(litellm, "completion", completion)
    assert session.send_message("hello")["error"] == "offline"
    assert calls[0]["timeout"] == 123
