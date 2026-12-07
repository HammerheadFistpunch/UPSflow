"""Manual reserve runs share the monthly evaluation without consuming extra auto runs."""
import asyncio
import json
from datetime import date

import pytest

from long_term import read_rows
from test_recovery_integration import app  # hardware-free UPSflow fixture


def test_manual_tuning_reruns_review_and_hourly_check_skips_existing_month(app, monkeypatch, tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "long_term_history": {"enabled": True},
        "devices": {"server": {"address": "AA", "reserve_tuning": {
            "mode": "recommend", "min_percent": 30, "max_percent": 85,
        }}},
    }), encoding="utf-8")
    config = app.load_config(path)
    (tmp_path / "logs").mkdir()
    history = app.TelemetryHistory(tmp_path / "logs" / "telemetry.sqlite3", 60)
    archive, tuning = app.long_term_settings(config, history)
    state = app.DeviceState("server", address="AA")
    panel = app.TuningPanel(config, path, archive, tuning, [state])

    def refresh(today, force_recent_days=0):
        archive.last_period = (today, today.replace(day=1))

    monkeypatch.setattr(archive, "refresh", refresh)
    monkeypatch.setattr(app, "current_tuning_inputs", lambda state, age: (60, 90))
    monkeypatch.setattr(app, "choose_reserve", lambda *args, **kwargs: (65, "Test recommendation"))

    async def check():
        with pytest.raises(ValueError, match="Unknown device"):
            await panel.run_reserve({"device": "other"}, 15)
        assert await panel.run_reserve({"device": "server"}, 15) == "recommended"
        assert await panel.run_reserve({"device": "server"}, 15, manual=False) is None
        assert await panel.run_reserve({"device": "server"}, 15) == "recommended"
        status = await panel.status()
        assert status["devices"]["server"]["latest"]["proposed"] == "65"
        assert len(read_rows(archive.decisions)) == 2
        assert all(row["month"] == date.today().replace(day=1).isoformat()
                   for row in read_rows(archive.decisions))

    asyncio.run(check())


def test_sparse_nonconsecutive_days_offer_review_without_auto_write(app, monkeypatch, tmp_path):
    from datetime import timedelta
    from long_term import DAILY_FIELDS, write_rows

    path = tmp_path / "config.json"
    path.write_text(json.dumps({"long_term_history": {"enabled": True}, "devices": {
        "server": {"address": "AA", "reserve_tuning": {
            "mode": "auto", "min_percent": 30, "max_percent": 85,
        }},
    }}), encoding="utf-8")
    config = app.load_config(path)
    (tmp_path / "logs").mkdir()
    history = app.TelemetryHistory(tmp_path / "logs" / "telemetry.sqlite3", 60)
    archive, tuning = app.long_term_settings(config, history)
    panel = app.TuningPanel(config, path, archive, tuning, [app.DeviceState("server", "AA")])
    monkeypatch.setattr(archive, "refresh", lambda today, force_recent_days=0: setattr(archive, "last_period", today))
    monkeypatch.setattr(app, "current_tuning_inputs", lambda state, age: (70, 95))
    monkeypatch.setattr(app, "apply_control", lambda *args: pytest.fail("provisional must not write"))
    today = date.today()
    rows = [dict.fromkeys(DAILY_FIELDS, "") | {
        "date": (today - timedelta(days=offset)).isoformat(), "device": "server",
        "reserve": 70, "charge_limit": 95, "tuning_signal": "early_full",
    } for offset in (2, 7, 13, 19)]
    write_rows(archive.daily, DAILY_FIELDS, rows)

    async def check():
        assert await panel.run_reserve({"device": "server"}, 15) == "recommended"
        decision = (await panel.status())["devices"]["server"]["latest"]
        assert decision["proposed"] == "65"
        assert "Provisional review only" in decision["reason"]
        assert "4 at current settings and 4 at current charge ceiling" in decision["reason"]
        assert "charge ceiling 95%" in decision["reason"]
        assert "4 early full" in decision["reason"]
        assert await panel.run_reserve({"device": "server"}, 15, manual=False) is None

    asyncio.run(check())


def test_no_eligible_days_reports_counts_and_skips_ollama(app, monkeypatch, tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"long_term_history": {"enabled": True}, "devices": {
        "server": {"address": "AA", "reserve_tuning": {
            "mode": "auto", "min_percent": 30, "max_percent": 85,
        }},
    }}), encoding="utf-8")
    config = app.load_config(path)
    (tmp_path / "logs").mkdir()
    history = app.TelemetryHistory(tmp_path / "logs" / "telemetry.sqlite3", 60)
    archive, tuning = app.long_term_settings(config, history)
    panel = app.TuningPanel(config, path, archive, tuning, [app.DeviceState("server", "AA")],
                            ollama=("http://localhost", "test"))
    monkeypatch.setattr(archive, "refresh", lambda today, force_recent_days=0: setattr(archive, "last_period", today))
    monkeypatch.setattr(app, "current_tuning_inputs", lambda state, age: (70, 95))
    monkeypatch.setattr(app, "apply_control", lambda *args: pytest.fail("must not write"))

    async def check():
        assert await panel.run_reserve({"device": "server"}, 15) == "unchanged"
        decision = (await panel.status())["devices"]["server"]["latest"]
        assert "0 matching eligible days in prior month" in decision["reason"]
        assert "0 at current settings and 0 at current charge ceiling" in decision["reason"]
        assert "Ollama skipped" in decision["reason"]

    asyncio.run(check())


def test_manual_review_uses_days_with_historical_reserve_at_same_ceiling(app, monkeypatch, tmp_path):
    from datetime import timedelta
    from long_term import DAILY_FIELDS, write_rows

    path = tmp_path / "config.json"
    path.write_text(json.dumps({"long_term_history": {"enabled": True}, "devices": {
        "server": {"address": "AA", "reserve_tuning": {
            "mode": "auto", "min_percent": 30, "max_percent": 85,
        }},
    }}), encoding="utf-8")
    config = app.load_config(path)
    (tmp_path / "logs").mkdir()
    history = app.TelemetryHistory(tmp_path / "logs" / "telemetry.sqlite3", 60)
    archive, tuning = app.long_term_settings(config, history)
    panel = app.TuningPanel(config, path, archive, tuning, [app.DeviceState("server", "AA")])
    monkeypatch.setattr(archive, "refresh", lambda today, force_recent_days=0: setattr(archive, "last_period", today))
    monkeypatch.setattr(app, "current_tuning_inputs", lambda state, age: (70, 100))
    monkeypatch.setattr(app, "apply_control", lambda *args: pytest.fail("historical data must not auto-apply"))
    today = date.today()
    rows = [dict.fromkeys(DAILY_FIELDS, "") | {
        "date": (today - timedelta(days=offset)).isoformat(), "device": "server",
        "reserve": 60, "charge_limit": 100, "tuning_signal": "below_target",
    } for offset in (2, 7, 13, 19)]
    write_rows(archive.daily, DAILY_FIELDS, rows)

    async def check():
        assert await panel.run_reserve({"device": "server"}, 15) == "recommended"
        decision = (await panel.status())["devices"]["server"]["latest"]
        assert decision["proposed"] == "75"
        assert "0 at current settings and 4 at current charge ceiling" in decision["reason"]
        assert "Historical reserves used: 60% on 4 days" in decision["reason"]
        assert await panel.run_reserve({"device": "server"}, 15, manual=False) is None

    asyncio.run(check())
