"""Push marker must only be written when the daily report was really delivered.

Live failure being guarded (Angelina local node, 2026-12-16 23:00): both Gemini
models answered HTTP 503 ten times, daily_analysis.main() printed
"Failed to generate report. Exiting." and did a bare `return`. failover's
_run_analysis_and_push only saw "no exception", so it wrote Heartbeat!B2
(push_marker_written date=2026-12-16) and reported pushed=True although nothing
reached Telegram. The shared marker then reads "already pushed today", which
makes the other node skip its backup push (dedup_skip).

Failure exits of main() that used to look like success:
  1. no report generated            -> bare `return`
  2. Telegram send failed           -> prints "Failed to send", keeps going and
                                       finishes with "Daily analysis complete"
Contract under test: main() returns True only if the report was delivered;
failover writes the marker only on `is True`; everything else (False, None, or
an exception) leaves the marker alone.

No network, no Google Sheets, no Telegram: gspread / google-auth are stubbed and
every I/O step of main() is replaced by a fake.
"""
import asyncio
import os
import sys
import types

import pytest
import structlog.testing

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# A parent directory may carry its own `app` package and a conftest that puts it
# first on sys.path (the workspace root does). Pin THIS repo's app/ so the tests
# can never silently exercise a different copy of failover.py.
if sys.path[:1] != [ROOT]:
    if ROOT in sys.path:
        sys.path.remove(ROOT)
    sys.path.insert(0, ROOT)
for _mod in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
    _f = getattr(sys.modules[_mod], "__file__", "") or ""
    if not os.path.abspath(_f).startswith(ROOT):
        del sys.modules[_mod]

# app.heartbeat / app.sheets_tracker import these at module level; neither is
# needed here (the Sheets calls are patched out) and neither is installed in CI.
for _name in ("gspread", "google", "google.oauth2", "google.oauth2.service_account"):
    sys.modules.setdefault(_name, types.ModuleType(_name))
sys.modules["google.oauth2.service_account"].Credentials = object

import app.daily_analysis as da          # noqa: E402
import app.failover as fo                # noqa: E402


def test_tests_exercise_this_repos_code_not_another_copy():
    for mod in (fo, da):
        assert os.path.abspath(mod.__file__).startswith(ROOT), mod.__file__


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
class Calls:
    """Records which I/O steps main() reached."""

    def __init__(self):
        self.telegram = 0
        self.store = 0
        self.sheets = 0


def _fake_main_io(monkeypatch, *, report="REPORT BODY", telegram=True,
                  store=True, calls=None):
    """Replace every network/file step of daily_analysis.main() with a fake."""
    calls = calls if calls is not None else Calls()

    async def _tw(client):
        return {"monthly_summary": {}, "top_gainers": [], "institutional": []}

    async def _us(client):
        return {}

    async def _news(client):
        return []

    async def _kb():
        return "kb"

    async def _report(market_data, knowledge, is_weekend=False):
        return report

    async def _telegram(msg):
        calls.telegram += 1
        return telegram

    async def _store(text):
        calls.store += 1
        return store

    monkeypatch.setattr(da, "fetch_twse_daily", _tw)
    monkeypatch.setattr(da, "fetch_us_market", _us)
    monkeypatch.setattr(da, "fetch_news", _news)
    monkeypatch.setattr(da, "get_knowledge_context", _kb)
    monkeypatch.setattr(da, "generate_report", _report)
    monkeypatch.setattr(da, "send_telegram", _telegram)
    monkeypatch.setattr(da, "store_to_knowledge", _store)
    monkeypatch.setattr(da, "SHEETS_ENABLED", False)
    monkeypatch.setattr(da, "HEARTBEAT_ENABLED", False)
    return calls


@pytest.fixture
def marker(monkeypatch):
    """Spy on the dedup marker write inside failover."""
    writes = []
    monkeypatch.setattr(fo, "write_last_push_date",
                        lambda date_str=None: writes.append(date_str or "today"))
    return writes


# --------------------------------------------------------------------------- #
# 1. incident replay: real main() + real _run_analysis_and_push
# --------------------------------------------------------------------------- #
def test_report_generation_failure_does_not_write_the_marker(monkeypatch, marker):
    calls = _fake_main_io(monkeypatch, report=None)       # Gemini 503 -> no report
    result = asyncio.run(fo._run_analysis_and_push())
    assert marker == [], "marker written although no report was generated"
    assert result is False
    assert calls.telegram == 0                            # nothing was sent


def test_telegram_send_failure_does_not_write_the_marker(monkeypatch, marker):
    calls = _fake_main_io(monkeypatch, telegram=False)
    result = asyncio.run(fo._run_analysis_and_push())
    assert marker == [], "marker written although Telegram rejected the report"
    assert result is False
    assert calls.telegram == 1


def test_a_delivered_report_writes_the_marker_exactly_once(monkeypatch, marker):
    _fake_main_io(monkeypatch)
    assert asyncio.run(fo._run_analysis_and_push()) is True
    assert len(marker) == 1


# --------------------------------------------------------------------------- #
# 2. main(): what it returns
# --------------------------------------------------------------------------- #
def test_main_returns_false_when_no_report(monkeypatch):
    _fake_main_io(monkeypatch, report=None)
    assert asyncio.run(da.main()) is False


def test_main_returns_false_when_telegram_fails(monkeypatch):
    _fake_main_io(monkeypatch, telegram=False)
    assert asyncio.run(da.main()) is False


def test_main_returns_true_when_the_report_is_delivered(monkeypatch):
    _fake_main_io(monkeypatch)
    assert asyncio.run(da.main()) is True


def test_non_critical_steps_failing_after_delivery_still_count_as_delivered(monkeypatch):
    # knowledge-base store fails, Sheets recording raises, heartbeat stamp raises:
    # the report WAS sent, so none of these may turn the outcome into a failure.
    calls = _fake_main_io(monkeypatch, store=False)

    def _boom(*a, **k):
        raise RuntimeError("sheets down")

    monkeypatch.setattr(da, "SHEETS_ENABLED", True)
    monkeypatch.setattr(da, "record_daily_data", _boom, raising=False)
    monkeypatch.setattr(da, "HEARTBEAT_ENABLED", True)
    monkeypatch.setattr(da, "write_heartbeat", _boom, raising=False)
    monkeypatch.setenv("INSTANCE_ROLE", "local")
    assert asyncio.run(da.main()) is True
    assert calls.store == 1


def test_failed_telegram_send_still_records_the_attempt_but_reports_failure(monkeypatch):
    # the tracker row ("推撥狀態: 失敗") keeps being written; only the return value
    # tells the caller the push did not happen
    _fake_main_io(monkeypatch, telegram=False)
    rows = []
    monkeypatch.setattr(da, "SHEETS_ENABLED", True)
    monkeypatch.setattr(da, "record_daily_data", rows.append, raising=False)
    assert asyncio.run(da.main()) is False
    assert len(rows) == 1 and rows[0]["推撥狀態"] == "失敗"


def test_exception_in_main_still_propagates(monkeypatch, marker):
    _fake_main_io(monkeypatch)

    async def _explode(client):
        raise RuntimeError("TWSE exploded")

    monkeypatch.setattr(da, "fetch_twse_daily", _explode)
    with pytest.raises(RuntimeError, match="TWSE exploded"):
        asyncio.run(fo._run_analysis_and_push())
    assert marker == []


# --------------------------------------------------------------------------- #
# 3. failover: how the result of main() is interpreted
# --------------------------------------------------------------------------- #
def _main_returning(value, calls=None):
    async def _main():
        if calls is not None:
            calls.append(1)
        return value
    return _main


@pytest.mark.parametrize("value", [False, None, 0, "", "ok"])
def test_only_an_explicit_true_writes_the_marker(monkeypatch, marker, value):
    monkeypatch.setattr(fo, "run_daily_analysis", _main_returning(value))
    assert asyncio.run(fo._run_analysis_and_push()) is False
    assert marker == []


def test_true_writes_the_marker_and_returns_true(monkeypatch, marker):
    monkeypatch.setattr(fo, "run_daily_analysis", _main_returning(True))
    assert asyncio.run(fo._run_analysis_and_push()) is True
    assert len(marker) == 1


def test_a_skipped_marker_is_logged_with_a_reason(monkeypatch, marker):
    monkeypatch.setattr(fo, "run_daily_analysis", _main_returning(False))
    with structlog.testing.capture_logs() as logs:
        asyncio.run(fo._run_analysis_and_push())
    events = [e for e in logs if e.get("event") == "push_marker_skipped"]
    assert len(events) == 1, logs
    assert events[0]["log_level"] == "warning"
    assert events[0].get("reason")


def test_quota_errors_are_still_swallowed_and_do_not_write_the_marker(monkeypatch, marker):
    async def _quota():
        raise RuntimeError("429 quota exceeded")

    monkeypatch.setattr(fo, "run_daily_analysis", _quota)
    assert asyncio.run(fo._run_analysis_and_push()) is False
    assert marker == []


def test_other_errors_still_propagate_and_do_not_write_the_marker(monkeypatch, marker):
    async def _err():
        raise ValueError("unrelated")

    monkeypatch.setattr(fo, "run_daily_analysis", _err)
    with pytest.raises(ValueError):
        asyncio.run(fo._run_analysis_and_push())
    assert marker == []


# --------------------------------------------------------------------------- #
# 4. the roles that call it
# --------------------------------------------------------------------------- #
@pytest.fixture
def roles(monkeypatch, marker):
    state = {"heartbeats": 0}
    monkeypatch.setattr(fo, "already_pushed_today", lambda *a, **k: False)
    monkeypatch.setattr(fo, "write_heartbeat",
                        lambda *a, **k: state.__setitem__("heartbeats", state["heartbeats"] + 1))
    monkeypatch.setattr(fo, "is_local_online", lambda *a, **k: False)
    return state


def test_local_role_failed_push_leaves_no_marker_but_still_stamps_the_heartbeat(
        monkeypatch, marker, roles):
    monkeypatch.setattr(fo, "INSTANCE_ROLE", "local")
    monkeypatch.setattr(fo, "run_daily_analysis", _main_returning(False))
    out = asyncio.run(fo.run_daily_push())
    assert out["pushed"] is False
    assert marker == []
    assert roles["heartbeats"] == 1       # existing behaviour: local is alive


def test_local_role_delivered_push_writes_marker_and_heartbeat(monkeypatch, marker, roles):
    monkeypatch.setattr(fo, "INSTANCE_ROLE", "local")
    monkeypatch.setattr(fo, "run_daily_analysis", _main_returning(True))
    out = asyncio.run(fo.run_daily_push())
    assert out["pushed"] is True
    assert len(marker) == 1 and roles["heartbeats"] == 1


def test_cloud_failover_failed_push_leaves_no_marker(monkeypatch, marker, roles):
    monkeypatch.setattr(fo, "INSTANCE_ROLE", "cloud")
    monkeypatch.setattr(fo, "run_daily_analysis", _main_returning(False))
    out = asyncio.run(fo.run_daily_push())
    assert out == {"role": "cloud", "action": "failover_push", "pushed": False}
    assert marker == []


def test_cloud_failover_delivered_push_writes_marker(monkeypatch, marker, roles):
    monkeypatch.setattr(fo, "INSTANCE_ROLE", "cloud")
    monkeypatch.setattr(fo, "run_daily_analysis", _main_returning(True))
    out = asyncio.run(fo.run_daily_push())
    assert out["pushed"] is True and len(marker) == 1


def test_dedup_skip_paths_never_call_the_analysis(monkeypatch, marker, roles):
    calls = []
    monkeypatch.setattr(fo, "already_pushed_today", lambda *a, **k: True)
    monkeypatch.setattr(fo, "run_daily_analysis", _main_returning(True, calls))
    for role in ("local", "cloud"):
        monkeypatch.setattr(fo, "INSTANCE_ROLE", role)
        asyncio.run(fo.run_daily_push())
    assert calls == [] and marker == []
