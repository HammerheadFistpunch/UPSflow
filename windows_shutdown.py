"""Opt-in, local Windows shutdown policy; never accepts remote commands."""
import logging
import json
import tempfile
import ipaddress
from urllib.parse import urlsplit
import math
import os
import subprocess
import time
from pathlib import Path
from uuid import uuid4

LOG = logging.getLogger("upsflow.shutdown")
DEFAULTS = dict(enabled=False, device="server", threshold_percent=20,
                persistence_seconds=60, countdown_seconds=60, dry_run=True)


def shutdown_heartbeat_keys(message):
    """Map decoded River 2 heartbeat readings to shutdown freshness keys."""
    keys = set()
    if getattr(message, "ac_in_vol", None) is not None:
        keys.add("inverter")
    # River 2 battery_level is sourced from f32_show_soc by ha-ef-ble.
    if getattr(message, "f32_show_soc", None) is not None:
        keys.add("battery")
    return keys


def options(config):
    raw = config.get("windows_shutdown", {})
    if not isinstance(raw, dict) or set(raw) - DEFAULTS.keys():
        raise ValueError("Invalid windows_shutdown settings")
    result = dict(DEFAULTS, **raw)
    for key in ("enabled", "dry_run"):
        if type(result[key]) is not bool:
            raise ValueError(f"{key} must be boolean")
    for key, low, high in (("threshold_percent", 1, 95),
                           ("persistence_seconds", 10, 3600),
                           ("countdown_seconds", 10, 3600)):
        if type(result[key]) is not int or not low <= result[key] <= high:
            raise ValueError(f"{key} must be an integer between {low} and {high}")
    if not isinstance(result["device"], str):
        raise ValueError("device must be a configured device name")
    return result


def valid_number(value, low, high):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def shutdown_windows():
    if os.name != "nt":
        raise OSError("Windows shutdown is only available on Windows")
    executable = Path(os.environ["SystemRoot"]) / "System32" / "shutdown.exe"
    # A positive native timeout implies /f; use an internal countdown instead.
    subprocess.run([str(executable), "/s", "/t", "0", "/c",
                    "UPSflow: critical battery during utility outage"],
                   check=True, timeout=10, capture_output=True)


class ShutdownController:
    def __init__(self, settings, action=shutdown_windows):
        self.settings = settings
        self.action = action
        self.since = None
        self.fired = False
        self.countdown_id = None
        self.countdown_remaining = None
        self.status = "Disabled" if not settings["enabled"] else "Waiting for telemetry"

    def reconfigure(self, settings):
        if settings != self.settings:
            self.settings = settings
            self.since = None
            self.fired = False
            self.countdown_id = None
            self.countdown_remaining = None
            self.status = "Waiting for telemetry" if settings["enabled"] else "Disabled"

    @property
    def countdown(self):
        if self.countdown_id is None or self.countdown_remaining is None:
            return None
        return {"id": self.countdown_id, "remaining_seconds": self.countdown_remaining}

    def update(self, *, connected, fresh, battery, voltage, ac_threshold, now=None):
        now = time.monotonic() if now is None else now
        s = self.settings
        if not s["enabled"]:
            return
        valid = (connected and fresh and valid_number(battery, 0, 100)
                 and valid_number(voltage, 0, 300))
        if not valid:
            self.since = None
            self.countdown_id = None
            self.countdown_remaining = None
            self.status = "Waiting for valid fresh telemetry"
            return
        if voltage >= ac_threshold or battery > s["threshold_percent"]:
            self.since = None
            self.fired = False
            self.countdown_id = None
            self.countdown_remaining = None
            self.status = "Armed; shutdown conditions not met"
            return
        if self.fired:
            return
        if self.since is None:
            self.since = now
        elapsed = now - self.since
        remaining = s["persistence_seconds"] + s["countdown_seconds"] - elapsed
        if elapsed < s["persistence_seconds"]:
            self.status = "Confirming low battery during outage"
        elif remaining > 0:
            if self.countdown_id is None:
                self.countdown_id = uuid4().hex
            self.countdown_remaining = math.ceil(remaining)
            self.status = f"Shutdown countdown: {math.ceil(remaining)} seconds"
        else:
            self.fired = True
            self.countdown_id = None
            self.countdown_remaining = None
            if s["dry_run"]:
                self.status = "Dry run: shutdown would have been requested"
                LOG.warning(self.status)
            else:
                try:
                    self.action()
                    self.status = "Windows shutdown requested"
                    LOG.warning(self.status)
                except Exception:
                    self.status = "Windows shutdown failed; check service permissions"
                    LOG.exception(self.status)


def local_write_allowed(peer, headers, require_origin=True):
    """Require a loopback connection and loopback Host, plus same-origin browser POST."""
    try:
        if not peer or not ipaddress.ip_address(peer[0]).is_loopback:
            return False
        host = headers.get("host", "")
        parsed = urlsplit("http://" + host)
        if parsed.hostname not in {"localhost", "127.0.0.1", "::1"} or parsed.username or parsed.path or parsed.query or parsed.fragment:
            return False
        if any(key in headers for key in ("forwarded", "x-forwarded-for", "x-forwarded-host")):
            return False
        if not require_origin:
            return True
        return (headers.get("origin") == "http://" + host
                and headers.get("x-upsflow-local") == "1"
                and headers.get("sec-fetch-site", "same-origin") == "same-origin")
    except (ValueError, TypeError):
        return False


class ShutdownSettingsStore:
    def __init__(self, path):
        self.path = Path(path)

    def load(self, legacy_config):
        try:
            if not self.path.exists():
                return options(legacy_config)
            return options({"windows_shutdown": json.loads(self.path.read_text(encoding="utf-8"))})
        except (OSError, ValueError, TypeError):
            LOG.exception("Invalid shutdown settings; disabling shutdown")
            return options({})

    def save(self, settings):
        settings = options({"windows_shutdown": settings})
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                             dir=self.path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(settings, handle, indent=2)
                handle.write("\n")
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
