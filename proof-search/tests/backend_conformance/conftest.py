import pytest

from tests.backend_conformance.rocq import create_case as rocq_case
from tests.backend_conformance.lean import create_case as lean_case


@pytest.fixture(params=[pytest.param(rocq_case, id="rocq"),
                        pytest.param(lean_case, id="lean", marks=pytest.mark.lean)])
def case_factory(request, tmp_path):
    """Each registered backend runs the same contract tests."""
    if request.param is lean_case and not request.config.getoption("--runlean"):
        pytest.skip("need --runlean and a built Pantograph REPL")
    count = 0

    def create(scenario="branch"):
        nonlocal count
        directory = tmp_path / str(count)
        count += 1
        directory.mkdir()
        case = request.param(directory, scenario)
        request.addfinalizer(case.backend.close)
        assert case.backend.load(), case.backend.get_last_error()
        return case

    return create


@pytest.fixture
def case(case_factory):
    return case_factory()
