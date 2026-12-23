# How claude-swap works — maintainer guide

This guide explains how claude-swap works on the inside, so you can review or
change it later without reverse-engineering the code. It covers two features
in depth:

- [**Pre-warming**](#pre-warming) (`autoswitch.preWarmReserves` /
  `autoswitch.preWarmActive`)
- [**Auto-continue**](#auto-continue) (`cswap resume`)

It also covers the surrounding pieces they rely on. For the user-level "how
do I use it", see [AUTO-CONTINUE.md](./AUTO-CONTINUE.md),
[SETUP.md](./SETUP.md) and [WINDOWS.md](./WINDOWS.md).

---

## 1. Module map

| Module | What it owns |
|---|---|
| `switcher.py` | Accounts, switching, and collecting usage for every account. The core. |
| `credentials.py`, `macos_keychain.py` | Where credentials live: files on Windows/Linux, the Keychain on macOS. |
| `oauth.py` | Token refresh, the usage API, and the pre-warm ping. |
| `usage_store.py` | Cached usage per account (`cache/usage.json`): last good reading, failure backoff, poll schedule. |
| `autoswitch.py` | The `cswap auto` engine: adaptive polling, when and where to switch, quarantine, pre-warm. |
| `settings.py` | `settings.json`, with sections `autoswitch.*`, `ui.*`, `run.*`, `updates.*`, `usage.*` and `resume.*`, validated through `SETTING_SPECS`. |
| `claude_locks.py`, `locking.py` | Claude Code's own lock protocol (respected while swapping credentials), and cswap's file locks. |
| `process_detection.py` | Running Claude Code sessions, read from `~/.claude/sessions/<pid>.json`. |
| `session.py` | `cswap run` profiles (one account per terminal). |
| `transcript.py` | Reads a session transcript's tail: is it stopped on a usage limit, and until when? |
| `inbox.py` | Client for Claude Code's cross-session inbox (socket / named pipe). |
| `hooks.py` | Installs and removes claude-swap's `StopFailure` hook in Claude Code's `settings.json`. |
| `resume.py` | The auto-continue engine: `arm` (hook handler), the readiness policy, the waiter. |
| `resume_cli.py` | `cswap resume install / uninstall / status / now` output and one-shot actions. |
| `antigravity.py` | Google Antigravity primitives: `agy usage` quota buckets, its windows (hubs), process ancestry, the transcript reader, `agentapi send-message`. |
| `antigravity_resume.py` | Antigravity auto-continue: `arm` (the Stop hook's handler), the readiness policy, the waiter, and the plugin it installs (§4.13). |
| `antigravity_cli.py` | `cswap agy usage / status / install / uninstall / now / cancel`. |
| `cli.py` | Argument parsing and dispatch for every command. |
| `notifications.py` | Desktop notifications (Windows toast, macOS banner, Linux notify-send). |
| `tui/` | The `cswap` / `cswap watch` dashboard. |
| `lines.py`, `poll_policy.py` | (upstream) Per-window switch lines; the usage endpoint's polling cadence and budget. |
| `fsutil.py`, `spawn.py`, `mappings.py`, `launch_agent.py` | (upstream) Atomic writes, process spawning, directory→account mappings, the macOS menu bar service. |

Rows without "(upstream)" either belong to the fork outright or carry fork
insertions; §6 lists exactly which.

---

## 2. Files on disk

The **backup dir** is `~/.claude-swap-backup` on Windows and macOS, and
`$XDG_DATA_HOME/claude-swap` on Linux. `cswap config path` prints where
`settings.json` lives.

| Path | Written by | Contents |
|---|---|---|
| `settings.json` | `cswap config` | User settings, in sections `autoswitch`, `ui`, `run`, `updates` (upstream) and `resume` (fork). |
| `autoswitch_state.json` | auto engine | `lastSwitchAt`, `lastSwitchTo`, `quarantine{}`, and `preWarm{<slot>: {lastPingAt, backoffUntil, consecutiveFailures}}`. The legacy `preWarmed{}` key is unused. |
| `cache/usage.json` | anything that fetches usage | Per-account last good reading, fetch errors, backoff, poll plan. |
| `claude-swap.log` | everything | Rotating log, 1 MB × 3. Auto-continue lines start with `auto-continue:`. |
| `resume/<session-id>.json` | `arm`, waiter, `resume now` | The resume record (see §4.5). |
| `resume/<session-id>.waiter.lock` | waiter | Held for the waiter's lifetime; it's how "only one waiter per session" is enforced. |
| `resume/<session-id>.force` | `cswap resume now` | Tells that session's waiter to go now. |
| `resume/.records.lock` | `arm`, waiter | Serializes read-modify-writes of records. |
| `resume/snapshots/claude-settings.<timestamp>.json` | `resume install/uninstall` | A copy of Claude Code's `settings.json` taken before each change. |
| `antigravity/usage.json` | anything reading Antigravity quota | The last `agy usage` answer, reused for 60 s; `.usage.lock` serializes fetches. |
| `antigravity/resume/<conversation-id>.json` | Antigravity `arm`, waiter, `agy now/cancel` | The Antigravity resume record (§4.13). `.waiter.lock`, `.force` and `.records.lock` play the same roles as under `resume/`. |
| `antigravity/snapshots/config.<timestamp>.json` | `agy install/uninstall` | A copy of `~/.gemini/config/config.json` taken before each change. |

These belong to Claude Code. claude-swap reads them and touches only the
hook entry:

| Path | Used for |
|---|---|
| `~/.claude/settings.json` | The `StopFailure` hook entry (only our entry is ever added or removed). |
| `~/.claude/sessions/<pid>.json` | Live sessions: `sessionId`, `status` (`busy`/`idle`/`waiting`), `messagingSocketPath`, `procStart`, `name`. |
| `~/.claude/sessions/<pid>.<64 hex>.key` | The session's `peerToken`, used to authenticate as an outside peer. |
| `~/.claude/projects/<project>/<session-id>.jsonl` | Session transcript: limit stops, prompts, delivered messages. |
| `~/.claude.json` | `oauthAccount`: which account the live login is. |
| `~/.claude/.credentials.json` | The live OAuth credential (Windows/Linux). |

These belong to Google Antigravity. claude-swap writes only its own plugin
directory and that plugin's entry in `config.json`:

| Path | Used for |
|---|---|
| `~/.gemini/config/plugins/claude-swap/` | Our plugin: `plugin.json`, `hooks.json`, `hooks/stop.py`. |
| `~/.gemini/config/config.json` | `plugins.claude-swap.enabled` (only our key is added or removed). |
| `~/.gemini/antigravity/daemon/hub_<port>.json` | One per window's `agy --hub`: `pid`, `httpPort`, `csrfToken`. Files outlive their windows. |
| `~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript*.jsonl` | Conversation steps: the stop, user turns, the delivered message. |
| `~/.gemini/bin/agy` | The CLI: `agy usage --json`, `agy agentapi send-message`. |

---

## 3. Pre-warming

### Why

A 5-hour usage window starts on an account's first real message and resets 5
hours later. The usage endpoint is read-only and never starts one. Starting
an idle account's window early, with one tiny real request, makes its reset
land sooner. Once you've drained it, you wait less to loop back to it.

### When it fires

`AutoSwitchEngine._prewarm_idle_accounts` runs on every `cswap auto` tick,
after usage is collected and never in `--dry-run`. An account is pinged only
if **all** of these hold:

1. The matching setting is on: `preWarmReserves` for inactive accounts,
   `preWarmActive` for the live one.
2. It's an OAuth account (API-key accounts have no windows) and isn't
   quarantined. The quarantine check applies to reserves only.
3. Its usage shows **no 5-hour window running** (`_is_truly_idle`): no
   `resets_at` on `five_hour`, and pct ≤ 0. A window that merely reads 0%
   doesn't count.
4. It hasn't been pinged successfully in the last **5 hours**
   (`PREWARM_GUARD_S`).
5. It isn't in failure backoff (`backoffUntil`).
6. No live `cswap run` session owns its token.

### Credential rules

These matter: getting them wrong logs Claude Code out.

| Account | Credential used | Refreshed if expired? | Persisted? |
|---|---|---|---|
| Reserve | Its backup copy in the backup dir | Yes, then saved back to the backup | Yes (backup only) |
| Active | The **live** login (`read_live_credentials`) | **Never.** `try_prewarm_account(is_active=True)` returns `token-expired` without making any request | **Never** |

Why the ping never refreshes the active account: Claude Code owns that
credential, and rotating its refresh-token family outside Claude Code's lock
protocol can log out a running Claude Code. The ping only *uses* the live
token, and only while it is valid.

Keeping that token fresh is the usage poller's job. Since the 2026-11 upstream
sync (v0.30), `switcher._fetch_active_usage` refreshes an expired active token
under Claude Code's own lock protocol (`.oauth_refresh.lock` + `.claude.lock`),
which Claude Code 2.1.218+ adopts. So while `cswap auto` runs, the active
token is normally valid, and active pre-warm can fire overnight too. That is
*inferred from upstream's code and docstring*; not yet observed overnight on
this machine.

### The ping

`oauth.try_prewarm_account` sends `POST https://api.anthropic.com/v1/messages`
with `PREWARM_MODEL` (Haiku 4.5), `max_tokens: 1`, the OAuth bearer token and
`anthropic-beta`. Its cost is negligible.

### Failure handling

A failed ping sets `backoffUntil` (`_prewarm_backoff_s`):

- When the server sends a `Retry-After`, it's honored **in full**.
- Otherwise the wait is exponential: 30 s, doubling up to 600 s.

This exists because of the 2026-08-03 incident: an unguarded retry loop
hammered a burst-blocked account every tick for hours.

### What you see

Each successful ping emits an `account-prewarmed` event `{number, email,
active}`. It shows up in `cswap auto` output and in `--json` streams.

---

## 4. Auto-continue

### 4.1 The problem (measured)

Claude Code's transcripts were scanned for usage-limit stops on 2026-11-02:

- There were about **45 stops in two weeks** across VS Code sessions, often
  6 sessions in the same minute.
- Every one was resumed **by hand** ("carry on pls"), between 25 minutes and
  **27 hours** after the limit had reset.
- Several were resumed right after an account switch, before the old
  account's reset.
- Claude Code's built-in `autoContinueAtUsageLimit` never fired in those VS
  Code sessions (v2.1.301–2.1.314).

### 4.2 Big picture

```mermaid
sequenceDiagram
    participant CC as Claude Code session
    participant Hook as cswap resume arm (StopFailure hook)
    participant W as waiter (cswap resume wait)
    participant Auto as cswap auto (separate loop)
    CC->>CC: turn ends on usage limit (transcript: usage_limit_reached, resetsAt)
    CC->>Hook: StopFailure {session_id, transcript_path, error: rate_limit}<br/>env: CLAUDE_CODE_MESSAGING_SOCKET + _TOKEN
    Hook->>Hook: read stop from transcript, write resume/<sid>.json
    Hook->>W: spawn detached (inherits env incl. own-child token)
    Hook-->>CC: exit (async hook, ~0.05 s)
    Auto->>Auto: switches account / limit resets
    loop every 30 s (2 s slices)
        W->>W: read transcript, session status, live login, cached usage, lastSwitchAt
    end
    W->>CC: inbox: {"type":"auth","token":own-child} + {"type":"user",...continue...}
    CC->>CC: records message (selfSent), starts a new turn
    W->>W: confirm message is in the transcript → state "resumed"
```

### 4.3 Components

**`hooks.py` — install / uninstall**
- Adds one entry to Claude Code's `settings.json`: `hooks.StopFailure[] =
  {matcher: "rate_limit", hooks: [{type: command, command: "<python> -m
  claude_swap resume arm", timeout: 30, async: true}]}`.
- The command is the **exact installation running `cswap resume install`**:
  either its launcher, or `sys.executable -m claude_swap`. It's never "first
  `cswap` on PATH", because a machine can have several cswap installs.
- Before every write, the file is copied into `resume/snapshots/`. Only our
  entry is touched, recognized by a command ending in `resume arm` that
  contains `cswap` / `claude_swap` / `claude-swap`.
- `cswap resume copy on` adds a second entry the same way:
  `hooks.UserPromptSubmit[] = {hooks: [{type: command, command: "<python> -m
  claude_swap resume prompt", timeout: 30, async: true}]}` (no matcher; that
  event has none). It's recognized by a command ending in `resume prompt`.
  Each install/uninstall touches only its own entry (§4.14).

**`transcript.py` — reading a transcript**
- Reads only the last 512 KB.
- Counts only main-chain turn records: user or assistant, not sidechain, not
  meta.
- A stop is an assistant record with `isApiErrorMessage` plus `apiError:
  "usage_limit_reached"`, or `rate_limit_info.status: "rejected"`, or the
  legacy text `"...limit reached|<epoch>"`.
- The reset time comes from `apiErrorParams.rate_limit_info.resetsAt`, falling
  back to `quotaLimits.resetsAt`.
- Status is `stalled` (last turn record is a stop), `progressed` (real
  assistant output after it), `pending` (a user turn after it with no reply
  yet), or `unknown`.
- Other API errors (overloaded, ...) are skipped: they neither lift a stop nor
  count as progress.
- Peer messages are meta user turns, so they're skipped too. Only the reply
  they provoke moves the state.
- Background-task notices (`origin.kind: "task-notification"`) are skipped
  the same way. One often lands right after a stop, because the stop ends the
  turn its task ran under, and it stays unanswered. Counted as a prompt, it
  made the stop read `pending`. That happened to 7 of 17 real stops from
  2026-11-04 to 11-09, and their waiters stood down with "no usage-limit stop
  showed up".
- `reply_outcome()` reads how the session answered a delivered message: the
  first main-chain assistant record after it. The answer is real output (or a
  new limit stop, which the hook re-arms), or an API error, flagged
  `account_refused` on 401/403.

**`inbox.py` — delivery**
- Writes newline-delimited JSON to the session's `messagingSocketPath`: a
  named pipe on Windows, a Unix socket elsewhere.
- The first line is `{"type":"auth","token":…}`, required on Windows. Then
  `{"type":"user","message":{"role":"user","content":…}}`.
- On Windows it retries while the pipe is busy (`ERROR_PIPE_BUSY`).
- `peer_token()` reads `<pid>.<hex>.key`, ignoring keys whose `procStartFt`
  doesn't match (a reused PID).

**`resume.py` — `arm`, policy and waiter.** Covered in the sections below.

**`resume_copy.py` — carry-on copies.** Running a session on as a copy on the
live account when Claude Code won't send its messages from it (§4.14).

**`resume_cli.py` — commands**
- `status` joins records with live sessions, and also lists live sessions
  stopped on a limit with no record (e.g. stopped before install).
- `now` either tells a live waiter to go (force flag), or sends directly as
  a peer.

### 4.4 Lifecycle of one stop

```mermaid
stateDiagram-v2
    [*] --> waiting: arm (StopFailure hook)
    waiting --> resumed: ready + idle → posted → confirmed in transcript → answered without an API error
    resumed --> waiting: the answer was an API error (account refused: wait for another login)
    waiting --> undelivered: posted but never recorded (held/refused), or peer-only to a bypass session
    waiting --> gave_up: loop guard (maxConsecutive continues hit the limit again)
    waiting --> moved_on: session produced output after the stop (user / built-in continued it)
    waiting --> session_gone: session process ended or /clear'd
    waiting --> timed_out: waited > 8 days
    waiting --> cancelled: cswap resume cancel
    waiting --> copied: wrong-owner refusal + resume.autoCopy → carried on in a copy (§4.14)
    note right of waiting: sub-states held (older than maxWaitHours) and paused (resume off) never auto-deliver; resume now / on still work
    resumed --> waiting: next limit stop (new arm)
```

How the waiter loop works (`Waiter._loop`):

1. Load the record. Stop unless its state is `waiting`.
2. Check the timeout (`MAX_WAIT_S`, 8 days) and whether the session still
   exists (`find_session`).
3. Read the transcript:
   - Output after the stop (or after arming, if the stop isn't known yet)
     means **moved on**.
   - If no stop shows up within `ARM_GRACE_S` (120 s), the event was about
     something else (a helper query or subagent): also **moved on**.
4. If a *new* stop appears, fold it in with `note_stall`, which applies the
   loop guard.
5. Check readiness (§4.6), or the force flag.
6. Deliver only if:
   - the session status is `idle` or `waiting` (`DELIVERABLE_STATUSES`; the
     terminal UI's limit dialog shows as `waiting`), **and**
   - the transcript still ends on the stop. A session waiting on a
     permission prompt is therefore never poked.
7. Otherwise sleep (2 s slices, watching the force flag) and loop.

### 4.5 The resume record (`resume/<session-id>.json`)

| Field | Meaning |
|---|---|
| `sessionId`, `transcriptPath`, `cwd` | From the hook input. |
| `configHome`, `globalConfigPath` | Where this session's Claude Code config lives (respects `CLAUDE_CONFIG_DIR`). |
| `defaultProfile` | `false` for a `cswap run` profile, where account switches never help. |
| `socketPath` | The inbox address from the hook's environment (a fallback; the live session file wins). |
| `identityEmail`, `identityOrg` | The account the session was on **at the stop**, read when the hook ran. |
| `stallUuid`, `stalledAt`, `resetsAt`, `limitType` | The stop being waited on. |
| `state`, `detail` | Lifecycle state (§4.4) and a human reason. |
| `consecutive`, `lastResumeAt`, `resumedStallUuid` | Loop-guard bookkeeping. |
| `copySessionId` | State `copied` only: the copy the session went on in (§4.14). |
| `armedAt`, `updatedAt` | Timestamps (epoch seconds). |

**The own-child token is never written to disk.** It lives only in the
waiter's environment, inherited from the hook.

### 4.6 Readiness policy (`evaluate`)

The first rule that matches wins:

| # | Condition | Result |
|---|---|---|
| 1 | `now ≥ resetsAt + resume.slackSeconds` (default 90 s) | **ready**: `limit-reset` |
| 2 | `resume.onSwitch`, default profile, and the live login differs from the one at the stop **or** `lastSwitchAt` is later than the stop | **ready**: `account-switched`, unless cached usage shows the new account's limited window at ≥ 100% (and not yet reset) |
| 3 | Default profile; the live account's cached usage, fetched ≥ 60 s after the stop, shows the limited window ≤ 98% | **ready**: `headroom` |
| 4 | otherwise | wait (≤ 30 s, or until the reset is due) |

Two rules run *before* row 1 and override it:

| # | Condition | Result |
|---|---|---|
| 0a | `resume.maxWaitHours` > 0 and the stop is older than that (default 24 h) | **held**: never auto-delivers; one notification; `resume now` (force flag) still works |
| 0b | `resume.enabled` is false (`cswap resume off`) | **paused**: same, until `cswap resume on` |

Settings are re-read on every pass, so `off`/`on` and config edits apply to
running waiters within one poll. A `cancelled` record (`cswap resume cancel`)
ends the waiter. That is also checked right after the pre-send jitter, so
a cancel that lands in those seconds still wins.

Things to know:
- The waiter never calls the usage API and never switches. It reads
  `cache/usage.json` and `autoswitch_state.json`, which the single `cswap
  auto` loop keeps fresh. Ten stopped sessions therefore add zero API
  traffic.
- "Limited window": `five_hour` or `seven_day`, per the stop's
  `rateLimitType`. For other types, the higher of the two.
- The 90 s slack gives Claude Code's own auto-continue (terminal UI) room to
  act first. If it does, the waiter sees "moved on" and stands down.
- Once ready, the waiter waits a random 0–20 s (`JITTER_S`), so sessions
  stopped on the same limit don't all start in the same second. It then
  re-checks that nobody typed in the meantime.

### 4.6b Stops drive `cswap auto` (`resume.switchOnStop`)

The waiter never switches, but `cswap auto` reads the same records.
`resume.limit_stops()` returns the limits Claude Code itself reported, newest
first, and the engine acts on them at the top of each tick, before any usage
collection:

| Filter (in `limit_stops`) | Why |
|---|---|
| `state == waiting` only | a session that carried on, or was continued, says nothing about the account now |
| not `rehearsal`, default profile only | rehearsal stops are fakes; `cswap run` profiles are pinned to one account |
| `resetsAt` still in the future (5 h trust when it isn't recorded) | the limit lifts at its own reset |
| the transcript shows no work since the stop (`moved_on_since_stop`) | the record's state can lie: a waiter killed by a sign-out leaves it `waiting` |

The engine (`_active_limit_stop`) then takes the newest stop whose identity is
the active account and whose `stalledAt` is later than `lastSwitchAt`. An
earlier stop belongs to the account it already left.

Within `SWITCH_SETTLE_S` (60 s) of the switch, a stop may come from a session
still on the old token: Windows and Linux sessions re-read the credentials
file on change, and macOS caches the Keychain for ~30 s. So inside that window
a stop counts only if its `resetsAt` differs from the departure's
`leftRecoveryAt` by more than `SAME_RESET_TOLERANCE_S` (120 s), which makes it
a different account's limit.

Without this, a wrong landing would stick. The waiter continues sessions 0-50
s after a switch (30 s poll plus 0-20 s jitter), so a spent landing account's
stop lands inside the window, and its `stalledAt` never changes again.

A re-stop's identity is right: the waiter exits once it delivers, so the next
stop goes through `arm`, which reads the live login. A waiter still waiting
keeps the arm-time identity for a new stall (`Waiter._note`), and that costs
at most one extra cycle. Given a stop that counts:

- It skips usage collection and pre-warm. It decides on
  `usage_entries_by_account(fetch=set())`, the store as it stands, with no
  network call before `_freshen_target`.
- The trigger is `at-limit`, whatever the stale reading says: no cooldown, no
  unhealthy-tick counting, and escape ranking.
- If ranking finds nothing (no candidate readable), `_unmeasured_escape`
  lands blind. This comes before API-key fallback, since those cost money.
  - **Who qualifies:** unreadable candidates that have a `last_good` reading
    from within one weekly window (`BLIND_READING_MAX_AGE_S`) and no
    `http-401`/`http-403` `last_error`. The age rule exists because both of a
    stale reading's windows have reset by then, so it reads 0% and wins. On
    2026-11-10, slot 4's reading from Oct 19 won every blind landing. Its
    subscription had lapsed, so every continue onto it got 403
    (13 of 13 from Nov 3 to Nov 9). `last_error` alone can't catch that: a
    refused slot's error cycles through 403, 429 and invalid_grant.
  - **Never a target at all:** a slot whose stored plan shows a lapsed
    subscription (`subscription.is_expired`: `canceled` and back on the free
    tier, read from the plan cache by `lapsed_subscription_numbers()`). This
    holds for every trigger, not only blind landings.
  - **Who is skipped:** accounts in `_known_spent`. That covers every account
    a live stop names, plus `lastSwitchFrom` when it was left at
    `leftHeadroom ≤ 0` before its `leftRecoveryAt`. A stop's own record stops
    counting once its session is continued elsewhere.
  - **Order:** usage is monotone within a window, so `last_good` is a floor
    until its reset (`resume.window_pct`, which counts reset windows as 0).
    Floors of 100% or more are skipped; the lowest goes first, with sequence
    order breaking ties.
  - `priority-consume-first` keeps its own freshness rule, so there the blind
    landing usually holds.
- The departure is recorded as `leftHeadroom: 0` and
  `leftRecoveryAt: <reported resetsAt>`, so the no-return bar releases at the
  real reset.
- The decision goes to `claude-swap.log`:
  `Session <id> stopped on account <n>'s <type> limit; leaving it now`.

Known gap: `lastSwitchAt` is written only by engine switches. After a manual
`cswap switch` onto an account that a live stop still names (before its
reset), the engine leaves it again on the next tick.

A tick slower than `SLOW_TICK_S` (120 s) logs
`Auto-switch tick took <n>s (stalled?)`. On 2026-11-03 the S4U daemon
printed nothing from 07:11 to 07:33 while the machine was awake (no sleep in
the System log). Its next line still named the pre-07:27 account. Every
network call and lock in the tick path has a timeout, so the cause is still
open, and this warning is how the next one gets caught.

### 4.7 Loop guard

- When a new stop follows one of our continues with **no** real output and
  **no** human-typed prompt in between, `consecutive` goes up by one.
- Any output or prompt in between resets it to 0.
- At `resume.maxConsecutive` (default 3) the state becomes `gave-up` and a
  notification fires. This stops a session from ping-ponging against a limit
  that isn't really lifting.

### 4.8 Delivery, tokens and confirmation

There are two ways to authenticate to a session's inbox. They behave very
differently in sessions that bypass permission prompts:

| Token | Where it comes from | How Claude Code treats the message |
|---|---|---|
| **Own-child** | `CLAUDE_CODE_MESSAGING_TOKEN`, exported only to that session's hooks and tool commands | As the session's own child (`origin.selfSent: true`). Delivered even in `bypassPermissions`, unless `crossSessionInbound` is `hold`/`refuse`. |
| **Peer** | `peerToken` in `~/.claude/sessions/<pid>.<hex>.key` | As another session. A bypass-mode receiver **holds** it for approval. VS Code can't show that dialog, so it's dropped after `dialogExpiry`, leaving no trace. |

The waiter always uses the own-child token it inherited from the hook. It
uses the peer token only when that doesn't match the session's inbox, and
then **refuses** if the session runs `bypassPermissions` without
`crossSessionInbound: accept`.

**Confirmation.** "Posted" proves nothing, because a held message vanishes.
After posting, the waiter polls the transcript for up to 60 s for our marker
`[claude-swap auto-continue]`. It only counts a **user turn's text**, or a
**queued-command attachment's prompt** (a mid-turn delivery). Assistant
output and tool results don't count: a session that edits cswap itself
quotes the marker in its own tool calls (found live, 20 false matches). A
queued prompt is stored as content blocks, so their text is joined first.

A message that lands while the session is busy (say you typed at the same
moment) is queued, and Claude Code records it only when the turn consumes
it, which can be minutes later. So past 60 s the waiter keeps polling while
the session is `busy` or `waiting`, for up to 30 minutes. Once the session is
idle again with no match, the state becomes `undelivered` and you're notified.
(Found live: a message queued behind a typed "carry on" was recorded after
~70 s and was wrongly flagged `undelivered`.)

**The answer.** Recorded is not the same as continued. The record is marked
`resumed` once the message is recorded, so a stop the continue runs into
counts for the loop guard. Then the waiter keeps its lock and watches the
answer for up to `REPLY_TIMEOUT_S` (120 s) with `transcript.reply_outcome`:

- **Real output, or no answer within 120 s** (a long first step): resumed,
  and the notification fires.
- **A new limit stop:** the hook re-arms the record. It finds this waiter's
  lock and spawns nobody, so the waiter sees the record back in `waiting`
  and carries on with it instead of exiting.
- **An API error with 401/403** (lapsed subscription:
  `oauth_org_not_allowed`): the record goes back to `waiting` with
  `refusedEmail`/`refusedOrg`. `evaluate` holds while the live login is that
  account, even past the limit's reset. You get one notification. The refused
  account is the live login, unless the `credential_org` attachment before
  the refused request names a different organization. That means an old
  token was still in flight after `cswap auto` left the account, so the
  waiter retries on the new login instead of blaming it. All 13 real
  refusals named slot 4's organization.
- **A wrong-owner refusal** (`stored_login_refused` / `session_owner_profile`,
  measured live, Claude Code 2.1.353, 2026-12-20): the session belongs to a
  specific account, and the live login isn't it. Claude Code never sends the
  request — this is the auto-continue counterpart of the VS Code dialog
  "Nothing was sent: This session can't continue on your current sign-in" —
  and records a synthetic reply instead. The record goes back to `waiting`
  with `needsOwner`. Unlike an account refusal, `evaluate` doesn't wait for
  "a different login" (every other login is refused the same way); it waits
  for the live login to become `identity` again — the account the session was
  on at the stop. With `resume.autoCopy` on, the waiter doesn't wait for it:
  it carries the session on in a copy on the live account and the record
  ends `copied` (§4.14). Without it, a session whose owning account is
  disabled or gone for good never continues this way: the fix is signing into
  it directly in that window, or a copy (`/fork`, "Continue in a copy").
- **Any other API error:** back to `waiting`, retried after `POLL_S`
  without a notification.

Each failure counts toward `resume.maxConsecutive`. A new stop clears the
refusal. Before this (until 2026-11-10), every continue from Nov 3 to Nov 9
answered 403 on a lapsed slot and was logged `resumed`. None of those errors
is a `rate_limit` StopFailure, so nothing re-armed the session, and it sat
there until the user typed "carry on".

### 4.9 Idempotency and concurrency

- **StopFailure fires repeatedly for one limit** (helper queries,
  subagents). Repeated `arm` calls are cheap no-ops:
  - same stop, already resumed → `already-resumed`
  - a waiter is alive → `already-waiting`
  - the session just moved on, and no stop is visible → `recently-moved-on`
    (60 s damping).
- **The hook can run before the stop is flushed to the transcript.** `arm`
  still spawns a waiter, which picks the stop up once it lands (with the
  120 s grace).
- **One waiter per session:** `<sid>.waiter.lock` is a non-blocking lock. A
  second waiter exits at once.
- **Record writes:** `arm` and the waiter both read-modify-write under
  `.records.lock`.
- **The waiter process** is spawned in the background and fully disowned:
  - Windows: `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP |
    CREATE_BREAKAWAY_FROM_JOB`, falling back to no breakaway if the job
    refuses. Not `DETACHED_PROCESS`: a venv's `Scripts\python.exe` (pipx
    installs) is a launcher that starts the real interpreter as a child, and
    a console program started by a process with *no* console gets a new,
    visible one. That was one empty terminal window per waiting session.
    `CREATE_NO_WINDOW` gives the waiter a console without a window, which the
    interpreter and the toast-notification PowerShell inherit. Toasts also
    pass `CREATE_NO_WINDOW` themselves.
  - POSIX: `start_new_session`.
  - In both cases there's no inherited stdio, so it never holds Claude Code's
    hook pipes open.
- **Pruning:** finished records older than 7 days are removed. Waiting
  records never are.
- **Orphans** (`reconcile_orphans`, run by every `arm` and by `resume
  status`): a sign-out or reboot kills waiters mid-wait. On 2026-11-03 a
  Fast Startup "shut down" at 10:18 left two records `waiting` with no
  waiter, for sessions that later carried on. A waiting record with no live
  waiter is finished the way its waiter would have: `moved-on` when the
  transcript shows work after the stop, `session-gone` when no process runs
  it. Those two checks run first, and only then is the waiter lock probed.
  So a waiter that is just starting (its session is live and stopped) never
  loses its lock to the probe. A restored session that is still stopped
  stays `waiting`. Nothing can continue it without a fresh hook, because its
  new process has a new inbox and token.

### 4.10 Claude Code behaviours this relies on

Each row says what breaks, and how to notice, if Claude Code changes it.

| Fact | Since | Source | If it changes |
|---|---|---|---|
| `StopFailure` hook event; matcher = error code (`rate_limit`); output ignored; `async` supported | v2.1.78 | [hooks docs](https://code.claude.com/docs/en/hooks) | `arm` never runs; `cswap resume status` shows nothing after a stop |
| Hooks and tool commands get `CLAUDE_CODE_MESSAGING_SOCKET` and `CLAUDE_CODE_MESSAGING_TOKEN` | v2.1.224 (v2.1.234 on Windows) | [cross-session messaging](https://code.claude.com/docs/en/cross-session-messaging); probed live | waiter falls back to the peer token, so bypass sessions become `undelivered` |
| Inbox wire format: auth line, then user line | same | docs + Claude Code's own `[uds-messaging] Inject messages` recipe | posts fail or are ignored, so `undelivered` |
| Own-child token ⇒ delivered in bypass mode; peer ⇒ held | same | docs; probed live (`selfSent: true`; held peer message left no trace) | bypass sessions become `undelivered` |
| An idle session starts a new turn with an inbox message | same | docs; proven live in a VS Code session | message waits until you type |
| Limit stop = `isApiErrorMessage` + `apiError: usage_limit_reached` + `rate_limit_info.resetsAt` | observed v2.1.301–2.1.314 | user transcripts | stops not detected (waiter stays `waiting` → `moved-on` after grace) |
| Session file `status` ∈ busy/idle/waiting; `waitingFor: "dialog open"` for dialogs | observed v2.1.314 | binary strings | waiter may wait for idle forever (visible as `waiting-for-idle`) |
| Hook edits picked up by running sessions ("file watcher") | — | hooks docs | restart sessions after install |

Known Claude Code gaps worth tracking:
- `StopFailure` doesn't carry the reset time
  ([#97975](https://claudeissues.com/issue/97975-feature-pass-quotalimits-ratelimittype-resetsat-to-the-stopfailure-hook-input)),
  which is why the transcript is read.
- It fires for helper queries and subagents
  ([#91419](https://claudeissues.com/issue/91419-bug-stopfailure-fires-for-internal-helper-queries-and-subagent-failures-on-the-p)),
  which is why `arm` is idempotent and damped.

### 4.11 How it was verified, and how to re-check

All on Windows 11 with Claude Code 2.1.314, 2026-11-02:

| Claim | Evidence | Re-check |
|---|---|---|
| Wire format and pipe | Message posted from a detached process arrived in a live session | `tests/test_inbox.py` posts to a real named pipe / Unix socket |
| Hook gets both env vars; detached child survives the session exit | Probe hook (async + sync) logged both vars; children's 30 s heartbeats ran after the session ended | Recipe A below |
| Own-child token reaches a `bypassPermissions` session; peer token is held | Throwaway `claude -p --permission-mode bypassPermissions` run: the child message was delivered and recorded `selfSent: true`; the peer message, posted while the session was alive, never appeared | Recipe B below |
| Whole production path wakes an idle VS Code session | `cswap resume arm` with a hook-shaped event (synthetic stop), and later `cswap resume test`: waiter waited while the session was busy → delivered once idle → new turn, recorded `selfSent`, confirmed | Recipe C below |
| Installed hook command runs under Claude Code's real hook runner | 3/3 runs: `armed` → `session-gone` | Recipe A, using the installed command |
| Policy, loop guard, waiter loop, idempotency | 60+ unit tests | `uv run pytest tests/test_resume.py tests/test_transcript.py tests/test_hooks.py tests/test_resume_cli.py` |

Not tested yet: the interactive terminal UI's limit dialog, and macOS/Linux.

**Recipe A — fire `StopFailure` without using tokens.** An invalid model
fails with `model_not_found`. Put the hook under that matcher in a
throwaway settings file:

```bash
# probe.json: {"hooks":{"StopFailure":[{"matcher":"model_not_found","hooks":[
#   {"type":"command","command":"<installed hook command>","async":true,"timeout":30}]}]}}
claude -p "hi" --model claude-nonexistent-x --settings probe.json --max-turns 1
grep "auto-continue" ~/.claude-swap-backup/claude-swap.log | tail -2
# expect: "armed session <id>" then "<id> session-gone" (the -p session already exited)
rm ~/.claude-swap-backup/resume/<id>*   # tidy up
```

**Recipe B — own-child vs peer token into a bypass session.**
1. Run `claude -p --permission-mode bypassPermissions --model haiku`.
2. Ask it to run, through its Bash tool, a detached Python process that waits
   a few seconds and then calls
   `claude_swap.inbox.post_message(os.environ["CLAUDE_CODE_MESSAGING_SOCKET"], "PROBE child", os.environ["CLAUDE_CODE_MESSAGING_TOKEN"])`.
3. Ask it to run a second one that uses
   `inbox.peer_token(~/.claude/sessions, <session pid>, <procStart>)` instead.
4. Ask it to sleep, then report which messages it received.
5. Expect only "PROBE child". In its transcript, the child message is an
   attachment with `origin.selfSent: true`, and the peer message is absent.

**Recipe C — wake an idle session through the production path:
`cswap resume test`.** In any chat, ask Claude to "run `cswap resume test`,
then stop". `rehearse()` then:
- finds the calling session from its own inbox env vars;
- writes a stand-in transcript holding one fake usage-limit stop, at
  `resume/<sid>.rehearsal.jsonl`. Claude Code's own files are never written;
- records `rehearsal: true` and `confirmPath` = the real transcript;
- spawns the normal waiter.

The waiter treats a rehearsal as ready at once, with no jitter. It waits
for the turn to end and sends a TEST message ("no task to continue, just
confirm"). It confirms delivery in the **real** transcript.

Expect a new turn in that chat about 10 s after it goes idle, and `cswap
resume status` → `resumed`, `auto-continue test passed`. Verified live
2026-11-02: armed at 22:50:17, delivered and confirmed at 22:50:32.

### 4.11b Review: finished, abandoned and half-done sessions (2026-11-02)

The concern: some sessions are abandoned on purpose, and some stop half-way,
so continuing *everything* is wrong. The review answered it with data, not
heuristics. Every `usage_limit_reached` stop in `~/.claude/projects/*/*.jsonl`
was replayed. The snippet under "Re-measuring the problem" (§7) lists the same
stops; "what you did next" means the first human-origin prompt after the stop.

- **166 stop episodes** (a stop plus its retries), 49 sessions; 143 five-hour,
  23 weekly. 147 of them hit mid-task, after the turn had done work.
- After the stop, the user: came back and said carry on **~82 %**; never touched
  the session again **~8 %** (14, three of them automated test runs);
  redirected **~5 %** (answers to questions, `/model`, new instructions);
  unclear or moved on elsewhere ~5 %.
- **Abandonment is not predictable at stop time.** Batch size (median 5 vs 3,
  overlapping ranges), earlier stops (0 for both) and minutes since the last
  prompt (14 vs 12) don't separate the groups.
- **Rejected:** "a new chat started after the stop in the same folder" →
  1 false block of 127 continued, 0 of 15 abandoned caught.
- **Chosen:**
  - the 24 h hold (0a), which matches Claude Code's own 24 h line for its
    built-in auto-continue;
  - explicit `off` / `cancel`;
  - a continue message that re-checks state and stops if finished, stale or
    waiting on the user. A wrong continue therefore costs one short turn.

Not detectable and therefore not modelled:
- whether a still-open tab is wanted;
- whether a weekly-limit session days later still matters (the hold covers
  this);
- whether the user is at the keyboard.

### 4.12 Troubleshooting

| Symptom | Check |
|---|---|
| A session stopped and nothing happened | `cswap resume status`. No row means `arm` never ran: is the hook installed (`Auto-continue: on`)? Is Claude Code ≥ 2.1.234? Is the hook command still valid after reinstalling Python? Run `cswap resume install` again to re-pin it. |
| Row stuck in `waiting-for-reset` | Expected while no account is free. `cswap auto` must be running for the account-switch trigger to fire. |
| Row `waiting-for-idle (busy)` | The session is mid-turn. It continues once the session goes idle. |
| Row `undelivered` | The session held or refused the message: check `crossSessionInbound`, or it was the peer fallback against a bypass session. Type "continue" there. |
| Row `gave-up` | The loop guard tripped: continues kept hitting the limit, or the API kept answering them with an error (the detail names it). Wait for a real reset, or raise `resume.maxConsecutive`. |
| Row `waiting-for-another-account (<email> refused the continue)` | That account answered 401/403, typically a lapsed subscription. It continues once `cswap auto` switches away. If the account is dead for good, `cswap disable <n>` keeps it out of rotation. |
| Row `waiting-for-owner (<email> is the only account this session continues on)` | Claude Code refused the continue because the live login isn't who the session belongs to (`stored_login_refused`/`session_owner_profile`). It continues once `cswap auto` lands back on that account; if it's disabled or gone for good, sign into it there directly, or `/fork` the session to keep your current sign-in (resends the earlier messages, readable by its org). |
| Row `copied` · `carried on in a copy: “<name>” (<id>)` | Claude Code wouldn't continue the session on the live account, so it went on in a copy. Open `<name>` from Claude Code's session list. `copySessionId` in `--json` is its id. |
| Row `waiting` · `waiting to carry it on in a copy: …` | A copy is wanted but not possible yet: no login, the live account disabled or exhausted, or the session back on its own account. It retries every minute. |
| Notification "not carried on in a copy: … team/enterprise …" | Copies never cross into or out of a non-personal plan, or to an account claude-swap doesn't manage. The waiter goes back to waiting for the owner account. |
| A typed message was refused and nothing happened | `cswap resume status`: `Carry-on copies` must be on with the prompt hook installed. Check `resume/copies/<id>.pending.json` (what was noted, until it's sent) and `grep "auto-continue" claude-swap.log`. The watcher waits `resume.copyAfterSeconds` first. |
| `resumed`, but the session sits on "Claude Code can't use your Claude subscription" | Fixed 2026-11-10 (see 4.8 "The answer"). A waiter from older code may still report it this way. |
| Row `waiting` · `held` | Stopped longer ago than `resume.maxWaitHours`. `cswap resume now <name>` continues it, `cswap resume cancel <name>` drops it. |
| Row `waiting` · `paused` / header says paused | `cswap resume off` is in effect; `cswap resume on` re-enables. |
| Row `cancelled` | You cancelled it; it won't continue by itself. Type in the session as usual. |
| Need details | `grep "auto-continue" <backup dir>/claude-swap.log` |
| Undo everything | `cswap resume uninstall`. To restore Claude Code's settings exactly, copy the newest file from `resume/snapshots/` back. |

### 4.13 Google Antigravity

The same arm → wait → deliver shape, on a different host. The user-facing
side is in [AUTO-CONTINUE.md](./AUTO-CONTINUE.md#google-antigravity). Measured
on Windows 11 with the extension 1.14.0 and `agy` 1.5.30 (2026-12-15).

**Antigravity behaviours this relies on**

- **Hooks.** A plugin's `hooks.json` declares hooks; a plugin is enabled by
  `plugins.<name>.enabled` in `~/.gemini/config/config.json`, and open
  windows load it on their next turn. `agy plugin install` failed on Windows
  ("Access is denied" on a rename), so `cswap agy install` writes the
  directory itself. Hooks run synchronously, inside the agent loop, through
  `cmd /c` with the plugin directory as cwd, and must answer protojson
  (`{}` is valid).
- **The Stop payload** carries `conversationId`, `terminationReason`
  (`NO_TOOL_CALL`, `ERROR`, ...), `error`, `modelName`, `transcriptPath` and
  `workspacePaths`. Its environment has no window address or token, so the
  hosting window is found by walking up the hook's process ancestry to an
  `agy --hub` pid (depth 3 here).
- **Quota stops.** A real one ended with `terminationReason: ERROR` and
  `error` "transport error (ResourceExhausted, HTTP 429): Individual quota
  reached ... Resets in 48m6s". `agy usage --json` reported the matching
  bucket spent, with a reset time within 30 s of the error's. `agy`'s own
  strings say it stops instead of retrying "when the delay is longer than
  30 seconds or the quota is a daily or billing cap".
- **Delivery.** `agy agentapi send-message <id> <text>`, with
  `ANTIGRAVITY_LS_ADDRESS=127.0.0.1:<httpPort>` and
  `ANTIGRAVITY_CSRF_TOKEN=<csrfToken>` from the window's `hub_<port>.json`,
  adds a `SYSTEM_MESSAGE` step, and an idle conversation runs a new turn on
  it. `--as-user` is refused outside Antigravity's own sidecars. Sending
  through a window that doesn't host the conversation moves it there and
  stops its background tasks ("server restart"), so `choose_hub` returns
  None rather than guess.
- **Windows are live only if their port answers.** A closed window's
  `hub_<port>.json` stays on disk, and its pid stayed openable while another
  process held a handle to it. `live_hubs` requires the pid *and* a connect
  to `httpPort`. A running hub accepts in under 60 ms. Windows takes about a
  second to refuse a closed loopback port, so only pids that look alive are
  probed. `arm` skips the probe, since the hook's own hub is its ancestor.

**Readiness (`evaluate`).** If a bucket in the model's group is spent, the
waiter waits until the latest reset among the spent buckets, plus
`resume.slackSeconds`. If no bucket is spent and the error doesn't look like
a quota error, the state is `not-a-limit`. If it does look like one, the
waiter waits 120 s and checks again. After the wait, a fresh reading with
nothing spent means ready. Moved-on means a `USER_INPUT`, or a finished
`PLANNER_RESPONSE`, after the stop step. Delivery is confirmed by our marker
showing up as a `SYSTEM_MESSAGE` after the last step before sending, within
90 s.

**The waiter's own rules.**

- It re-reads the `resume` settings every round, so `cswap resume off`
  holds a waiter that is already waiting. `arm` starts a waiter even while
  paused.
- Past `resume.maxWaitHours` after the stop (8 days with no cap set) it
  stops waiting (`timed-out`), whatever the reason. That includes `agy usage`
  failing every time, for example when signed out.
- It records the send (`lastResumeAt`) before it confirms. A stop that
  arrives then, typically the continue running straight into the quota,
  counts toward `resume.maxConsecutive`. When the waiter finishes and finds
  a newer stop waiting, it takes that stop over instead of exiting.
- A record with `lastResumeAt` whose message is already in the transcript
  is marked `resumed` without sending again.
- `reconcile_orphans` runs in `arm` and in `cswap agy status`. It finishes a
  `waiting` record whose waiter died as `moved-on` if the conversation went
  on, and otherwise starts a new waiter.
- `antigravity/.usage.lock` is held across the `agy usage` call on purpose.
  Waiters that wake at the same reset then make one call between them.
  Only Antigravity waiters and `cswap agy usage` take this lock, so the
  "no network under a lock" rule in architecture.md, which is about the
  account locks, is not at stake.

**Hook cost.** `hooks/stop.py` is stdlib-only and answers normal stops
without starting claude-swap. For an `ERROR` stop it runs `cswap agy arm`,
which takes about 50 ms itself. The interpreter and package start-up take
the rest: 1-4 s measured, the high end with three stops at once.

**How to re-check live.** Point the plugin's `hooks.json` command at a
wrapper that, for one chosen throwaway conversation, rewrites
`terminationReason` to `ERROR` and `error` to a quota message before it
pipes the payload into the real `hooks/stop.py`. Send that conversation a
message through its hub (`agy agentapi send-message`). Expect `cswap agy
status` to show `waiting`, then `resumed` about 4 minutes later, and the
agent to reply. Run `cswap agy install` afterwards to restore the hook
command. Delete the throwaway conversations with
`agy --app_data_dir=antigravity conversations clean <id>`. Without that flag
it searches the CLI's data directory and answers "not found". It also leaves
`brain/<id>/` behind.

| Symptom | Check |
|---|---|
| A quota stop and no row in `cswap agy status` | `Plugin: installed, enabled`? Is the Python in the hook command still installed? `cswap agy install` re-pins it. |
| `unsupported` | The conversation is from the Antigravity CLI: there's no window to deliver through. |
| `waiting for an Antigravity window ...` | The hosting window is closed. Open the conversation's folder in Antigravity. |
| `undelivered` | `agy agentapi send-message` failed, or the marker never showed up in the transcript. The detail names which. |
| Need details | `grep "antigravity:" <backup dir>/claude-swap.log` |

---

### 4.14 Carry-on copies (`resume_copy.py`, `resume.autoCopy`)

**The problem (measured, Claude Code 2.1.353, 2026-12-20).** Every session's
transcript carries `session-owner` records (`accountUuid`, `organizationUuid`,
`via: "login"`), re-appended before each request. A session whose owner record
has `via` is pinned: after a switch, every message to it — typed or sent by
the waiter — is refused with a synthetic assistant record (`model
"<synthetic>"`, `isApiErrorMessage`, `apiError: "stored_login_refused"`,
`apiErrorParams.refusal: "session_owner_profile"`). Nothing reaches the API.
An older owner record without `via` still continued in place.

| Tried (on clones of real sessions) | Result |
|---|---|
| `claude -p --resume <id>` | refused: "add --allow-account-switch (same session) or --fork-session (a copy)" |
| `-p --resume <id> --allow-account-switch` | runs, but the owner stays the old account |
| stream-json (the VS Code extension's mode) + `--allow-account-switch` | **refused** — so a `claudeCode.claudeProcessWrapper` can't fix the open tab |
| `-p --resume <id> --fork-session --session-id <new>` | runs; the copy is owned by the live account and opens in VS Code with no flags |

So a copy is the only way on, and it's what the dialog's "Continue in a copy"
does too. claude-swap makes it in the background:

```
claude -p --resume <source> --fork-session --session-id <new> --name "<title> (continued)"
       [--model <last model>] [--permission-mode <mode>]
       [--allow-dangerously-skip-permissions]   # bypassPermissions only
```

- **Run from the session's `cwd`**, with the prompt on stdin and output to
  `resume/copies/<new>.log`. Detached the same way as the waiter. The prompt
  is a file under `resume/copies/` that removes itself: the copy holds it
  open as stdin while it runs, and on Windows it can't be deleted until then
  (WinError 32, found live: deleting it crashed the watcher after the copy
  had started). It's opened delete-on-close (`O_TEMPORARY`), so it goes when
  the copy exits; elsewhere it's unlinked once open. What the user typed
  isn't kept beyond the transcripts.
- **Environment.** Every `CLAUDE_CODE_*`, `CLAUDE_AGENT_SDK_*`, `CLAUDECODE`,
  `CLAUDE_PID` and `CLAUDE_EFFORT` is removed (keeping a short allowlist of
  user settings such as `CLAUDE_CODE_GIT_BASH_PATH`). A partial strip leaked
  the invoking session into the copy's `derived-from` record as `via:
  "subprocess"`. `CLAUDE_CONFIG_DIR` is removed too: these are default-profile
  sessions, and on macOS it changes the keychain entry name.
- **Binary.** The IDE extension's bundled CLI of the session's own version
  (`sessions/<pid>.json` `version`) first, then `claude` on PATH,
  `~/.local/bin`, then the newest bundled one.
- **Confirmation.** `reply_outcome` on the copy's transcript, for the marker
  message: real output → done; another wrong-owner refusal → failed; the
  process exited without an answer → failed with the log tail; still working
  after `CONFIRM_START_S` → done ("the copy is working on it").
- **Copy markers.** 2.1.353 copies have no `forkedFrom`; they carry a
  `derived-from` record listing `{id, via: "fork" | "compact" | "subprocess"}`.
  Older copies and the extension's button use `forkedFrom.sessionId`.
  `copied_from` reads both.

**Two triggers.**

1. *A continue that's refused* (the waiter, §4.4). On a wrong-owner answer
   with `autoCopy` on, `_try_copy` runs the carrier at once with the usual
   continue message, worded to say why it's a copy. It never runs when the
   live login is the owner again: then the plain continue works.
2. *A message the user typed that's refused.* `UserPromptSubmit` fires
   **before** the refusal is written (measured), so `cswap resume prompt`
   (`note_prompt`) only notes the prompt in `resume/copies/<id>.pending.json` and
   starts one `cswap resume carry <id>` watcher (`PromptWatcher`, one per
   session under `resume/copies/<id>.watch.lock`; later prompts join it). The
   watcher finds the user turn, waits for its answer, and on a wrong-owner
   refusal waits `copyAfterSeconds` for the user to press "Continue in a
   copy" themselves (a sibling transcript newer than the refusal whose
   `copied_from` names the session → stand down). Then it sends every pending
   message, quoted unchanged under a header explaining where they came from.
   The messages stay noted until they've gone on or can't: a transient
   outcome (the waiter is making a copy right now and holds the carry lock,
   no login, the live account disabled or exhausted) is retried every
   `COPY_RETRY_S` (15 s) for up to `COPY_RETRY_MAX_S` (30 min), re-checking
   each round whether the user copied it by hand or it went through. When the
   session's own account is signed in again, the user is told to type the
   message there again.
   The hook ignores the waiter's own marker messages and prompts to sessions
   already on the live account.

**Ledger (`resume/copies.json`).** `copies[<source>] = {copyId,
anchor, at, email, org, name, source}`, written after a confirmed fork.
`anchor` is the source's last real answer uuid at copy time. A later message
for the same source follows the chain (up to `MAX_CHAIN`) while each link's
anchor still matches, so it goes on in the existing copy instead of a new one:

- the copy is on the live account → `-p --resume <copy>` in place, no fork;
- another switch happened → fork the copy onto the new account;
- the copy is open in a tab (a live session with another pid) → nothing is
  sent; the user is told to type there;
- our own earlier run on it is still working (`runs[<copy>]` pid alive and
  its transcript written within `RUN_IDLE_MAX_S`) → wait for it.

A repeated continue for a stop already carried on returns `already` without
a second run, and `arm` won't re-arm a `copied` record for the same stall.
`resume/copies/<source>.lock` serializes carriers for one session.

**Where copies may go (`copy_blocker`).** Both orgs' plan types come from the
plan cache (`cache/subscription_plans.json`); only `claude_pro` and
`claude_max` count as personal, and an unknown plan blocks. The live account
must be a cswap slot. Those are permanent: notified once, then the waiter
waits for the owner as before. No login, a disabled slot or a 100% usage
reading are transient: retried. Continuing a copy in place on its own account
skips the plan checks (nothing crosses accounts).

**Verified live (2026-12-20, clones of real sessions, then removed):** the
fork ran in bypass mode with a working Bash tool, saw the refused message,
took the `--name` as its title, was owned by the live org, had a
`derived-from` naming only the source, and opened in stream-json mode with no
flags.

**Verified end to end (2026-12-21, disposable haiku sessions, then removed).**
A session made on account 1, its `session-owner` records then set to account
3 (real ids), so plain `-p --resume` refused it ("started with another
account"). The real hook command ran with a `UserPromptSubmit` input, then the
transcript got the user turn and a refusal record copied from a real VS Code
refusal. The watcher waited the grace, forked through the real `claude`, and
the record ended `copied` ~27 s after the refusal; the copy answered the
message. A second refused message went on **in place** in the same copy (no
new transcript). Two steps were supplied by hand because a headless run
doesn't reproduce VS Code: on this test session a `--input-format
stream-json` run fired no `UserPromptSubmit` hook (nothing was noted) and
wasn't refused (it answered), unlike the clone of a real session in the
table above. What else the extension's refusal keys on isn't pinned down; in
VS Code both the hook and the refusal are on record (07e960b7:
`hook_success UserPromptSubmit`, then the refusal). The prompt hook costs ~0.7 s of a background process per prompt
(async: typing never waits).

**With `claude.disableAccountDialog` on (upstream's setting).** It writes
`CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1` into the `env` block of
`~/.claude/settings.json`. Measured on 2.1.353 (2026-12-21, three disposable
sessions stranded on account 3 as above, then removed), 3 of 3: plain `-p
--resume` was refused without the variable and went on **in place** with it
(same transcript, no copy). The owner records still named account 3, and the
next run without the variable was refused again, so ownership never moves:
the variable must be present in every process that continues the session.
The sessions were made without it, so it works per process, not per session:
a stranded session goes on in place once a process that has it resumes the
session. The prompt hook still noted the message (the session belongs to
another account: a `.watch.lock` appeared); no copy was made and no watcher
was left running, though `claude-swap.log` has no line for the stand-down
itself. Copies stay the fallback for processes already running when the
variable was set (whether a running process picks up the settings change is
unverified).

**Limits.** The original tab keeps its dialog; the copy is opened from the
session list (claude-swap doesn't open tabs). A copy that stops on a usage
limit while running headless isn't re-carried: its `-p` process exits, so its
waiter ends `session-gone`. If the user also presses "Continue in a copy"
after the grace period, two copies can exist.

## 5. Windows deployment notes (this machine)

- **Two editable installs of this repo are on PATH:** pipx
  (`~/.local/bin/cswap.exe` → `~/pipx/venvs/claude-swap`) and a `pip --user`
  copy under Python 3.13. Both run the repo's code. The hook is pinned to the
  pipx interpreter (`~/pipx/venvs/claude-swap/Scripts/python.exe -m
  claude_swap resume arm`), whose path survives `pipx upgrade`.
- **`cswap auto` runs from Task Scheduler** ("Claude Swap Auto") with an
  **S4U** logon, so it runs outside your desktop session. Two consequences:
  - Its toast notifications may not appear.
  - Its log, `~/.claude-swap-backup/autostart-task.log`, is **UTF-16**
    (PowerShell 5.1 `*>>`), and it can **lag or stall** while the engine keeps
    working. On 2026-11-03 after a sleep/wake, it stopped at 06:27 while the
    engine switched accounts at 06:31. The reliable record is
    `~/.claude-swap-backup/claude-swap.log`: switches, fetch failures and
    auto-continue all go there, written by cswap itself. Check that one
    first.
- **Auto-continue waiters run inside your desktop session** (spawned by
  Claude Code's hook), so they can reach the sessions' `\\.\pipe\LOCAL\…`
  inboxes and show notifications.
- **After changing code**, restart the task. Stopping it kills only its
  PowerShell wrapper; the Python loop exits on its next log write (seconds
  later), so check before starting:
  ```powershell
  Stop-ScheduledTask -TaskName 'Claude Swap Auto'
  Get-Process python, cswap -ErrorAction SilentlyContinue | Where-Object SessionId -eq 0   # wait until empty
  Start-ScheduledTask -TaskName 'Claude Swap Auto'
  ```
  Reopen any `cswap watch` windows to load new dashboard code. Hooks and
  waiters always start fresh, so they need nothing.

---

## 6. Syncing with upstream (realiti4/claude-swap)

This fork tracks [realiti4/claude-swap](https://github.com/realiti4/claude-swap)
through a git remote called `upstream`. The first sync (2026-11-02) brought in
393 upstream commits, going from v0.19 to v0.30.0b1.

The second sync (2026-11-03) took 10 commits, up to `b14dfb9`: subscription
plans in `cswap list`, setup-token header probes. All four conflicts were the
same shape. Both sides added a settings section (upstream `usage`, the fork
`resume`), so the fix is to keep both: the dataclass, the
`_SECTION_DEFAULT_SOURCES` entry, the specs, the `effective_settings` loader,
plus the key counts in `test_config_cli.py` (now 22) and the tail of
`test_autoswitch.py`. Expect the same the next time upstream adds a section.

The third sync (2026-11-10) took 103 commits, up to `5ac68bf` (past v1.0.0).
It brought Pro plans labeled by name, login-expiry notes, Windows history
sharing through junctions, and the `keyring` dependency dropped. No `src/`
file conflicted. The four conflicts were all keep-both:

- `.gitignore`: upstream's `*.cswap` rule;
- `README.md`: upstream's auto-switch rules link, placed before the fork's
  pre-warm and auto-continue sections;
- an import in `tests/test_settings.py`;
- `uv.lock`: taken from upstream, then regenerated with `uv lock` so it
  includes the fork's dev tools. This machine's uv writes `revision = 3`.

Two upstream TUI timing tests (`test_login_expiry.py` card width,
`test_tui.py` refresh counts) failed once in 2 parallel full runs under load.
They passed in every serial run.

The fourth sync (2026-12-21) took 127 commits, up to `1d3669b` (v1.7.0 plus
6): Claude Desktop accounts, session mode, `cswap login`, the `claude`
settings section with `claude.disableAccountDialog`, and CI on Linux,
Windows and macOS across Python 3.12-3.15. Ten files conflicted, all
keep-both except one line upstream superseded:

- `settings.py`, `tests/test_settings.py`: upstream's `claude` section next
  to the fork's `resume` section (the second sync's shape again). The key
  counts in `test_config_cli.py` are now 28.
- `autoswitch.py`: the fork's `limit_stop` branch runs first, ahead of
  upstream's new blind-reading check (`_active_reading_blind`). The fork's
  pre-warm and limit-stop methods sit before upstream's `_room`.
- `cli.py`: `apply-preset` next to upstream's new `path` help, and the
  `--count` checks next to upstream's `login` flag checks. The fork's old
  `--email` check was dropped: upstream's version also allows `login`.
- `tests/test_cli.py`, `tests/test_locking.py`, `pyproject.toml`,
  `README.md`: both sides' additions.
- `uv.lock`: upstream's, regenerated with `uv lock`.

The merge passed 4841 tests (197 skipped) on Python 3.15.0b3 and on 3.12.13. mypy segfaults
under that beta here; the CI lint job runs on 3.12, so lint locally in a 3.12
environment: `UV_PROJECT_ENVIRONMENT=.venv312 uv sync --python 3.12`.

After a sync, `cswap --version` still shows the old version and suggests
`pipx upgrade claude-swap`. Never run that on this fork: it replaces the
editable install with upstream's PyPI release, which has no auto-continue.

**Keep the fork small.** The fork's own code is the files listed under
`[tool.ruff] include` in `pyproject.toml` (auto-continue for Claude Code and
Antigravity, notifications, their tests), plus small, well-marked insertions in upstream files:

| Upstream file | Fork insertion |
|---|---|
| `settings.py` | `pre_warm_*` fields, `ResumeSettings` (incl. `switch_on_stop`), the `resume` + pre-warm specs, `PRESETS` / `apply_preset`, `load_resume_settings`, the `resume` entries in `_SECTION_DEFAULT_SOURCES` and `effective_settings` |
| `autoswitch.py` | `PREWARM_GUARD_S`, `_prewarm_backoff_s`, `PreWarmEvent`, `_is_truly_idle`, the pre-warm call in `_tick_inner`, `_prewarm_idle_accounts`; limit stops (§4.6b): the `resume` import, `SLOW_TICK_S` / `SAME_RESET_TOLERANCE_S`, `_logged_stop`, the timing in `tick()`, the stop check before usage collection and the `limit_stop` branch in `_tick_inner` (plus its `left_snapshot` override and `_unmeasured_escape` call), `_limit_stops` / `_active_limit_stop` / `_known_spent` / `_unmeasured_escape` |
| `oauth.py` | `op` parameter on `_log_usage_failure`; `PingOutcome` + `try_prewarm_account` at the end |
| `switcher.py` | `read_live_credentials`, `cached_usage_entry`, `account_number_for_identity` |
| `process_detection.py` | `messaging_socket_path`, `name`, `proc_start` on `ClaudeSession` |
| `transfer.py` | plaintext-export warning |
| `cli.py` | `auto --notify`, `config apply-preset`, the `resume` group, `add --count`, the `agy` dispatch in `main()` and its help line |
| `tests/test_locking.py` | `CHILD_WAIT_S`, `_start_holder`; `_hold_lock_process` holds the lock until released instead of for a fixed time, and both concurrency tests assert the holder took it. Also suitable to send upstream as a fix |

**Never reformat upstream files.** Upstream doesn't run ruff. The fork's lint
(CI `lint` job) covers only fork-owned files. Reformatting upstream code was
what turned the first sync into ~200 conflicts in 29 files.

**Next sync, step by step:**

```bash
git fetch upstream
git merge-tree --write-tree --name-only HEAD upstream/main   # preview: conflicted files, nothing written
git merge upstream/main                                      # usually small now
uv sync && uv run pytest && uv run ruff check . && uv run ruff format --check .
```

Resolve any conflict by keeping upstream's code and re-applying the fork
insertion from the table above.

**Then restart every long-running cswap process: the "Claude Swap Auto" task
and each open `cswap watch` window.** The install is editable, so Python reads
`src/` live, and many imports are lazy. A process started before the merge
holds the old version of the modules it has already loaded and gets the new
version of any it imports later. On 2026-11-10 that made `cswap watch` show
`Refresh failed: cannot import name 'can_junction' from 'claude_swap.fsutil'`.
The new `session.py` asked the old in-memory `fsutil` for a function that
didn't exist yet. The same mismatch inside the daemon turned a successful
credential backup into "Backup write failed after a consumed refresh", because
`_post_backup_write` imports `session` lazily and that `except Exception`
doesn't log what it caught. Waiters and hook runs are fresh processes, so
they're unaffected.

**Windows quirk (confirmed 2026-11-03).** On this machine, every *new* copy
of `scripts/windows/install-autostart.ps1` (a fresh worktree, a temp copy, a
rewrite) is blocked right after it is written, and can't even be deleted
afterwards: Windows reports "the file contains a virus or potentially
unwanted software". The cause is the installed third-party antivirus (not
Defender, whose real-time protection is off here). It treats a script that
registers a hidden, auto-starting PowerShell task as a persistence pattern.
The existing checkout is unaffected.

Consequences:
- don't `git worktree add`, and don't rewrite that script in place;
- use `git merge-tree` or a plain merge in the main checkout;
- clear blocked copies from the antivirus's quarantine.

## 7. Research notes and roadmap

### What the research found (2026-11-02)

- **Cross-session messaging** is a documented, supported way for "a script or
  hook to post into a session". On native Windows it needs an auth line.
  Messages from the session's own children are verified by token
  ([docs](https://code.claude.com/docs/en/cross-session-messaging)).
  Third-party tools such as [cc-peer](https://pypi.org/project/cc-peer/) use
  the same inbox.
- **`StopFailure`** (v2.1.78+) is the right trigger. Its output is ignored, so
  it can't continue the session itself; it can only start something that will
  ([hooks](https://code.claude.com/docs/en/hooks),
  [guide](https://agentpatterns.ai/tool-engineering/stopfailure-hook/)).
- **Built-in `autoContinueAtUsageLimit`** (terminal UI, v2.1.234+) waits for
  the *same* account's reset. It re-arms at most twice, skips resets more than
  24 h away, and didn't fire in VS Code here
  ([write-up](https://wmedia.es/en/tips/claude-code-session-limit-auto-continue),
  [settings](https://code.claude.com/docs/en/settings-reference)).
  claude-swap's advantage: continuing right after an **account switch**,
  across every stopped session at once.
- **Channels** (MCP push into a session) need a development flag during the
  research preview, so they aren't usable for this yet.

### Roadmap (by impact)

1. **Switch from the hook itself.** Since 2026-11-03 a stop makes the loop
   switch on its next tick (§4.6b). That still depends on the loop ticking:
   a stalled daemon (the 22-minute silence in §4.6b) can't act. The waiter
   could run one engine tick itself when the stop names the live account.
   It would need a guard against double switches with the loop: `_perform`
   would re-check `current` under the state lock.
2. **"Use it or lose it" strategy.** Among candidates with headroom, prefer
   the account whose window resets soonest, since its unused quota is lost at
   reset anyway. Today's only strategy, `best`, picks the most headroom.
3. **A readable background log.** Add `cswap auto --log-file` (UTF-8,
   rotating) and use it in `install-autostart.ps1`, replacing the UTF-16
   `*>>`.
4. **An auto-continue panel in `cswap watch`.** Show waiting, continued and
   stopped sessions, with "continue now".
5. **Time-anchored pre-warm.** Ping at a chosen time of day, e.g. 06:00, so
   resets land mid-morning.
6. **Re-check the remaining caveats:** the terminal UI's limit dialog,
   macOS/Linux, and whether toasts from S4U tasks appear.

### Re-measuring the problem

This scans every transcript for usage-limit stops and shows how long each
one sat before it was resumed:

```python
# python measure_stops.py — one line per usage-limit stop, newest sessions included
import glob, json, os
from datetime import UTC, datetime

def records(path):
    for line in open(path, encoding="utf-8", errors="replace"):
        try:
            yield json.loads(line)
        except ValueError:
            pass

for path in glob.glob(os.path.expanduser("~/.claude/projects/*/*.jsonl")):
    recs = list(records(path))
    for i, r in enumerate(recs):
        if r.get("apiError") != "usage_limit_reached":
            continue
        info = (r.get("apiErrorParams") or {}).get("rate_limit_info") or {}
        reset = info.get("resetsAt")
        by_hand = next((x for x in recs[i + 1:]
                        if (x.get("origin") or {}).get("kind") == "human"), None)
        print(os.path.basename(path)[:8], r.get("timestamp"), info.get("rateLimitType"),
              "resets", datetime.fromtimestamp(reset, UTC).isoformat() if reset else "?",
              "| resumed by hand:", by_hand.get("timestamp") if by_hand else "never")
```
