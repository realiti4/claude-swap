# Session mode: how `cswap run` works

Reference for `cswap run`. Everyday use, and mapping directories to accounts, are in the [README](../README.md#run-multiple-accounts-at-the-same-time-session-mode).

## What a launch does

`cswap run 2` starts Claude Code as account 2 in the current terminal and nowhere else. Your default login in `~/.claude`, every other terminal and the VS Code extension keep the account they had, so two accounts can work side by side.

It does this without switching anything. Each account gets a profile directory of its own, and Claude Code is started with `CLAUDE_CONFIG_DIR` pointing at it. Everything after `--` is passed to `claude` unchanged, and cswap exits with claude's exit code.

```bash
cswap run 2                     # by slot number
cswap run user@example.com      # by email, or by alias
cswap run 2 -- --resume         # arguments for claude go after '--'
cswap run                       # the account mapped to this directory (see cswap map)
```

You can run the same account in several terminals; they share one profile.

An API-key account runs the same way, and always in a session profile, also when it is your default login: the key is never copied, so there is no second copy to drift. Its profile holds no login, only the onboarding state and the key's approval, so Claude Code does not ask about the key. `cswap run` hands the key to claude as `ANTHROPIC_API_KEY` and drops, with a warning, any other auth variable of your shell and `ANTHROPIC_BASE_URL`.

Claude Code's own configuration still applies, as it does to any login, and decides where the key goes. A base URL set under `env` in `settings.json` (shared into the profile by default, see below) or in a project's `.claude/settings.json` receives the key, and a provider such as Vertex selected in your shell can too. The key is also in the environment of the processes claude starts, hooks for example.

## Profiles

A profile lives in `sessions/<slot>-<email>/` under the [backup directory](../README.md#data-locations). The first `cswap run` of an account creates it from the account's stored login, refreshing the token once so the session starts with a fresh one. When the token endpoint refuses that login (`invalid_grant`), the run starts nothing, leaves the profile as it is and says to sign in again with `cswap login N`. Later launches reuse the profile after a local check that it is still signed in to the right account.

On macOS, Claude Code keeps each profile's login in a Keychain item of its own, separate from the default login's.

A profile is removed together with its account (`cswap remove`), and all of them by `cswap purge`. When the account's stored login is replaced (you sign in to it again, or import it), the profile takes the new login on its next launch. A session that is running at that moment keeps its own copy until it exits.

## What a session shares with `~/.claude`

A session is meant to feel like your normal Claude Code, so your setup follows you into it:

| Shared | How |
|---|---|
| `settings.json`, `keybindings.json`, `CLAUDE.md` | linked into the profile |
| `skills/`, `commands/`, `agents/`, `rules/` | linked into the profile |
| User-scope MCP servers | copied on every launch (see [MCP servers](#mcp-servers)) |
| `projects/` and `history.jsonl` (chat history) | linked into the profile (see [Chat history](#chat-history)) |

Because these are links, a change made inside a session, such as one made through `/config`, lands in `~/.claude` and shows up everywhere.

If a profile already holds a file or folder of its own under one of these names, cswap leaves it alone and says `Not sharing <name>`. It only ever removes links and copies it created itself.

`--no-share` launches with a bare profile: none of the settings, skills and so on, and no mirrored MCP servers. It removes what an earlier launch shared. Chat history is a separate choice and stays shared unless you also pass `--no-share-history`.

### On Windows

Folders are shared through a directory junction, which needs no special rights. A file needs a symlink, which Windows allows in Developer Mode or in an elevated terminal. Without that, `settings.json`, `keybindings.json` and `CLAUDE.md` are copied into the profile on every launch instead, so a change made inside the session is replaced by the `~/.claude` version the next time you launch.

## Chat history

History is shared by default: every account reads and writes the conversations in `~/.claude`, so a conversation started under one account shows up in `--resume` under the others.

```bash
cswap run 2 --no-share-history            # this launch keeps the account's own history
cswap config set run.shareHistory false   # every launch does
```

If an account kept its own history before (sharing was off), that history is merged into `~/.claude` on its next shared launch, and nothing already saved is deleted. When the same conversation file exists on both sides with different contents, one copy is kept and the other is set aside in `history-conflicts/` in the backup directory; the launch tells you when that happens.

The merge waits while another Claude Code is still running in the same profile, because it would move files out from under it. The launch then says `keeps its own … for now` and the merge happens on a later launch.

On Windows, conversations (`projects/`) are always shared, through a junction. The prompt history file (`history.jsonl`) is shared only when a symlink can be created, and otherwise stays per-account. It is never copied, since a copy would split the history in two.

## MCP servers

User-scope MCP servers (`claude mcp add -s user`) are copied from your default profile on every launch. The default profile is the single source: add, edit and remove servers there. A change made inside a session is overwritten on the next launch, and nothing flows back.

Definitions are copied as they are, including inline `env` and `headers` values. MCP OAuth sign-ins are not copied, so an HTTP server may ask you to authenticate once per profile through `/mcp`. Project-scope servers are not touched.

## Running your default account

Running the account that is already your default login starts plain `claude` on that login, with a note saying so, and creates no session. A second copy of the same login would go stale as soon as one of the two refreshed its token.

Two exceptions:

- `--require-session` refuses instead of launching. Use it in a script or wrapper that depends on the isolation, because a later `cswap switch` changes the account under a plain `claude`.
- When the default login holds no usable token any more (missing, or emptied by Claude Code after a failed refresh), the account launches in its session profile from its stored login, since plain `claude` would only stop at "Not logged in". On macOS, where `.credentials.json` still holds the account's stored login and the session profile holds none, cswap instead writes it to the Keychain item and starts plain `claude`.

A bare `cswap run` in a directory with no mapping also starts plain `claude` on the default login. With `--require-session` it refuses instead.

## Tokens

A session refreshes its own copy of the account's token while it runs. After it exits, cswap captures the refreshed login back into the account's stored backup before a switch, swap, move or usage check uses it, so the two do not drift apart. A later `cswap run` that has to write the profile again saves that login first, and stops with the reason when it cannot. On macOS, a `cswap run` that cannot reuse the profile also stops while the profile's Keychain item cannot be read, unless the profile is already due to be set up again. It also stops when that item holds another login than the stored one and cannot be deleted.

While a session is running, switching your default login onto the same account is allowed with a warning: two live copies of one login can invalidate each other. `cswap switch` refuses outright when the session has already refreshed past the stored backup, because activating that backup could only fail. Exit the session first, or pick another account.

## Usage

While a session runs, its account's usage is read with the session's own credential, which cswap never refreshes. If the server refuses that read, the account shows as token expired, and the read is not retried until the session renews the credential on its next call.

## While a session is running

These commands refuse on an account with a running session, and name its process id: `cswap remove`, `cswap swap`, `cswap move`, and adding a different account into its slot. `cswap purge` refuses while any session is running. Exit the session and retry. `cswap run` joins a running session's profile, but refuses when a `/login` inside that session signed it in to another account, or when the profile may hold a login and `claude auth status` fails or does not report that account as signed in.

A `cswap run` that is still starting is not a running session yet. When it notices that `cswap swap`, `cswap move` or `cswap remove` changed which account its slot holds, it starts nothing and says to check `cswap list` and run the command again. A change that lands after its last check goes unnoticed.

Inside a session's own terminal, the commands that change accounts or the default login refuse as well: `switch`, `add`, `add-token`, `login`, `remove`, `swap`, `move`, `alias` and `purge`. Run them from a normal terminal.

If several machines share one home directory, see [Shared home directories](../README.md#data-locations): running sessions are found by local process id.

## Environment

`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN` and the two file-descriptor variants (`CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR`, `CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR`) are removed from the session's environment, with a warning, because any of them would override the account you chose. A `CLAUDE_CONFIG_DIR` that is already set is replaced for the launch, also with a warning.

`CLAUDE_SECURESTORAGE_CONFIG_DIR` is removed too, with a warning. While it is set, Claude Code reads its login from the credential store that variable names, not from the session profile.

The plain `claude` launches described above get your environment unchanged.

## Scripting

cswap writes its own launch notices to stderr, so stdout carries only what claude prints:

```bash
cswap run 2 -- -p "…" --output-format json | jq
```

`cswap run` must come first on the command line: write `cswap run 2 --debug`, not `cswap --debug run 2`.
