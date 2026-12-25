"""Custom exceptions for Claude Switch."""


class ClaudeSwitchError(Exception):
    """Base exception for Claude Switch errors."""

    pass


class CredentialError(ClaudeSwitchError):
    """Error related to credential operations."""

    pass


class CredentialReadError(CredentialError):
    """Failed to read credentials."""

    pass


class CredentialWriteError(CredentialError):
    """Failed to write credentials."""

    pass


class ConfigError(ClaudeSwitchError):
    """Error related to configuration operations."""

    pass


class SwitchError(ClaudeSwitchError):
    """Error during account switch operation."""

    pass


class TargetCredentialDead(SwitchError):
    """A switch target's stored login was proven dead (a profile 401 that a
    refresh did not cure). Nothing was activated, and the slot is struck unless
    it is the active one and its live login is a different one. ``number`` is
    the target's slot.
    """

    def __init__(self, message: str, number: str):
        super().__init__(message)
        self.number = number


class TargetCredentialUnconfirmed(TargetCredentialDead):
    """A switch target's login was rejected, but nothing confirmed it dead
    (busy, transient, or a fault of the slot's own store). Not struck, and not
    activated either. A subclass, so ``except TargetCredentialDead`` catches
    both.
    """


class SessionError(ClaudeSwitchError):
    """Error setting up or launching a session-mode profile."""

    pass


class SignInError(ClaudeSwitchError):
    """A sign-in run through Claude Code did not produce a usable login."""

    pass


class LockError(ClaudeSwitchError):
    """Error acquiring lock."""

    pass


class ClaudeCodeLockTimeout(LockError):
    """Timed out acquiring one of Claude Code's own advisory locks.

    Raised when ``~/.claude.lock`` / ``~/.claude.json.lock`` stays held past
    our bounded wait — usually Claude Code mid-token-refresh. Nothing has been
    mutated when this raises; the operation is safe to retry.
    """

    pass


class AccountNotFoundError(ClaudeSwitchError):
    """Account not found."""

    pass


class ValidationError(ClaudeSwitchError):
    """Validation error."""

    pass


class TransferError(ClaudeSwitchError):
    """Error during account export or import."""

    pass


class MigrationError(ClaudeSwitchError):
    """Error migrating the backup directory between layouts (e.g. legacy → XDG)."""

    pass


class MigrationIncomplete(ClaudeSwitchError):
    """A one-time data migration could not finish for every record.

    Raised by run-once migrations (see ``migrations.py``) when some entries
    failed or the source backend was inaccessible. The migration runner treats
    this as "not applied" so the migration is retried on the next run rather
    than being recorded as done with records left behind.
    """

    pass
