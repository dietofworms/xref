from __future__ import annotations

from pathlib import Path

import pytest

from tests.scenario.harness import Scenario, new_scenario


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    # Every scenario test runs real dbt, so it belongs with the `dbt` marker.
    here = Path(__file__).parent
    for item in items:
        if here in Path(str(item.fspath)).parents:
            item.add_marker(pytest.mark.dbt)


@pytest.fixture
def scenario(tmp_path: Path) -> Scenario:
    return new_scenario(tmp_path)
