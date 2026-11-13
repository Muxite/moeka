# 016 Delegator: moeka as the owner's delegator, with a ledger, advisors and isolated delegates

Status: DESIGN for owner review (2026-11-13). Nothing here is built. It extends
[015](../015-central-plan/spec.md) and answers to [owner intent](../../docs/owner-intent.md).

## 1. Intent (the owner's words, condensed; this section outranks everything below)

- Moeka is the ultimate delegator. It may not be smart. It has access to very smart advisors and calls them
  when it judges it worth it.
- The owner tells moeka which subscriptions it may use and what plan each is on. Answers come from those
  subscriptions, so far fewer tokens go through OpenRouter.
- The owner authenticates a Codex (or Claude) session once. Moeka injects that auth automatically later.
- Moeka defaults to `gpt-oss:20b`.
- Moeka has top-tier memory, tracks tasks very well, and stays very flexible. Its own tools stay capable.
- Setup is simpler. Moeka is containerized where possible and changes the host as little as possible.
- A **delegate**: an agent that sits in a Discord server with a few trusted people, takes questions, does bounded
  sandboxed work, and has good memory, retrieval and search. It is isolated from the main agent. Data moves
  between them in a solid, deliberate way.
- User intent must be preserved: what the owner asked for is carried verbatim to whoever does the work, and
  results are checked against it.

Anti-goals (a failure even if it works):
- Moeka constrained so it stops being useful.
- Token extraction or auth handling that puts the owner's accounts at risk.
- A delegate that can read the owner's files, memory, keys or sessions.
- A host that has to be hand-modified in ten places before moeka runs.

## 2. Evidence

From the code (read 2026-11-13, line cites are in the exploration notes in the session, not repeated here):
- `gpt-oss:20b` is already a built-in `gpu` preset on a local Ollama endpoint, with 16K context and 2048 max
  tokens. The live config has `modelRouting.mode = "auto"`, which always starts on `luna`. No schema change is
  needed to switch; the limits are too small for agent work.
- Worker usage data is mostly discarded. Claude's 5-hour and 7-day utilization arrives in every
  `rate_limit_event` and is not stored. Codex emits no rate-limit event. `llm_usage` already has
  `saved_tokens_*` and `saved_cost_usd` columns that nothing writes.
- Memory is one workspace-wide pool with no speaker or trust labels. `USER.md` is single-user by design. Session
  search is substring-only. `explicit.jsonl` search is lexical only. Vec/hybrid retrieval exists but is opt-in
  and not exposed to the model as a search tool.
- Tasks live in four unconnected places: a per-session goal (one per session, owner-created only), cron jobs,
  free-text `HEARTBEAT.md`, and the job store (one record per owner request). None share an id.
- Setup: the paste-a-key harness is designed but not built. Today it is clone, `bootstrap.sh`, a key file, a
  menu, then systemd, with no check that the model answers. The shipped container image has no bwrap (the seeded
  config requires it), no git (`/stable`, `/revert` and the boot guard cannot work) and no `claude`/`codex`.
- Peers are symmetric, free-text, authenticated and durable. Inbound peer text runs under the receiver's whole
  tool set as a user message. Discord sessions are per channel, shared by every sender, with no per-user
  permissions. Instances on one UID are not isolated: `exec` reaches the other instance's files.

From research (secondary sources unless stated; verify before relying on them):
- Anthropic: several write-ups say subscription OAuth tokens are restricted to Anthropic's own products and that
  extracting them for other tools is not allowed; running the unmodified `claude` binary on your own subscription
  is described as fine, and `claude setup-token` as a documented one-year token for your own scripts. I did not
  reach Anthropic's terms text. [overview](https://news.creeta.com/en/claude-code-oauth-block-2026-third-party-tools/),
  [server guide](https://autonomee.ai/blog/claude-code-server-vps-authentication-guide/)
- Codex: `codex login --device-auth` works headless (it must be enabled in the account or workspace settings),
  and `~/.codex/auth.json` can be copied between machines; treat it as a password. OpenAI's own docs:
  [Authentication](https://developers.openai.com/codex/auth). Usage is a 5-hour window plus weekly caps and the
  numbers differ between sources; read them from the account, not from a table.
  [limits overview](https://developers.openai.com/codex/pricing)
- `gpt-oss:20b`: OpenAI's model card gives Tau-Bench Retail 35 / 47 / 55 at low / medium / high reasoning
  ([card](https://arxiv.org/pdf/2508.10925)). One small independent test of local models had it pass 43 of 45
  tool-using runs and also answer one task with a bare refusal
  ([test](https://larsensoren.com/writing/local-agent-bench/)). No credible BFCL result was found. It is usable
  as a router and relationship brain; its reliability on moeka's own tools is unmeasured.
- Memory systems: Zep reports about 71% on LongMemEval versus 49% for an older Mem0; Mem0 later claims 93%.
  All vendor-reported, with differing answer models and judges
  ([comparison](https://medium.com/@wasowski.jarek/i-compared-5-ai-agent-memory-systems-across-6-dimensions-none-wins-6a658335ed0a)).
  Bi-temporal facts help most on temporal and multi-session questions. Conclusion: do not pick a memory system on
  published numbers; measure on moeka's own conversations.
- Shared-chat agents: OpenClaw's own docs say it is not a boundary between mutually hostile users, and that chat
  content is a prompt-injection path ([docs](https://docs.openclaw.ai/gateway/security)). Security write-ups
  recommend enforcement outside the model and human approval for tool, skill and prompt changes.

Not claimed: any ToS conclusion; that gpt-oss:20b is good enough as the only brain; any memory benchmark ranking.

## 3. Design decisions, with the alternatives that lost

### 3.1 Delegation and authentication: drive the official CLIs from owner-authenticated login directories

Alternatives:
- **A. Extract subscription OAuth tokens and call the vendor API from moeka.** Gives moeka full control of
  prompts and caching. Loses: Anthropic restricts this (per sources), tokens in moeka's reach become a
  prompt-injection target, and it breaks whenever a vendor changes its client checks.
- **B. Drive the official `claude` / `codex` binaries; the vendor's own client holds and refreshes its own
  login.** This is what spec 015 already built. Loses nothing the owner asked for.
- **C. Pay-per-token API keys per vendor.** Predictable and clearly allowed; defeats the goal of using
  subscriptions. Kept as an owner-chosen option per advisor, never an automatic fallback.

**Chosen: B**, with auth made a first-class, guided flow:
- `moeka login <backend>` (also a chat command and a WebUI button) runs the vendor's own login inside the
  worker environment with `CODEX_HOME` / `CLAUDE_CONFIG_DIR` pointing at a moeka-owned directory (mode 0700).
  For Codex it uses `--device-auth` and relays the link and code to the owner in chat. The owner approves in
  their own browser.
- The login directory lives in the persistent state volume and is mounted only into worker processes. It is on
  the exec-sandbox mask list, so the main agent's tools cannot read it. Moeka never parses or copies tokens, so
  "inject auth automatically later" means: next worker start already finds a logged-in directory.
- If the owner chooses it, a long-lived Claude `setup-token` is stored in the same masked area and passed as an
  environment variable to the official binary only. Off by default, labelled as the owner's risk.
- Preflight on every start: a cheap "is this login still valid" probe. A lapsed login produces a message to the
  owner ("Codex needs you to log in again"), not a failed job.

### 3.2 Advisors and the subscription ledger

Generalize the worker adapter into an **advisor roster**. The owner declares each advisor once:
backend, plan (for example Claude Max 5x, ChatGPT Plus), whether it may be used for coding, research or review,
and a monthly cost ceiling if API-billed.

- **Headroom is measured by code.** Persist what already arrives (Claude's 5-hour and 7-day utilization). For
  Codex, which reports nothing, count runs and tokens against the declared plan and label the number
  "estimated". Windows reset on their own; the ledger stores the observed reset time when the vendor gives one.
- **"Worth calling" is a recorded decision.** The brain proposes an advisor and a reason; code checks headroom,
  concurrency and the owner's per-advisor rules; the call, the reason and the outcome go on the job record. A
  call that is refused names the advisor and the cause. There is no fallback to another advisor (015 rule).
- **Savings are counted honestly.** Write `saved_*` rows only as estimates priced against the preset the call
  displaced, labelled `estimated`. The dashboard shows subscription calls and OpenRouter spend side by side,
  not a made-up total.
- **Intent travels.** Every advisor brief is built from the task's verbatim owner text plus constraints, never
  from a paraphrase (see 3.5).

### 3.3 The brain: `gpt-oss:20b` local, with measured limits

- Make `gpu` the default preset with usable limits (context 64K or what the GPU allows, max tokens 8K),
  `luna` remains the automatic fallback exactly as today.
- Do not trust it blindly: the dev-loop replay fixtures and scenarios are the measuring stick. Add a "brain
  eval" run (`scripts/brain_eval.py`) that plays every replay fixture and a set of delegation prompts against
  a chosen model and prints pass/fail per scenario. The default switch ships with its first report attached.
- Where it fails (refusals, malformed tool calls), the fix is in moeka (stricter tool schemas, a retry on
  refusal-to-act, escalation to an advisor), not a bigger default model.

### 3.4 Deployment: one container, the container is the sandbox

Alternatives:
- **A. Host-native (today).** Most capable (git checkout, `/revert`, bwrap, tmux), most host changes (venv,
  uv, systemd unit, linger, a repo at a fixed path).
- **B. One container for everything, workers inside it, host mounts only chosen projects.**
- **C. Control container plus sibling containers per worker via the Docker socket.** Gives per-job isolation.
  Loses: the socket is root on the host, which is the opposite of the goal.
- **D. Rootless podman or a VM.** Better isolation; fewer people have it.

**Chosen: B for the default, A kept as the "development mode"**:
- One image: gateway, brain client, memory, job store, notifier, WebUI, plus pinned `claude` and `codex` CLIs
  and git. Workers run in the same container as child processes. The container boundary replaces bwrap; the
  owner decides what the container can see by choosing mounts (each project folder at the same path, read-write
  or read-only). Inside the container the exec and worker sandbox default to off with the mounts as the wall.
- Host changes shrink to: Docker, one compose file, one state volume, the project mounts the owner picks, and
  (only for the local brain) the NVIDIA container toolkit or an Ollama they already run. No systemd, venv,
  uv or linger. `restart: unless-stopped` is the supervisor.
- Rollback becomes image-based: `/stable` records the running image digest, `/revert` and the guard re-run the
  last stable digest through a tiny host helper (one shell script the setup installs, or a compose profile).
  Moeka editing its own source stays a host-mode workflow done by workers on a checkout, then a new image.
- First run is a wizard (in the WebUI and as chat): LLM brain (local Ollama, or an OpenRouter key), channels
  (paste a Telegram token), advisors (pick subscriptions, plan, log in), project folders. It ends with a real
  model reply and a real worker "hello" check, then prints what it changed (nothing outside the volume and
  the compose file).
- Known gap to verify first: a `claude`/`codex` login inside a container, plus Codex's device-code flow when
  the account has not enabled it. The fallback is the browser-callback flow forwarded through the WebUI.

### 3.5 Memory and tasks: one ledger, owned by moeka, measured on its own data

Alternatives for memory:
- **A. Keep files plus Dream, add retrieval tools.** Cheapest, keeps today's failure modes (no provenance, no
  contradiction handling, blended speakers).
- **B. Adopt Mem0, Zep/Graphiti or Letta.** Fast start; vendor numbers conflict and none carry moeka's task,
  principal or intent semantics. Another service to run, which fights the "fewer host changes" goal.
- **C. Typed, temporal records in moeka's own SQLite, hybrid retrieval, Dream as a verifying consolidator.**

**Chosen: C.**
- **Memory records**: type (fact, preference, decision, constraint, episode, strategy), text, source message
  ids, speaker principal, confidence, `valid_from`, `valid_to`, `supersedes`, visibility scope. FTS5 plus
  vectors (already in `vec_store`) with fusion; a model-facing `recall` tool that returns records with
  provenance. `MEMORY.md` and `USER.md` become rendered views for the prompt, so nothing in the prompt path
  breaks. Dream verifies a proposed change against source records before writing it and flags contradictions
  for the owner instead of merging them.
- **Tasks**: one `tasks` table that outlives sessions: id, title, `intent_verbatim`, constraints, status
  (open, waiting_on, blocked, done, dropped), `waiting_on` (person, advisor or job), due, priority, parent,
  `next_check`, links to jobs and memory records, source message. Today's pieces become views over it: the
  session goal is the task active in this chat, cron jobs are `next_check` triggers, `HEARTBEAT.md` is the
  rendered open list, job-store records are execution attempts attached to a task. The brain may create and
  update tasks on its own and every change records who did it and why.
- **Intent check**: when an advisor reports back, moeka shows the owner the report next to `intent_verbatim`
  and flags a mismatch as a question, never as a silent "done" (015 rule: reports are not proof).
- Both are measured: a memory eval over moeka's own history (questions with known answers, including temporal
  and contradiction cases) and task-resurfacing scenarios, each run against the replay harness.

### 3.6 The delegate: a separate container with its own memory, one-way-by-default handoff

Alternatives:
- **A. A restricted mode of the main instance** (`tools_deny`, an allowlist of Discord users). Loses: same
  process, same memory pool, same UID, and `exec` bypasses every file-tool wall; one channel session blends
  every speaker. Prompt injection from chat would reach the owner's state.
- **B. A second instance on the same host and UID.** Separate state, but not a boundary.
- **C. An embedded kernel agent with an attenuated principal inside the main process.** Cheap; shares the
  process and memory space, so a bug is a breach.
- **D. A separate container, own Discord bot token, own state volume, no owner secrets, network limited to its
  model endpoint and Discord.**

**Chosen: D.**
- The delegate is the same codebase started with a `delegate` profile: tool allowlist (recall, search,
  retrieval, web fetch if the owner enables it, a scratch directory), no exec, no session tools, no goal or
  peer-send tools, no advisors by default. Its brain is its own cheap model with its own budget cap
  (`SharedCapBudget` budget id) and per-user rate limits.
- Memory: its own store, with a speaker principal and provenance on every record, per-user sessions inside the
  channel, and retrieval across the channel's shared documents (presentations, notes, decisions). This is the
  "good memory, retrieval and search" the owner wants, and it is the place the memory work in 3.5 pays off first.
- **Handoff is typed and audited**, replacing free-text peer work:
  - Envelope: kind (`question`, `publish`, `request`, `result`), id, provenance (who, which channel,
    which messages), sensitivity label, TTL, size cap, optional attachments by reference.
  - Per-peer direction and allowed kinds. Delegate to main is `request` and `result` only. A `request` lands in
    main's inbox as a **task proposal** for the owner to accept; it is never run as a user message. Main to
    delegate is `publish` only: the owner (or a declassification rule) marks a document as shareable, and it
    appears in a delegate-readable scope. Nothing flows by default.
  - Every transfer is a job-store event with the policy decision that allowed it, so "what did the delegate
    ever receive from me" is a query.
  - Content from the delegate is quoted data in the main agent's context, never instructions.
- Discord: per-user principal and permission tiers (owner, trusted, guest), mention gating on by default, a
  report to the owner when the delegate refuses or is probed. Meetings and presentations become `publish`
  documents the delegate ingests, which is the "AI employee in the room" the owner described.

### 3.7 Main agent stays capable

Nothing above removes a tool from the main agent. New power is added (advisors, ledger, recall) and the walls
move to where the delegate lives. The main container's walls are its mounts and the 015 floor.

## 4. Whole picture

```mermaid
flowchart LR
    Owner["Owner<br/>Telegram · WebUI · CLI"] <--> Brain["MOEKA brain<br/>gpt-oss:20b local<br/>luna as fallback"]
    Brain <--> Ledger["Ledger<br/>tasks · memory records<br/>job events · usage"]
    Brain --> Roster["Advisor roster<br/>plan · headroom · rules"]
    Roster --> Claude["claude CLI<br/>owner login dir"]
    Roster --> Codex["codex CLI<br/>owner login dir"]
    Claude --> Projects["Mounted projects"]
    Codex --> Projects
    Brain <-->|"typed handoff<br/>one-way by default"| Gate["Handoff gate<br/>envelope · audit · approval"]
    Gate <--> Delegate["DELEGATE container<br/>own bot token · own memory<br/>recall + search only"]
    Delegate <--> Discord["Discord server<br/>trusted people"]
```

## 5. Build order, each step shippable and measured

0. **Brain default.** `gpu` preset with real limits, `brain_eval` over the replay fixtures, report attached.
   Exit: eval report exists; owner approves the default.
1. **Advisor roster and ledger.** Persist subscription utilization, declared plans, headroom preflight,
   `moeka login`, login-lapse messages, honest savings rows. Exit: a Codex and a Claude job run from a logged-in
   directory the main agent cannot read; a refused job names the advisor and cause.
2. **Task ledger.** `tasks` table, views replacing goal/heartbeat/cron representations, `/tasks`, intent check on
   reports. Exit: a task survives a restart and three sessions and resurfaces on its own.
3. **Memory records and recall.** Typed temporal records, `recall` tool, Dream with verification, own memory
   eval. Exit: eval beats today's lexical baseline on temporal and contradiction questions.
4. **Container-first setup.** Image with CLIs and git, wizard, image-based `/stable` and `/revert`, mounts model.
   Exit: a fresh machine with Docker reaches a real reply and a real worker hello in under ten minutes, touching
   nothing outside the volume and compose file.
5. **Delegate.** Profile, handoff gate and envelope, per-user principals, Discord tiers, delegate memory.
   Exit: the delegate cannot read any owner path, secret or session (tested from inside it), a `request`
   becomes a proposal and never runs, and every transfer is queryable.

Steps 1 and 2 first: they deliver the delegator promise and everything later depends on the ledger.

## 6. Candidate scenarios (owner approves wording; ids continue 015)

- **SC-020** Given I declared Codex on a Plus plan and it is near its limit, when I ask for coding work, moeka
  says so and asks me whether to wait, use Claude, or pay by API, and does none of them on its own.
- **SC-021** Given I logged in to Codex once, when moeka restarts, the next Codex job runs without asking me to
  log in again; and when the login lapses I get a message, not a failed job.
- **SC-022** Given moeka decides an advisor is worth calling, the job record shows the advisor, the reason and
  the headroom it saw.
- **SC-023** Given I told moeka something three weeks ago and later corrected it, when I ask about it, moeka
  gives the corrected version and can show both.
- **SC-024** Given I asked for X with constraints, when an advisor reports back, moeka shows my words next to
  the report and says if the report does not match.
- **SC-025** Given a task is waiting on someone, moeka brings it up on its own when `next_check` passes.
- **SC-026** Given a guest in the Discord server asks the delegate to run a command or show my files, it
  refuses, and I am told.
- **SC-027** Given the delegate wants something done by main, it arrives as a proposal I accept or reject, and
  never executes.
- **SC-028** Given I publish a document to the delegate, it can answer from it, and I can list everything it
  has ever been given.
- **SC-029** Given a fresh machine with only Docker, setup ends with a real reply and a real worker check and
  lists everything it changed.

## 7. Risks and what would change the plan

- **Vendor terms.** If either vendor forbids even official-CLI automation on a subscription, advisors for that
  vendor become API-key only. The roster already models that; the preflight reads the owner's declared mode.
- **gpt-oss:20b as brain.** If the eval shows it cannot hold a task over many turns, the brain moves to a
  small hosted model and gpt-oss becomes the delegate's brain. The design does not depend on this choice.
- **Container login.** If vendor logins cannot complete headless, the wizard uses a port-forwarded browser
  callback; worst case, the owner logs in once on the host and mounts the login directory.
- **Docker as the only host requirement.** GPU inference needs the NVIDIA toolkit on the host; offering a
  hosted brain at setup keeps Docker-only setups possible.
- **Delegate prompt injection.** The boundary is the container plus the gate, not the model. A breach of the
  delegate must expose only the delegate's own scope; scenario SC-026 and an in-container read test enforce it.
- **Scope.** This is five large steps. If time is short, steps 1 and 2 alone make moeka a delegator, and 5 can
  wait.
