# 016 Delegator: moeka as the owner's delegator, with a ledger, advisors and isolated delegates

Status: DESIGN, owner confirmed the intent and the direction (2026-11-13), revised the same day for native-first
simplification, multiple container instances and crash hardening. Nothing here is built. It extends
[015](../015-central-plan/spec.md) and answers to [owner intent](../../docs/owner-intent.md).

## 1. Intent (the owner's words, condensed; this section outranks everything below)

- Moeka is the ultimate delegator. It may not be smart. It has access to very smart advisors and calls them
  when it judges it worth it.
- The owner tells moeka which subscriptions it may use and what plan each is on. Answers come from those
  subscriptions, so far fewer tokens go through OpenRouter.
- The owner authenticates a Codex (or Claude) session once. Moeka injects that auth automatically later.
- `gpt-oss:20b` is moeka's main brain.
- **Native's feature set is the goal.** Native keeps every feature and becomes simple and light. Containers are
  a way to deliver that same feature set where it deploys better, never a reduced version of it.
- The container image can be saved. Starting a second container from it gives a second, separate moeka with
  different abilities, while both call the same model.
- Containers are hardened so they survive sudden crashes.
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

### 3.3 The brain: `gpt-oss:20b`, with the weaknesses handled in moeka

- `gpt-oss:20b` is the main brain (owner decision). Make `gpu` the default preset with usable limits (context 64K
  or what the GPU allows, max tokens 8K); `luna` stays the automatic fallback exactly as today.
- Its weak points are known: occasional bare refusals and tool-call mistakes. They are fixed in moeka, not by
  swapping the model: strict tool schemas, one retry when a turn refuses to act, and escalation to an advisor
  when the task needs a smarter model. This is what "not smart, but wicked smart advisors on call" means in code.
- The dev-loop replay fixtures and scenarios are the measuring stick. `scripts/brain_eval.py` plays every replay
  fixture and a set of delegation prompts against a chosen model and prints pass or fail per scenario. The
  default switch ships with its first report, and each later failure becomes a new fixture.

### 3.4 Deployment: one config contract, two supervisors

The owner's rule: **native's feature set is the goal.** Every capability native has today is a requirement for
moeka, and a container is only a different way to run it. So the design is one feature set, one instance
definition, two supervisors. Where a container cannot deliver a native feature, that is a gap to close or a
documented reason to run that instance natively, not a quiet loss.

Alternatives:
- **A. Native only, simplified.** Keeps every feature. Still ties the machine to a repo path, a venv and a
  systemd unit, and cannot be copied to another machine as one object.
- **B. Container only.** Portable and tidy. Loses the git-based rollback and direct host access, and making
  moeka edit its own source becomes awkward.
- **C. Docker-socket sibling containers.** Rejected: the socket is root on the host.
- **D. Both, sharing one instance format and one setup wizard.**

**Chosen: D.**
- **One instance** = a state directory (config, keys, memory, sessions, job and task stores, login directories)
  plus a **profile** (section 3.8). The same directory runs natively or in a container, and
  `moeka.sh export/import` already moves a native one as a tarball.
- **One setup command**, `moeka setup`, builds that instance in either mode: pick the brain, paste a channel
  token, declare advisors and plans, log in, choose project folders, finish with a real model reply and a real
  worker "hello". It prints everything it changed. This is the paste-a-key harness that is designed but never
  built.
- **Parity table.** Each native feature and how the container delivers it. A row marked "gap" is work, not a
  decision to drop the feature.

  | Native feature | In a container |
  |---|---|
  | Git checkout, `/stable`, `/revert`, boot guard | Same commands through the release backend: image digests and the crash-loop stop (3.9) |
  | bwrap exec and worker sandbox, `.env` masks, source protection | The container wall plus read-only root and chosen mounts; bwrap inside is optional where user namespaces are allowed (gap: verify, 3.4 risks) |
  | Direct project access at real paths | Bind mounts at the same paths, read-write or read-only per project |
  | Workers (`claude`, `codex`) and their logins | Pinned programs in the image, login directories on the state volume |
  | tmux tool, ffmpeg, wonhee bridge | Installed in the image; wonhee is a mounted tree or a second instance (gap: bridge reads a live checkout) |
  | Moeka editing and improving its own source | A worker edits a checkout mounted into a dev instance; a new image is built from it (gap: needs the dev-instance recipe) |
  | systemd supervision, linger, `moeka.sh` commands | Restart policy and healthcheck; the same `moeka` commands run inside the container |
  | Multiple named instances with disjoint ports | Profiles and one network (3.8) |

  A test enforces the table: each row has a scenario that runs in both modes, and a new native feature
  without a container answer fails the build.
- **Native made light.** What makes native heavy today, and the fix:
  - The `vec` extra pulls CUDA torch (several GB). `VecStore` already accepts an injected `Embedder`; add an
    Ollama-backed embedder so the same local server that runs the brain also embeds, and drop torch from the
    default install. (To verify: embedding quality and speed on moeka's own memory data.)
  - The unit file hard-codes `%h/projects/moeka`; render it with the real path.
  - `keys.env` is only read by the shell script; make Python read it so `nanobot gateway` works the same way
    anywhere.
  - `uv` bootstrap and the interactive menu go away; `moeka setup` replaces them. The only `sudo` left is
    the optional linger setting, which setup explains and the owner may decline.
  - Result: git clone, one command, no CUDA stack, no menu. Native keeps bwrap, tmux, the git rollback and
    direct project access.
- **Container mode.** One image, which holds the gateway, memory, notifier, WebUI, pinned `claude` and `codex`
  programs and git. The owner chooses what it can see by mounting project folders at the same paths. The
  container boundary replaces bwrap there, so the exec and worker sandboxes default to off with the mounts as
  the wall. Host changes: Docker, a compose file, a state volume, the chosen mounts.
- **Rollback behind one interface.** `/stable` and `/revert` call a release backend: in native mode it tags
  and checks out git (today's code); in container mode it records and re-runs an image digest. The owner types
  the same commands either way.
- **Saving the image.** `docker save` (or a registry) produces one file holding the exact moeka, CLIs and
  dependencies. `docker load` plus the exported state volume reproduces an instance on another machine. Pin
  the image by digest in compose so an update never happens by accident.
- Known gaps to verify first: bwrap inside the container (user namespaces), the wonhee bridge, and a vendor login inside a container, and Codex's device-code flow when the account
  has not enabled it. Fallback: a browser-callback flow forwarded through the WebUI, or logging in once on the
  host and mounting the login directory.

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
- The delegate is the same image started with the `delegate` profile (section 3.8): tool allowlist (recall, search,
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

### 3.8 Instances and profiles: many moekas, one image, one model

Starting a second container from the same image gives a second, separate moeka. What makes it different is its
**profile**, a named set of abilities written as data:
- tool allowlist and denylist, advisors it may call (usually none for a delegate), channels and their tokens,
  mounts and write roots, memory visibility (what it may read from published scopes), per-instance budget cap
  and rate limits, and its model preset.
- Shipped profiles: `main` (everything the owner has today), `delegate` (recall and search only), and
  `worker-host` (no chat channel, runs advisor jobs for another instance) as an option.
- An instance is the triple (profile, state volume, secrets). Two instances share nothing unless the handoff
  gate (section 3.6) moves something between them. Both may call the same model endpoint.

Sharing one model across instances:
- The repo already has the pattern: `compose.inference.yaml` runs one Ollama container on a private
  `moeka-inference` network, and moeka containers join that network. Keep it. Ollama has no login, so only moeka
  containers sit on that network, and a delegate gets the model endpoint and nothing else on the host.
- One GPU means one queue. The main brain must not be starved by the delegate: per-instance concurrency and
  rate caps (the shared-budget code covers cost; add a concurrency limit for local inference), main gets
  priority, and Ollama's parallel setting is set for the number of instances.
- Native and containers can share the same endpoint too (`host.docker.internal` is already in compose).

### 3.9 Crash survival: the hardening is in the code; the container adds the supervisor

A sudden crash means a killed process, an out-of-memory kill, a power loss, or the container being stopped
without warning. Most protection is code that native mode gets too:
- **Durable stores.** Every store (sessions, jobs, tasks, memory, handoff, usage) uses WAL. A killed process is
  already safe under WAL; losing power needs `synchronous=FULL` on the stores whose loss hurts (jobs, tasks,
  memory, handoff, sessions). Today several stores leave this at the default and the shared budget uses NORMAL.
  Set it explicitly and test it.
- **Atomic file writes** for config, state markers and the rendered views, written to a temp file, fsynced and
  renamed. Several modules already do this; make it one helper and the only way.
- **Startup self-check.** On boot, run a quick integrity check on each store, take a snapshot with SQLite's
  backup API on a schedule, and on a failed check restore the last good snapshot and tell the owner.
- **Re-attach, never assume.** Jobs and notifications already reconcile after restarts (015). Extend that to
  every long-running thing: tasks keep `next_check`, handoffs keep their delivery state, workers are matched by
  recorded process identity. In a container the workers die with it, so the record says "worker lost, outcome
  unknown" and the vendor session id lets the next start resume it.
- **Graceful stop.** On SIGTERM flush the stores, mark in-flight jobs, and exit inside the stop timeout. On
  SIGKILL none of that runs, which is why the stores must already be safe without it.
- **Container supervision.** A real init process (reaps children, forwards signals), a healthcheck that checks
  the model reply path and the stores (not just that the port is open), `restart: unless-stopped` with
  backoff, a read-only root filesystem with a tmpfs for scratch, the state volume as the only writable place,
  memory and pid limits, `cap_drop: ALL` and `no-new-privileges`. A crash loop stops restarting and tells the
  owner, and image-based `/revert` brings back the last stable digest. Native uses the systemd unit it already
  has (`Restart=on-failure` with backoff) and the boot guard.
- **Test it by crashing it.** A test kills the process with SIGKILL at random points in a replay fixture (mid
  job, mid notification, mid write) and checks that the stores open, no notification is sent twice, and the
  job record shows the truth after restart.

## 4. Whole picture

```mermaid
flowchart LR
    Owner["Owner<br/>Telegram · WebUI · CLI"] <--> Brain["MOEKA main<br/>profile: main<br/>gpt-oss:20b · luna fallback"]
    Brain <--> Ledger["Ledger<br/>tasks · memory records<br/>job events · usage"]
    Brain --> Roster["Advisor roster<br/>plan · headroom · rules"]
    Roster --> Claude["claude CLI<br/>owner login dir"]
    Roster --> Codex["codex CLI<br/>owner login dir"]
    Claude --> Projects["Mounted projects"]
    Codex --> Projects
    Brain <-->|"typed handoff<br/>one-way by default"| Gate["Handoff gate<br/>envelope · audit · approval"]
    Gate <--> Delegate["MOEKA delegate<br/>profile: delegate · own volume<br/>own bot token · recall + search"]
    Model["Ollama gpt-oss:20b<br/>private inference network"]
    Brain --> Model
    Delegate --> Model
    Delegate <--> Discord["Discord server<br/>trusted people"]
```

## 5. Build order, each step shippable and measured

0. **Brain default.** `gpu` preset with real limits, `brain_eval` over the replay fixtures, report attached.
   Exit: eval report exists; owner approves the default.
1. **Crash hardening and light native.** Section 3.9 code (durability settings, atomic-write helper, startup
   self-check, snapshots, kill-test) and the native lightening in 3.4 (Ollama embedder, rendered unit,
   Python reads `keys.env`, `moeka setup`). Exit: the kill-test passes against every store; a fresh native
   install reaches a real reply with no CUDA packages and no menu.
2. **Advisor roster and ledger.** Persist subscription utilization, declared plans, headroom preflight,
   `moeka login`, login-lapse messages, honest savings rows. Exit: a Codex and a Claude job run from a
   logged-in directory the main agent cannot read; a refused job names the advisor and cause.
3. **Task ledger.** `tasks` table, views replacing goal/heartbeat/cron representations, `/tasks`, intent check
   on reports. Exit: a task survives a restart and three sessions and resurfaces on its own.
4. **Memory records and recall.** Typed temporal records, `recall` tool, Dream with verification, own memory
   eval. Exit: eval beats today's lexical baseline on temporal and contradiction questions.
5. **Container mode, profiles and the release backend.** Image with CLIs and git, hardened compose, profiles
   as data, image-digest `/stable` and `/revert`, `docker save` round trip. Exit: two instances from one saved
   image run with different profiles against one model, each unable to see the other's state.
6. **Delegate.** The `delegate` profile, handoff gate and envelope, per-user principals, Discord tiers,
   delegate memory. Exit: the delegate cannot read any owner path, secret or session (tested from inside it),
   a `request` becomes a proposal and never runs, and every transfer is queryable.

Steps 1 to 3 come first. Hardening and the light native install protect everything built on top, and the
advisor roster and task ledger deliver the delegator promise. The container and the delegate come after.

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
- **SC-029** Given a fresh machine (native or Docker), `moeka setup` ends with a real reply and a real worker
  check and lists everything it changed.
- **SC-030** Given moeka is killed without warning in the middle of a job, when it starts again, every store
  opens, no notification is sent twice, and the job record says what is known and what is not.
- **SC-031** Given two containers from one saved image with different profiles, when both use the same model,
  neither can read the other's memory, keys or sessions, and the delegate cannot starve the main brain.
- **SC-032** Given I save the image and export an instance, when I load them on another machine, that moeka
  comes up with the same memory and tasks and asks me only to log in to vendors again.
- **SC-034** Given any native feature, when I run the same instance in a container, the feature works or the
  setup tells me exactly which one does not and why.
- **SC-033** Given a native install, when I run setup, it installs no CUDA packages and needs no menu, and
  `/stable` and `/revert` still work the way they do today.

## 7. Risks and what would change the plan

- **Vendor terms.** If either vendor forbids even official-CLI automation on a subscription, advisors for that
  vendor become API-key only. The roster already models that; the preflight reads the owner's declared mode.
- **gpt-oss:20b as the only brain.** The owner decided it is the main brain. If the eval shows it cannot hold a
  task over many turns, the fix is more structure in moeka (shorter turns, the task ledger as the memory,
  earlier escalation to an advisor), and the report says which scenarios drove it. `luna` remains the
  fallback.
- **One GPU, several instances.** Concurrent chats slow the main brain. Caps and priority are in the design; the
  real numbers need measuring on the owner's GPU.
- **Ollama embeddings replacing torch.** Retrieval quality may differ from the current embedder. The memory
  eval decides; the torch path stays as an opt-in extra.
- **Container login.** If vendor logins cannot complete headless, the wizard uses a port-forwarded browser
  callback; worst case, the owner logs in once on the host and mounts the login directory.
- **Docker as the only host requirement.** GPU inference needs the NVIDIA toolkit on the host; offering a
  hosted brain at setup keeps Docker-only setups possible.
- **Delegate prompt injection.** The boundary is the container plus the gate, not the model. A breach of the
  delegate must expose only the delegate's own scope; scenario SC-026 and an in-container read test enforce it.
- **Scope.** This is five large steps. If time is short, steps 1 and 2 alone make moeka a delegator, and 5 can
  wait.
