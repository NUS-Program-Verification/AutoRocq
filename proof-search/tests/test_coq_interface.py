"""CoqInterface's core surface, against a real coq-lsp session on examples/example.v."""

# example.v's goal reduces on `orb`'s first argument, so `reflexivity.` alone
# would close it; going through both destruct branches exercises more of
# apply_tactic's step bookkeeping on the way to Qed.
PROOF = [
    " intros b.",
    " destruct b.",
    " simpl.",
    " reflexivity.",
    " simpl.",
    " reflexivity.",
]


def test_load_opens_the_admitted_proof(coq):
    """load() has to find the admitted proof and pop its terminator."""
    assert coq.proof is not None, "no unproven proof found"
    assert coq.get_proof_status()["has_proof"], "load() left the session outside a proof"

    steps = [step.text.strip() for step in coq.proof.steps]
    assert steps == ["Proof."], f"expected only 'Proof.' to remain, got {steps}"

    # example.v imports Utf8, so the goal comes back in notation form rather
    # than as `orb true b = true`.
    goal = coq.get_goal_str()
    assert "(true || b)%bool = true" in goal, goal
    assert coq.get_proof_status()["proof_steps"] == 1


def test_context_terms_include_the_files_own_definitions(coq):
    """get_context_terms must reflect what the file declares."""
    terms = coq.get_context_terms()
    assert terms, "context has no terms at all"
    assert "orb_true_l" in terms, "the file's own lemma is missing from the context"
    assert "reduce_eq" in terms, "the file's Ltac is missing from the context"
    assert "orb" in terms, "the imported stdlib is missing from the context"


def test_a_bad_tactic_fails_without_breaking_the_session(coq):
    """A rejected tactic must report why and leave the proof where it was."""
    steps_before = coq.get_proof_status()["proof_steps"]

    assert not coq.apply_tactic(" exact I."), "nonsense tactic reported success"
    assert coq.get_last_error(), "a failed tactic recorded no error"
    assert coq.get_proof_status()["proof_steps"] == steps_before, "failed tactic left a step behind"

    # The session must still accept a good tactic afterwards.
    assert coq.apply_tactic(" intros b."), coq.get_last_error()
    assert coq.get_proof_status()["proof_steps"] == steps_before + 1


def test_a_full_proof_runs_through_to_qed(coq):
    """Stepwise application has to close the proof."""
    for offset, tactic in enumerate(PROOF, start=1):
        assert coq.apply_tactic(tactic), f"{tactic.strip()}: {coq.get_last_error()}"
        assert coq.get_proof_status()["proof_steps"] == 1 + offset

    # Goals are exhausted, but the proof is not closed until Qed lands.
    assert "No more goals." in coq.get_goal_str(), coq.get_goal_str()

    assert coq.apply_tactic(" Qed."), coq.get_last_error()
    assert coq.proof.steps[-1].text.strip() == "Qed."
    assert not coq.proof_file.unproven_proofs, "Qed left the proof unproven"
