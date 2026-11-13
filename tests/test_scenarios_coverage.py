"""Every owner-approved scenario has a test, and every scenario tag names a real scenario.

Scenarios live in ``specs/015-central-plan/scenarios.md`` (ids ``SC-001``...). Tests prove them with
``@pytest.mark.fr("SC-0xx")``. ``scripts/scenarios.py`` prints the same mapping as a table.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import scenarios  # noqa: E402


def test_scenarios_file_has_ids() -> None:
    assert len(scenarios.scenario_ids()) >= 10


def test_every_scenario_has_at_least_one_test() -> None:
    tags = scenarios.tagged_tests()
    untested = sorted(set(scenarios.scenario_ids()) - set(tags))
    assert not untested, f"scenarios with no @pytest.mark.fr test: {untested}"


def test_every_scenario_tag_names_a_real_scenario() -> None:
    known = set(scenarios.scenario_ids())
    unknown = sorted(
        {i for i in scenarios.tagged_tests() if i.startswith("SC-")} - known
    )
    assert not unknown, f"tests tagged with scenario ids that are not in scenarios.md: {unknown}"
