# Per-account proxies

Assign each Claude account its own HTTP or SOCKS5 egress proxy:

```bash
cswap proxy 2 http://user:password@proxy.example:3128
cswap proxy 3 socks5://proxy.example:1080
cswap proxy                         # list routes; passwords are redacted
cswap proxy 2 --unset               # return this account to a direct route
```

Start Claude with `cswap run` after assigning or changing a proxy:

```bash
cswap run 2
```

The launch receives a loopback `HTTPS_PROXY` address. The local router opens
HTTPS CONNECT tunnels through the account's upstream. A configured proxy is
fail-closed: if it cannot connect, the request fails rather than escaping over
a direct connection.

## Default and isolated sessions

An isolated session for a non-default account stays pinned to that account's
proxy. Automatic or manual switching of the default login does not reroute it.

When the requested account is already the default login, `cswap run` launches
plain Claude on that login. Its router follows `activeAccountNumber` in
`sequence.json`, so both `cswap switch` and `cswap auto` change its upstream to
the newly active account. The router closes old tunnels after a route change;
Claude reconnects through the new route. An in-flight request on an old tunnel
can be interrupted by this reconnect.

Bare `cswap run` on the default login follows switches the same way. An account
without a proxy uses a direct route while another account's proxy is active.

The router binds only to `127.0.0.1` and stops when its Claude process exits.
Starting Claude directly, or an already-running Claude process, does not pick
up the managed route: launch it through `cswap run` after configuring proxies.

## cswap's own requests

Usage checks, OAuth profile lookups, and token refreshes use the proxy assigned
to the account whose credential is involved. Re-login with `cswap login
NUM|EMAIL` also gives Claude Code's sign-in process that account's route.
Parallel usage workers can therefore use different upstreams independently.

## URL and storage rules

- `http://` upstreams use HTTP CONNECT. `socks5://` and `socks5h://` upstreams
  use SOCKS5 with remote DNS. Username/password authentication is supported.
- Only HTTPS is placed through the managed router for Claude. The router is a
  CONNECT tunnel, not a TLS-intercepting proxy.
- URLs are stored in `sequence.json`, written with mode `0600`. Passwords are
  redacted from `cswap proxy` output and are never included in validation
  errors. Proxy assignments are machine-local and are not part of `cswap
  export`.
- `NO_PROXY` entries that would bypass the router for Anthropic or Claude are
  removed from managed launches. Other entries, such as `localhost`, remain.
- This feature manages proxy routes, not VPN interfaces or system VPN settings.
