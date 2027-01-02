# Codex profiles

Install the [Codex CLI](https://developers.openai.com/codex/cli/) and use a separate local name for each login. Codex handles [sign-in](https://developers.openai.com/codex/auth/). A name is a label, not proof of who signed in.

```sh
cswap codex add work
cswap codex add personal --device-auth
cswap codex list
cswap codex switch work
cswap codex run
cswap codex run personal -- exec "Summarize this project"
```

The first profile becomes the default. `switch` affects future `cswap codex run` launches only. Giving `run` a name overrides the default for that launch. Running sessions, plain `codex`, `cswap list --codex` and Claude accounts keep their own selections. There is no automatic fallback to another identity. Use `--` before Codex arguments.

## Sign-in and recovery

- Names start with a letter or digit and contain up to 64 ASCII letters, digits, underscores or hyphens. Matching ignores case.
- `add NAME --no-login` creates a home offline. After an interrupted sign-in, retry with `login NAME` or `login NAME --device-auth`. `status [NAME]` runs Codex login status.
- `rename OLD NEW` keeps the same home. `disable NAME` stops new launches and usage checks, and clears the default if selected. `enable NAME` permits selection again. Use `switch NAME` to set a new default.
- `remove NAME` archives the profile without deleting files or revoking its login. `list --all --offline` includes archived profiles. `restore NAME` brings one back disabled. Archived names remain reserved.
- To sign out, close running sessions and use `cswap codex logout NAME --yes` **before** archiving or disabling. A disabled or archived profile must be restored and enabled first. Sign-out does not erase conversation history.

## Usage and selection

`cswap codex list` queries each enabled profile through the official CLI. `usage [NAME]` checks one profile and exits with status 1 if unavailable. `list --offline` reads local labels and selection only. `list --json` and `usage --json` return `schemaVersion: 1` and `profiles`, each with `name`, `active`, `enabled`, `archived` and `usage`. Usage has the [Codex windows and credit balance](json-output.md) or is `null` when skipped or unavailable. No login files or email addresses are included.

`cswap codex tui` opens the keyboard picker. Use arrows and Enter to select, E to enable or disable, R to refresh and Q to quit. On macOS, `cswap codex menubar` opens a standalone menu with the `menubar` extra installed. Both views check usage on request.

## What stays on disk

Each profile has its own `CODEX_HOME` under `homes` in a sibling of the Claude backup directory with `-codex-profiles` appended to its name. The registry stores labels, opaque IDs and selection state. Keep this directory private: Codex may store credentials and conversations there. The registry is separate from Claude exports and purge. Sign in afresh on another machine rather than copying credentials.

Profile launches omit inherited `CODEX_*` and `OPENAI_*` variables and set `CODEX_HOME` for the child. Use a trusted Codex executable on PATH. Profiles separate Codex state, not operating-system access: they share the same user, workspace and system policies. Review project configuration before running it.
