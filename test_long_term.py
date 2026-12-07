from datetime import date

from long_term import DailyReading, LongTermHistory, DAILY_FIELDS, midnight, read_rows, recommendation, write_rows
from telemetry_history import TelemetryHistory


def test_week_and_month_use_daily_totals_across_calendar_boundary(tmp_path):
    history = TelemetryHistory(tmp_path / "telemetry.sqlite3", 60)
    archive = LongTermHistory(history, 0)
    device = {
        "connected": True, "stale": False, "ac_present": True, "reserve_enabled": True,
        "raw_telemetry": {"battery_level": 95, "solar_input_power": 60,
                          "energy_backup_battery_level": 70, "battery_charge_limit_max": 100},
    }
    for day in (date(2026, 9, 30), date(2026, 10, 1)):
        for minute in (0, 1, 10, 11):
            history.append(midnight(day) + minute * 60_000, {"devices": {"server": device}})
    archive.refresh(date(2026, 10, 5))
    assert [row["solar_wh"] for row in read_rows(archive.weekly)] == ["4.0"]
    assert [row["solar_wh"] for row in read_rows(archive.monthly)] == ["2.0"]
    assert not any(row["tuning_signal"] for row in read_rows(archive.daily))
    LongTermHistory(history, 0).refresh(date(2026, 10, 5))
    assert len(read_rows(archive.daily)) == 2
    assert [row["solar_wh"] for row in read_rows(archive.monthly)] == ["2.0"]


def test_daily_refresh_adds_completed_day_before_week_ends(tmp_path):
    history = TelemetryHistory(tmp_path / "telemetry.sqlite3", 60)
    archive = LongTermHistory(history, 0)
    device = {"connected": True, "stale": False, "ac_present": True,
              "reserve_enabled": True, "raw_telemetry": {
                  "battery_level": 95, "solar_input_power": 60,
                  "energy_backup_battery_level": 70, "battery_charge_limit_max": 100}}
    for day in (date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 3)):
        for minute in (0, 1):
            history.append(midnight(day) + minute * 60_000, {"devices": {"server": device}})
    archive.refresh(date(2026, 10, 3))
    assert "2026-10-02" in {row["date"] for row in read_rows(archive.daily)}
    archive.refresh(date(2026, 10, 4))
    assert "2026-10-03" in {row["date"] for row in read_rows(archive.daily)}


def test_auto_dc_port_power_counts_as_solar_when_car_channel_is_zero():
    day = date(2026, 11, 25)
    reading = DailyReading()
    device = {"ac_present": True, "reserve_enabled": True, "raw_telemetry": {
        "battery_level": 70, "solar_input_power": 0, "dc_port_input_power": 60,
        "car_input_power": 0, "dc_mode": 0, "energy_backup_battery_level": 50,
        "battery_charge_limit_max": 100,
    }}
    reading.add(device, midnight(day), 24 * 3600)
    row = reading.row(day, "server")
    assert row["solar_wh"] == 1440
    assert row["tuning_signal"] == "below_target"

    reading = DailyReading()
    device["raw_telemetry"]["car_input_power"] = 60
    reading.add(device, midnight(day), 24 * 3600)
    assert reading.row(day, "server")["tuning_signal"] == ""


def test_manual_refresh_recalculates_cached_days_with_new_solar_classification(tmp_path):
    history = TelemetryHistory(tmp_path / "telemetry.sqlite3", 60)
    archive = LongTermHistory(history, 0)
    day = date(2026, 11, 25)
    device = {"connected": True, "stale": False, "ac_present": True,
              "reserve_enabled": True, "raw_telemetry": {
                  "battery_level": 70, "solar_input_power": 0, "dc_port_input_power": 60,
                  "car_input_power": 0, "dc_mode": 0, "energy_backup_battery_level": 50,
                  "battery_charge_limit_max": 100}}
    history.append(midnight(date(2026, 11, 24)), {"devices": {"server": device}})
    for minute in (0, 1, 2):
        history.append(midnight(day) + minute * 60_000, {"devices": {"server": device}})
    archive.refresh(date(2026, 11, 26))
    old = read_rows(archive.daily)
    assert old[0]["solar_wh"] == "2.0"
    old[0]["solar_wh"] = 0  # Existing CSV written by the previous classifier.
    write_rows(archive.daily, DAILY_FIELDS, old)
    archive.refresh(date(2026, 11, 26), force_recent_days=30)
    assert read_rows(archive.daily)[0]["solar_wh"] == "2.0"


def test_recommendation_uses_matching_prior_month_and_respects_bounds():
    month = date(2026, 11, 1)
    rows = [
        {"date": f"2026-10-{day:02}", "device": "server", "reserve": "70",
         "charge_limit": "100", "tuning_signal": "early_full"}
        for day in range(1, 15)
    ]
    assert recommendation(rows, "server", month, 70, 100, 68, 85)[0] == 68
    assert recommendation(rows, "server", month, 75, 100, 68, 85)[0] == 75
    assert recommendation(rows, "network", month, 70, 100, 68, 85)[0] == 70
    for row in rows:
        row["tuning_signal"] = "below_target"
    assert recommendation(rows, "server", month, 70, 100, 68, 85)[0] == 75


def test_ollama_accepts_larger_changes_and_labels_rules_fallback(monkeypatch):
    import io
    import json
    from urllib.error import URLError

    import ollama_tuning

    settings = ("http://example.test:11434", "qwen3.5:9b")
    rows = [
        {"date": f"2026-10-{day:02}", "device": "server", "reserve": "70",
         "charge_limit": "100", "tuning_signal": "early_full"}
        for day in range(1, 15)
    ]
    args = settings, rows, "server", date(2026, 11, 1), 70, 100, 30, 85

    def reply(percent):
        def respond(request, timeout):
            assert request.full_url == settings[0] + "/api/chat"
            assert json.loads(request.data)["model"] == settings[1]
            content = json.dumps({"reserve_percent": percent, "reason": "Consistently fills early."})
            return io.BytesIO(json.dumps({"message": {"content": content}}).encode())
        return respond

    monkeypatch.setattr(ollama_tuning, "urlopen", reply(52))
    assert ollama_tuning.choose_reserve(*args) == (52, "Ollama (qwen3.5:9b): Consistently fills early.")
    monkeypatch.setattr(ollama_tuning, "urlopen", reply(29))
    proposed, reason = ollama_tuning.choose_reserve(*args)
    assert proposed == 65
    assert reason.startswith("Rules fallback (Ollama failed: invalid")

    def offline(*args, **kwargs):
        raise URLError("offline")

    monkeypatch.setattr(ollama_tuning, "urlopen", offline)
    proposed, reason = ollama_tuning.choose_reserve(*args)
    assert proposed == 65
    assert reason.startswith("Rules fallback (Ollama failed: connection")
    assert "Ollama skipped" in ollama_tuning.choose_reserve(settings, [], *args[2:])[1]


def test_ollama_cannot_hold_reserve_when_majority_days_are_below_target(monkeypatch):
    import io
    import json
    import ollama_tuning

    rows = [
        {"date": f"2026-11-{day:02}", "device": "network", "reserve": "60",
         "charge_limit": "85", "tuning_signal": "below_target"}
        for day in (2, 5, 9, 14, 20, 27)
    ]

    def reply(request, timeout):
        body = json.loads(request.data)
        assert "majority of eligible days are below_target, raise the reserve" in body["messages"][0]["content"]
        assert body["messages"][1]["content"].count('"reserve": "60"') == 6
        return io.BytesIO(json.dumps({"message": {"content": json.dumps({
            "reserve_percent": 60, "reason": "Avoid extra grid charging."
        })}}).encode())

    monkeypatch.setattr(ollama_tuning, "urlopen", reply)
    proposed, reason = ollama_tuning.choose_reserve(
        ("http://example.test", "qwen3.5:9b"), rows, "network", date(2026, 12, 1),
        60, 85, 30, 80, rows=rows, min_days=3,
    )
    assert proposed == 65
    assert "Rules override" in reason
    assert "below the charge ceiling" in reason


def test_ollama_efficiency_rejects_correction_far_from_observed_balance(monkeypatch):
    import ollama_tuning

    days = [{"target_percent": 46.0}]
    settings = ("http://example.test:11434", "model")
    monkeypatch.setattr(ollama_tuning, "chat_json", lambda *_: {
        "correction_percent": 50, "reason": "Too high.",
    })
    value, reason = ollama_tuning.choose_efficiency(settings, days, 19)
    assert value is None
    assert "Kept the existing correction" in reason
    monkeypatch.setattr(ollama_tuning, "chat_json", lambda *_: {
        "correction_percent": 46.0, "reason": "Matches the observed balance.",
    })
    assert ollama_tuning.choose_efficiency(settings, days, 19)[0] == 46
