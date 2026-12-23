import pytest

from tests.scenarios.harness import ScenarioHarness
from tests.sync_helpers import running_bank


@pytest.fixture
def harness(seeded_db, tmp_path):
    with running_bank(tmp_path / "bank") as url:
        yield ScenarioHarness(url)
