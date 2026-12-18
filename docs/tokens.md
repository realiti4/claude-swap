# Token figures

`cswap tokens` shows how many tokens this computer sent to and received from the model, totalled per account and listed per prompt. The figures come from the transcripts Claude Code writes under its config directory (`~/.claude/projects`, or `projects` in `CLAUDE_CONFIG_DIR` when that is set); nothing is asked of the usage API for them.

## Which account a request is charged to

Per-account figures are an estimate: each request is credited from cswap's switch log, and the server's usage reading wins where they disagree. `cswap tokens` prints that sentence under its title, and its `--json` carries `accountsEstimated: true`. Only the split between accounts is estimated: each API response counts once, on one account, even when a resumed, forked or compacted session copies it into another transcript. It counts with the largest input and output any copy of it records. A reply whose four usage counts are all zero made no request and is skipped, its time included: Claude Code 2.1.287 and 2.1.346 write the copy of a reply from before a session's compaction that way, with that reply's time, when the session goes on in a new transcript, and that time is neither when the new transcript began nor when its next request was sent.

The switch log is every account change cswap logs: switches, forced activations, a `cswap add` or credential update of the login Claude Code is using, and the swaps, moves, removals and additions that renumber slots. A transcript does not say which login sent each request, so a request is credited to the account that was active when it was sent, and one already in flight when a switch lands stays with the account that sent it. Requests sent within a minute after a switch are the ones whose account rests on Claude Code having picked up the new login at once; `cswap tokens` lists their share.

A `cswap run` session is credited to the account it runs as when its transcript names that login (Claude Code 2.1.331 and 2.1.332 do) and the login is a stored account that was not the default login's when the session began; none of its requests counts as sent just after a switch. A request that a resumed or forked session copied is credited this way only when every session that could have sent it runs as the same account; otherwise it is credited by time.

The estimate has one known limitation. A running Claude Code, the VS Code extension in particular, can keep using the login it started with for longer than that minute: measured on one machine during a fast auto-switch rotation (issue #612), requests from several hours were credited to an account whose own usage reading showed no open window.

## The first run reads in slices

A first read of a month of transcripts takes longer than a command may run, so each `cswap tokens` reads for up to three seconds, newest sessions first, and remembers where it stopped. Until the read is complete, the report says how far back it is complete; later runs finish the job. A transcript that cannot be opened counts as not yet read until it can be. Once complete, a run reads only what Claude Code appended since the last one.

Everything older than Claude Code's own session cleanup (`cleanupPeriodDays`, which Claude Code 2.1.287 takes as 30 days when it is unset) was never there to read. The same holds after cswap read nothing for longer than that period: Claude Code may have deleted transcripts it never read.

## Where the history is kept

`cswap tokens` keeps what it reads in a ledger, `history/tokens.json` under the [backup directory](../README.md#data-locations); the transcripts of another `CLAUDE_CONFIG_DIR` get a ledger of their own beside it. It keeps hourly sums per account and model for 400 days, longer than Claude Code keeps the transcripts they come from. A first run builds the ledger from the transcripts alone: the ledger `cswap tokens` of releases 1.6.0 and 1.7.0 keeps in `cache/tokens_ledger.json` is neither read nor written. What each file holds is listed in [architecture.md](architecture.md#state-on-disk).

## Not visible here

Usage that never passed through this computer (claude.ai, other machines on the same account), `cswap run` sessions with `run.shareHistory` off (they keep their transcripts in their own config directory), requests whose usage Claude Code writes to no transcript (compaction, title generation and away summaries may be among them), transcripts Claude Code deleted before the first read, and a login changed outside cswap, until `cswap add` records it (requests between Claude Code's own sign-in and the add stay with the previous account).

The numbers behind these rules, and how the transcripts are read, are in the docstring of `src/claude_swap/tokens.py`. The `--json` fields are in [json-output.md](json-output.md).
