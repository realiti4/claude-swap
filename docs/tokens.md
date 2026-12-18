# Token figures

With `tokens.show` on, `cswap list`, `cswap status` and the list `cswap switch` prints show, beside each usage window, how many tokens this computer sent to and received from the model on that account while the window has been open, and on the account header how many since the billing period began and in the period before it; the TUI, `cswap watch`, the menu bar and `cswap auto` read no transcripts. The figures come from the transcripts Claude Code writes under its config directory (`~/.claude/projects`, or `projects` in `CLAUDE_CONFIG_DIR` when that is set); nothing is asked of the usage API for them.

```
  8: name@example.com · Team · ↑9.8G ↓41.2M since Nov 14 · previous: ↑38.5G ↓162.0M
     ├ 5h:      0%   ↑   1.2M ↓   3.4k
     ├ 7d:     93%   ↑   2.9G ↓  11.4M   resets 15:00         in 1h 0m
     ├ Fable: 100%   ↑   1.1G ↓   4.2M   resets 15:00         in 1h 0m  (!)
     └ login:                           expires Dec 8 07:09   in 6d 17h
```

## What the figures mean

- `↑` is **sent**: input tokens plus the tokens read from and written to the prompt cache, everything a request carried to the model. `↓` is **received**: the tokens the model generated.
- A window's figure covers the requests sent since that window opened, which is its reset time minus its length (five hours, or seven days for the weekly and per-model rows). A per-model row counts only that model's requests. A window whose reset has passed shows no figure, like its percentage.
- A `5h` row at 0% with no reset shows the tokens sent since that reading was taken: any request since then would have opened the window.
- The header figure covers the current **billing period**, taken to renew on the subscription's monthly anniversary (nothing cswap reads states the renewal date), from the start of its hour, when the account's profile reports when the subscription began (`plan.subscriptionCreatedAt` in `--json`; a time without a zone is read as UTC, and a subscription whose first hour has not begun is not used), else from local midnight of the day of the month set with `cswap config set tokens.billingDay N`, else of the first of the month (in a zone whose offset is not a whole number of hours, from the next whole hour). `since` names the day it started, and `--json` says which rule applied (`anchor`).
- `previous:` gives the billing period before the current one, by the same rule; for a subscription still in its first period, it is the month before the subscription began, by the same anniversary. It shows only when at least 90% of that period lies at or after the start of the logs this computer has read (`tokenScan.historyFrom` in `--json`), with `≥` while it is a lower bound: it starts before then, or transcripts are still unread. Below 90% it is left out, with a note naming the day the logs here start; while a first read has not yet found that start, it is left out under the note saying how far back the read is complete. On a terminal too narrow for the header line with it, it moves to a line of its own under the header; piped output keeps it on the header line.
- `≥` marks a lower bound: transcripts that could add to the figure have not all been read yet (see below).

## Which account a request is charged to

Per-account figures are an estimate: each request is credited from cswap's switch log, and the server's usage reading wins where they disagree. `cswap tokens` prints that sentence under its title and `cswap tokens --graph`, with or without `--quota`, under its legend, `cswap list` and `cswap status` print no note, and the `--json` of all three carries `accountsEstimated: true`. Only the split between accounts is estimated: each API response counts once, on one account, even when a resumed, forked or compacted session copies it into another transcript. It counts with the largest input and output any copy of it records. A reply whose four usage counts are all zero made no request and is skipped, its time included: Claude Code 2.1.287 and 2.1.346 write the copy of a reply from before a session's compaction that way, with that reply's time, when the session goes on in a new transcript, and that time is neither when the new transcript began nor when its next request was sent.

The switch log is every account change cswap logs: switches, forced activations, a `cswap add` or credential update of the login Claude Code is using, and the swaps, moves, removals and additions that renumber slots. A transcript does not say which login sent each request, so a request is credited to the account that was active when it was sent, and one already in flight when a switch lands stays with the account that sent it. Requests sent within a minute after a switch are the ones whose account rests on Claude Code having picked up the new login at once; `cswap tokens` lists their share.

A `cswap run` session is credited to the account it runs as when its transcript names that login (Claude Code 2.1.331 and 2.1.332 do) and the login is a stored account that was not the default login's when the session began; none of its requests counts as sent just after a switch. A request that a resumed or forked session copied is credited this way only when every session that could have sent it runs as the same account; otherwise it is credited by time.

The estimate has one known limitation. A running Claude Code, the VS Code extension in particular, can keep using the login it started with for longer than that minute: measured on one machine during a fast auto-switch rotation (issue #612), requests from several hours were credited to an account whose own usage reading showed no open window.

## The first run reads in slices

A first read of a month of transcripts takes longer than a command may run, so each `cswap list`, `cswap status` or `cswap tokens` reads for up to three seconds, newest sessions first, and remembers where it stopped; `cswap tokens --graph` stops a little sooner, the more so the more requests the history holds one by one, to leave time to sum every window. Figures whose span the read has not yet reached carry `≥`, with a note saying how far back the read is complete; later runs finish the job. A transcript that cannot be opened counts as not yet read until it can be. Once complete, a run reads only what Claude Code appended since the last one, and a `cswap list` or `cswap status` within fifteen seconds of the last read reads nothing new.

Everything older than Claude Code's own session cleanup (`cleanupPeriodDays`, which Claude Code 2.1.287 takes as 30 days when it is unset) was never there to read, so a figure whose span began before then (a billing period, or a usage window when that period is under a week) is a lower bound and says so. The same holds after cswap read nothing for longer than that period: Claude Code may have deleted transcripts it never read.

## Where the history is kept

The figures and `cswap tokens` are summed from one ledger, `history/tokens.json` under the [backup directory](../README.md#data-locations), so it is there once either has read the transcripts; the transcripts of another `CLAUDE_CONFIG_DIR` get a ledger of their own beside it. It keeps hourly sums per account and model for 400 days, longer than Claude Code keeps the transcripts they come from. `history/usage-YYYY-MM.jsonl` keeps the usage readings that changed ([while the figures are on](#settings)), to set the figures beside the server's percentages over time. A first run builds the ledger from the transcripts alone: the ledger `cswap tokens` of releases 1.6.0 and 1.7.0 keeps in `cache/tokens_ledger.json` is neither read nor written. What each file holds is listed in [architecture.md](architecture.md#state-on-disk).

## Settings

- The figures are off by default; `cswap config set tokens.show true` turns them on. Off, no transcript is read and no usage reading is kept, and the views show no figure or token note; [json-output.md](json-output.md#tokenscan-and-accountsestimated) says which `--json` fields they then leave out. `cswap tokens` and its graph read the transcripts whatever `tokens.show` says, since reading them is what they are for.
- `cswap config set tokens.billingDay 14` starts the billing period on the 14th for accounts without a usable subscription date: none in the profile, a subscription not begun yet, or a lapsed plan.

## Token use over time

`cswap tokens --graph` draws each account's tokens window by window: a row per measure the list shows (the billing period, the 7-day window, each per-model window, and the 5-hour window where the plan has one), a column per window, oldest first, and the window still running right of the `│` that runs down the page. Each percentage is the account's last stored reading, however old, and it goes once its window has reset; nothing is asked of the usage API.

```
Tokens this computer sent per window (input + cache): the use, not the limit
  8  team@example.com  · Team  peak   last    now
     ├ billing          ░▆│█   3.6G   2.9G   3.6G
     ├ 7d           ░▄▇█▅▇│▇   1.1G   910M   940M  73%
     ├ Fable         ░▆▇██│▇   310M   300M   270M  99%
     └ 5h            ░░▁▅▂│█   290M    80M   290M  61%
```

- **The columns.** Billing periods go back month by month by the rule of the header's `since`, by the subscription's anniversary also before the subscription began. Weekly limits reset at a fixed time each week, so each weekly and per-model window lies a whole number of weeks from the stored reading's reset, however old that reading is; a per-model row follows its own reset. The 5h row's earlier windows are placed by the usage readings cswap recorded while they ran, and the others rebuilt from this computer's requests: a window opens at the ten-minute floor of the first request after the one before it reset. A row with no window to place is left out, such as a weekly row whose reading has no reset. An idle 5-hour reading names no window: its row shows the earlier ones and any window this computer's requests opened since, rebuilt from them, where the list counts from when that reading was taken.
- **The bars.** `▁` to `█` is a window's tokens sent, on the scale of the row's peak; `_` means nothing was sent; `░` means the window is not counted in full: it began before the logs this computer has read (the legend names the day, and the day the per-model history starts), or transcripts that could add to it, or move a 5-hour window rebuilt from requests, are still unread. A window that ended before the last eight days keeps its bar while a read catches up, because every request in it was counted already. A rebuilt 5-hour window is `░` too until the recorded readings confirm the rebuild for its account: they go back a week, and the windows its requests of the last eight days open by themselves end within a minute of each reset they reach, recorded or in the stored reading, at least three times. The check waits for a read of every transcript, since one still unread could move those windows. `≈` after the 5h label marks a row that draws rebuilt windows. Readings are recorded only while `tokens.show` is on.
- **The figures.** `peak` is the largest window drawn, `last` the latest closed one, `now` the running one (`≥` while it is a lower bound; a running 5-hour window rebuilt from requests has none until its bar would be drawn, since an unread request could open it earlier); the header says how old the reading is once that is over an hour.
- **The width.** The newest windows that fit are drawn, older ones behind `‹`; below about 60 columns the figures give way, `last` first, before the windows do. Piped output is drawn `COLUMNS` wide, or 100 columns, and has no colour unless `FORCE_COLOR` is set.

`cswap tokens --graph 3 dev` draws only the accounts named (numbers, aliases or emails), in list order, and `--weeks N` only the last N weeks; `--tall` draws one account with three rows per measure, its peak on an axis and the dates its windows start under them, and `--json` prints every window it can draw, with the readings behind them ([json-output.md](json-output.md#cswap-tokens---graph---json)). Requests credited to no managed account are on no row.

### Weekly limits in this computer's tokens

`cswap tokens --graph --quota` sets each per-model weekly window (Fable and the like) beside the usage readings cswap recorded of it, to show how much of this computer's use one whole limit holds. A week's figure is the tokens sent from its start until its reading stood at a whole percent from 20 to 99, weighted by kind, times 100 and divided by that percent: local tokens per server percent. Each window has a block of its own, with a row per account grouped by plan, a column per week on one scale per plan, and `median`, `last`, `now` (the stored reading's percentage) and `change` (the last week against the median of the weeks before it, from three of them on). A limit that changes shows as a step in every account of its plan; a change in one account's use moves that account's row alone.

```
Fable: weighted tokens this computer sent per 100 % of the weekly limit
                          median   last   now change
 Team     8   ██████▆▆▆│▆  30.3M  24.1M   44%   -20%
          9  ░████ █▃▆▆│▆  30.2M  24.2M   53%   -20%
 Ultra   13   ███░█████│█  58.7M  58.4M   29%    -1%
```

- **The unit.** A token weighs what Anthropic's API price list charges for it against an input token, at its standard multipliers: cache write 1.25, cache read 0.1, output 5. The list charges cache reads at 0.025 on Fable 5.1 and 5.2 and at 0.05 on Opus 5.5 and Sonnet 5.5, so the standard 0.1 is the price of neither. How a subscription's percentage weighs tokens is not published, so the unit is a model, fixed so that weeks compare.
- **Which reading.** A reading below an earlier one of the same week means the count restarted (a limit reset or a grant); it and the later ones are left out. The week takes the highest whole percent from 20 to 99 at a moment the history can cut at exactly: while the week runs, the first reading showing it, the stored reading included; once it has closed, a whole hour between the first and the last recorded reading showing it, so a closed week's figure does not change later. A week whose readings from 20 to 99 % each changed before a whole hour is `░`, as is one that began before the logs this computer has read or whose transcripts are still unread; a week with no such reading is blank, as are the weeks before an account's first reading.
- **The error.** The server's percentage comes in whole percents, so a figure can be up to 1/pct off (5 % at 20 %). Use this computer cannot see makes it low, and tokens credited to the wrong account move it either way: an account more than 1.5 times from the median of its plan's accounts is marked `?`, once three of them have a median, and does not set the plan's scale. Marks and scales are taken over every account, whichever are named.
- **Filling in.** Usage readings are recorded only while `tokens.show` is on, each time cswap fetches an account's usage (`cswap list`, `cswap status`, `cswap auto`, the dashboard), and the weeks start at the first one recorded, 58 weeks back at most. The command reads them newest month first until 3.8 seconds after it started; the weeks it did not reach are `░`, and `--weeks N` reads fewer. `--quota` prints no JSON.

## Not visible here

Usage that never passed through this computer (claude.ai, other machines on the same account), `cswap run` sessions with `run.shareHistory` off (they keep their transcripts in their own config directory), requests whose usage Claude Code writes to no transcript (compaction, title generation and away summaries may be among them), transcripts Claude Code deleted before the first read, and a login changed outside cswap, until `cswap add` records it (requests between Claude Code's own sign-in and the add stay with the previous account).

The numbers behind these rules, and how the transcripts are read, are in the docstring of `src/claude_swap/tokens.py`; which span each row covers is derived in `src/claude_swap/token_windows.py`, and each window of the graph in `src/claude_swap/token_series.py`. The `--json` fields are in [json-output.md](json-output.md).
