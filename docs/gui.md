# Graphical window (GUI): what it does

Reference for `cswap gui`. A one-line introduction is in the [README](../README.md#graphical-window-gui).

## What it shows

One card per account: slot number, alias (or email), the org tag (`[personal]` or the organization name), the plan, and an *active* mark on the account Claude Code is using. Below that are a bar per usage window (5h, 7d, per-model windows such as Fable, and extra-usage spend) with its reset time, coloured green, amber from 70% and red from 90%. The dark mark on a bar is the auto-switch line that window is judged against: the account's own threshold, else `autoswitch.threshold`, and `autoswitch.weeklyThreshold` on the weekly windows when it is set.

A card without bars says why, in the same words as `cswap list`:

- **`usage unavailable (setup-tokens cannot read the usage endpoint …)`**: a setup-token account. `cswap config set usage.headerProbe true` reads its usage from a 1-token request instead (see the README's [add-token limits](../README.md#add-an-account-from-a-raw-token-or-api-key)).
- **`re-login needed`**: the account's stored login is dead. The card gets a *Sign in again* button.
- **`API key (no quota)`**: an API-key account, which has no subscription usage.
- **`last read 2h ago (http-429)`**: the latest check failed and the bars show the last good reading.

When a stored login is close to expiring, its card says when (`login expires Nov 14 03:00  in 5d 12h`). Once it has expired, the line turns red and the card gets *Sign in again*. The active account's card also lists the Claude Code instances running on it (`Running: CLI in ~/proj (2), VS Code in ~/repo`), as `cswap list` does.

The window takes a fresh reading every 3 seconds, like `cswap watch`. The usage store decides when a reading actually asks Anthropic's usage endpoint, so leaving the window open sends no more requests than running `cswap list`.

## Actions

Along the top:

- **Switch**: to the account with the most quota left (`cswap switch --strategy best`), to the next account (`cswap switch`), or to the next one not at its limit (`--strategy next-available`).
- **Add account**: *Save the current login* (`cswap add`), *Sign in to another account* (`cswap login`, in a terminal) and *Add a setup token or API key* (`cswap add-token`, with an optional email label, alias and slot; a slot that is taken asks before it is replaced).
- **Auto-switch** turns the auto-switcher on and off; see below.

In the menu bar:

- **Accounts** repeats *Add account*, and has *Import accounts…* (`cswap import`; it asks whether accounts that already exist are overwritten, which is `--force`) and *Export all accounts…* (`cswap export`; it asks whether to include everything, which is `--full`). An export holds your logins in plain text.
- **Tools**:
  - *Settings…* edits every `cswap config` key, checked as `cswap config set` checks them. One bad value saves nothing, and an empty field returns a key to its default. Saving an auto-switch setting while auto-switch runs restarts it with the new value.
  - *Folder mappings…* lists `cswap map` and removes one. A mapping is made from a card (below).
  - *Token status* shows `cswap list --token-status`.
  - *Stashed credentials…* lists `cswap unclaimed` and drops one.
  - *Import usage readings…* is `cswap import-usage`: pick another machine's `cswap list --json` output and, optionally, a hold in seconds.

On a card:

- **Click** anywhere except its buttons to switch to that account.
- **Actions** opens:
  - *Rename alias…*: an empty name removes the alias.
  - *Auto-switch settings…*: the account's own switch-away threshold (40–99.9%) and priority tier (0–1000), as `cswap threshold` and `cswap priority` set them.
  - *Disable in auto-switch* / *Enable in auto-switch*: `cswap disable` and `cswap enable`.
  - *Move to slot…*: `cswap move`; an account already in that slot swaps places with it.
  - *Sign in again…*: `cswap login <num>`, in a terminal.
  - *Run in a new terminal*: `cswap run <num>`, so that terminal uses this account and everything else stays on the active one (see [session-mode.md](session-mode.md)).
  - *Remote Control in a new terminal*: `cswap rc <num>`.
  - *Use for a folder…*: `cswap map <num> <folder>`, so `cswap run` in that folder uses this account.
  - *Export this account…*: `cswap export --account <num>`.
  - *Remove…*: asks for confirmation, then does `cswap remove`.

  The sign-in, terminal and folder entries are not offered for API-key accounts, which session mode does not run.
- **Sign in again** appears on the card itself when the account's login is dead or expired.

Closing the window while an action is running waits for that action to finish.

## Auto-switch

The checkbox runs the same engine as `cswap auto`, with the same `autoswitch.*` settings and the same cooldown and quarantine state, so it agrees with a `cswap auto` running elsewhere. The rules for when it switches and where it lands are in [auto-switch.md](auto-switch.md).

It is off whenever the window opens, and ticking it asks first. While it runs, the label beside it says when it last checked, and the status line reports each switch and anything that needs attention, such as a quarantined account. Unticking it or closing the window stops it; closing waits for a check that is under way.

## Terminal windows

Sign-in, session mode and Remote Control run in a terminal, because each one needs one. On Windows the window opens a new console, through a small `gui-<action>.cmd` script in the data directory. On macOS it opens Terminal through a `gui-<action>.command` script there. On Linux it uses the first of `gnome-terminal`, `konsole`, `xfce4-terminal`, `x-terminal-emulator` and `xterm` it finds. The terminal stays open when the command ends, so its last message can be read. With no terminal to use, the window copies the command to your clipboard to run yourself.

For sign-in, open the link in a private window if your browser is logged in to another claude.ai account. The new account appears in the window when the sign-in finishes.

## When a switch applies

The status line after a switch says when Claude Code picks up the new account, in the words `cswap switch` uses. The README's [Tips](../README.md#tips) have the details.

## Not in the window

- `cswap purge` and `cswap upgrade` act on what the window itself is using: purge deletes the data directory while the window keeps writing its usage cache there, and upgrade replaces the program the window runs from, which Windows refuses while it runs. Close the window and run them in a terminal.
- `--json` output and `cswap auto --once` are for scripts.
- `cswap run`'s own flags (`--no-share-history`, `--require-session`, arguments for `claude`). History sharing for every launch is the `run.shareHistory` setting.

## Requirements

The window is built with tkinter, which ships with Python, so it needs no extra package. Some Python builds leave tkinter out: install `python3-tk` (Debian, Ubuntu), `python3-tkinter` (Fedora) or `python-tk` (Homebrew). `cswap gui` says so when it is missing, and when there is no display to open a window on. The terminal dashboard, `cswap tui`, works in both cases.
