from pathlib import Path
import os
import re
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.lean


CORPUS = Path(__file__).resolve().parents[2] / "NTP4VC"
PROJECT = Path(__file__).resolve().parents[1] / "lean-project"
MANIFEST = CORPUS / "test_set.lean.txt.lst"
if not MANIFEST.is_file():
    # Modules that import these fixtures are skipped too; Rocq tests still run.
    pytest.skip("Initialize the corpus with: git submodule update --init NTP4VC",
                allow_module_level=True)
TARGETS = MANIFEST.read_text().splitlines()


def module_path(module):
    root = CORPUS / "generation" / "lean" if module.startswith("Why3.") else CORPUS / "data" / "why3"
    return root / (module.replace(".", "/") + ".lean")


def imports(source):
    return re.findall(r"^import (\S+)", source.read_text(), re.MULTILINE)


def test_corpus_contains_all_targets_and_their_transitive_imports():
    assert len(TARGETS) == len(set(TARGETS)) == 600
    pending = [CORPUS / target for target in TARGETS]
    visited = set()
    while pending:
        source = pending.pop()
        if source in visited:
            continue
        assert source.is_file(), f"Missing Lean source: {source}"
        visited.add(source)
        pending.extend(module_path(module) for module in imports(source)
                       if module != "Mathlib")
    assert len(visited) == 871


@pytest.mark.parametrize("target", TARGETS)
def test_target_has_one_unfinished_theorem(target):
    content = (CORPUS / target).read_text()
    assert len(re.findall(r"^theorem \S+", content, re.MULTILINE)) == 1
    assert content.count(":= sorry") == 1


@pytest.fixture(scope="session")
def lean_build(request):
    if not request.config.getoption("--runlean"):
        pytest.skip("need --runlean and the NTP4VC Lake dependencies")
    assert shutil.which("lake"), "Install Lean 4.35.0 and put lake on PATH"
    environment = os.environ.copy()
    environment.setdefault("LEAN_NUM_THREADS", "2")

    def build(*targets):
        modules = [Path(target).relative_to("data/why3").with_suffix("").as_posix()
                   for target in targets]
        result = subprocess.run(
            ["lake", "build", *["+" + module.replace("/", ".") + ":olean"
                                for module in modules]],
            cwd=PROJECT, env=environment, capture_output=True, text=True, timeout=300,
        )
        # Each transient setup file repeats Mathlib's full import graph.
        for setup in (PROJECT / ".lake" / "build" / "ir").rglob("*.setup.json"):
            setup.unlink()
        assert result.returncode == 0, result.stdout + result.stderr

    return build


# Bound parallel compilation while sharing Lake's dependency traversal.
@pytest.mark.parametrize("targets", [TARGETS[i:i + 8] for i in range(0, len(TARGETS), 8)],
                         ids=[f"targets-{i + 1}-{i + 8}" for i in range(0, len(TARGETS), 8)])
def test_targets_elaborate_with_native_lean(lean_build, targets):
    # The benchmark deliberately leaves the target proof as sorry.
    lean_build(*targets)


SMOKE_PROOFS = {
    "data/why3/pearl/word_common_factor_vcg/lean/word_common_factor_Top_powerqtvc.lean":
        "by omega",
    "data/why3/pearl/sf_vcg/lean/sf_HoareLogic_reduce_to_zeroqtvc.lean":
        "by\n  constructor\n  · exact fact0\n  · intro x1 hx\n    split <;> omega",
    "data/why3/frama_c/standard_algorithms/max_element/max_element_Why3_ide_vcg/lean/"
    "max_element_Why3_ide_VCmax_element_post_result_goal2.lean":
        "by exact fact3.1",
}


@pytest.mark.parametrize("target,proof", SMOKE_PROOFS.items())
def test_native_verifier_distinguishes_unfinished_invalid_and_complete_proofs(
        lean_build, target, proof):
    lean_build(target)
    source = (CORPUS / target).read_text()
    namespace = re.search(r"^namespace (\S+)", source, re.MULTILINE)[1]
    theorem = re.search(r"^theorem (\S+)", source, re.MULTILINE)[1]
    query = f"\n#print axioms {namespace}.{theorem}\n"

    def verify(content):
        return subprocess.run(
            ["lake", "env", "lean", "--stdin"], cwd=PROJECT,
            input=content + query, capture_output=True, text=True, timeout=60,
        )

    unfinished = verify(source)
    assert unfinished.returncode == 0, unfinished.stdout + unfinished.stderr
    assert "sorryAx" in unfinished.stdout
    invalid = verify(source.replace(":= sorry", ":= by exact missing_ntp4vc_proof"))
    assert invalid.returncode != 0
    complete = verify(source.replace(":= sorry", ":= " + proof))
    assert complete.returncode == 0, complete.stdout + complete.stderr
    assert f"{namespace}.{theorem}" in complete.stdout
    assert "sorryAx" not in complete.stdout + complete.stderr
