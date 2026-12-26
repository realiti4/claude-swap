# Desktop widget (macOS, Übersicht)

`extras/ubersicht/claude-swap.widget` is a widget for [Übersicht](https://tracesof.net/uebersicht/), a free app that puts widgets on the macOS desktop. It lists every account with its 5h and 7d usage bars, the time to each reset and the plan, marks the active account, and switches to an account when you click it. Drag its title to move it.

## Install

1. Install Übersicht (`brew install --cask ubersicht`) and start it.
2. Copy the widget folder into Übersicht's widgets folder:

   ```bash
   cp -R extras/ubersicht/claude-swap.widget "$HOME/Library/Application Support/Übersicht/widgets/"
   ```

The widget runs `cswap list --json` every minute. Übersicht runs commands with a minimal `PATH`, so the widget adds `~/.local/bin`, `/opt/homebrew/bin` and `/usr/local/bin`, where uv, pipx and Homebrew install `cswap`. If yours is elsewhere, edit `CSWAP` at the top of `index.jsx`.

## What it shows

- Bars turn amber at 70% and red at 90%. A `▲` before the countdown means the weekly window is ahead of pace (`aheadOfPace` in [json-output.md](json-output.md#pace-fields-on-weekly-windows)).
- A window whose reset time has passed shows `?`, as the CLI does.
- When usage cannot be read, the row shows the last known figures with a note, or the reason (`token expired`, `needs cswap login`, …). Disabled accounts are dimmed.

## Options

Drag the widget by its title to move it; the position is kept across restarts.

Set `COMPACT = true` at the top of `index.jsx` for one line per account with its 5h and 7d percentages, coloured like the bars; hover an account for its reset times. Short names from `cswap alias` read better there than emails.

Edit `index.jsx`: `refreshFrequency` for how often it refreshes (milliseconds), `cardStyle` for its size and colours.

Clicking an account runs `cswap switch <number>` and redraws the widget straight away. The widget only reads `cswap list --json` and runs `cswap switch`; it stores nothing itself.
