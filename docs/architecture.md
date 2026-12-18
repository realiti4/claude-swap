# Architecture: where things live and how they fit

For contributors and their coding agents. This page is a map: which module owns what, how the few flows that cross modules run, and the rules that hold across the codebase. It names files and functions instead of linking to lines, so search for the name.

Each topic has one home. What users see is in the [README](../README.md) and the other pages in this folder. How a mechanism works, with its numbers and edge cases, is in the docstring of the module that owns it. This page only connects them, so it should change rarely.

## What the tool does

claude-swap keeps a backup of each Claude Code login in a numbered slot: the credential, and the `oauthAccount` section of `.claude.json`. Switching makes one slot the live login by writing it where Claude Code reads it. Usage display, auto-switch, session mode and the menu bar are all built on that.

It works on the same files and Keychain items Claude Code uses, and takes Claude Code's own locks while it does.

## Modules

**Surfaces.** They parse input and render output, and hold no account logic.

- `cli.py`: argument parsing and one function per command. `printer.py` styles the output; `json_output.py` owns the shapes of `--json` for list, status, switch and `cswap tokens --graph`.
- `list_view.py`: the terminal layout of `cswap list` and `cswap status`, with a usage bar per window. Piped or captured output keeps the plain layout. `usage_rows.py` walks a measurement into the rows both layouts print, and `usage_bars.py` holds the bar and the palette that this layout and the TUI paint with. `graph_view.py` draws `cswap tokens --graph` in that palette, a row per measure or with `--tall` three, and `graph_quota.py` its `--quota` page; the graph is the one output fitted to `COLUMNS` also when piped.
- `tui/`: the Textual dashboard. Blocking work runs in thread workers, never on the UI loop.
- `menubar.py`: the macOS menu bar shell. `launch_agent.py` runs it under launchd and `app_bundle.py` gives it a bundle identifier.

**Core.**

- `switcher.py`: `ClaudeAccountSwitcher`. Slots, add, remove, switch, swap, move, usage collection and the token refresh gate. See the map below.
- `autoswitch.py`: `AutoSwitchEngine`. Decides when to switch and reports through typed events; it never prints. `lines.py` holds the per-window switch lines.
- `session.py`: `SessionManager`, behind `cswap run`. `mappings.py` maps a directory to an account.
- `signin.py`: runs Claude Code's own sign-in in a scratch profile for `cswap login` and returns what it stored.
- `desktop.py`: behind `cswap desktop`. Starts a copy of the Claude Desktop app per account on a data folder of its own and finds the running ones.
- `usage_store.py`: `UsageStore`, the per-account usage table. `poll_policy.py` holds every polling number. `snapshot_source.py` is the read path for dashboards.
- `usage_readings.py`: the usage readings that changed, kept to compare token use with the server's percentages over time.
- `oauth.py`: the token, usage and profile endpoints, the header probe, and the formatting of reset times. `subscription.py` reads the plan label; `pace.py` computes the weekly pace marker.
- `transfer.py`: export and import. `settings.py`: `settings.json`. `migrations.py`: one-time data migrations. `update_check.py`: the PyPI version check.
- `tokens.py`: `Ledger`, the token counts read from Claude Code's transcripts and credited to accounts by the switch history, or a `cswap run` session to the account it runs as. `token_windows.py` decides which span of it each usage row and the billing period cover, as `pace.py` does for the pace marker, and `token_series.py` cuts it into each account's billing periods, weeks and 5-hour windows back through the history, summed in one pass; `token_quota.py` sets each per-model week of it beside the recorded usage readings, as tokens per server percent.

**Storage and platform.** Leaf modules that the core calls.

- `credentials.py`: `CredentialStore`, which decides Keychain or file and reads and writes both. `macos_keychain.py` wraps the `security` tool.
- `paths.py`: resolves Claude Code's config and credential paths the way Claude Code does, and the backup root and its `history/`.
- `claude_locks.py`: Claude Code's lock protocol. `locking.py`: cswap's own `FileLock`.
- `process_detection.py`: finds running Claude Code instances. `spawn.py`: runs helper processes without `fork()`.
- `fsutil.py`: atomic writes and link helpers. It imports nothing from the package.

## Finding things in `switcher.py`

It is one class of about 8,000 lines. The methods sit in roughly this order:

| Looking for | Search for |
|---|---|
| Slot lookup, aliases, reordering | `resolve_account`, `set_alias`, `swap_accounts`, `move_account` |
| Which slot is active | `_active_slot`, `current_account_number` |
| Per-account threshold, priority, disable | `set_account_threshold`, `set_account_priority`, `set_account_disabled` |
| Refreshing a stored token | `consume_backup_grant` |
| Adding and removing accounts | `add_account`, `add_account_from_token`, `login_account`, `remove_account` |
| Fetching usage | `_fetch_active_usage`, `_fetch_account_usage`, `_collect_usage_entries` |
| What dashboards read | `accounts_snapshot` |
| `cswap list` and `cswap status` | `list_accounts`, `status` |
| Token figures beside the usage rows | `token_roster`, `_token_counts`, `token_report`, `token_graph`, `token_quota` |
| Switching | `switch`, `switch_to`, `_classify_outgoing_credential`, `_perform_switch` |

## State on disk

Everything lives under the backup root (its location per platform is in the [README](../README.md#data-locations)).

| Path | Owner | Holds |
|---|---|---|
| `sequence.json` | `switcher.py` | The slots, each slot's identity, alias and policy, and which slot is active |
| `configs/`, `credentials/` (Keychain on macOS) | `switcher.py` through `CredentialStore` | Each slot's backed-up config and credential |
| `cache/usage.json` | `usage_store.py` | Last good usage reading and fetch state per account |
| `history/usage-YYYY-MM.jsonl`, `history/usage-state.json` | `usage_readings.py` | Each usage reading that changed, and one per account every six hours, a file per month (`tokens.HISTORY_DAYS`); each account's last reading |
| `history/tokens.json`, `history/tokens.<hash>.json` (`tokens._ledger_names`) | `tokens.py` | Read offsets per transcript, per-request token counts (`tokens.RETENTION_S`), hourly sums per account and model and past 5-hour windows (`tokens.HISTORY_DAYS`), the account changes read from the log, and the login each session runs under, hashed |
| `history/tokens.json.scanned`, one beside each ledger | `tokens.py` | When the last read that found nothing new started, for the ledger file as it was saved |
| `cache/tokens_ledger.json` | none | The ledger of `cswap tokens` in releases 1.6.0 and 1.7.0 ([tokens.md](tokens.md#where-the-history-is-kept)) |
| `settings.json` | `settings.py` | User preferences |
| `autoswitch_state.json` | `autoswitch.py` | Cooldown and quarantined accounts |
| `mappings.json` | `mappings.py` | Directory to account |
| `sessions/<num>-<email>/` | `session.py` | One Claude Code profile per account |
| `signin/` | `signin.py` | The scratch Claude Code profile of a `cswap login`, present only while one runs |
| `desktop/<email>-<hash>/` | `desktop.py` | One Claude Desktop data folder per account, with that window's own sign-in |

## Flows that cross modules

### Usage collection

Every surface gets usage from one function, `_collect_usage_entries` in `switcher.py`. `cswap list`, `cswap status` and the usage-aware switch strategies call it on demand. The TUI and the menu bar reach it through `SnapshotSource.take`. The auto engine calls it on its own schedule from `_collect_scheduled_usage`.

A caller only nominates accounts. Whether a request is actually sent is decided in one place, `UsageStore.reserve`, which checks freshness, backoff, another process's claim and the stored poll plan under the store lock, then hands out a lease. This is why a dashboard that repaints every few seconds sends no more requests than one `cswap list`.

The fetch runs with no store lock held. `UsageStore.record` then merges the result: a success replaces the last good reading and stores the next poll time from `poll_policy.py`; a failure only updates the backoff fields, so the last good reading keeps being shown.

While `tokens.show` is on ([tokens.md](tokens.md#settings)), the collector then hands each new reading to `usage_readings.record`, outside the store lock; `cswap import-usage` does the same for the readings `UsageStore.adopt` took. That module's lock (`history/.usage-readings.lock`) is a leaf lock, waited for half a second at most.

Read next: the module docstrings of `usage_store.py`, `poll_policy.py` and `snapshot_source.py`.

### Token figures

With `tokens.show` on, `list_accounts` and `status` call `tokens.start_scan` right after the account list is built: a thread loads the ledger and starts a `tokens.Refresh` thread on it, so the ledger is loaded and the transcripts are read while usage is collected over the network. The refresh stops reading at a deadline counted from the start the CLI passes as `token_budget_from` for `list`, `status` and a switch (`tokens.deadline_for`); a switcher built without one, as the menu bar, the TUI and `cswap auto` hold, starts no scan. The refresh saves where it got to, and the next command continues; `_token_counts` waits for the load and then for the refresh (its docstring says how long), then joins each slot's usage reading, plan record and settings into spans (`token_windows.account_spans`) and sums them in one pass over the ledger (`Ledger.span_totals`). The row helpers draw the result; `json_output.tokens_to_json` owns its JSON. `cswap tokens` runs the same bounded refresh through `token_report`, and `cswap tokens --graph` through `token_graph`, which keeps part of the budget to sum every window of each account in one pass (`Ledger.history`, `token_series.TokenIndex`); with `--quota`, `token_quota` then reads the recorded usage readings (`usage_readings.scoped_points`), newest month first, until a time of its own.

Every caller passes the ledger a `tokens.Roster` built by `token_roster`: each slot's identity today, the live slot and the stored logins (`_stored_logins`). The ledger replays the logged account changes from it to credit each request to an identity, and credits a `cswap run` session to the identity of the stored login its transcript names.

Each ledger file has a lock of its own beside it in `history/` (`.tokens.lock`, or `.tokens.<hash>.lock` for `tokens.<hash>.json`), a leaf lock: it is never held together with cswap's lock or Claude Code's, and no network runs under it. A refresh that finds it held returns at once with what the ledger already holds. While it folds, the ledger reads the 5-hour resets `usage_readings` recorded (`five_hour_resets`, which takes no lock) to place each past 5-hour window; `token_graph` has it place the windows since the last fold the same way and check those it rebuilt against the same resets and the stored reading's (`Ledger.five_hour_history`).

Read next: the module docstrings of `tokens.py` and `token_windows.py`. The rules as users see them are in [tokens.md](tokens.md).

### A switch

`switch` picks a target and `switch_to` is given one; both end in `_perform_switch`. It takes three locks in a fixed order: cswap's own lock, Claude Code's credential lock, Claude Code's config lock. Under them it:

1. backs up the outgoing login into its slot, after `_classify_outgoing_credential` decides whether the live credential really belongs to that slot;
2. reads the target slot's backup;
3. writes the target credential to the live store;
4. replaces `oauthAccount` in the live `.claude.json`, leaving the rest of the file alone;
5. records the new active slot in `sequence.json`.

A failure rolls the earlier steps back. Everything under the locks is local I/O; the identity lookup that step 1 needs is fetched before the locks are taken.

Read next: the module docstring of `claude_locks.py`, and the docstring of `_classify_outgoing_credential`.

### Token refresh

A refresh token works once: after it is used, only its successor is valid. Refreshing a stored credential therefore goes through one gate, `consume_backup_grant`, which serializes refreshes per slot, re-reads the freshest copy before it posts, and always persists or stashes the successor. The auto engine uses it before activating a target, and session mode before seeding a profile. The usage poll uses it for an idle account only after the usage endpoint has answered 401 to the stored token, so a refresh token is not sent over a network that has just failed a cheaper request.

The active account is the one exception. Its expired token is refreshed in `_fetch_active_usage`, inside Claude Code's own credential lock, so a running Claude Code adopts the new token instead of colliding with it.

Read next: the docstrings of `consume_backup_grant` and `_fetch_active_usage`.

### Session mode

`cswap run` calls `SessionManager.run`. `setup_session` creates or reuses the account's profile directory, seeds it with the slot's credential, and links the user's settings and history from `~/.claude` into it. Claude Code is then started with `CLAUDE_CONFIG_DIR` pointing at the profile, which leaves the default login untouched.

If the account is already the active default login, it starts plain `claude` instead, because two copies of one credential drift apart.

Read next: the module docstring of `session.py`.

### A sign-in

`cswap login` calls `login_account`, which starts with `signin.run`: Claude Code's own `claude auth login`, run with `CLAUDE_CONFIG_DIR` pointing at a scratch directory, so the live login is not touched. cswap speaks no OAuth for this. It reads back the account and the credential Claude Code stored in that directory and deletes it.

`login_account` then checks whose credential it is and, under the three locks a switch takes, stores it in the slot that account already has or in a new one. A new slot is not activated. When the account is the one Claude Code is using, the live login is rewritten from the slot before the locks are released, so a switch never finds the slot holding a newer login than the live store.

Read next: the module docstring of `signin.py`, and the docstring of `login_account`.

### Auto-switch

`AutoSwitchEngine.tick` collects usage, ranks the candidates (`_rank_candidates`), freshens the chosen target's token (`_freshen_target`) and calls `switcher.switch_to`. `cswap auto`, the TUI's auto screen and the menu bar all run this same engine and render its events. Cooldown and quarantine are kept in `autoswitch_state.json` under their own lock, so a cron-driven `--once` and a long-running loop agree.

Read next: the module docstring of `autoswitch.py`. The rules as users see them are in [auto-switch.md](auto-switch.md).

## Rules that hold everywhere

- **Lock order.** cswap's lock, then Claude Code's credential lock, then its config lock. Never the other way round.
- **No network under a lock.** A switch does only local I/O under its locks, and the usage store never holds its lock across a fetch. The single deliberate exception is the token refresh described above.
- **A used refresh token's successor is never dropped.** Once the refresh is posted, the new credential is persisted or stashed, whatever else fails.
- **A live credential enters a slot only when it is known to belong there.** Writing another account's credential into a slot destroys that slot's only refresh token.
- **The active slot is read from the live login.** `_active_slot` decides it. The account `.claude.json` names is only its fallback, because another program signed in to a different account can rewrite that name. Ask `current_account_number` instead of matching the config yourself. The answer is for display and for choosing: it never licenses a credential write.
- **The usage store persists readings and fetch state only.** Labels such as "token expired" are derived on every pass and never written.
- **Polling numbers live in `poll_policy.py` only.**
- **Collection and the engine tick never raise.** A failure becomes a state or an event.
- **Surfaces hold no account logic.** Dashboards read through `SnapshotSource`; the engine does not print.
- **Import direction.** `session.py`, `signin.py`, `desktop.py` and `credentials.py` do not import `switcher.py`. `fsutil.py` imports nothing from the package. The TUI's heavy imports stay inside `tui.run`, and `usage_bars.py` imports no Textual, so the CLI can draw bars without it. `tokens.py`, `token_windows.py`, `token_series.py`, `token_quota.py`, `usage_readings.py`, `graph_view.py` and `graph_quota.py` are imported only on the paths that use them, so while `tokens.show` is off no command but `cswap tokens` loads them.
- **Paths come from `paths.py`.** Do not hardcode `~/.claude`; Claude Code's own resolution has cases that differ.
- **`cache/` holds only what can be fetched or read again.** The move from `~/.claude-swap-backup` may wipe it. What cannot be rebuilt, the token ledger and the usage readings, lives in `history/` (`paths.get_history_dir`), which that move carries across instead of wiping.

## Tests

`uv sync`, then `uv run pytest`. CI runs the same on Linux, macOS and Windows. Tests are mostly one file per module, `tests/test_<module>.py`.

Tests cannot write the real account store: `tests/conftest.py` installs a process-wide guard that refuses any write under the real data paths, on top of the per-test temporary home.

`tests/test_display_goldens.py` pins the token figures of list and status byte for byte; its docstring says how to rewrite a golden after a change to the views. `tests/test_graph_goldens.py` pins `cswap tokens` and its graph the same way, with goldens and an update variable of its own.
