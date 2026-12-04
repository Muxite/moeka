# Moeka sentinel

A dumb, always-on watchdog. It probes a fixed list of health checks and, when its own probes
confirm an outage that normal restarts did not fix, starts **one** medic process (a Claude
Code session the owner configures). It has no model, no tools and no chat channels, and it
imports only the Python standard library, so it runs even when Moeka's own environment is
broken.

- **Input:** a Unix socket in a 0700 directory; the caller's uid must match. Three verbs:
  `status`, `checkin <heartbeat>`, `probe_now`. None of them starts the medic or passes text
  to it.
- **Probes:** `http` (status code only, no redirects, body never read), `systemd_user`,
  `docker`, `heartbeat`. Results are reduced to closed values before anything is written.
- **Medic:** starts after `fail_after` failed rounds of a critical check, at most one at a
  time, with a cooldown and a daily cap kept on disk. Off (`would_spawn` in the log) until
  `[medic].enabled = true`.
- **Owner alerts:** `notify_telegram.py` sends medic started, recovered, still down and gave up
  to the owner through Moeka's bot. Send only; it never reads updates.
- **Config:** TOML, must be owned by the user and not writable by group or others.

```bash
python3 -I sentinel/sentinel.py --config ~/.config/moeka-sentinel/sentinel.toml check
python3 -I sentinel/sentinel.py --config ... run
python3 -I sentinel/sentinel.py --config ... ctl status
uvx pytest -q --confcutdir=sentinel sentinel/
```

The deployment (checks, medic prompt, runbook, systemd unit) and the threat model live in
the private automax repo: `docs/SENTINEL.md` and `deploy/sentinel/`.
