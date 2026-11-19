# 015 Scenarios: the behaviors the owner approves

Status: DRAFT for owner approval (2026-11-13). Source: [docs/owner-intent.md](../../docs/owner-intent.md) and the
Target experience, Decided and Anti-goals sections of [spec.md](./spec.md).

How this file works:
- Each scenario is one behavior in plain words, with a stable id. The owner approves the wording here.
- Each id is proved by tests tagged `@pytest.mark.fr("SC-0xx")`. `tests/test_scenarios_coverage.py` fails when a
  scenario has no test or a tag names an unknown id.
- `python scripts/scenarios.py` prints every scenario with its tests and their result; agents paste that table
  into their report, so the owner reads scenarios, not code.
- Changing a scenario's wording changes what moeka must do. Do that only with the owner.

## Hearing and telling

**SC-001 It confirms it heard me.**
- Given I send a request that takes more than a few seconds
- When the turn is still running after the ack delay
- Then moeka sends one short "heard" message naming the job, and a failing ack never breaks the turn.

**SC-002 A dead turn still reports, and names who failed.**
- Given a turn ends with no answer (the Oct 26 case: a policy wall, then silence)
- When the loop would have said "I couldn't produce a final answer"
- Then the system sends a report built from the job record, naming the side and the cause, and does not guess.

**SC-003 It tells me on its own when work ends, once.**
- Given a job finishes, fails, needs an answer or ends with an unknown outcome
- When the job record changes state
- Then I get one message in the chat the request came from, and parent and wonhee jobs do not repeat each other.

**SC-004 It never double-sends.**
- Given a notification was being sent when moeka crashed or the send result is unknown
- When moeka restarts
- Then that notification is marked uncertain and is not sent again.

**SC-005 A restart does not leave me guessing.**
- Given a chat job was in flight when moeka restarted
- When moeka comes back
- Then the job is recorded as an unknown outcome and I am told.

**SC-006 Status comes from the record.**
- Given I ask what moeka is working on
- When it answers
- Then the answer is read from the job record (active, recent, children), never from what it said earlier.

**SC-019 Every failure names its side and cause.**
- Given a job fails, is blocked or has an unknown outcome
- When the record is written
- Then a side (moeka, worker, wonhee, policy) and a cause are required, or the write is refused.

## Access

**SC-007 Read never implies write.**
- Given a folder I granted for reading only
- When any tool tries to write there
- Then it is refused, and the message names the missing write grant.

**SC-008 `.env` files stay unreadable.**
- Given a `.env` or `.env.*` file inside a folder I granted, even for writing
- When any tool tries to read or write it
- Then it is refused.

**SC-009 Moeka cannot rewrite its own source.**
- Given moeka's running source tree
- When a file tool or the shell sandbox tries to write there, even with a write grant
- Then it is refused.

## Delegating to a worker

**SC-010 The backend is explicit and never swapped.**
- Given Claude Code and Codex are separate accounts with separate usage
- When a backend is disabled, out of usage or fails
- Then the job fails with that backend and cause named, and moeka does not try the other.

**SC-011 A follow-up resumes the same session.**
- Given a worker finished or asked me a question
- When I answer or send a follow-up
- Then the worker resumes the same session by its explicit session id.

**SC-012 A restart does not lose a worker.**
- Given a worker was running when moeka restarted
- When moeka comes back
- Then a live worker is re-attached and settled, and a vanished one with no result is an unknown outcome.

**SC-013 A worker's report is not proof.**
- Given a worker says it finished
- When moeka stores the result
- Then it is recorded as that backend's report, a missing or blocked status is not treated as done, and
  consequential changes still wait for me.

**SC-014 A chat job knows the work it started.**
- Given a request starts a worker or a wonhee job
- When the child is still running
- Then the chat job is linked to it, and the child's result is what gets reported.

**SC-018 A worker only gets what the task needs.**
- Given a worker runs in a project folder
- When it starts
- Then its workspace is writable, `.env` files and other owner state are hidden, only granted folders are
  visible, and it survives a moeka restart.

## Self-improvement and rollback

**SC-015 A new skill needs evidence or my approval.**
- Given Dream wants to stage a brand-new skill
- When there are not three completed repeats and I have not run `/approve-skill`
- Then it is refused with the reason, and the model cannot approve its own skill.

**SC-016 Review asks me once, only in downtime.**
- Given moeka sees a repeated pattern
- When no job is active and it is outside quiet hours
- Then it asks me once per pattern, and builds nothing.

**SC-017 I can always roll it back.**
- Given a version I marked with `/stable`
- When I run `/revert`, or three boots of one commit fail within ten minutes
- Then moeka returns to the newest stable mark, and a healthy boot resets the count.

## Cost and routing

**SC-020 Every job shows what it cost.**
- Given a job made model calls and started workers
- When I open it with `/jobs <id>`
- Then I see its requests, tokens and dollars, including what its workers used. Calls with no known price
  are counted as unpriced, not dropped, and subscription use shows tokens next to a zero dollar figure.

**SC-021 A rate-limited or over-pace route gives way to another one.**
- Given a model route answered "rate limited" and said when it resets, or is running ahead of an even pace
  through its weekly (or other) allowance
- When the next request arrives
- Then moeka uses another route that costs nothing extra, or queues the request until the reset. The end of
  each allowance period is kept for hard items. It never moves to a paid route by itself. Worker backends
  are covered by SC-010 and are not swapped.

**SC-022 A missing login switches that route off, once.**
- Given a route's login or key is gone or expired
- When a call to it fails with "not logged in" or an invalid key
- Then that route is skipped until I fix it, the job names the route and the cause, and moeka does not
  retry it in a loop.

**SC-025 Private footage stays off free tiers that train on inputs.**
- Given footage or text I marked private
- When moeka picks a route for a call that includes it
- Then only routes that do not train on inputs are eligible. If none is allowed, the job waits and tells me
  why.

**SC-026 A paid route is used only when I allowed it.**
- Given every route that costs nothing extra is cooling down or switched off
- When a request has not been allowed to spend money
- Then it is queued with the time it will retry, and a retry never turns on paid spend.

## Wonhee delivery

**SC-023 An overdue or interrupted delivery is flagged.**
- Given a Wonhee image or video has an expected delivery time
- When that time passes with no delivered record, or moeka restarts while a delivery is in flight
- Then I get a message naming the project and what is missing. Nothing is marked done without a delivered
  or failed record.

**SC-024 An unknown position is looked at, not guessed.**
- Given I ask for an edit at a point in a video and moeka cannot place it from what it already knows
- When it needs that position
- Then it asks a cheap vision model to look at the footage, uses the answer to make the edit, and tells me
  what it asked and what came back.
