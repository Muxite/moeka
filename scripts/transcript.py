#!/usr/bin/env python3
"""Print the conversation a replay fixture produces, with timings and the final job record.

Usage:
    python scripts/transcript.py oct26_policy_wall        # a fixture in tests/replay/fixtures
    python scripts/transcript.py path/to/fixture.json
    python scripts/transcript.py --all

Runs the real agent loop with a scripted model inside a throwaway HOME and workspace; it never
touches ~/.nanobot. Agents attach this output to their reports so the owner reads a conversation
instead of a claim.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _bind_repo_tests_package() -> None:
    """``tests`` is a namespace package; a site-packages ``tests`` (linkpreview, via the WhatsApp
    channel's neonize) would shadow it. Same fix as the root conftest."""
    import importlib.machinery
    import importlib.util

    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    spec = importlib.machinery.ModuleSpec("tests", None, is_package=True)
    spec.submodule_search_locations = [str(REPO / "tests")]
    sys.modules["tests"] = importlib.util.module_from_spec(spec)


_bind_repo_tests_package()


def _isolate(root: Path) -> None:
    """Throwaway HOME and session dirs, mirroring the root conftest's isolation."""
    home = root / "home"
    home.mkdir(parents=True)
    os.environ["HOME"] = str(home)
    os.environ.pop("MOEKA_WORKSPACE", None)
    os.environ.pop("NANOBOT_HOME", None)
    sys.path.insert(0, str(REPO))
    from nanobot.kernel import legacy

    runtime = root / "runtime"
    runtime.mkdir()
    legacy.legacy_runtime_subdir = lambda name: (runtime / name).mkdir(parents=True, exist_ok=True) or runtime / name  # type: ignore[assignment]  # noqa: E501
    legacy.legacy_sessions_dir = lambda: runtime / "legacy-sessions"  # type: ignore[assignment]


def _print(result) -> None:
    fx = result.fixture
    print(f"== {fx['name']}  ({fx.get('scenario', 'no scenario')})")
    if fx.get("about"):
        print(f"   {fx['about']}")
    for ln in result.lines:
        body = ln.text.replace("\n", "\n" + " " * 16)
        print(f"{ln.at:6.2f}s  {ln.who:<6}  {body}")
    if result.job is not None:
        print(f"-- job {result.job.id}: {result.job.state.value}")
        for ev in result.history:
            side = getattr(ev.side, "value", ev.side) or ""
            print(f"   {ev.state.value:<16} {side:<8} {ev.cause or ''}")
    from tests.replay.harness import check

    problems = check(result)
    print("-- expectations: " + ("all met" if not problems else "NOT MET"))
    for p in problems:
        print(f"   {p}")


async def _main(args: list[str]) -> int:
    root = Path(tempfile.mkdtemp(prefix="moeka-transcript-"))
    _isolate(root)
    from loguru import logger

    logger.remove()
    from tests.replay.harness import check, fixture_paths, load_fixture, run_fixture

    paths = fixture_paths() if "--all" in args else [Path(a) for a in args if not a.startswith("-")]
    if not paths:
        print(__doc__)
        return 2
    bad = 0
    for i, p in enumerate(paths):
        result = await run_fixture(load_fixture(p), root / f"run{i}")
        _print(result)
        print()
        bad += bool(check(result))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main(sys.argv[1:])))
