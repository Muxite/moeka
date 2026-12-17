# moeka

**One assistant you keep talking to: it remembers what you want, hands repository work to Claude Code or Codex and media work to Wonhee, follows up, and tells you when the work is done, late or stuck.**

![moeka: one assistant that keeps your intent and briefs stronger agents](docs/media/hero.jpg)

| Measured on `main` | value |
|---|---|
| Tests collected, `pytest --collect-only`, core install (channel extras skipped) | **10,656** |
| GitHub Actions Test Suite on the README's base commit (`a6a9002`) | passing |
| Roles tested end to end | 1: the Wonhee content coworker with verified delivery |

Honest state: moeka is a self-hosted fork of [nanobot](https://github.com/HKUDS/nanobot) with an operator layer on
top. Its one tested role is the content coworker, where every image or video gets a delivery record with an
expected-by time and nothing is marked done without a delivered or failed record. The route policy runs in shadow
mode only, and the RSI (self-improvement) work is research, not a demonstrated result.

```bash
git clone https://github.com/Muxite/moeka.git && cd moeka
python -m venv .venv && . .venv/bin/activate && python -m pip install -e .
moeka webui        # then Settings > Models: pick a provider and a model
```

![One request: you, the moeka runtime and its owner controls, the workers it briefs](docs/media/diagram.svg)

| Moeka owns | The worker owns |
|---|---|
| your intent, constraints and history | repository investigation and technical planning |
| choosing whom to ask, and the conversation with you | code changes, tests, debugging |
| one durable job record per request (`/jobs`, with tokens and dollars) | a reviewable result and its technical blockers |

**Guarantees.** Unsure requests go to the worker as a question, not an invented plan. A worker's report is quoted
as a report ("Codex reports that...") with its commit or artifact, and merging or deploying stays yours. A failure
names which side broke and why, and moeka messages you on its own when work finishes or fails. The file wall has
separate read and write grants, `.env` files stay unreadable and moeka cannot rewrite its own source. `/stable`
marks a known-good version, `/revert` returns to it, and a boot guard reverts after repeated failed starts.

| Command | Does |
|---|---|
| `moeka` / `moeka -m "..."` | chat in the terminal / send one request |
| `moeka webui` | browser UI |
| `moeka gateway --background` / `moeka gateway status` | keep channels and automations running / check it |
| `bin/moeka.sh new research` | create a separate named assistant with its own memory, keys and ports |

Telegram is built in; Discord installs with `python -m pip install -e ".[discord]"`. Needs Python 3.11+, a model
provider or a local OpenAI-compatible server, and Bun for the source WebUI. Docs: [daily agents](./docs/daily-agents.md),
[operating moeka](./docs/operator.md), [Python SDK](./docs/python-sdk.md), [multiple instances](./docs/multiple-instances.md).
Product story, use cases, RSI direction and the full doc map: [ARCHITECTURE.md](ARCHITECTURE.md).

<sub>MIT. Built on nanobot; upstream attribution is kept in [LICENSE](./LICENSE) and [third-party notices](./THIRD_PARTY_NOTICES.md). The `nanobot` command remains a compatibility alias.</sub>
