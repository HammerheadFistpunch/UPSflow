"""Opt-in, local Windows shutdown policy; never accepts remote commands."""
import logging
import math
import os
import subprocess
import time
from pathlib import Path

LOG = logging.getLogger("upsflow.shutdown")
DEFAULTS = dict(enabled=False, device="server", threshold_percent=20,
                persistence_seconds=60, countdown_seconds=60, dry_run=True)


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
        self.status = "Disabled" if not settings["enabled"] else "Waiting for telemetry"

    def update(self, *, connected, fresh, battery, voltage, ac_threshold, now=None):
        now = time.monotonic() if now is None else now
        s = self.settings
        if not s["enabled"]:
            return
        valid = (connected and fresh and valid_number(battery, 0, 100)
                 and valid_number(voltage, 0, 300))
        if not valid:
            self.since = None
            self.status = "Waiting for valid fresh telemetry"
            return
        if voltage >= ac_threshold or battery > s["threshold_percent"]:
            self.since = None
            self.fired = False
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
            self.status = f"Shutdown countdown: {math.ceil(remaining)} seconds"
        else:
            self.fired = True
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
