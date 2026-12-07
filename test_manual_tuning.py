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

    def refresh(today):
        archive.last_period = (today, today.replace(day=1))

    monkeypatch.setattr(archive, "refresh", refresh)
    monkeypatch.setattr(app, "current_tuning_inputs", lambda state, age: (60, 90))
    monkeypatch.setattr(app, "choose_reserve", lambda *args: (65, "Test recommendation"))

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
