import subprocess
from textwrap import dedent

import pytest

from prover_backends.lean.pantograph import Server
from prover_backends.lean.pantograph.expr import Site
from prover_backends.lean.pantograph.message import TacticFailure
from prover_backends.lean.pantograph.server import get_version
from prover_backends.lean.pantograph.utils import get_event_loop, _get_proc_path
from tests.test_ntp4vc import CORPUS, PROJECT, SMOKE_PROOFS, imports, lean_build

pytestmark = pytest.mark.lean


@pytest.fixture
def server_factory(request):
    if not request.config.getoption("--runlean"):
        pytest.skip("need --runlean and a built Pantograph REPL")
    assert _get_proc_path().is_file(), "Run lake build repl in lean/pantograph/_native"

    def create(**kwargs):
        server = Server(options={"automaticMode": True, "printDependentMVars": True},
                        **kwargs)

        def close():
            process = server.proc
            server._close()
            if process is not None:
                get_event_loop().run_until_complete(process.wait())

        request.addfinalizer(close)
        return server

    return create


def observe(server, state):
    return server.run("goal.print", {"stateId": state.state_id})


def test_native_version(server_factory):
    server_factory()
    assert get_version() == "0.3.20"


def test_branch_identity_selected_goal_and_restore(server_factory):
    server = server_factory()
    initial = server.goal_start("∀ P : Prop, P → P ∧ P")
    introduced = server.goal_tactic(initial, "intro P hp")
    checkpoint = server.goal_tactic(introduced, "constructor")
    before = observe(server, checkpoint)
    left, right = checkpoint.goals
    assert left.target == right.target == "P"
    assert left.id != right.id
    assert [(v.name, v.t) for v in left.variables] == [("P", "Prop"), ("hp", "P")]
    solved_right = server.goal_tactic(checkpoint, "exact hp", Site(goal_id=1))
    assert solved_right.goals == [left]
    assert observe(server, checkpoint) == before
    solved_left = server.goal_tactic(checkpoint, "exact hp", Site(goal_id=0))
    assert solved_left.goals == [right]
    complete = server.goal_tactic(solved_left, "exact hp")
    assert complete.is_solved
    assert server.goal_root(complete) is not None


@pytest.mark.parametrize("tactic", [
    "exact missing_pantograph_term",
    'have extra := hp; fail "reject"',
    "sorry",
    "constructor <;> sorry",
])
def test_rejected_tactics_leave_checkpoint_usable(server_factory, tactic):
    server = server_factory()
    initial = server.goal_start("∀ P : Prop, P → P ∧ P")
    checkpoint = server.goal_tactic(initial, "intro P hp")
    before = observe(server, checkpoint)
    with pytest.raises(TacticFailure):
        server.goal_tactic(checkpoint, tactic)
    assert observe(server, checkpoint) == before
    assert server.goal_tactic(checkpoint, "exact ⟨hp, hp⟩").is_solved


def test_shared_witness_instantiation_and_restore(server_factory):
    server = server_factory()
    initial = server.goal_start("∃ n : Nat, n = 2 ∧ n + 0 = 2")
    checkpoint = server.goal_tactic(initial, "refine ⟨?n, And.intro ?left ?right⟩")
    before = observe(server, checkpoint)
    witness, left, right = checkpoint.goals
    assert left.sibling_dep == right.sibling_dep == {0}
    progressed = server.goal_tactic(checkpoint, "exact Eq.refl 2", Site(goal_id=1))
    assert len(progressed.goals) == 1
    assert progressed.goals[0].id == right.id
    assert progressed.goals[0].target != right.target
    assert observe(server, checkpoint) == before
    replayed = server.goal_tactic(checkpoint, "exact Eq.refl 2", Site(goal_id=1))
    assert replayed.goals == progressed.goals
    assert server.goal_tactic(replayed, "rfl").is_solved


@pytest.mark.parametrize("target,proof", SMOKE_PROOFS.items())
def test_ntp4vc_load_prove_and_verify_export(server_factory, lean_build, target, proof):
    lean_build(target)
    source = CORPUS / target
    original = source.read_bytes()
    content = original.decode()
    server = server_factory(imports=imports(source), project_path=str(PROJECT))
    # Pantograph receives imports at startup; distillation takes the body only.
    body = "\n".join(line for line in content.splitlines() if not line.startswith("import "))
    unit, = server.load_sorry(body, ignore_values=False)
    assert len(unit.goal_state.goals) == 1
    assert unit.goal_state.goals[0].variables
    before = observe(server, unit.goal_state)
    complete = server.goal_tactic(unit.goal_state, dedent(proof.removeprefix("by")).strip())
    assert complete.is_solved
    assert observe(server, unit.goal_state) == before

    exported = content.replace(":= sorry", ":= " + proof)
    assert server.check_track(body, body.replace(":= sorry", ":= " + proof)).succeeded
    assert not server.check_track(body, body).succeeded
    invalid = body.replace(":= sorry", ":= by exact missing_pantograph_term")
    assert not server.check_track(body, invalid).succeeded
    result = subprocess.run(["lake", "env", "lean", "--stdin"],
                            cwd=PROJECT, input=exported, text=True,
                            capture_output=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "sorry" not in result.stdout + result.stderr
    assert source.read_bytes() == original
