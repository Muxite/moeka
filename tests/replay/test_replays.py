"""Recorded conversations replayed through a real AgentLoop with a scripted model (spec 015).

Each fixture names the scenario it proves in its ``scenario`` field (see
``specs/015-central-plan/scenarios.md``); ``scripts/scenarios.py`` reads the same field.
"""

from __future__ import annotations

import pytest

from tests.replay.harness import check, fixture_paths, load_fixture, run_fixture


def _param(path):
    sc = load_fixture(path).get("scenario")
    marks = [pytest.mark.fr(sc)] if sc else []
    return pytest.param(path, id=path.stem, marks=marks)


def test_there_are_fixtures() -> None:
    assert len(fixture_paths()) >= 4


@pytest.mark.parametrize("path", [_param(p) for p in fixture_paths()])
async def test_replay(path, tmp_path) -> None:
    result = await run_fixture(load_fixture(path), tmp_path)
    problems = check(result)
    assert not problems, "\n".join(problems) + "\n\n" + "\n".join(
        f"{ln.at:6.2f}s {ln.who:<6} {ln.text}" for ln in result.lines
    )
