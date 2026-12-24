# JSON output reference

`cswap list --json`, `cswap status --json` and `cswap switch --json` print a single JSON object on stdout; human-readable notices go to stderr. The commands and an example are in the [README](../README.md#json-output-for-scripting).

## Contract

- Every payload carries a `schemaVersion` (currently `1`).
- On a handled error stdout is `{"schemaVersion":1,"error":{...}}` with a non-zero exit code.
- `--switch`/`--switch-to` report `{"switched": true|false, "from": …, "to": …, "reason": …}`.

## Usage windows

Each account row has a `usage` object with `fiveHour` and `sevenDay` windows (`pct`, `resetsAt`).

- A window's `pct` is `null` when the usage API reported `utilization: null` for it.
- A window the account does not have (an Ultra account's `fiveHour`) is omitted.
- A per-model `scoped` window carries `probeAfter` (ISO-8601) when a setup-token's Fable probe (`usage.fableProbe`) found it used up: the row is kept as read, and Fable is not asked again before that time.
- Usage is served from a per-account cache: when the usage API is briefly unreachable, the last-known numbers are shown instead of nothing (the human view heads them with their age and the failure, e.g. `last read 6m ago (timeout)`).
- A window's `pct` is the figure as last read. Once its `resetsAt` has passed, that figure describes the window that ended; the human views print `?` for it, and the JSON is unchanged.

## Optional row fields

These apply to `list` rows and the managed active row from `status --json`. All are additive.

| Field | Present when | Meaning |
|---|---|---|
| `usageFetchedAt`, `usageAgeSeconds` | the row has decision-trusted usage | How old the measurement is. |
| `lastGoodUsage`, `lastGoodFetchedAt`, `lastGoodAgeSeconds` | `usage` is null but a last-known measurement exists: data too old to drive a decision (`usageStatus` stays `unavailable`), or a row in a non-`ok` state such as `token_expired` | Preserves the human display without making the account actionable. |
| `usageError` | `usage` is null and nothing else explains it (`usageStatus` is `unavailable`) | The last fetch failure by kind (e.g. `http-429`, `timeout`). |
| `usageRetryAt` | the cache is backing off from that failure | The time of the next attempt. |
| `disabled` | the account is held out of rotation with `cswap disable` | `true`; absent otherwise. |
| `threshold` | a per-account threshold is set with `cswap threshold` | e.g. `85.0`; absent otherwise, so a fleet that never sets a policy emits rows identical to before. |
| `alias` | an alias is set with `cswap alias` | e.g. `"dev"`; accounts without one omit the key. |
| `loginExpiresAt` | the stored login records when its refresh token expires | ISO-8601 UTC: the moment the slot will need `cswap login N`, so a script can warn a few days ahead instead of discovering `relogin_required`. Absent when Claude Code recorded no such date for that login. |
| `usableAt` | the account is at a limit, judged on `usage` (`list` rows only) | ISO-8601: when it can serve requests again, the `resetsAt` of the last full window to reset. The windows that count are the ones auto-switch weighs: `fiveHour`, `sevenDay` and the per-model windows named in `autoswitch.model`. Absent when the account is usable, its usage is unknown, or a full window carries no reset time. |
| `plan` | the slot's subscription plan has been read from the profile endpoint at least once | `label` as the human views print it (`Ultra`, `Max 5x`, `Pro`, `Team`, `Free`), the raw `tier`, then `organizationType`, `billingType`, `subscriptionStatus`, `planDisplayName` and `subscriptionCreatedAt` when the profile carried them, `expired` (`true` once the subscription is `canceled` and the account is back on the free tier; the human views show that as a highlighted `Free`) and `fetchedAt`, the last successful profile read. Plans refresh on their own six-hour cadence, not with usage. |
| `tokens` | the token figures were computed this run (see the next section for when they are not) | The tokens this computer sent and received on the account, from Claude Code's transcripts ([tokens.md](tokens.md)): `anchor`, what started the billing period (`subscription`, `setting` or `calendar`); `period`, since the billing period began; `previousPeriod`, the billing period before it by the same rule and anchor, with an exclusive `end` (ISO-8601 UTC) where `period` starts, present also where the views leave it out ([tokens.md](tokens.md#what-the-figures-mean)); then `fiveHour`, `sevenDay` and `scoped` (a list of the per-model windows, each with its `name`), a window without a figure leaving out its key. Each figure has `start` (ISO-8601 UTC), `sent`, `received` and `complete` (`false` while unread transcripts could add to it, as for every span that starts before `tokenScan.historyFrom`). The `usage` object is unchanged. |

`cswap list --json --usable-first` orders `accounts` by the same judgement: usable accounts first, then those with a `usableAt`, soonest first, then those at a limit with no known end, then those whose usage is unknown. Ties keep the usual order. Because it reads `usage`, a reading too old to act on counts as unknown. The human view orders the same way.

## `tokenScan` and `accountsEstimated`

Payloads that carry `tokens` rows also carry `tokenScan`: how far Claude Code's transcripts have been read. `scannedAt` is when the last read started, `complete` whether every transcript was read to its end, `pendingUntil` the newest modification time among files with unread bytes, raised to the read's start when it stopped before listing every file (figures whose span starts before it are lower bounds), and `historyFrom` the earliest time the figures can account for. They also carry `accountsEstimated: true`: which account paid for each request is an estimate ([tokens.md](tokens.md#which-account-a-request-is-charged-to)), so an account's figures can differ from what it was charged even when `complete` is true. When this run shows no figures because the read did not finish in time, `tokenScan` carries `"skipped": true`; when an error stopped them, `"failed": true` (`claude-swap.log` names it). Either way its other fields are null or false, and no row carries `tokens` and there is no `accountsEstimated`; read both markers with a default, since each is present only when true. The rows' `tokens`, `tokenScan` and `accountsEstimated` are all absent when the figures are off (`tokens.show`) or Claude Code has no transcripts on this computer.

## Pace fields on weekly windows

Weekly windows (`sevenDay` and per-model `scoped` entries, never `fiveHour`) additively carry pace fields once the week is about a day old.

| Field | Meaning |
|---|---|
| `expectedPct` | Where usage would sit if spread evenly across the week. |
| `aheadOfPace` | `true` when meaningfully above that: the same signal the human views show as an `(ahead)`/`(ahead of pace)` marker. |
| `projectedExhaustionAt` | The current rate extrapolated into an ETA to 100%. |
| `willLastToReset` | Whether the quota will last to the reset at the current rate. |

The two projections stay `--json`-only, since a linear projection is too rough to present as fact in the UI.

## `cswap auto --json`

`cswap auto --json` emits an event stream instead: one JSON object per line (`{"schemaVersion":1,"event":"switch","ts":…, …}`) with kinds like `poll`, `switch`, `no-switch`, `account-quarantined`, `all-exhausted`, `error`. The contract is additive: new kinds and fields may appear, so scripts should ignore unknown ones.

## `cswap tokens --json`

`{"schemaVersion": 1, "hours": …, "accountsEstimated": true, "totals": {…}, "prompts": […], "tokenScan": {…}}`. No prompt or reply text is included; the rules behind the figures are in [tokens.md](tokens.md).

- `accountsEstimated` is always `true`, as in the payloads above.
- `totals` maps each account to `sent`, `received`, `calls`, `prompts`, `cacheRead`, `uncertainCalls` and `uncertainSent`, keyed by the slot the account holds today, whichever slot it had when it paid (`"?"` when unknown, or an account no longer managed). The last two count the requests sent just after a switch, whose account is the least certain ([tokens.md](tokens.md#which-account-a-request-is-charged-to)).
- Each entry of `prompts`, oldest first, has `ts` (when it was sent, as a UTC ISO time like `2026-12-01T09:30:00Z`), `account`, `accounts`, `project` (folder name only), `calls`, `sent`, `received`, `cacheRead`, `peakContext` and `models` (model id → calls, in the order the models first served the prompt, by send time). `account` is the account that served the prompt's first request, by send time. `accounts` maps every account that paid for any of its requests to `calls`, `sent` and `received`, in the order they first did; it has more than one key only when a switch happened while the prompt was being answered, and `totals` then counts the prompt once in `prompts` under each of them. Both name accounts as `totals` does.
- `tokenScan` has the four fields above, and never carries `skipped`, since `cswap tokens` reports what its read reached. It is absent when Claude Code has no transcripts on this computer and none were ever read here; without the transcripts, `cswap tokens` reports what earlier reads kept, with their `tokenScan`. When the ledger file is one a later build wrote, or one this build cannot read and cannot move aside, or an error stopped the read, it carries `"failed": true` with its other fields null or false, as above, and `totals` and `prompts` are empty; `claude-swap.log` says which.

## `cswap tokens --graph --json`

`{"schemaVersion": 1, "accountsEstimated": true, "graph": {"accounts": […]}, "tokenScan": {…}}`: every window `cswap tokens --graph` can draw, oldest first, each row from the window that holds the later of the history start and, with `--weeks N`, the time N weeks ago, never more than 400 days back. Until a read has listed every transcript, `tokenScan.historyFrom` is `null` and the rows start where the first read reaches back to, Claude Code's session cleanup period (`cleanupPeriodDays`) before that read began ([tokens.md](tokens.md#the-first-run-reads-in-slices)). What the windows are, and when one counts in full, is in [tokens.md](tokens.md#token-use-over-time). `--tall` and `--quota` take no `--json`.

Each account, in list order, has `number`, `email` and `alias` (when one is set), then:

| Key | Present when | Holds |
|---|---|---|
| `billing` | always | `anchor` (`subscription`, `setting` or `calendar`, as in a list row's `tokens`) and `windows`, one per billing period |
| `sevenDay` | the account's stored usage reading has a 7-day window | the reading and `windows`, one per week |
| `scoped` | the reading has per-model windows | one entry per window, in the reading's order: `name`, the reading and `windows` |
| `fiveHour` | the reading has a 5-hour window | the reading, `rebuildConfirmed` and `windows`, one per 5-hour window |

The reading is the stored one the row's windows are placed by, as read: `pct`, `usageFetchedAt` and `resetsAt` (as the usage API sent it; absent when it sent none). Once `resetsAt` has passed, `pct` describes the window that ended then, not the `current` one. `usageFetchedAt` is when that reading was taken: the last good one, however old, which a list row calls `lastGoodFetchedAt` once it is too old to act on. A row whose reading gives no window to place, such as a weekly row without a reset, has `"windows": []`.

Each window has `start` and an exclusive `end` (ISO-8601 UTC; the running window's `end` is when it resets or the next billing period begins), `sent`, `received`, `cacheRead` and `cacheWrite` (part of `sent`; `null` for a window that starts before `tokenScan.modelsFrom`, whose hourly sums may not split them out, and for every window while `modelsFrom` is `null`), `complete` (whether its figures are final, and for a 5-hour window rebuilt from requests its bounds too; the graph draws a bar only then), `approximate` (a 5-hour window rebuilt from this computer's requests rather than placed by a usage reading's reset) and `current` (the window still running). `rebuildConfirmed` says whether the recorded readings confirm the rebuild for the account: the graph draws its approximate windows only then. It is `false` until `tokenScan.complete` is `true`: the check waits for a read of every transcript. Requests credited to no managed account (`"?"` in `cswap tokens --json`) are in no account's windows.

`tokenScan` and `accountsEstimated` are as [above](#tokenscan-and-accountsestimated); `tokenScan` adds `modelsFrom`, the time from which the sums per model are complete. When the read failed, for a reason given above for `cswap tokens --json`, `graph.accounts` is empty, `tokenScan` carries `"failed": true` and there is no `accountsEstimated`. With no account managed, or no transcripts on this computer and none read here before, the document is `{"schemaVersion": 1, "graph": {"accounts": []}}`. A handled error, such as a name that matches no account, prints the error envelope of the [contract](#contract) instead, with exit code 1.
