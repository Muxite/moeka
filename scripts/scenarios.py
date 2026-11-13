#!/usr/bin/env python3
"""Print the owner-approved scenarios with the tests that prove them and their result.

Usage:
    python scripts/scenarios.py            # table: scenario, title, tests, pass/fail
    python scripts/scenarios.py --no-run   # table without running the tests

Scenarios are read from specs/015-central-plan/scenarios.md; tests are found by scanning
tests/ for ``@pytest.mark.fr("SC-0xx")``. Stdlib only, so the scan itself never imports moeka.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCENARIOS = REPO / "specs" / "015-central-plan" / "scenarios.md"
_HEADING = re.compile(r"^\*\*(SC-\d{3}) (.+?)\*\*\s*$", re.MULTILINE)


def scenario_titles() -> dict[str, str]:
    return {m.group(1): m.group(2) for m in _HEADING.finditer(SCENARIOS.read_text(encoding="utf-8"))}


def scenario_ids() -> list[str]:
    return sorted(scenario_titles())


def _fr_ids(node: ast.AST) -> list[str]:
    ids: list[str] = []
    for dec in getattr(node, "decorator_list", []):
        call = dec if isinstance(dec, ast.Call) else None
        if call is None or not isinstance(call.func, ast.Attribute) or call.func.attr != "fr":
            continue
        ids += [a.value for a in call.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
    return ids


def tagged_tests() -> dict[str, list[str]]:
    """Map scenario id -> pytest node ids (``path::name``) tagged with it."""
    found: dict[str, list[str]] = {}
    for path in sorted((REPO / "tests").rglob("test_*.py")):
        rel = path.relative_to(REPO)
        if "heldout" in rel.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for sid in _fr_ids(node):
                    found.setdefault(sid, []).append(f"{rel.as_posix()}::{node.name}")
    for fx in sorted((REPO / "tests" / "replay" / "fixtures").glob("*.json")):
        sid = json.loads(fx.read_text(encoding="utf-8")).get("scenario")
        if sid:
            found.setdefault(sid, []).append(f"tests/replay/test_replays.py::test_replay[{fx.stem}]")
    return found


def _run(node_ids: list[str]) -> dict[str, str]:
    """Run the tests once and return node id -> passed|failed|skipped."""
    cmd = [sys.executable, "-m", "pytest", "-q", "-rA", "--no-header", "-p", "no:cacheprovider", *node_ids]
    out = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True).stdout
    result: dict[str, str] = {}
    for line in out.splitlines():
        m = re.match(r"^(PASSED|FAILED|SKIPPED|ERROR)\s+(\S+)", line)
        if m:
            result[m.group(2)] = {"PASSED": "passed", "SKIPPED": "skipped"}.get(m.group(1), "failed")
    return result


def main(argv: list[str]) -> int:
    run = "--no-run" not in argv
    titles, tags = scenario_titles(), tagged_tests()
    results = _run(sorted({t for ts in tags.values() for t in ts})) if run and tags else {}
    bad = 0
    print(f"{'ID':<7} {'STATUS':<8} SCENARIO")
    for sid in sorted(titles):
        tests = tags.get(sid, [])
        if not tests:
            status = "NO TEST"
        elif not run:
            status = f"{len(tests)} test"
        else:
            states = [results.get(t, "failed") for t in tests]
            status = "FAIL" if "failed" in states else ("skipped" if all(s == "skipped" for s in states) else "pass")
        bad += status in {"NO TEST", "FAIL"}
        print(f"{sid:<7} {status:<8} {titles[sid]}")
        for t in tests:
            print(f"{'':<16}{results.get(t, '-'):<8} {t}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
