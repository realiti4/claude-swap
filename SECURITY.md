# Security

claude-swap stores login credentials. If you find a flaw in how it stores, moves or exposes them, please report it privately and not in a public issue.

## Reporting a vulnerability

Use [Report a vulnerability](https://github.com/realiti4/claude-swap/security/advisories/new) on GitHub. Only the maintainer can see the report.

Say which cswap version and operating system you used and how to reproduce the problem. Do not include a token, an API key or the contents of a credential file.

I maintain claude-swap in my spare time, so a reply can take a while. Fixes go into the next release; older releases are not patched.

## What is not a vulnerability

A program that runs as your own user can read the credentials cswap stores. The same is true of the login Claude Code keeps for itself, and cswap does not try to protect against it.

Anything else that is not a security problem belongs in the [bug report form](https://github.com/realiti4/claude-swap/issues/new/choose).
