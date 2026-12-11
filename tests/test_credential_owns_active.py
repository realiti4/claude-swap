"""The live credential, not the label on it, decides which account is active.

Claude Desktop rewrites ``oauthAccount`` in ``~/.claude.json`` with its own login when a
Code session starts, so the file can name one slot while the live credential belongs to
another. Upstream (_active_slot) answers from the login; these pin that behaviour.
"""

import json

from tests.test_autoswitch import EngineHarness


def _creds(num: int, refresh: str | None = None) -> str:
    return json.dumps({"claudeAiOauth": {"accessToken": f"sk-{num}", "refreshToken": refresh or f"rt-{num}"}})


def _harness(temp_home) -> EngineHarness:
    h = EngineHarness(temp_home)
    h.seed(1, "a@example.com")
    h.seed(2, "b@example.com")
    return h


def _live(h: EngineHarness, credential: str, file_names: int) -> None:
    """A live credential, and a ``.claude.json`` that names slot ``file_names``."""
    (h.temp_home / ".claude" / ".credentials.json").write_text(credential)
    (h.temp_home / ".claude.json").write_text(json.dumps({
        "oauthAccount": {"emailAddress": f"{'ab'[file_names - 1]}@example.com", "accountUuid": f"uuid-{file_names}"},
        "projects": {"keep": "me"},
    }))


def test_the_credential_decides_when_the_file_names_another_slot(temp_home):
    h = _harness(temp_home)
    _live(h, _creds(2), file_names=1)
    assert h.switcher.current_account_number() == "2"


def test_the_file_stays_the_answer_when_the_credential_matches_no_slot(temp_home):
    h = _harness(temp_home)
    _live(h, _creds(9), file_names=1)
    assert h.switcher.current_account_number() == "1"


def test_a_credential_that_two_slots_share_proves_nothing(temp_home):
    h = _harness(temp_home)
    h.switcher._write_account_credentials("1", "a@example.com", _creds(2))  # same lineage as slot 2
    _live(h, _creds(2), file_names=1)
    assert h.switcher.current_account_number() == "1"
