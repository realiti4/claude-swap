# Claude Desktop: how `cswap desktop` works

Reference for `cswap desktop`. It is experimental and works on macOS and Windows. On Windows it needs the app installed per user: see [On Windows](#on-windows).

## What it does

`cswap desktop 2` opens a Claude Desktop window for account 2, beside your normal Claude Desktop app and beside the windows of your other accounts. Each window stays signed in to its own account, so you can use two accounts in the desktop app at the same time and never sign one out to use the other.

```bash
cswap desktop 2                 # open account 2's window, or bring it forward
cswap desktop user@example.com  # by email, or by alias
cswap desktop                   # list the windows: open or closed, size on disk
cswap desktop 2 --delete        # delete account 2's desktop folder
```

`cswap switch` and `cswap auto` do not touch the desktop app. They change the login of the command line and the IDE extensions, as before.

## How it works

Each window is a separate copy of the Claude Desktop app, started on a data folder of its own. The app keeps its sign-in in its data folder, so a copy on another folder has another sign-in. Your normal app keeps its usual folder and is not changed.

cswap starts the copy with `--user-data-dir`, a switch of the browser engine the app is built on. Anthropic does not document it for Claude Desktop, so a future version of the app may stop taking it. If the app starts and leaves the folder empty, cswap says so.

Running `cswap desktop 2` again while that window is open brings it forward. On macOS the app itself does not stop two copies from using one folder, so cswap checks the running processes before it starts one, and refuses to start anything when it cannot read them. On Windows the app allows one copy per folder, and cswap tells a running copy by the lock file it holds in its data folder. It starts and deletes nothing when it cannot check that file.

The app is started with the environment of a login session, not your terminal's. Variables such as `CLAUDE_CONFIG_DIR` or an exported token do not reach it. On Windows that is what the machine and your user account have set, the same as for an app you start from the Start menu.

Measured on Claude Desktop 18.35363.2, on macOS and on Windows 11.

## On Windows

cswap starts the app through the launcher of its per-user install, `%LOCALAPPDATA%\AnthropicClaude\claude.exe`. Without that file `cswap desktop` says so and starts nothing. The MSIX package of the app is not supported: it was not tried.

Closing a window does not quit the app. It keeps running, `cswap desktop` lists the window as open, and `cswap desktop 2` shows it again. To quit, choose **File**, then **Exit**, in the menu at the top left of that window. cswap never ends the app for you.

## Signing in

The first time a window opens it shows the sign-in screen. Sign in there as the account the window is for. cswap does not copy any login into the desktop app, and it does not check which account you signed in with. `cswap desktop` marks a window whose last sign-in, by the app's own record, was a different account.

If you sign in by email and the browser offers to open the app after you click the link, cancel and choose **Log in with code**, then type the code into the window you started from. Every copy of the app answers the same links, and which copy a link reaches was not tested. On Windows the links are registered to the app with no data folder (read in the registry, not tried), so expect one to reach your normal app.

A window stays signed in after you quit it.

## What the windows share

This section was seen on macOS. On Windows the Code tab of a window was not tried.

Every window uses your normal `~/.claude` and `~/.claude.json`, like the command line does. Settings, MCP servers, skills, `CLAUDE.md` and project memory are the same in all of them.

Conversations started in the VS Code extension can be opened from a window's Code tab with `/resume`, in a Local environment. This was seen with one account.

The Code tab's own list of conversations is kept per window. A conversation you start in account 1's window is not listed in account 2's window, and continuing one desktop conversation in another account's window is not supported.

The terminal does list them: `claude --resume` in the project's folder shows a conversation that was started in a desktop window (seen with Claude Code 2.1.337). To pick one up under another account you can try `cswap run 2 -- --resume`. Opening one that way was not tried.

Read in the app's code, not tried: a copy on its own data folder turns off the local pairing with the Claude in Chrome extension.

## Where the data is

Each account's window has a folder in `desktop/` under the [backup directory](../README.md#data-locations), named after the account's email. It holds that window's sign-in, its list of conversations and the Claude Code the app downloads for its Code tab, which makes it several hundred megabytes.

The folder is deleted with its account by `cswap remove`, which names it before asking, by `cswap desktop N --delete`, and with everything else by `cswap purge`. All three refuse while the window is open: quit that window first. On Windows a closed window still counts as open until you [quit the app](#on-windows). A window you open while `cswap purge` is deleting waits, and is then not started. `cswap swap` and `cswap move` leave the folder with its account.

Opening a window and deleting a folder take turns through one empty lock file, `~/.claude/.cswap-desktop.lock`. `cswap purge` leaves it behind.

## Not covered

- Linux.
- The MSIX package of the app on Windows.
- On Windows, the Code tab of a window and what the windows share.
- How the app's updater behaves while several copies run. All windows are the one installed app.
- Sign-in with Google or SSO in a window. Only the email sign-in was tried.

## Following the active account: `cswap desktop-swap` (macOS, experimental)

`cswap switch` and `cswap auto` change Claude Code's login, not the normal Desktop app's. `autoswitch.desktop` makes the engine also sign the normal app in as the active account: when the account Desktop shows (`lastKnownAccountUuid` in its `config.json`) is not the active one, it quits the app, saves the sign-in the app holds to that account's slot, writes the active account's slot in, and starts the app again. The slots are in `desktop-slots/` under the backup directory.

```bash
cswap desktop-swap capture    # Desktop shows account A: save its sign-in
cswap desktop-swap signout    # save, clear the sign-in locally, open the login screen
                              # sign in as account B, then: cswap desktop-swap capture
cswap config set autoswitch.desktop true
cswap desktop-swap now        # swap now; --force ignores a running conversation
cswap desktop-swap status
```

The swap is skipped, and tried again on the next tick, while a Code conversation had activity in the last minute (`autoswitch.desktopIdleSeconds`, default 60) or waits for input, and when the process list cannot be read. It writes only the `oauth:*` keys, `lastKnownAccountUuid`, `lastActiveOrgUuid`, the account's `nonHardwareKey` entry and `Cookies` of the app's data folder, after a backup of those files in `desktop-slots/_backups/`. It copies the newest record of each conversation between the accounts' `claude-code-sessions/<account>/<org>` folders while the app is quit, so every account lists the same conversations. The folders stay real directories: Claude Desktop cannot save sessions through a symlink (`ENOTDIR`). `signout` removes the sign-in from the files and never uses the app's own sign-out, which could revoke the token just saved.

A slot is a copy of a refresh token that rotates, so it is good only until the app next uses its own copy; each swap writes the outgoing sign-in back first. A slot whose token the server refused shows the login screen: sign in again and run `capture`.
