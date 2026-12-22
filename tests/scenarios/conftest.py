import pytest

from tests.scenarios.harness import ScenarioHarness


@pytest.fixture
def harness() -> ScenarioHarness:
    return ScenarioHarness()
