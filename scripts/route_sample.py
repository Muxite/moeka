#!/usr/bin/env python3
"""Send a few tiny real calls through moeka's own provider stack into a separate ledger.

Usage: python scripts/route_sample.py [preset ...]   (default: haiku groq)
Calls go through the same providers, retry code and ledger observer the service uses, but the
usage rows land in ~/.nanobot/probes/route-sample/llm_usage.sqlite3, not the live ledger.
Replay them with: python scripts/route_replay.py --db <that file> --days 1
A deliberately wrong key adds failed-call rows (auth errors) so the replay has failures too.
"""
from __future__ import annotations

import asyncio
import dataclasses
import sys
from pathlib import Path

from nanobot.config.loader import load_config, resolve_config_env_vars
from nanobot.kernel.env import Paths
from nanobot.kernel.legacy import LegacyEnvironment
from nanobot.providers.factory import build_provider_snapshot

OUT = Path.home() / ".nanobot" / "probes" / "route-sample"
PROMPTS = ["Reply with exactly the single word: OK"] * 3 + [
    'Return only this JSON object with n set to 7, no prose: {"n": 0}',
]


async def run(name: str, config, env, bad_key: bool = False) -> None:
    if bad_key:
        config = config.model_copy(deep=True)
        slot = config.model_presets[name].provider
        getattr(config.providers, slot).api_key = "invalid-key-for-failure-sample"
    snap = build_provider_snapshot(config, preset_name=name, env=env)
    prompts = PROMPTS[:2] if bad_key else PROMPTS
    for text in prompts:
        r = await snap.provider.chat_with_retry(
            messages=[{"role": "user", "content": text}],
            model=snap.model,
            max_tokens=512,
        )
        tag = "bad-key " if bad_key else ""
        print(f"{tag}{name}: {r.finish_reason} {(r.content or '')[:40]!r} {r.error_kind or ''}")


async def main(names: list[str]) -> None:
    config = resolve_config_env_vars(load_config())
    OUT.mkdir(parents=True, exist_ok=True)
    env = LegacyEnvironment.from_config(config)
    env = dataclasses.replace(env, paths=Paths(
        work_dir=env.paths.work_dir, state_dir=env.paths.state_dir, overlap_ok=True,
        data_dir_override=OUT,
    ))
    for name in names:
        await run(name, config, env)
    await run(names[-1], config, env, bad_key=True)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:] or ["haiku", "groq"]))
