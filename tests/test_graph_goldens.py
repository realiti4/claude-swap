"""Byte-for-byte goldens of ``cswap tokens``.

Each case runs ``cswap tokens`` end to end (``cli._tokens_command``) in the
temporary home, over made-up transcripts and switch log lines, checks that
it writes nothing to stderr and compares what it prints with its file under
``tests/goldens/graph``: the report and its ``--json`` in each argument form
the command takes, past the default ``--limit`` and at the edges of the
window, while the read is complete, still reading, failed or without
transcripts, in colour and on a terminal, and ``--help`` 100 columns wide.
The clocks and the time zone are those of ``tests/test_display_goldens.py``,
whose builder writes the scenarios; the goldens and their update variable
are this module's own.

A ``.txt`` golden ends every line in ``|``, so trailing blanks stay visible,
and writes each ESC byte as the four characters ``\\x1b``. A ``.json``
golden holds the document as the command prints it.

To accept a change to the output, run::

    CSWAP_GRAPH_GOLDENS_UPDATE=1 uv run pytest tests/test_graph_goldens.py -n 0

It rewrites each golden the run renders differently, or writes it for a new
case, and fails that case, so the run lists them for review.

The cases that run the report are skipped where ``time.tzset`` is missing,
that is on Windows.
"""

import difflib
import os
import shutil
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import cli, printer, tokens
from tests import test_display_goldens as display
from tests.test_display_goldens import frozen  # noqa: F401 - the fixture, used by name

GOLDENS = Path(__file__).parent / "goldens" / "graph"
UPDATE_VARIABLE = "CSWAP_GRAPH_GOLDENS_UPDATE"

NOW, M, H, D, MIL = display.NOW, display.M, display.H, display.D, display.MIL
Acct, Req, Scenario = display.Acct, display.Req, display.Scenario

needs_tzset = pytest.mark.skipif(not hasattr(time, "tzset"), reason="the time zone needs time.tzset")


# -- Made-up history ----------------------------------------------------------


def _log(sw, at: float, message: str) -> None:
    """Append one line to claude-swap.log, stamped ``at`` seconds from NOW in local time."""
    stamp = datetime.fromtimestamp(NOW + at)
    with open(sw.backup_dir / "claude-swap.log", "a", encoding="utf-8") as log:
        log.write(f"{stamp:%Y-%m-%d %H:%M:%S},000 - INFO - {message}\n")


def _tool_result(at: float) -> dict:
    """A tool's output carried back to the model: no prompt, but it sends the next request."""
    return {"type": "user", "timestamp": display.iso(NOW + at),
            "message": {"role": "user", "content": [{"type": "tool_result", "content": "x"}]}}


def _transcript(path: Path, records: list[dict], last: float) -> None:
    """Write ``records``, the file modified two seconds after ``last`` (from NOW)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(display._line(record) for record in records), encoding="utf-8")
    os.utime(path, (NOW + last + 2, NOW + last + 2))


def _switches() -> Scenario:
    """Two accounts today and slot 3's, removed since, over the last five days.

    Slot 3's requests count as ``?``, and the last switch lands half a
    minute before a request.
    """
    accounts = (Acct("1", "one@example.com", "org-one"), Acct("2", "two@example.com", "org-two"))
    intervals = (
        (-5 * D, "1", (Req(-5 * D + 10 * M, inp=1_200, cache_read=3 * MIL, out=40_000),)),
        (-3 * D, "3", (Req(-3 * D + 10 * M, display.FABLE, inp=800, cache_read=2 * MIL, out=25_000),)),
        (-2 * D, "2", (Req(-2 * D + 10 * M, inp=500, cache_read=MIL, out=9_000),)),
        (-20 * H, "1", (Req(-19 * H, display.OPUS_48, inp=300, cache_read=400_000, out=3_000),)),
        # Sent half a minute after the switch.
        (-2 * H, "2", (Req(-2 * H + 30, inp=250, cache_read=150_000, cache_write=2_000, out=1_500),)),
    )
    return Scenario(accounts, "2", intervals)


def _build_switches(home: Path, monkeypatch):
    """The ``_switches`` scenario, plus the transcripts its intervals do not write.

    A prompt the switch 20 hours ago splits between slots 2 and 1, a
    subagent of slot 3's session, and a session in a project whose folder
    name is longer than the report's column. All of it is read before the
    command runs.
    """
    sw = display.build(home, _switches(), monkeypatch)
    _log(sw, -2 * D + H, "Removed account 3: gone@example.com")
    project = display._project(home)
    _transcript(project / "split.jsonl", [
        display._prompt(NOW - 20 * H - 40),
        display._reply(NOW - 20 * H - 39, "split-1", Req(0, inp=600, cache_read=900_000, out=4_000)),
        _tool_result(-20 * H + 20),
        display._reply(NOW - 20 * H + 21, "split-2",
                       Req(0, display.FABLE, inp=200, cache_read=700_000, out=6_000)),
    ], -20 * H + 21)
    _transcript(project / "s01" / "subagents" / "agent-a.jsonl", [
        {**display._prompt(NOW - 3 * D + 11 * M), "message": {"role": "user", "content": "the parent's task"}},
        display._reply(NOW - 3 * D + 11 * M + 1, "sub-1",
                       Req(0, display.FABLE, inp=400, cache_read=1_500_000, out=12_000)),
    ], -3 * D + 11 * M + 1)
    long_name = "/home/u/a-much-longer-project-name"
    _transcript(home / ".claude" / "projects" / "-home-u-a-much-longer-project-name" / "long.jsonl", [
        {**display._prompt(NOW - 30 * H), "cwd": long_name},
        display._reply(NOW - 30 * H + 1, "long-1",
                       Req(0, display.OPUS_48, inp=700, cache_read=2_500_000, out=30_000)),
    ], -30 * H + 1)
    tokens.ledger_for(sw.backup_dir).refresh(sw.token_roster(), force=True)
    return sw


def _busy() -> Scenario:
    """Thirty prompts of one request each over the last 23 hours, more than
    the report lists by default, each of a size of its own."""
    requests = tuple(Req(-23 * H + k * 45 * M, inp=1_000 * (k + 1), cache_read=10_000 * (k + 1),
                         out=100 * (k + 1)) for k in range(30))
    return Scenario((Acct("1", "one@example.com", "org-one"),), "1", ((-24 * H, "1", requests),))


def _edges() -> Scenario:
    """A request at the start of the 24-hour and of the 192-hour window, and
    one a minute before and after each, each of a size of its own."""
    sent_at = (-192 * H - M, -192 * H, -192 * H + M, -24 * H - M, -24 * H, -24 * H + M)
    requests = tuple(Req(at, inp=(6 - n) * 100_000, out=(6 - n) * 1_000) for n, at in enumerate(sent_at))
    return Scenario((Acct("1", "one@example.com", "org-one"),), "1", ((-193 * H, "1", requests),))


SCENARIOS = {
    # The display goldens' thirteen accounts over a 20-day history.
    "fleet": lambda home, monkeypatch: display.build(home, display.fleet(), monkeypatch),
    "switches": _build_switches,
    "busy": lambda home, monkeypatch: display.build(home, _busy(), monkeypatch),
    "edges": lambda home, monkeypatch: display.build(home, _edges(), monkeypatch),
    # Nothing written: the command stops in its parser.
    "none": lambda home, monkeypatch: None,
}


# -- Read states --------------------------------------------------------------


def _complete(sw, monkeypatch, home):
    """Every transcript was read before the command, which reads nothing new."""


def _kept(sw, monkeypatch, home):
    """Claude Code's projects/ folder is gone; a new process loads the ledger as saved."""
    shutil.rmtree(home / ".claude" / "projects")
    monkeypatch.setattr(tokens, "_LEDGERS", {})
    # Bound to time.time as a default argument.
    tokens.ledger_for(sw.backup_dir).clock = lambda: NOW


def _reading(sw, monkeypatch, home):
    """A transcript the command's read has no time left for."""
    display._write_requests(display._project(home) / "late.jsonl", "late",
                            (Req(-2 * D, inp=9_000, out=900),))
    monkeypatch.setattr(tokens, "MIN_SCAN_S", 0.0)
    # The walk lists fewer than 500 entries, so it is not cut; the read stops
    # before the file's first piece.
    monkeypatch.setattr(tokens, "deadline_for", lambda started: time.monotonic() - 10)


def _failed(sw, monkeypatch, home):
    """An error stops the command's read."""
    def fail(*_a, **_kw):
        raise OSError("golden failure")

    monkeypatch.setattr(tokens.Ledger, "_scan_all", fail)


def _empty(sw, monkeypatch, home):
    """No transcripts here, and no read ever kept a ledger."""
    shutil.rmtree(home / ".claude" / "projects")
    (sw.backup_dir / "history" / tokens.CACHE_FILENAME).unlink()
    monkeypatch.setattr(tokens, "_LEDGERS", {})


STATES = {
    "complete": _complete,
    "kept": _kept,
    "reading": _reading,
    "failed": _failed,
    "empty": _empty,
}


# -- Cases --------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    """One run of ``cswap tokens`` and the golden it must print.

    ``argv`` follows ``cswap tokens``. ``state`` sets up the read before
    the run, ``colour`` turns the styling on, ``terminal`` makes stdout a
    terminal, and ``columns`` is ``COLUMNS``: the width argparse wraps the
    help to and, with ``terminal``, the terminal's.
    """

    golden: str
    scenario: str
    argv: tuple[str, ...] = ()
    state: str = "complete"
    colour: bool = False
    columns: int = 100
    terminal: bool = False


def _forms(golden: str, *forms: tuple[str, ...], scenario: str = "fleet", **kw) -> list[Case]:
    """One case per argument form, all of them printing ``golden``."""
    return [Case(golden, scenario, form, **kw) for form in forms]


# Cases that share a golden print the same bytes and must keep doing so:
# abbreviations, explicit defaults, the clamped hours and every order of the
# arguments print what their plain form prints, and a terminal of any width
# what a pipe gets.
CASES = [
    *_forms("report.txt", (), ("--hours", "24"), ("--limit", "25"), ("--hours=24", "--limit=25")),
    *_forms("report--192h.txt", ("--hours", "192"), ("--hours=192",), ("--ho", "192"),
            ("--hours", "1000")),
    *_forms("report--limit0.txt", ("--limit", "0"), ("--li", "0"), ("--lim=0",), ("--limit", "-1")),
    *_forms("report--192h--limit3.txt", ("--hours", "192", "--limit", "3"),
            ("--limit", "3", "--hours", "192")),
    # Fewer than 0.1 hours is read as 0.1.
    *_forms("report--min.txt", ("--hours", "0"), ("--hours", "-5")),
    *_forms("report.json", ("--json",), ("--js",), ("--j",)),
    *_forms("report--192h.json", ("--json", "--hours", "192"), ("--hours", "192", "--json"),
            ("--j", "--ho", "192"), ("--json", "--hours", "1000")),
    *_forms("report--min.json", ("--json", "--hours", "0"), ("--json", "--hours", "-5")),
    *_forms("report--limit0.json", ("--json", "--limit", "0")),
    # More prompts than the default --limit lists.
    *_forms("busy.txt", (), ("--limit", "25"), ("--limit=25",), scenario="busy"),
    *_forms("busy--limit26.txt", ("--limit", "26"), scenario="busy"),
    *_forms("busy.json", ("--json",), ("--json", "--limit", "25"), scenario="busy"),
    # A window holds what was sent at or after its start, which can fall
    # between two whole minutes.
    *_forms("edges.txt", (), scenario="edges"),
    *_forms("edges.json", ("--json",), scenario="edges"),
    *_forms("edges--192h.txt", ("--hours", "192"), scenario="edges"),
    *_forms("edges--192h.json", ("--json", "--hours", "192"), scenario="edges"),
    *_forms("edges--23.99h.txt", ("--hours", "23.99"), scenario="edges"),
    Case("report--colour.txt", "fleet", colour=True),
    # Without projects/, the report holds what the ledger kept.
    Case("report.txt", "fleet", state="kept"),
    Case("report.json", "fleet", ("--json",), state="kept"),
    Case("report--reading.txt", "fleet", state="reading"),
    Case("report--reading--colour.txt", "fleet", state="reading", colour=True),
    Case("report--reading.json", "fleet", ("--json",), state="reading"),
    Case("report--failed.txt", "fleet", state="failed"),
    Case("report--failed--colour.txt", "fleet", state="failed", colour=True),
    Case("report--failed.json", "fleet", ("--json",), state="failed"),
    Case("empty.txt", "fleet", state="empty"),
    Case("empty.json", "fleet", ("--json",), state="empty"),
    # A removed account, a prompt split by a switch, calls just after one,
    # a subagent and a long project name.
    Case("switches.txt", "switches"),
    Case("switches--colour.txt", "switches", colour=True),
    Case("switches--192h.txt", "switches", ("--hours", "192")),
    Case("switches--192h.json", "switches", ("--json", "--hours", "192")),
    *[Case(golden, scenario, argv, columns=columns, terminal=True)
      for golden, scenario, argv in (("report.txt", "fleet", ()), ("switches.txt", "switches", ()),
                                     ("report.json", "fleet", ("--json",)))
      for columns in (60, 80)],
    *_forms("help--100.txt", ("--help",), ("-h",), scenario="none"),
]


def _encode(out: str) -> str:
    """Printed text as a ``.txt`` golden holds it (module docstring)."""
    assert out.endswith("\n")
    return "".join(line.replace("\x1b", "\\x1b") + "|\n" for line in out[:-1].split("\n"))


def render(case: Case, home: Path, monkeypatch, capsys) -> str:
    """What ``cswap tokens`` prints for the case, encoded as its golden holds it."""
    sw = SCENARIOS[case.scenario](home, monkeypatch)
    STATES[case.state](sw, monkeypatch, home)
    monkeypatch.setattr(printer, "_colors_enabled", case.colour)
    # The program name in the help and errors comes from argv[0]; argparse
    # wraps to COLUMNS.
    monkeypatch.setattr(sys, "argv", ["cswap", "tokens", *case.argv])
    monkeypatch.setenv("COLUMNS", str(case.columns))
    capsys.readouterr()
    if case.terminal:
        # Captured stdout that says it is a terminal, which printer asks.
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        assert printer.stdout_is_terminal()
        assert shutil.get_terminal_size((100, 24)).columns == case.columns
    try:
        cli._tokens_command(list(case.argv))
    except SystemExit as exc:  # --help
        assert exc.code == 0
    out, err = capsys.readouterr()
    assert err == ""
    return out if case.golden.endswith(".json") else _encode(out)


# -- Goldens ------------------------------------------------------------------


# The case of this run that matched or wrote each golden: a later case that differs fails.
_SEEN: dict[str, Case] = {}


def _check_golden(case: Case, actual: str, update: bool) -> None:
    """Pass if ``actual`` is ``case``'s golden, else fail.

    With ``update`` a golden that differs, or is missing, is written first.
    Cases that share a golden must render the same bytes, so a case that
    differs from the golden another case of this run matched or wrote fails
    and writes nothing.
    """
    path = GOLDENS / case.golden
    expected = path.read_text(encoding="utf-8") if path.exists() else None
    if actual == expected:
        _SEEN[case.golden] = case
        return
    if update:
        if case.golden in _SEEN:
            pytest.fail(
                f"{case} renders other bytes than {_SEEN[case.golden]}, which this run matched or wrote;"
                " one of them needs a golden of its own",
                pytrace=False,
            )
        GOLDENS.mkdir(parents=True, exist_ok=True)
        path.write_text(actual, encoding="utf-8")
        _SEEN[case.golden] = case
        pytest.fail(f"{case.golden} written", pytrace=False)
    diff = "".join(difflib.unified_diff(
        (expected or "").splitlines(keepends=True), actual.splitlines(keepends=True),
        f"tests/goldens/graph/{case.golden}", "rendered",
    ))
    pytest.fail(
        f"{case.golden} renders differently:\n{diff}\n"
        f"{UPDATE_VARIABLE}=1 with -n 0 rewrites it (module docstring).",
        pytrace=False,
    )


def _case_id(case: Case) -> str:
    terminal = f"@terminal-{case.columns}" if case.terminal else ""
    return f"{case.golden}@{case.state}{terminal}:{' '.join(case.argv) or 'no-args'}"


def _update() -> bool:
    """Whether this run rewrites the goldens it renders differently (module docstring)."""
    update = os.environ.get(UPDATE_VARIABLE) == "1"
    if update and os.environ.get("PYTEST_XDIST_WORKER"):
        # One process sees every case of a golden, so it can tell when two of them differ.
        pytest.fail(f"{UPDATE_VARIABLE} runs with -n 0", pytrace=False)
    return update


@needs_tzset
@pytest.mark.parametrize("case", [case for case in CASES if case.scenario != "none"], ids=_case_id)
def test_cswap_tokens_prints_its_golden(case, temp_home, frozen, monkeypatch, capsys):
    _check_golden(case, render(case, temp_home, monkeypatch, capsys), _update())


@pytest.mark.parametrize("case", [case for case in CASES if case.scenario == "none"], ids=_case_id)
def test_the_help_prints_its_golden(case, temp_home, monkeypatch, capsys):
    """The parser prints the help and exits before any clock or zone is read."""
    _check_golden(case, render(case, temp_home, monkeypatch, capsys), _update())


def test_every_golden_belongs_to_a_case():
    assert {path.name for path in GOLDENS.iterdir()} == {case.golden for case in CASES}


def test_every_case_has_an_id_of_its_own():
    """A failure names the case that broke, its width included."""
    ids = [_case_id(case) for case in CASES]
    assert sorted(ids) == sorted(set(ids))


# -- Refusals -----------------------------------------------------------------


# What argparse refuses, and the last line it prints for each.
REFUSALS = [
    (("3",), "unrecognized arguments: 3"),
    (("--json", "extra"), "unrecognized arguments: extra"),
    (("--h", "5"), "ambiguous option: --h could match --help, --hours"),
    (("--hours", "abc"), "argument --hours: invalid float value: 'abc'"),
    (("--limit", "2.5"), "argument --limit: invalid int value: '2.5'"),
    (("--hours",), "argument --hours: expected one argument"),
    (("--limit",), "argument --limit: expected one argument"),
]


@pytest.mark.parametrize(("argv", "error"), REFUSALS, ids=[" ".join(argv) for argv, _ in REFUSALS])
def test_a_refused_form_keeps_its_error_text(argv, error, monkeypatch, capsys):
    """Each refusal exits 2 before anything is read, with its last line as it was.

    The usage line argparse prints above that line is the help's, which
    ``help--100.txt`` pins.
    """
    monkeypatch.setattr(sys, "argv", ["cswap", "tokens", *argv])
    with patch.object(cli, "ClaudeAccountSwitcher", side_effect=AssertionError("read")), \
         pytest.raises(SystemExit) as exc:
        cli._tokens_command(list(argv))
    out, err = capsys.readouterr()
    assert exc.value.code == 2 and out == ""
    assert err.splitlines()[-1] == f"cswap tokens: error: {error}"


# -- The update ---------------------------------------------------------------


def _goldens_in(tmp_path: Path, monkeypatch, *names: str) -> None:
    """Point the module at copies of ``names`` in ``tmp_path``, so nothing under tests/ is written."""
    for name in names:
        (tmp_path / name).write_bytes((GOLDENS / name).read_bytes())
    monkeypatch.setitem(globals(), "GOLDENS", tmp_path)
    monkeypatch.setitem(globals(), "_SEEN", {})


def _case(golden: str) -> Case:
    return next(case for case in CASES if case.golden == golden)


def test_an_update_rewrites_each_golden_the_run_renders_differently(tmp_path, monkeypatch):
    """Its case fails, so the run lists what it wrote; a golden that matches stays as it is."""
    _goldens_in(tmp_path, monkeypatch, "report.txt", "empty.txt")
    report, empty = _case("report.txt"), _case("empty.txt")
    report_text = (tmp_path / "report.txt").read_text(encoding="utf-8")
    empty_text = (tmp_path / "empty.txt").read_text(encoding="utf-8")

    # Without an update the case fails with its diff and the golden stays.
    with pytest.raises(pytest.fail.Exception, match=r"(?s)report\.txt renders differently.*\+moved\|"):
        _check_golden(report, "moved|\n", update=False)
    assert (tmp_path / "report.txt").read_text(encoding="utf-8") == report_text

    _check_golden(empty, empty_text, update=True)
    with pytest.raises(pytest.fail.Exception, match=r"^report\.txt written$"):
        _check_golden(report, "moved|\n", update=True)
    # A new case's golden is written the same way.
    with pytest.raises(pytest.fail.Exception, match=r"^report--min\.txt written$"):
        _check_golden(_case("report--min.txt"), "new|\n", update=True)

    assert (tmp_path / "empty.txt").read_text(encoding="utf-8") == empty_text
    assert (tmp_path / "report.txt").read_text(encoding="utf-8") == "moved|\n"
    assert (tmp_path / "report--min.txt").read_text(encoding="utf-8") == "new|\n"


def test_an_update_creates_the_goldens_directory(tmp_path, monkeypatch):
    """An update creates a missing goldens directory, so deleting it records every golden afresh."""
    _goldens_in(tmp_path / "graph", monkeypatch)
    with pytest.raises(pytest.fail.Exception, match=r"^report\.txt written$"):
        _check_golden(_case("report.txt"), "new|\n", update=True)
    assert (tmp_path / "graph" / "report.txt").read_text(encoding="utf-8") == "new|\n"


def test_an_update_keeps_a_golden_another_case_of_the_run_rendered_otherwise(tmp_path, monkeypatch):
    """Cases that share a golden render the same bytes, so the later case fails and writes nothing."""
    _goldens_in(tmp_path, monkeypatch, "report.txt", "empty.txt")
    report, empty = _case("report.txt"), _case("empty.txt")
    empty_text = (tmp_path / "empty.txt").read_text(encoding="utf-8")

    _check_golden(empty, empty_text, update=True)
    with pytest.raises(pytest.fail.Exception, match="renders other bytes"):
        _check_golden(replace(empty, argv=("--hours", "24")), "other|\n", update=True)
    with pytest.raises(pytest.fail.Exception, match="written"):
        _check_golden(report, "moved|\n", update=True)
    with pytest.raises(pytest.fail.Exception, match="renders other bytes"):
        _check_golden(replace(report, argv=("--hours", "24")), "other|\n", update=True)

    assert (tmp_path / "empty.txt").read_text(encoding="utf-8") == empty_text
    assert (tmp_path / "report.txt").read_text(encoding="utf-8") == "moved|\n"


@pytest.mark.parametrize(
    ("value", "worker", "outcome"),
    [
        pytest.param(None, None, "renders differently", id="unset"),
        pytest.param("0", None, "renders differently", id="zero"),
        pytest.param("1", None, "written", id="update"),
        pytest.param("1", "gw0", "runs with -n 0", id="update-under-xdist"),
    ],
)
def test_only_an_update_in_one_process_rewrites_a_stale_golden(
    value, worker, outcome, tmp_path, temp_home, monkeypatch, capsys
):
    """A case whose golden is stale fails; the update variable without xdist rewrites it first."""
    case = _case("help--100.txt")
    _goldens_in(tmp_path, monkeypatch, case.golden)
    golden = tmp_path / case.golden
    committed = golden.read_text(encoding="utf-8")
    golden.write_text("stale|\n", encoding="utf-8")
    # The display goldens' variable does not reach this module's goldens.
    monkeypatch.setenv("CSWAP_GOLDENS_UPDATE", "1")
    for name, setting in ((UPDATE_VARIABLE, value), ("PYTEST_XDIST_WORKER", worker)):
        if setting is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, setting)

    with pytest.raises(pytest.fail.Exception, match=outcome):
        test_the_help_prints_its_golden(case, temp_home, monkeypatch, capsys)
    assert golden.read_text(encoding="utf-8") == (committed if outcome == "written" else "stale|\n")
