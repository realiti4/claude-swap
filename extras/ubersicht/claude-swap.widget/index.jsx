// claude-swap desktop widget for Übersicht (https://tracesof.net/uebersicht/).
// Shows every account's 5h and 7d usage from `cswap list --json`; click an
// account to switch to it, drag its title to move it. Setup and options:
// docs/ubersicht.md.

import { run } from "uebersicht";

// Übersicht runs commands with a minimal PATH, so add the places uv, pipx and
// Homebrew install cswap to.
const CSWAP =
  'PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" cswap';

export const command = `${CSWAP} list --json 2>/dev/null`;

export const refreshFrequency = 60 * 1000;

// One line per account with its 5h and 7d percentages, instead of bars.
const COMPACT = false;

// Where the widget starts; dragging the title moves it from here.
export const className = `
  top: 20px;
  left: 20px;
`;

const cardStyle = {
  width: COMPACT ? 220 : 240,
  boxSizing: "border-box",
  padding: "12px 14px",
  borderRadius: 12,
  background: "rgba(28, 28, 30, 0.72)",
  backdropFilter: "blur(20px)",
  WebkitBackdropFilter: "blur(20px)",
  color: "rgba(255, 255, 255, 0.92)",
  font: '12px -apple-system, BlinkMacSystemFont, "Helvetica Neue", sans-serif',
};

const POSITION_KEY = "claude-swap-widget-position";

const STATUS_LABELS = {
  token_expired: "token expired",
  relogin_required: "needs cswap login",
  api_key: "API key, no quota",
  keychain_unavailable: "Keychain unavailable",
  foreign_credential: "credential mismatch",
  no_credentials: "no credentials",
  unavailable: "usage unavailable",
};

export const parsePayload = (output) => {
  try {
    const payload = JSON.parse(output);
    return payload.error
      ? { error: payload.error.message || "cswap reported an error" }
      : { accounts: payload.accounts || [] };
  } catch (e) {
    return { error: output ? "could not read cswap output" : "cswap not found" };
  }
};

export const accountLabel = (account) =>
  account.alias || account.email || `Account ${account.number}`;

export const accountUsage = (account) =>
  account.usage || account.lastGoodUsage || null;

export const barColor = (pct) =>
  pct >= 90 ? "#ff453a" : pct >= 70 ? "#ffd60a" : "#32d74b";

const resetPassed = (window, now) =>
  Boolean(window.resetsAt) && Date.parse(window.resetsAt) <= now;

export const windowRow = (name, window, now) =>
  window
    ? resetPassed(window, now)
      ? { name, pct: null, countdown: "", ahead: false }
      : {
          name,
          pct: window.pct,
          countdown: window.countdown || "",
          ahead: Boolean(window.aheadOfPace),
        }
    : null;

export const usageRows = (usage, now) =>
  usage
    ? [
        windowRow("5h", usage.fiveHour, now),
        windowRow("7d", usage.sevenDay, now),
      ].filter(Boolean)
    : [];

const usageNote = (account) =>
  account.usageStatus === "ok"
    ? ""
    : account.lastGoodUsage
      ? "last known usage"
      : STATUS_LABELS[account.usageStatus] || account.usageStatus;

export const statusNote = (account) =>
  [account.disabled ? "disabled" : "", usageNote(account)]
    .filter(Boolean)
    .join(" · ");

export const parsePosition = (stored) => {
  try {
    const { x, y } = JSON.parse(stored);
    return Number.isFinite(x) && Number.isFinite(y) ? { x, y } : { x: 0, y: 0 };
  } catch (e) {
    return { x: 0, y: 0 };
  }
};

const loadPosition = () =>
  parsePosition(
    typeof localStorage === "undefined" ? null : localStorage.getItem(POSITION_KEY),
  );

export const initialState = { output: null, error: null, position: loadPosition() };

export const updateState = (event, previousState) =>
  event.type === "UB/COMMAND_RAN" || event.type === "SWITCHED"
    ? { ...previousState, output: event.output, error: event.error || null }
    : event.type === "MOVED"
      ? { ...previousState, position: event.position }
      : previousState;

export const dragPosition = (start, origin, pointer) => ({
  x: origin.x + pointer.clientX - start.clientX,
  y: origin.y + pointer.clientY - start.clientY,
});

// React may reuse the mousedown event object, so copy its coordinates first.
const startDrag = (event, origin, dispatch) => {
  const start = { clientX: event.clientX, clientY: event.clientY };
  const move = (pointer) =>
    dispatch({ type: "MOVED", position: dragPosition(start, origin, pointer) });
  const stop = (pointer) => {
    window.removeEventListener("mousemove", move);
    window.removeEventListener("mouseup", stop);
    localStorage.setItem(
      POSITION_KEY,
      JSON.stringify(dragPosition(start, origin, pointer)),
    );
  };
  event.preventDefault();
  window.addEventListener("mousemove", move);
  window.addEventListener("mouseup", stop);
};

const switchTo = (number, dispatch) =>
  run(`${CSWAP} switch ${number} --json >/dev/null 2>&1; ${command}`).then(
    (output) => dispatch({ type: "SWITCHED", output }),
  );

export const pctText = (pct) => (pct == null ? "?" : `${Math.round(pct)}%`);

export const usageTooltip = (rows) =>
  rows
    .map((row) =>
      [row.name, pctText(row.pct), row.countdown && `resets in ${row.countdown}`]
        .filter(Boolean)
        .join(" "),
    )
    .join("\n");

const Pct = ({ row }) => (
  <span
    style={{
      width: 34,
      textAlign: "right",
      color: row.pct == null ? "inherit" : barColor(row.pct),
    }}
  >
    {pctText(row.pct)}
  </span>
);

const Bar = ({ row }) => (
  <div style={{ display: "flex", alignItems: "center", gap: 6, marginTop: 3 }}>
    <span style={{ width: 18, opacity: 0.6 }}>{row.name}</span>
    <div
      style={{
        flex: 1,
        height: 6,
        borderRadius: 3,
        background: "rgba(255, 255, 255, 0.15)",
        overflow: "hidden",
      }}
    >
      <div
        style={{
          width: `${Math.min(row.pct || 0, 100)}%`,
          height: "100%",
          background: barColor(row.pct || 0),
        }}
      />
    </div>
    <span style={{ width: 34, textAlign: "right" }}>{pctText(row.pct)}</span>
    <span style={{ width: 50, textAlign: "right", opacity: 0.6 }}>
      {row.ahead ? "▲ " : ""}
      {row.countdown}
    </span>
  </div>
);

const Account = ({ account, now, dispatch }) => {
  const note = statusNote(account);
  const rows = usageRows(accountUsage(account), now);
  const action = account.active ? "Active account" : "Click to switch";
  return (
    <div
      onClick={() => !account.active && switchTo(account.number, dispatch)}
      title={COMPACT ? [usageTooltip(rows), note, action].filter(Boolean).join("\n") : action}
      style={{
        padding: COMPACT ? "3px 8px" : "6px 8px",
        margin: "0 -8px",
        borderRadius: 8,
        cursor: account.active ? "default" : "pointer",
        background: account.active ? "rgba(255, 255, 255, 0.1)" : "none",
        opacity: account.disabled ? 0.45 : 1,
      }}
    >
      <div style={{ display: "flex", gap: 6, alignItems: "baseline" }}>
        <span style={{ color: account.active ? "#32d74b" : "transparent" }}>
          ●
        </span>
        <span
          style={{
            flex: 1,
            fontWeight: account.active ? 600 : 400,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          {account.number}. {accountLabel(account)}
        </span>
        {COMPACT ? (
          rows.length ? (
            rows.map((row) => <Pct key={row.name} row={row} />)
          ) : (
            <span style={{ opacity: 0.6, fontStyle: "italic" }}>{note}</span>
          )
        ) : (
          <span style={{ opacity: 0.6 }}>
            {(account.plan && account.plan.label) || ""}
          </span>
        )}
      </div>
      {COMPACT ? null : rows.map((row) => <Bar key={row.name} row={row} />)}
      {note && !COMPACT ? (
        <div style={{ marginTop: 3, opacity: 0.6, fontStyle: "italic" }}>
          {note}
        </div>
      ) : null}
    </div>
  );
};

// Übersicht keeps a widget's state across a hot reload, so a state from an
// older version of this file may carry no position.
export const render = ({ output, error, position: saved }, dispatch) => {
  const position = saved || loadPosition();
  const parsed = error
    ? { error: String(error) }
    : output == null
      ? { error: "Loading…" }
      : parsePayload(output);
  const now = Date.now();
  return (
    <div
      style={{
        ...cardStyle,
        transform: `translate(${position.x}px, ${position.y}px)`,
      }}
    >
      <div
        onMouseDown={(e) => startDrag(e, position, dispatch)}
        title="Drag to move"
        style={{
          display: "flex",
          gap: 6,
          marginBottom: COMPACT ? 4 : 6,
          opacity: 0.8,
          cursor: "move",
        }}
      >
        <span style={{ flex: 1, fontWeight: 600 }}>claude-swap</span>
        {COMPACT
          ? ["5h", "7d"].map((name) => (
              <span key={name} style={{ width: 34, textAlign: "right", opacity: 0.6 }}>
                {name}
              </span>
            ))
          : null}
      </div>
      {parsed.error ? (
        <div style={{ opacity: 0.7 }}>{parsed.error}</div>
      ) : parsed.accounts.length === 0 ? (
        <div style={{ opacity: 0.7 }}>No accounts yet: run cswap add</div>
      ) : (
        parsed.accounts.map((account) => (
          <Account
            key={account.number}
            account={account}
            now={now}
            dispatch={dispatch}
          />
        ))
      )}
    </div>
  );
};
