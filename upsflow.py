from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import json
import logging
import os
import sqlite3
import sys
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from ble_recovery import BLEWatchdog, DeviceState
from efficiency import balance_days, valid_correction
from long_term import (LongTermHistory, matching_days, recent_eligible_days_at_limit,
                       recent_matching_days, number, read_rows)
from ollama_tuning import choose_efficiency, choose_reserve, ollama_settings
from power_control import checked_state, execute_power, power_state
from telemetry_history import TelemetryHistory
from windows_shutdown import ShutdownController, options as shutdown_options, ShutdownSettingsStore, local_write_allowed, shutdown_heartbeat_keys

from bleak import BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

# ha-ef-ble is packaged as a Home Assistant integration, so importing
# custom_components.ef_ble would execute its Home Assistant-dependent __init__.py.
# UPSflow only needs the standalone eflib package. The dependency is installed
# editable so its source tree remains available inside the virtual environment.
def _load_eflib_path() -> None:
    repo_root = Path(__file__).resolve().parent
    candidates = [
        repo_root / ".venv" / "src" / "ha-ef-ble" / "custom_components" / "ef_ble",
        Path(sys.prefix) / "src" / "ha-ef-ble" / "custom_components" / "ef_ble",
    ]
    for path in candidates:
        if (path / "eflib" / "__init__.py").is_file():
            sys.path.insert(0, str(path))
            return
    raise RuntimeError(
        "Could not locate the ha-ef-ble eflib source package. "
        "Run 'python -m pip install -r requirements.txt' in the UPSflow virtual environment."
    )


_load_eflib_path()

import eflib
from eflib.devices import river2
from eflib.props.raw_data_field import raw_field
from eflib.props.transforms import pdiv

LOG = logging.getLogger("upsflow")
DEFAULT_CONFIG = Path("config.json")
RIVER2_PREFIXES = (b"R601", b"R603")


class UPSFlowRiver2(river2.Device):
    """River 2 with the AC input telemetry needed by UPSflow."""

    ac_input_voltage = raw_field(river2.pb_inv.ac_in_vol, pdiv(1000, 2)).default_when_missing(0)
    ac_input_current = raw_field(river2.pb_inv.ac_in_amp, pdiv(1000, 2)).default_when_missing(0)


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise SystemExit(
            f"Missing {path}. Copy config.example.json to config.json and fill in your EcoFlow user ID and BLE addresses."
        )
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Invalid JSON in {path}: {exc}") from exc


def river2_from_advertisement(
    ble_dev: BLEDevice, adv_data: AdvertisementData
) -> UPSFlowRiver2 | None:
    sn = eflib.sn_from_advertisement(adv_data)
    if sn is None or sn[:4] not in RIVER2_PREFIXES:
        return None
    return UPSFlowRiver2(ble_dev, adv_data, sn.decode("ascii"))


async def scan() -> None:
    print("Scanning for EcoFlow River 2 BLE devices...\n")
    devices = await BleakScanner.discover(return_adv=True)
    found = 0

    for address, (ble_dev, adv_data) in devices.items():
        device = river2_from_advertisement(ble_dev, adv_data)
        if device is None:
            continue
        found += 1
        print(f"Name:    {device.name}")
        print(f"Serial:  {device.serial_number}")
        print(f"Address: {address}")
        print()

    if not found:
        print("No River 2 devices found.")
        print("Make sure Bluetooth is enabled, both units are awake, and the Windows host is nearby.")


def install_telemetry(state: DeviceState) -> None:
    device = state.device
    parser = eflib.get_fixed_length_coding_device(device)
    if parser is None:
        raise RuntimeError("River 2 telemetry parser is unavailable")

    def record_telemetry(message):
        # Ignore any buffered callbacks from a retired connection.
        if state.device is not device:
            return
        now = time.monotonic()
        state.last_update = now
        # ha-ef-ble passes decoded RawData objects, with absent fields set to None.
        for key in shutdown_heartbeat_keys(message):
            state.power_updates[key] = now
        if isinstance(message, river2.Mr330MpptHeart):
            state.power_updates.update(ac=now, dc=now)
        elif isinstance(message, river2.DirectPdHeartbeatPack):
            state.power_updates["reserve"] = now

    parser.on_message_processed(record_telemetry)


def value(device: UPSFlowRiver2, name: str, default: float | int = 0) -> float | int:
    result = getattr(device, name, None)
    return default if result is None else result


def dc_mode_label(mode: Any) -> str:
    """Return the stable display/API label for eflib's DCMode value."""
    if mode is None:
        return "UNKNOWN"
    label = getattr(mode, "name", None)
    if label:
        return str(label).upper()
    text = str(mode).upper()
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    return text


def format_device(state: DeviceState, stale_seconds: int) -> list[str]:
    d = state.device
    battery = value(d, "battery_level", 0)
    ac_w = value(d, "ac_input_power", 0)
    ac_v = value(d, "ac_input_voltage", 0)
    dc_w = value(d, "dc_port_input_power", 0)
    dc_mode = dc_mode_label(getattr(d, "dc_mode", None))
    total_in = value(d, "input_power", 0)
    dc12_w = value(d, "dc12v_output_power", 0)
    usb_w = float(value(d, "usba_output_power", 0)) + float(value(d, "usbc_output_power", 0))
    output = value(d, "output_power", 0)
    net = float(total_in) - float(output)

    age = "never"
    if state.last_update:
        age = f"{time.monotonic() - state.last_update:.0f}s"

    threshold = float(CONFIG.get("ac_present_voltage", 80.0))
    ac_present = float(ac_v) >= threshold
    stale = state.last_update == 0 or (time.monotonic() - state.last_update) > stale_seconds

    lines = [state.key.upper()]
    lines.append(f"  BLE:       {'Connected' if d is not None and d.is_connected else 'Disconnected'}")
    lines.append(f"  Battery:   {battery:.1f}%")
    lines.append(f"  AC input:  {'YES' if ac_present else 'NO'}")
    lines.append(f"  AC watts:  {ac_w:.0f} W")
    lines.append(f"  DC In:     {dc_w:.0f} W")
    lines.append(f"  DC State:  {dc_mode}")
    lines.append(f"  Total in:  {total_in:.0f} W")
    lines.append(f"  12V out:   {dc12_w:.0f} W")
    lines.append(f"  USB out:   {usb_w:.0f} W")
    lines.append(f"  Total out: {output:.0f} W")
    lines.append(f"  Net power: {net:+.0f} W")
    lines.append(f"  Telemetry: {'STALE' if stale else age + ' ago'}")
    if state.last_error:
        lines.append(f"  Error:     {state.last_error}")
    return lines


TELEMETRY_FIELDS = (
    "battery_level",
    "input_power",
    "output_power",
    "cell_temperature",
    "ac_input_power",
    "ac_output_power",
    "ac_input_voltage",
    "ac_input_current",
    "ac_ports",
    "ac_xboost",
    "ac_charging_speed",
    "ac_charging_power_min",
    "ac_charging_power_max",
    "dc_port_input_power",
    "solar_input_power",
    "car_input_power",
    "dc_mode",
    "dc_12v_port",
    "dc12v_output_power",
    "dc_charging_max_amps",
    "dc_charging_current_max",
    "usbc_output_power",
    "usba_output_power",
    "energy_backup",
    "energy_backup_battery_level",
    "battery_charge_limit_min",
    "battery_charge_limit_max",
    "remaining_time_charging",
    "remaining_time_discharging",
)


def json_value(raw: Any) -> Any:
    """Convert eflib values/enums into JSON-safe native values without losing raw telemetry."""
    if raw is None or isinstance(raw, (str, int, float, bool)):
        return raw
    if isinstance(raw, (list, tuple)):
        return [json_value(item) for item in raw]
    if isinstance(raw, dict):
        return {str(key): json_value(item) for key, item in raw.items()}
    name = getattr(raw, "name", None)
    if name is not None:
        return str(name)
    return str(raw)


def dc_12v_state(device: UPSFlowRiver2) -> bool | None:
    """Return the native 12V DC port state without conflating missing with OFF."""
    raw = getattr(device, "dc_12v_port", None)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)) and raw in (0, 1):
        return bool(raw)
    raw_value = getattr(raw, "value", None)
    if isinstance(raw_value, bool):
        return raw_value
    if isinstance(raw_value, (int, float)) and raw_value in (0, 1):
        return bool(raw_value)
    return None


def telemetry_device(state: DeviceState, stale_seconds: int) -> dict[str, Any]:
    d = state.device
    battery = float(value(d, "battery_level", 0))
    dc_12v_on = dc_12v_state(d)
    ac_w = float(value(d, "ac_input_power", 0))
    ac_v = float(value(d, "ac_input_voltage", 0))
    ac_out_w = float(value(d, "ac_output_power", 0))
    dc_w = float(value(d, "dc_port_input_power", 0))
    dc_mode = dc_mode_label(getattr(d, "dc_mode", None))
    total_in = float(value(d, "input_power", 0))
    dc12_w = float(value(d, "dc12v_output_power", 0))
    usba_w = float(value(d, "usba_output_power", 0))
    usbc_w = float(value(d, "usbc_output_power", 0))
    usb_w = usba_w + usbc_w
    output = float(value(d, "output_power", 0))
    net = total_in - output
    age = None if state.last_update == 0 else max(0.0, time.monotonic() - state.last_update)
    threshold = float(CONFIG.get("ac_present_voltage", 80.0))
    stale = age is None or age > stale_seconds

    raw = {field: json_value(getattr(d, field, None)) for field in TELEMETRY_FIELDS}
    return {
        "connected": bool(d is not None and d.is_connected),
        "name": json_value(getattr(d, "name", None)),
        "serial_number": json_value(getattr(d, "serial_number", None)),
        "address": json_value(getattr(d, "address", state.address)),
        "recovering": state.recovering,
        "recovery_attempts": state.recovery_attempts,
        "battery_percent": battery,
        "ac_present": ac_v >= threshold,
        "ac_voltage": ac_v,
        "ac_watts": ac_w,
        "ac_output_watts": ac_out_w,
        "dc_in_watts": dc_w,
        "dc_state": dc_mode,
        "dc_12v_port_on": dc_12v_on,
        "dc_enabled": dc_12v_on,
        "ac_enabled": power_state(d, "ac"),
        "reserve_enabled": power_state(d, "reserve"),
        "total_input_watts": total_in,
        "dc12v_output_watts": dc12_w,
        "usba_output_watts": usba_w,
        "usbc_output_watts": usbc_w,
        "usb_output_watts": usb_w,
        "output_watts": output,
        "net_watts": net,
        "telemetry_age_seconds": age,
        "stale": stale,
        "error": state.last_error,
        "raw_telemetry": raw,
    }


def find_device(states: list[DeviceState], key: str) -> DeviceState | None:
    return next((state for state in states if state.key == key), None)


async def control_dc_port(
    states: list[DeviceState], key: str, enabled: bool
) -> dict[str, Any]:
    state = find_device(states, key)
    if state is None:
        raise KeyError(f"device not configured: {key}")
    if state.device is None or not state.device.is_connected:
        raise ConnectionError(f"{key} is not connected")
    return await execute_power(state, "dc", "ON" if enabled else "OFF")


async def apply_control(
    states: list[DeviceState], key: str, control: str, value: Any
) -> dict[str, Any]:
    state = find_device(states, key)
    if state is None:
        raise KeyError(f"device not configured: {key}")
    if state.device is None or not state.device.is_connected:
        raise ConnectionError(f"{key} is not connected")

    controls = {
        "ac": ("enable_ac_ports", bool),
        "dc": ("enable_dc_12v_port", bool),
        "xboost": ("enable_ac_xboost", bool),
        "ac_always_on": ("enable_ac_always_on", bool),
        "energy_backup": ("enable_energy_backup", bool),
        "backup_reserve": ("set_energy_backup_battery_level", float),
        "charge_min": ("set_battery_charge_limit_min", float),
        "charge_max": ("set_battery_charge_limit_max", float),
        "dc_amps": ("set_dc_charging_amps_max", float),
        "dc_mode": ("set_dc_mode", str),
        "ac_charge_watts": ("set_ac_charging_speed", float),
    }
    spec = controls.get(control)
    if spec is None:
        raise ValueError(f"unsupported control: {control}")
    method_name, value_type = spec

    if value_type is bool:
        if not isinstance(value, bool):
            raise ValueError(f"{control} requires a boolean value")
        converted = value
    elif value_type is float:
        if isinstance(value, bool):
            raise ValueError(f"{control} requires a numeric value")
        try:
            converted = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{control} requires a numeric value") from exc
    else:
        converted = str(value).upper()
        if control == "dc_mode" and converted not in {"AUTO", "SOLAR", "CAR"}:
            raise ValueError("dc_mode must be AUTO, SOLAR, or CAR")

    if control == "dc_mode":
        converted = river2.DCMode[converted]

    if control in {"ac", "dc", "energy_backup"}:
        subsystem = "reserve" if control == "energy_backup" else control
        return await execute_power(state, subsystem, "ON" if converted else "OFF")
    result = await getattr(state.device, method_name)(converted)
    if result is False:
        raise ValueError(f"{control} rejected by device constraints")
    return {
        "status": "ok",
        "device": key,
        "control": control,
        "requested": converted.name if isinstance(converted, river2.DCMode) else converted,
    }


async def reset_dc_port(
    states: list[DeviceState], key: str, delay_seconds: float = 5.0
) -> dict[str, Any]:
    """Reset DC: verify current state, force OFF, verify, wait, then force ON and verify."""
    state = find_device(states, key)
    if state is None:
        raise KeyError(f"device not configured: {key}")
    return await execute_power(state, "dc", "CYCLE", delay_seconds)


def telemetry_snapshot(
    states: list[DeviceState], stale_seconds: int, poll_seconds: int
) -> dict[str, Any]:
    return {
        "service": "UPSflow",
        "read_only": False,
        "poll_seconds": poll_seconds,
        "stale_seconds": stale_seconds,
        "devices": {state.key: telemetry_device(state, stale_seconds) for state in states},
    }


DASHBOARD_HTML = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>UPSflow</title>
<style>
body{font-family:Segoe UI,Arial,sans-serif;margin:0;background:#f3f4f6;color:#17202a}main{max-width:1100px;margin:0 auto;padding:24px}
h1{margin:0 0 4px}.sub{color:#667085;margin-bottom:16px}nav{display:flex;gap:8px;margin-bottom:20px}
nav a{padding:8px 12px;border:1px solid #cfd5dc;border-radius:7px;background:white;color:#344054;text-decoration:none;font-weight:600}nav a.active{background:#344054;color:white}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:16px}.card{background:white;border:1px solid #d9dee5;border-radius:10px;padding:18px;box-shadow:0 1px 2px #0001}
h2{margin:0 0 14px}.row{display:flex;justify-content:space-between;gap:16px;border-top:1px solid #eee;padding:8px 0}.label{color:#667085}.value{font-variant-numeric:tabular-nums;text-align:right;overflow-wrap:anywhere}
.error{color:#b42318}.ok{color:#067647}.stale{color:#b54708}.positive{color:#067647}.negative{color:#b42318}
details{margin-top:14px;border-top:1px solid #eee;padding-top:10px}summary{cursor:pointer;color:#344054;font-weight:600}.raw{margin-top:8px}.raw .row{font-size:13px}
footer{margin-top:18px;color:#667085;font-size:13px}
</style></head><body><main>
<h1>UPSflow</h1><div class="sub">EcoFlow River 2 telemetry and local monitoring</div>
<nav><a class="active" href="/">Monitor</a><a href="/controls">Controls / Test</a><a href="/history">History</a></nav>
<div id="grid" class="grid"></div><footer id="status">Loading…</footer>
</main><script>
const esc=s=>String(s??"—");
const rawLabels={battery_level:"Battery level",input_power:"Total input power",output_power:"Total output power",cell_temperature:"Cell temperature",ac_input_power:"AC input power",ac_output_power:"AC output power",ac_input_voltage:"AC input voltage",ac_input_current:"AC input current",ac_ports:"AC ports",ac_xboost:"AC X-Boost",ac_charging_speed:"AC charging speed",ac_charging_power_min:"AC charging power min",ac_charging_power_max:"AC charging power max",dc_port_input_power:"DC input power",solar_input_power:"Solar input power",car_input_power:"Car input power",dc_mode:"DC mode",dc_12v_port:"12V DC port",dc12v_output_power:"12V output power",dc_charging_max_amps:"DC charging max amps",dc_charging_current_max:"DC charging current max",usbc_output_power:"USB-C output power",usba_output_power:"USB-A output power",energy_backup:"Energy backup",energy_backup_battery_level:"Energy backup battery level",battery_charge_limit_min:"Battery charge limit min",battery_charge_limit_max:"Battery charge limit max",remaining_time_charging:"Remaining charging time (min)",remaining_time_discharging:"Remaining discharging time (min)"};
function rawValue(name,v){if(v==null)return"—";if(typeof v==="number"){if(name==="dc_mode"){const modes={0:"AUTO",1:"SOLAR",2:"CAR"};return modes[v]??String(v)}if(name.includes("temperature")||name.includes("voltage")||name.includes("current")||name.includes("amps"))return v.toFixed(2);if(name.includes("power"))return Math.round(v)+" W";if(name==="battery_level")return Number(v).toFixed(1)+"%";return String(v)}if(typeof v==="object")return JSON.stringify(v);return String(v)}
function rawRows(d){return Object.entries(d.raw_telemetry||{}).map(([n,v])=>'<div class="row"><span class="label">'+esc(rawLabels[n]||n)+'</span><span class="value">'+esc(rawValue(n,v))+'</span></div>').join("")}
function formatRemainingTime(remainingMinutes){
 const totalMinutes=Math.max(0,Math.round(Number(remainingMinutes)));
 const hours=Math.floor(totalMinutes/60);
 const minutes=totalMinutes%60;
 return String(hours).padStart(2,"0")+":"+String(minutes).padStart(2,"0");
}
function remainingTimeRow(d,net){
 const raw=d.raw_telemetry||{};
 const charging=Number(raw.remaining_time_charging);
 const discharging=Number(raw.remaining_time_discharging);
 // River 2 reports 5999 as the upper/sentinel value when a charge estimate is unavailable.
 const validTime=v=>Number.isFinite(v)&&v>0&&v<5999;
 if(net>0 && validTime(charging))
   return '<div class="row"><span class="label">Time to charge</span><span class="value positive">+'+formatRemainingTime(charging)+'</span></div>';
 if(net<0 && validTime(discharging))
   return '<div class="row"><span class="label">Time to discharge</span><span class="value negative">-'+formatRemainingTime(discharging)+'</span></div>';
 return '<div class="row"><span class="label">Time remaining</span><span class="value">—</span></div>';
}
function card(key,d){
 const connected=d.recovering?'<span class="stale">Reconnecting</span>':d.connected?'<span class="ok">Connected</span>':d.recovery_attempts?'<span class="stale">Disconnected · retrying</span>':'<span>Disconnected</span>',ac=d.ac_present?'<span class="ok">YES</span>':'<span>NO</span>',net=Number(d.net_watts||0),nc=net>=0?"positive":"negative";
 const err=d.error?'<div class="row"><span class="label">Error</span><span class="value error">'+esc(d.error)+'</span></div>':"";
 return '<section class="card"><h2>'+esc(key).toUpperCase()+'</h2>'+
 '<div class="row"><span class="label">BLE</span><span class="value">'+connected+'</span></div>'+
 '<div class="row"><span class="label">Battery</span><span class="value">'+Number(d.battery_percent||0).toFixed(1)+'%</span></div>'+
 '<div class="row"><span class="label">AC input</span><span class="value">'+ac+'</span></div>'+
 '<div class="row"><span class="label">AC In</span><span class="value">'+Math.round(d.ac_watts||0)+' W</span></div>'+
 '<div class="row"><span class="label">DC In</span><span class="value">'+Math.round(d.dc_in_watts||0)+' W</span></div>'+
 '<div class="row"><span class="label">DC State</span><span class="value">'+esc(d.dc_state)+'</span></div>'+
 '<div class="row"><span class="label">Total Input</span><span class="value">'+Math.round(d.total_input_watts||0)+' W</span></div>'+
 '<div class="row"><span class="label">12V out</span><span class="value">'+Math.round(d.dc12v_output_watts||0)+' W</span></div>'+
 '<div class="row"><span class="label">USB out</span><span class="value">'+Math.round(d.usb_output_watts||0)+' W</span></div>'+
 '<div class="row"><span class="label">Total Output</span><span class="value">'+Math.round(d.output_watts||0)+' W</span></div>'+
 '<div class="row"><span class="label">Net power</span><span class="value '+nc+'">'+(net>=0?"+":"")+Math.round(net)+' W</span></div>'+
 remainingTimeRow(d,net)+err+
 '<details><summary>Show more</summary><div class="raw">'+
 '<div class="row"><span class="label">Name</span><span class="value">'+esc(d.name)+'</span></div>'+
 '<div class="row"><span class="label">Serial number</span><span class="value">'+esc(d.serial_number)+'</span></div>'+
 '<div class="row"><span class="label">BLE address</span><span class="value">'+esc(d.address)+'</span></div>'+
 '<div class="row"><span class="label">Derived AC voltage</span><span class="value">'+Number(d.ac_voltage||0).toFixed(1)+' V</span></div>'+
 '<div class="row"><span class="label">Derived AC input present</span><span class="value">'+ac+'</span></div>'+
 '<div class="row"><span class="label">Derived AC output</span><span class="value">'+Math.round(d.ac_output_watts||0)+' W</span></div>'+
 '<div class="row"><span class="label">Derived DC state</span><span class="value">'+esc(d.dc_12v_port_on==null?"UNKNOWN":d.dc_12v_port_on?"ON":"OFF")+'</span></div>'+
 '<div class="row"><span class="label">Telemetry age</span><span class="value">'+esc(d.telemetry_age_seconds==null?"Never":Number(d.telemetry_age_seconds).toFixed(1)+" s")+'</span></div>'+
 '<div class="row"><span class="label">Stale</span><span class="value">'+(d.stale?"YES":"NO")+'</span></div>'+rawRows(d)+'</div></details></section>';
}
let __upsflowRefreshBusy=false;\nasync function refresh(){if(__upsflowRefreshBusy)return;__upsflowRefreshBusy=true;try{const r=await fetch("/v1/telemetry",{cache:"no-store"});if(!r.ok)throw new Error("HTTP "+r.status);const p=await r.json();const grid=document.getElementById("grid");const open=[...grid.querySelectorAll("details")].map(d=>d.open);grid.innerHTML=Object.entries(p.devices||{}).map(([k,d])=>card(k,d)).join("");grid.querySelectorAll("details").forEach((d,i)=>{if(open[i])d.open=true});const s=Number(p.poll_seconds)>0?Number(p.poll_seconds):2;document.getElementById("status").textContent="Updated "+new Date().toLocaleTimeString()+" · Monitor · Refresh "+s+"s";window.__upsflowPollMs=s*1000}catch(e){document.getElementById("status").textContent="Telemetry unavailable: "+e;window.__upsflowPollMs=window.__upsflowPollMs||2000}finally{__upsflowRefreshBusy=false;setTimeout(refresh,window.__upsflowPollMs||2000)}}refresh();
</script></body></html>"""

CONTROLS_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>UPSflow Controls</title>
<style>
body{font-family:Segoe UI,Arial,sans-serif;margin:0;background:#f3f4f6;color:#17202a}main{max-width:900px;margin:0 auto;padding:24px}
h1{margin:0 0 4px}.sub{color:#667085;margin-bottom:16px}nav{display:flex;gap:8px;margin-bottom:20px}
nav a{padding:8px 12px;border:1px solid #cfd5dc;border-radius:7px;background:white;color:#344054;text-decoration:none;font-weight:600}nav a.active{background:#344054;color:white}
.card{background:white;border:1px solid #d9dee5;border-radius:10px;padding:18px;margin-bottom:16px;box-shadow:0 1px 2px #0001}
.control{border-top:1px solid #eee;padding:14px 0}.control:first-child{border-top:0;padding-top:0}
.control h3{margin:0 0 6px}.control p{margin:0 0 10px;color:#667085;font-size:13px}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.state{margin-left:auto;color:#667085;font-size:13px}
button,input,select{font:inherit}button{padding:9px 13px;font-weight:600;cursor:pointer}button:disabled{cursor:wait;opacity:.65}
input,select{padding:8px;border:1px solid #cfd5dc;border-radius:6px}.note{color:#667085;font-size:13px;margin-top:8px}
#status{color:#667085;font-size:13px}.error{color:#b42318}.ok{color:#067647}
#efficiency-settings form{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin:12px 0}
#efficiency-settings input[type=number]{width:6em}
#efficiency-settings small{flex-basis:100%}
</style></head><body><main><h1>UPSflow</h1><div class="sub">EcoFlow River 2 controls</div>
<nav><a href="/">Monitor</a><a class="active" href="/controls">Controls</a><a href="/history">History</a></nav><div id="devices"></div><div id="tuning-status" role="status"></div><div id="status">Loading…</div>
<section><h2>Local Windows shutdown</h2><p id="shutdown-status" role="status">Loading…</p>
<form id="shutdown-form">
<label><input type="checkbox" name="enabled"> Automatic shutdown</label>
<label>Device <select name="device"></select></label>
<label>Battery threshold (%) <input name="threshold_percent" type="number" min="1" max="95" required></label>
<label>Confirmation (seconds) <input name="persistence_seconds" type="number" min="10" max="3600" required></label>
<label>Countdown (seconds) <input name="countdown_seconds" type="number" min="10" max="3600" required></label>
<label><input type="checkbox" name="dry_run"> Dry run (no shutdown)</label>
<button type="submit" disabled>Save shutdown settings</button>
</form><p id="shutdown-save" role="status"></p><p>Requires utility AC failure and fresh telemetry. Edit on the Windows host via localhost; remote views are read-only.</p></section>
<section id="efficiency-correction" aria-label="Efficiency correction">
<h2>Efficiency correction</h2>
<p>Subtract a percentage of DC input from reported net power whenever DC input is active and the AC inverter is enabled.</p>
<div id="efficiency-settings"></div>
<p id="efficiency-status" role="status"></p>
</section>
<script>
const esc = (s) => String(s == null ? "—" : s);
const efficiencySettings = document.getElementById("efficiency-settings");
const efficiencyStatus = document.getElementById("efficiency-status");

function showEfficiency(data, updatedForm) {
  for (const [key, item] of Object.entries(data.devices)) {
    let form = document.getElementById("efficiency-" + key);
    if (!form) {
      form = document.createElement("form");
      form.id = "efficiency-" + key;
      form.innerHTML = '<strong></strong> <label>DC input loss (%) <input name="percent" type="number" min="0" max="100" step="0.01" required></label>'
        + '<label><input name="auto" type="checkbox"> Monthly Ollama calibration</label>'
        + '<button type="submit">Save</button><button type="button" name="calibrate">Calibrate now</button>'
        + '<small></small>';
      form.querySelector("strong").textContent = key === "server" ? "Server" : "Network";
      form.addEventListener("input", () => {
        form.dataset.dirty = "true";
        form.elements.calibrate.disabled = true;
      });
      form.onsubmit = event => {
        event.preventDefault();
        updateEfficiency(form, {device:key, action:"save", correction_percent:form.elements.percent.valueAsNumber,
          auto:form.elements.auto.checked});
      };
      form.elements.calibrate.onclick = () => updateEfficiency(form, {device:key, action:"calibrate"});
      efficiencySettings.append(form);
    }
    if (form.dataset.busy) continue;
    if (!form.dataset.dirty && (form === updatedForm || !form.contains(document.activeElement))) {
      form.elements.percent.value = item.correction_percent ?? "";
      form.elements.auto.checked = item.auto;
    }
    form.elements.auto.disabled = !data.ollama_model && !item.auto;
    form.elements.calibrate.disabled = !data.ollama_model || item.calibrating || !!form.dataset.dirty;
    form.querySelector("small").textContent = item.calibrating ? "Calibrating…" :
      [item.legacy_loss_watts ? `Previous ${item.legacy_loss_watts} W correction is active until you save or calibrate a percentage.` : "",
        item.reason || (data.ollama_model ? "" : "Enable long-term history and configure Ollama for calibration.")]
        .filter(Boolean).join(" ");
  }
}

async function updateEfficiency(form, payload) {
  const controls = [...form.elements];
  const disabled = controls.map(control => control.disabled);
  controls.forEach(control => { control.disabled = true; });
  form.dataset.busy = "true";
  efficiencyStatus.textContent = payload.action === "calibrate" ? "Calibrating with Ollama…" : "Saving…";
  let result;
  try {
    const response = await fetch("/v1/efficiency", {
      method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(payload)
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || "Request failed");
    result = data;
    delete form.dataset.dirty;
    efficiencyStatus.textContent = payload.action === "save" ? "Correction saved." : "Calibration finished. See the device result.";
  } catch (error) {
    efficiencyStatus.textContent = error.message;
  } finally {
    delete form.dataset.busy;
    controls.forEach((control, index) => { control.disabled = disabled[index]; });
  }
  if (result) {
    showEfficiency(result, form);
    loadEfficiency();
  }
}

let efficiencyRequestInProgress = false;
async function loadEfficiency() {
  if (efficiencyRequestInProgress || efficiencySettings.querySelector("[data-busy]")) return;
  efficiencyRequestInProgress = true;
  try {
    const response = await fetch("/v1/efficiency", {cache:"no-store"});
    if (!response.ok) throw new Error("HTTP " + response.status);
    const result = await response.json();
    if (!efficiencySettings.querySelector("[data-busy]")) showEfficiency(result);
  } catch (error) {
    efficiencyStatus.textContent = "Efficiency settings unavailable. " + error.message;
  } finally {
    efficiencyRequestInProgress = false;
  }
}


const controls = [
  ["ac","AC output","Turn the AC inverter/output on or off.","toggle"],
  ["dc","12V DC output","Turn the 12V DC output on or off.","toggle"],
  ["xboost","X-Boost","Enable or disable AC X-Boost.","toggle"],
  ["ac_always_on","AC always-on","Set the AC output always-on mode.","toggle"],
  ["energy_backup","Energy backup","Enable or disable Energy Backup mode.","toggle"],
  ["backup_reserve","Energy Backup reserve","Set the Energy Backup battery reserve percentage.","number"],
  ["charge_min","Minimum discharge limit","Set the minimum battery discharge limit percentage (0–30%).","number"],
  ["charge_max","Maximum charge limit","Set the maximum battery charge limit percentage.","number"],
  ["dc_amps","DC charging max amps","Set the maximum DC charging current (0–8 A).","number"],
  ["dc_mode","DC mode","Select AUTO, SOLAR, or CAR charging mode.","mode"],
  ["ac_charge_watts","AC charging power","Set AC charging power (100–940 W).","number"]
];

function raw(d, name) {
  return d && d.raw_telemetry ? d.raw_telemetry[name] : null;
}

function currentValue(d, control) {
  if (control === "ac") return raw(d, "ac_ports");
  if (control === "dc") return d.dc_12v_port_on;
  if (control === "xboost") return raw(d, "ac_xboost");
  if (control === "ac_always_on") return null;
  if (control === "energy_backup") return raw(d, "energy_backup");
  if (control === "backup_reserve") return raw(d, "energy_backup_battery_level");
  if (control === "charge_min") return raw(d, "battery_charge_limit_min");
  if (control === "charge_max") return raw(d, "battery_charge_limit_max");
  if (control === "dc_amps") return raw(d, "dc_charging_max_amps");
  if (control === "dc_mode") return raw(d, "dc_mode") || d.dc_state;
  if (control === "ac_charge_watts") return raw(d, "ac_charging_speed");
  return null;
}

function displayCurrent(value, control) {
  if (value == null || value === "") return "—";
  if (typeof value === "boolean") return value ? "ON" : "OFF";
  if (control === "dc_amps") return Number(value).toFixed(1) + " A";
  if (control === "ac_charge_watts") return Math.round(Number(value)) + " W";
  if (control === "backup_reserve" || control === "charge_min" || control === "charge_max") return Number(value).toFixed(0) + "%";
  return esc(value);
}

function makeControl(key, d, control, name, desc, type) {
  const wrap = document.createElement("div");
  wrap.className = "control";

  const h3 = document.createElement("h3");
  h3.textContent = name;
  wrap.appendChild(h3);

  const p = document.createElement("p");
  p.textContent = desc;
  wrap.appendChild(p);

  const row = document.createElement("div");
  row.className = "row";

  if (type === "toggle") {
    const on = document.createElement("button");
    on.textContent = "ON";
    on.onclick = () => setControl(key, control, true);
    const off = document.createElement("button");
    off.textContent = "OFF";
    off.onclick = () => setControl(key, control, false);
    row.append(on, off);
    if (["ac","dc","energy_backup"].includes(control)) {
      const cycle = document.createElement("button");
      cycle.textContent = "CYCLE";
      cycle.onclick = () => setControl(key, control, "CYCLE");
      row.appendChild(cycle);
    }
  } else if (type === "mode") {
    const select = document.createElement("select");
    ["AUTO","SOLAR","CAR"].forEach((mode) => {
      const option = document.createElement("option");
      option.value = mode;
      option.textContent = mode;
      select.appendChild(option);
    });
    const current = String(currentValue(d, control) || "AUTO").toUpperCase();
    if (["AUTO","SOLAR","CAR"].includes(current)) select.value = current;
    const set = document.createElement("button");
    set.textContent = "Set";
    set.onclick = () => setControl(key, control, select.value);
    row.append(select, set);
  } else {
    const input = document.createElement("input");
    input.type = "number";
    input.id = "input-" + control + "-" + key;
    if (control === "charge_min") { input.min = "0"; input.max = "30"; }
    else if (control === "dc_amps") { input.min = "0"; input.max = "8"; input.step = "0.5"; }
    else if (control === "ac_charge_watts") { input.min = "100"; input.max = "940"; input.step = "1"; }
    else { input.min = "0"; input.max = "100"; input.step = "1"; }
    const current = currentValue(d, control);
    if (current != null && current !== "") input.value = current;

    const unit = document.createElement("span");
    unit.textContent = control === "dc_amps" ? "A" : control === "ac_charge_watts" ? "W" : "%";

    const set = document.createElement("button");
    set.textContent = "Set";
    set.onclick = () => setControl(key, control, input.value);
    row.append(input, unit, set);
  }

  const state = document.createElement("span");
  state.className = "state";
  state.dataset.control = control;
  state.textContent = control === "ac_always_on"
    ? "Current: Not reported by River 2"
    : "Current: " + displayCurrent(currentValue(d, control), control);
  row.appendChild(state);
  wrap.appendChild(row);
  return wrap;
}

function makeTuningControl(key) {
  const wrap = document.createElement("div");
  wrap.className = "control";
  wrap.dataset.tuningDevice = key;
  wrap.innerHTML = `<h3>Reserve setpoint tuning</h3>
    <p>Auto applies monthly changes. Review shows a recommendation for you to apply manually.
    Off pauses tuning. <a href="#efficiency-correction">Power efficiency calibration</a></p>
    <form class="row">
      <label>Mode <select name="mode">
        <option value="off">Off</option>
        <option value="recommend">Review</option>
        <option value="auto">Auto</option>
      </select></label>
      <label>Min % <input name="minimum" type="number" min="0" max="100"></label>
      <label>Max % <input name="maximum" type="number" min="0" max="100"></label>
      <button type="submit">Save</button>
    </form>
    <div class="row"><button type="button" data-run-tuning>Run tuning now</button>
      <span class="note">Uses saved settings. With limited history, shows a recommendation for manual application.</span></div>
    <div class="note" data-tuning-detail></div>`;
  const form = wrap.querySelector("form");
  const status = document.getElementById("tuning-status");
  form.querySelector("button").disabled = true;
  form.oninput = () => { form.dataset.dirty = "true"; };
  form.onsubmit = async (event) => {
    event.preventDefault();
    const button = form.querySelector("button");
    button.disabled = true;
    form.dataset.saving = "true";
    status.textContent = "Saving " + key.toUpperCase() + " tuning…";
    try {
      const response = await fetch("/v1/reserve-tuning", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
          device: key, mode: form.elements.mode.value,
          min_percent: form.elements.minimum.valueAsNumber,
          max_percent: form.elements.maximum.valueAsNumber,
        }),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail);
      delete form.dataset.dirty;
      showTuning(wrap, result);
      status.textContent = key.toUpperCase() + " tuning saved.";
    } catch (error) {
      status.textContent = "Could not save tuning: " + error.message;
    } finally {
      delete form.dataset.saving;
      button.disabled = false;
    }
  };
  const run = wrap.querySelector("[data-run-tuning]");
  run.onclick = async () => {
    run.disabled = true;
    status.textContent = "Running " + key.toUpperCase() + " tuning…";
    try {
      const response = await fetch("/v1/reserve-tuning/run", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({device: key}),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || "HTTP " + response.status);
      showTuning(wrap, result);
      const decision = result.devices[key].latest;
      status.textContent = key.toUpperCase() + " tuning: " + decision.outcome
        + " (" + decision.current + "% → " + decision.proposed + "%). " + decision.reason;
    } catch (error) {
      status.textContent = "Could not run tuning: " + error.message;
    } finally {
      run.disabled = false;
    }
  };
  return wrap;
}

function showTuning(wrap, settings) {
  const form = wrap.querySelector("form");
  const item = settings.devices[wrap.dataset.tuningDevice];
  if (!item) return;
  if (!form.dataset.dirty && !form.contains(document.activeElement)) {
    form.elements.mode.value = item.mode;
    form.elements.minimum.value = item.min_percent ?? "";
    form.elements.maximum.value = item.max_percent;
  }
  form.querySelector("button").disabled = !settings.enabled;
  wrap.querySelector("[data-run-tuning]").disabled = !settings.enabled || item.mode === "off" || item.running;
  const labels = {off: "Off", recommend: "Review", auto: "Auto"};
  const decision = item.latest;
  let detail = settings.enabled ? "Long-term logging enabled · Current: " + labels[item.mode]
    : "Long-term logging is disabled. Enable it in config.json to use tuning.";
  if (settings.enabled) detail += settings.ollama_model
    ? " · Ollama (" + settings.ollama_model + "), with rules fallback" : " · Rules";
  if (decision) {
    const outcomes = {recommended: "Recommended", applied: "Applied", unchanged: "Unchanged",
      attempted: "Attempted", unconfirmed: "Unconfirmed"};
    detail += " · " + decision.month.slice(0, 7) + " " + outcomes[decision.outcome]
      + " (" + decision.current + "% → " + decision.proposed + "%). " + decision.reason;
  }
  wrap.querySelector("[data-tuning-detail]").textContent = detail;
}

async function loadTuning() {
  try {
    const response = await fetch("/v1/reserve-tuning", {cache: "no-store"});
    if (!response.ok) throw new Error("HTTP " + response.status);
    const settings = await response.json();
    document.querySelectorAll("[data-tuning-device]").forEach((wrap) => {
      if (!wrap.querySelector("form").dataset.saving) showTuning(wrap, settings);
    });
  } catch (error) {
    document.getElementById("tuning-status").textContent = "Tuning status unavailable: " + error.message;
  }
}

function render(devices) {
  const root = document.getElementById("devices");
  root.innerHTML = "";
  Object.entries(devices || {}).forEach(([key, d]) => {
    const card = document.createElement("section");
    card.className = "card";

    const h2 = document.createElement("h2");
    h2.textContent = key.toUpperCase();
    card.appendChild(h2);

    controls.forEach(([control,name,desc,type]) => {
      card.appendChild(makeControl(key, d, control, name, desc, type));
    });

    const note = document.createElement("div");
    note.className = "note";
    note.textContent = "Controls are sent directly to the River 2 over the existing authenticated BLE connection.";
    card.appendChild(note);
    card.appendChild(makeTuningControl(key));
    root.appendChild(card);
  });
}

function refreshCurrentStates(devices) {
  Object.entries(devices || {}).forEach(([key, d]) => {
    const card = [...document.querySelectorAll(".card")].find((node) =>
      node.querySelector("h2")?.textContent === key.toUpperCase()
    );
    if (!card) return;

    card.querySelectorAll(".state[data-control]").forEach((state) => {
      const control = state.dataset.control;
      if (control === "ac_always_on") {
        state.textContent = "Current: Not reported by River 2";
        return;
      }
      state.textContent = "Current: " + displayCurrent(currentValue(d, control), control);
    });

    card.querySelectorAll("input[id^='input-']").forEach((input) => {
      if (document.activeElement === input) return;
      const match = input.id.match(/^input-(.+)-(.+)$/);
      if (!match) return;
      const control = match[1];
      const value = currentValue(d, control);
      if (value != null && value !== "") input.value = value;
    });

    const select = card.querySelector(".control > .row > select");
    if (select && document.activeElement !== select) {
      const value = String(currentValue(d, "dc_mode") || "").toUpperCase();
      if (["AUTO", "SOLAR", "CAR"].includes(value)) select.value = value;
    }
  });
}

async function load() {
  const status = document.getElementById("status");
  status.textContent = "Loading telemetry…";
  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 5000);
    const response = await fetch("/v1/telemetry", {cache:"no-store", signal:controller.signal});
    clearTimeout(timer);
    if (!response.ok) throw new Error("HTTP " + response.status);
    const payload = await response.json();
    if (!document.querySelector(".card")) render(payload.devices);
    else refreshCurrentStates(payload.devices);
    await loadTuning();
    status.textContent = "Telemetry loaded " + new Date().toLocaleTimeString();
  } catch (error) {
    status.className = "error";
    status.textContent = "Telemetry unavailable: " + (error && error.message ? error.message : error);
  }
}

async function postControl(key, control, value) {
  const verified = ["ac","dc","energy_backup"].includes(control);
  const body = verified
    ? {subsystem:control === "energy_backup" ? "reserve" : control, action:value === "CYCLE" ? "CYCLE" : value ? "ON" : "OFF"}
    : {control:control,value:value};
  const response = await fetch("/v1/devices/" + encodeURIComponent(key) + (verified ? "/power" : "/control"), {
    method:"POST",
    headers:{"Content-Type":"application/json","Accept":"application/json"},
    body:JSON.stringify(body)
  });
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.detail || ("HTTP " + response.status));
  return payload;
}

async function setControl(key, control, value) {
  const status = document.getElementById("status");
  status.className = "";
  status.textContent = "Sending " + control + " to " + key.toUpperCase() + "…";
  try {
    const result = await postControl(key, control, value);
    status.className = "ok";
    status.textContent = result.verified ? control + " " + (value === "CYCLE" ? "cycle verified; ON" : result.final_state ? "ON verified" : "OFF verified") : control + " command sent; waiting for telemetry…";
    setTimeout(load, 500);
  } catch (error) {
    status.className = "error";
    status.textContent = "Control failed: " + (error && error.message ? error.message : error);
  }
}

load();
setInterval(load, 2000);
loadEfficiency();
setInterval(loadEfficiency, 30000);
const shutdownForm = document.getElementById("shutdown-form");
const shutdownSave = document.getElementById("shutdown-save");
let shutdownDirty = false, shutdownBusy = false;
shutdownForm.addEventListener("input", () => { shutdownDirty = true; });
function renderShutdown(data) {
  const s = data.settings;
  document.getElementById("shutdown-status").textContent = data.status +
    " | Device: " + s.device + " | Threshold: " + s.threshold_percent + "%" +
    " | Dry run: " + (s.dry_run ? "Yes" : "No");
  if (!shutdownDirty) {
    const select = shutdownForm.elements.device;
    select.replaceChildren(...data.devices.map(key => new Option(key, key)));
    select.value = s.device;
    for (const key of ["enabled", "dry_run"]) shutdownForm.elements[key].checked = s[key];
    for (const key of ["threshold_percent", "persistence_seconds", "countdown_seconds"])
      shutdownForm.elements[key].value = s[key];
  }
  for (const control of shutdownForm.elements) control.disabled = !data.editable || shutdownBusy;
  if (!data.editable) shutdownSave.textContent = "Open this page on the Windows host using localhost to edit.";
}
async function loadShutdown() {
  if (shutdownBusy) return;
  try {
    const response = await fetch("/v1/windows-shutdown", {cache:"no-store"});
    if (!response.ok) throw new Error("Unavailable");
    const data = await response.json();
    if (!shutdownBusy) renderShutdown(data);
  } catch (error) { document.getElementById("shutdown-status").textContent = "Shutdown status unavailable"; }
}
shutdownForm.addEventListener("submit", async event => {
  event.preventDefault();
  if (shutdownBusy) return;
  const e = shutdownForm.elements;
  const payload = {enabled:e.enabled.checked, dry_run:e.dry_run.checked, device:e.device.value,
    threshold_percent:e.threshold_percent.valueAsNumber, persistence_seconds:e.persistence_seconds.valueAsNumber,
    countdown_seconds:e.countdown_seconds.valueAsNumber};
  if (payload.enabled && !payload.dry_run && !confirm("Enable actual Windows shutdown when the configured conditions are met?")) return;
  shutdownBusy = true;
  for (const control of e) control.disabled = true;
  try {
    const response = await fetch("/v1/windows-shutdown", {method:"POST",
      headers:{"Content-Type":"application/json", "X-UPSflow-Local":"1"}, body:JSON.stringify(payload)});
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || "Save failed");
    shutdownDirty = false;
    shutdownSave.textContent = "Saved. Settings take effect immediately.";
  } catch (error) { shutdownSave.textContent = error.message; }
  finally { shutdownBusy = false; await loadShutdown(); }
});
loadShutdown();
setInterval(loadShutdown, 2000);
</script></main></body></html>"""




async def http_response(
    writer: asyncio.StreamWriter,
    status: int,
    payload: dict[str, Any] | str,
    content_type: str = "application/json",
    filename: str | None = None,
) -> None:
    if isinstance(payload, str):
        body = payload.encode("utf-8")
    else:
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    reason = {200: "OK", 400: "Bad Request", 404: "Not Found", 405: "Method Not Allowed", 409: "Conflict", 500: "Internal Server Error"}.get(status, "Error")
    attachment = f'Content-Disposition: attachment; filename="{filename}"\r\n' if filename else ""
    headers = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: {content_type}; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"{attachment}"
        "Cache-Control: no-store\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    writer.write(headers + body)
    await writer.drain()
    writer.close()
    await writer.wait_closed()


async def handle_http_client(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    states: list[DeviceState],
    stale_seconds: int,
    poll_seconds: int,
    history: TelemetryHistory | None = None,
    tuning_panel=None,
    shutdown_controller=None,
) -> None:
    try:
        request_line = await asyncio.wait_for(reader.readline(), timeout=2.0)
        parts = request_line.decode("ascii", "ignore").strip().split()
        if len(parts) < 2:
            await http_response(writer, 405, {"status": "error", "detail": "invalid request"})
            return
        method = parts[0].upper()
        target, _, query_string = parts[1].partition("?")
        headers: dict[str, str] = {}
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=2.0)
            if not line or line in {b"\r\n", b"\n"}:
                break
            if b":" in line:
                name, value_text = line.decode("iso-8859-1").split(":", 1)
                headers[name.strip().lower()] = value_text.strip()

        if method == "GET" and target == "/health":
            await http_response(writer, 200, {"status": "ok", "service": "UPSflow"})
        elif method == "GET" and target == "/v1/telemetry":
            await http_response(writer, 200, telemetry_snapshot(states, stale_seconds, poll_seconds))
        elif method == "GET" and target == "/":
            await http_response(writer, 200, DASHBOARD_HTML, "text/html")
        elif method == "GET" and target == "/history":
            page = Path(__file__).with_name("history.html")
            await http_response(writer, 200, page.read_text(encoding="utf-8"), "text/html")
        elif method == "GET" and target in {"/v1/history", "/v1/history.csv"}:
            if history is None:
                await http_response(writer, 404, {"detail": "Telemetry archival is disabled."})
                return
            try:
                query = parse_qs(query_string, max_num_fields=8)
                export = target.endswith(".csv")
                if export:
                    result = await asyncio.to_thread(history.export_csv, query)
                else:
                    corrections = (tuning_panel.corrections() if tuning_panel
                                   and query.get("corrected") == ["1"] else None)
                    args = (query,) if corrections is None else (query, corrections)
                    result = await asyncio.to_thread(history.read, *args)
            except ValueError as exc:
                await http_response(writer, 400, {"detail": str(exc)})
            except (OSError, sqlite3.Error):
                LOG.exception("Could not read telemetry history")
                await http_response(writer, 500, {"detail": "Telemetry archive is unavailable."})
            else:
                if export:
                    await http_response(writer, 200, result, "text/csv", filename="upsflow-history.csv")
                else:
                    await http_response(writer, 200, result)
        elif target in {"/v1/reserve-tuning", "/v1/reserve-tuning/run", "/v1/efficiency"} and method in {"GET", "POST"} and tuning_panel:
            efficiency = target == "/v1/efficiency"
            try:
                if target == "/v1/reserve-tuning/run" and method != "POST":
                    await http_response(writer, 405, {"detail": "POST required"})
                    return
                if method == "POST":
                    if headers.get("content-type", "").split(";")[0].strip() != "application/json":
                        raise ValueError("Content-Type must be application/json")
                    length = int(headers.get("content-length", "0"))
                    if not 0 < length <= 1024:
                        raise ValueError("request body required (max 1024 bytes)")
                    payload = json.loads(await asyncio.wait_for(reader.readexactly(length), timeout=2))
                    if target == "/v1/reserve-tuning/run":
                        await tuning_panel.run_reserve(payload, stale_seconds)
                    elif efficiency:
                        await tuning_panel.update_efficiency(payload)
                    else:
                        await tuning_panel.save(payload)
                result = tuning_panel.efficiency_status() if efficiency else await tuning_panel.status()
                await http_response(writer, 200, result)
            except (ValueError, TypeError, KeyError) as exc:
                await http_response(writer, 400, {"detail": str(exc)})
            except (OSError, sqlite3.Error):
                LOG.exception("Could not access tuning settings")
                await http_response(writer, 500, {"detail": "Could not access tuning settings"})
        elif target == "/v1/windows-shutdown" and method in {"GET", "POST"} and shutdown_controller:
            peer = writer.get_extra_info("peername")
            editable = os.name == "nt" and local_write_allowed(peer, headers, require_origin=False)
            try:
                if method == "POST":
                    if not editable or not local_write_allowed(peer, headers):
                        await http_response(writer, 403, {"detail": "Shutdown settings can only be changed from localhost"})
                        return
                    if headers.get("content-type", "").split(";")[0].strip() != "application/json":
                        raise ValueError("Content-Type must be application/json")
                    length = int(headers.get("content-length", "0"))
                    if not 0 < length <= 1024:
                        raise ValueError("request body required (max 1024 bytes)")
                    payload = json.loads(await asyncio.wait_for(reader.readexactly(length), timeout=2))
                    if not isinstance(payload, dict) or set(payload) != set(shutdown_controller.settings):
                        raise ValueError("Complete shutdown settings required")
                    new_settings = shutdown_options({"windows_shutdown": payload})
                    if new_settings["device"] not in {state.key for state in states}:
                        raise ValueError("Select a configured device")
                    shutdown_controller.store.save(new_settings)
                    shutdown_controller.reconfigure(new_settings)
                await http_response(writer, 200, {"settings": shutdown_controller.settings,
                    "status": shutdown_controller.status, "countdown": shutdown_controller.countdown,
                    "devices": [state.key for state in states], "editable": editable})
            except (ValueError, TypeError, KeyError) as exc:
                await http_response(writer, 400, {"detail": str(exc)})
            except OSError:
                LOG.exception("Could not save shutdown settings")
                await http_response(writer, 500, {"detail": "Could not save shutdown settings"})
        elif method == "GET" and target == "/controls":
            await http_response(writer, 200, CONTROLS_HTML, "text/html")
        elif method == "POST" and target.startswith("/v1/devices/") and target.endswith("/power"):
            key = target[len("/v1/devices/"):-len("/power")].strip("/")
            try:
                length = int(headers.get("content-length", "0"))
                if not 0 < length <= 1024:
                    raise ValueError("request body required (max 1024 bytes)")
                body = await asyncio.wait_for(reader.readexactly(length), timeout=2)
                payload = json.loads(body)
                subsystem, action = payload["subsystem"], payload["action"]
                if not isinstance(subsystem, str) or not isinstance(action, str):
                    raise ValueError("subsystem and action must be strings")
            except (ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
                await http_response(writer, 400, {"status": "error", "detail": str(exc)})
                return
            try:
                async with CONTROL_LOCK:
                    state = find_device(states, key)
                    if state is None:
                        raise KeyError(f"device not configured: {key}")
                    result = await execute_power(state, subsystem, action)
                await http_response(writer, 200, result)
            except KeyError as exc:
                await http_response(writer, 404, {"status": "error", "detail": str(exc)})
            except (ConnectionError, ValueError, RuntimeError) as exc:
                await http_response(writer, 409, {"status": "error", "detail": str(exc)})
            except Exception as exc:
                LOG.exception("Power control failed for %s", key)
                await http_response(writer, 500, {"status": "error", "detail": str(exc)})
        elif method == "POST" and target.startswith("/v1/devices/") and target.endswith("/control"):
            key = target[len("/v1/devices/"):-len("/control")].strip("/")
            if not key:
                await http_response(writer, 400, {"status": "error", "detail": "device key required"})
                return
            try:
                content_length = int(headers.get("content-length", "0"))
            except ValueError:
                await http_response(writer, 400, {"status": "error", "detail": "invalid content-length"})
                return
            if content_length <= 0 or content_length > 2048:
                await http_response(writer, 400, {"status": "error", "detail": "request body required"})
                return
            body = await asyncio.wait_for(reader.readexactly(content_length), timeout=2.0)
            try:
                payload = json.loads(body.decode("utf-8"))
                control = str(payload["control"]).strip()
                value = payload.get("value")
                if not control:
                    raise ValueError
            except (ValueError, KeyError, TypeError, json.JSONDecodeError, UnicodeDecodeError):
                await http_response(writer, 400, {"status": "error", "detail": "JSON body must contain 'control' and optional 'value'"})
                return
            try:
                async with CONTROL_LOCK:
                    result = await apply_control(states, key, control, value)
                await http_response(writer, 200, result)
            except KeyError as exc:
                await http_response(writer, 404, {"status": "error", "detail": str(exc)})
            except (ConnectionError, ValueError) as exc:
                await http_response(writer, 409, {"status": "error", "detail": str(exc)})
            except Exception as exc:
                LOG.exception("Control %s failed for %s", control, key)
                await http_response(writer, 500, {"status": "error", "detail": f"{type(exc).__name__}: {exc}"})
        elif method == "POST" and target.startswith("/v1/devices/") and target.endswith("/dc/reset"):
            key = target[len("/v1/devices/"):-len("/dc/reset")].strip("/")
            if not key:
                await http_response(writer, 400, {"status": "error", "detail": "device key required"})
                return
            try:
                async with CONTROL_LOCK:
                    result = await reset_dc_port(states, key)
                await http_response(writer, 200, result)
            except KeyError as exc:
                await http_response(writer, 404, {"status": "error", "detail": str(exc)})
            except ConnectionError as exc:
                await http_response(writer, 409, {"status": "error", "detail": str(exc)})
            except ValueError as exc:
                await http_response(writer, 409, {"status": "error", "detail": str(exc)})
            except Exception as exc:
                LOG.exception("DC reset failed for %s", key)
                await http_response(writer, 500, {"status": "error", "detail": f"{type(exc).__name__}: {exc}"})
        elif method == "POST" and target.startswith("/v1/devices/") and target.endswith("/dc"):
            key = target[len("/v1/devices/"):-len("/dc")].strip("/")
            if not key:
                await http_response(writer, 400, {"status": "error", "detail": "device key required"})
                return
            try:
                content_length = int(headers.get("content-length", "0"))
            except ValueError:
                await http_response(writer, 400, {"status": "error", "detail": "invalid content-length"})
                return
            if content_length <= 0 or content_length > 1024:
                await http_response(writer, 400, {"status": "error", "detail": "request body required"})
                return
            body = await asyncio.wait_for(reader.readexactly(content_length), timeout=2.0)
            try:
                payload = json.loads(body.decode("utf-8"))
                enabled = payload["enabled"]
                if not isinstance(enabled, bool):
                    raise ValueError
            except (ValueError, KeyError, TypeError, json.JSONDecodeError, UnicodeDecodeError):
                await http_response(writer, 400, {"status": "error", "detail": "JSON body must contain boolean 'enabled'"})
                return
            try:
                async with CONTROL_LOCK:
                    result = await control_dc_port(states, key, enabled)
                await http_response(writer, 200, result)
            except KeyError as exc:
                await http_response(writer, 404, {"status": "error", "detail": str(exc)})
            except ConnectionError as exc:
                await http_response(writer, 409, {"status": "error", "detail": str(exc)})
            except Exception as exc:
                LOG.exception("DC control failed for %s", key)
                await http_response(writer, 500, {"status": "error", "detail": f"{type(exc).__name__}: {exc}"})
        elif method != "GET":
            await http_response(writer, 405, {"status": "error", "detail": "GET or POST required"})
        else:
            await http_response(writer, 404, {"status": "error", "detail": "not found"})
    except (asyncio.TimeoutError, ConnectionError, UnicodeError):
        try:
            await http_response(writer, 405, {"status": "error", "detail": "invalid request"})
        except Exception:
            writer.close()
    except Exception:
        writer.close()
    finally:
        if not writer.is_closing():
            writer.close()


async def archive_telemetry(
    history: TelemetryHistory, states: list[DeviceState], stale_seconds: int, poll_seconds: int
) -> None:
    while True:
        started = time.monotonic()
        try:
            timestamp_ms = time.time_ns() // 1_000_000
            snapshot = telemetry_snapshot(states, stale_seconds, poll_seconds)
            await asyncio.to_thread(history.append, timestamp_ms, snapshot)
        except (OSError, sqlite3.Error, ValueError):
            if not history.write_failed:
                LOG.exception("Could not archive UPSflow telemetry")
            history.write_failed = True
        else:
            history.write_failed = False
        await asyncio.sleep(max(0, history.interval - (time.monotonic() - started)))


def current_tuning_inputs(state, stale_seconds):
    live = telemetry_device(state, stale_seconds)
    if not live["connected"] or live["stale"] or not live["ac_present"]:
        return None
    try:
        enabled = checked_state(state, "reserve")
    except (ConnectionError, ValueError):
        return None
    raw = live["raw_telemetry"]
    reserve, limit = raw["energy_backup_battery_level"], raw["battery_charge_limit_max"]
    if enabled and number(reserve) and number(limit) and 0 <= reserve < limit <= 100:
        return reserve, limit
    return None


async def tune_reserve(archive, state, tuning, month, daily, stale_seconds, ollama, manual=False):
    options = tuning.get(state.key)
    inputs = current_tuning_inputs(state, stale_seconds)
    if options is None or inputs is None:
        return None
    mode, minimum, maximum = options
    reserve, limit = inputs
    prior = matching_days(daily, state.key, month, reserve, limit)
    provisional = manual and len(prior) < 14
    recent_exact = (recent_matching_days(daily, state.key, date.today(), reserve, limit)
                    if provisional else prior)
    recent_at_limit = (recent_eligible_days_at_limit(daily, state.key, date.today(), limit)
                       if provisional else prior)
    historical_settings = provisional and len(recent_exact) < 3 and len(recent_at_limit) >= 3
    rows = recent_at_limit if historical_settings else recent_exact
    signals = (f"charge ceiling {limit}%; signals: "
               f"{sum(row['tuning_signal'] == 'below_target' for row in rows)} below target, "
               f"{sum(row['tuning_signal'] == 'early_full' for row in rows)} early full, "
               f"{sum(row['tuning_signal'] == 'on_target' for row in rows)} on target. ")
    if provisional:
        start = date.today() - timedelta(days=30)
        recent = [row for row in daily if row["device"] == state.key
                  and start.isoformat() <= row["date"] < date.today().isoformat()]
        exclusions = Counter(reason.strip() for row in recent if not row["tuning_signal"]
                             for reason in (row.get("ineligible_reason") or "unknown").split(";"))
        excluded_text = ", ".join(f"{count} {reason}" for reason, count in exclusions.most_common())
        past_reserves = Counter(str(row["reserve"]) for row in rows)
        reserve_text = ", ".join(f"{value}% on {count} days" for value, count in past_reserves.items())
        context = (f"{len(prior)} matching eligible days in prior month; "
                   f"{len(recent_exact)} at current settings and {len(recent_at_limit)} "
                   f"at current charge ceiling in last 30 completed days "
                   f"({sum(bool(row['tuning_signal']) for row in recent)} eligible of "
                   f"{len(recent)} logged days). "
                   + (f"Historical reserves used: {reserve_text}. " if historical_settings else "")
                   + (f"Exclusions can overlap: {excluded_text}. " if excluded_text else "")
                   + signals)
    else:
        context = f"{len(prior)} matching eligible days in prior month. " + signals
    proposed, reason = await asyncio.to_thread(
        choose_reserve, ollama, daily, state.key, month, reserve, limit, minimum, maximum,
        rows=rows, min_days=3 if provisional else 14
    )
    if provisional:
        reason = "Provisional review only; no automatic setpoint change. " + context + reason
    else:
        reason = context + reason
    async with CONTROL_LOCK:
        if (tuning.get(state.key) != options or current_tuning_inputs(state, stale_seconds) != inputs
                or date.today().replace(day=1) != month):
            return None
        args = (month, state.key, reserve, proposed)
        if proposed == reserve or mode == "recommend" or provisional:
            outcome = "unchanged" if proposed == reserve else "recommended"
            await asyncio.to_thread(archive.record, *args, outcome, reason)
            return outcome

        # Record the attempt before writing so a crash cannot trigger a second change.
        await asyncio.to_thread(archive.record, *args, "attempted", reason)
        outcome = "unconfirmed"
        baseline = state.power_updates.get("reserve", 0)
        try:
            async with asyncio.timeout(15):
                await apply_control([state], state.key, "backup_reserve", proposed)
                while True:
                    if state.device is None or not state.device.is_connected:
                        raise ConnectionError("BLE disconnected")
                    if (state.power_updates.get("reserve", 0) > baseline
                            and state.device.energy_backup_battery_level == proposed):
                        outcome = "applied"
                        break
                    await asyncio.sleep(0.25)
        except Exception as exc:
            reason = f"{reason}. {exc or type(exc).__name__}"
        await asyncio.to_thread(archive.record, *args, outcome, reason)
        return outcome


async def maintain_long_term(archive, states, tuning, stale_seconds, ollama, panel):
    while True:
        today = date.today()
        month = today.replace(day=1)
        try:
            async with panel.archive_lock:
                await asyncio.to_thread(archive.refresh, today)
            if tuning and archive.last_period is not None:
                for state in states:
                    if state.key in tuning:
                        await panel.run_reserve({"device": state.key}, stale_seconds, manual=False)
            for key, item in panel.efficiency_status()["devices"].items():
                if item["auto"] and item["last_auto_month"] != month.isoformat():
                    await panel.calibrate_efficiency(key, month)
        except (OSError, sqlite3.Error, ValueError):
            LOG.exception("Could not maintain long-term history")
        await asyncio.sleep(3600)


def long_term_settings(config, history):
    settings = config.get("long_term_history", {})
    if not isinstance(settings, dict):
        raise SystemExit("long_term_history must be a JSON object")
    if settings.get("enabled") is not True:
        return None, {}
    if history is None:
        raise SystemExit("long_term_history requires history_sample_seconds greater than zero")
    retention = settings.get("raw_retention_days", 0)
    if type(retention) is not int or (retention != 0 and retention < 35):
        raise SystemExit("raw_retention_days must be zero or at least 35")
    tuning = {}
    for key, device in config.get("devices", {}).items():
        options = device.get("reserve_tuning", {})
        if not isinstance(options, dict):
            raise SystemExit(f"{key}: reserve_tuning must be a JSON object")
        mode = options.get("mode", "off")
        if mode == "off":
            continue
        minimum, maximum = options.get("min_percent"), options.get("max_percent", 95)
        if (mode not in ("recommend", "auto") or type(minimum) is not int
                or type(maximum) is not int or not 0 <= minimum <= maximum <= 100):
            raise SystemExit(f"{key}: use recommend or auto with valid min_percent and max_percent")
        tuning[key] = mode, minimum, maximum
    return LongTermHistory(history, retention), tuning


class TuningPanel:
    def __init__(self, config, path, archive, tuning, states, ollama=None):
        self.config = config
        self.path = path.resolve()
        self.archive = archive
        self.tuning = tuning
        self.states = states
        self.keys = [state.key for state in states]
        self.ollama = ollama
        self.model = ollama[1] if ollama else None
        self.calibrating = set()
        self.reserve_lock = asyncio.Lock()
        self.archive_lock = asyncio.Lock()
        self.running_reserve = set()
        for key in self.keys:
            options = self.efficiency_options(key)
            if not isinstance(options, dict) or not valid_correction(
                options.get("correction_percent", options.get("correction_watts", 0))
            ):
                raise SystemExit(f"{key}: efficiency correction must be between 0 and 100")

    def efficiency_options(self, key):
        return self.config["devices"][key].get("efficiency_correction", {})

    def correction(self, key):
        options = self.efficiency_options(key)
        if "correction_percent" in options:
            return options["correction_percent"], 0
        if options.get("correction_watts"):
            return None, options["correction_watts"]
        return 0, 0

    def corrections(self):
        return {key: self.correction(key) for key in self.keys}

    def efficiency_status(self):
        devices = {}
        for key in self.keys:
            options = self.efficiency_options(key)
            percent, legacy = self.correction(key)
            devices[key] = {
                "correction_percent": percent,
                "legacy_loss_watts": legacy,
                "auto": options.get("auto") is True,
                "reason": options.get("reason"),
                "last_auto_month": options.get("last_auto_month"),
                "calibrating": key in self.calibrating,
            }
        return {"devices": devices, "ollama_model": self.model}

    async def set_efficiency(self, key, updates):
        options = await asyncio.to_thread(self.write_config, key, "efficiency_correction", updates)
        self.config["devices"][key]["efficiency_correction"] = options

    async def update_efficiency(self, payload):
        if not isinstance(payload, dict) or payload.get("device") not in self.keys:
            raise ValueError("Unknown device")
        key = payload["device"]
        action = payload.get("action")
        if action == "calibrate":
            if not self.ollama:
                raise ValueError("Enable long-term history and configure Ollama to calibrate")
            await self.calibrate_efficiency(key)
        elif action == "save":
            percent, auto = payload.get("correction_percent"), payload.get("auto")
            if not valid_correction(percent) or type(auto) is not bool:
                raise ValueError("Enter a loss percentage between 0 and 100")
            if auto and not self.ollama:
                raise ValueError("Enable long-term history and configure Ollama for monthly calibration")
            async with CONTROL_LOCK:
                await self.set_efficiency(key, {
                    "correction_percent": round(percent, 2), "auto": auto, "reason": "Saved manually.",
                })
        else:
            raise ValueError("Unknown efficiency action")

    async def calibrate_efficiency(self, key, month=None):
        if not self.ollama or key in self.calibrating:
            return
        self.calibrating.add(key)
        try:
            previous = self.efficiency_options(key)
            percent, legacy = self.correction(key)
            end = time.time_ns() // 1_000_000
            start = end - 7 * 86_400_000
            days = await asyncio.to_thread(
                balance_days, self.archive.history, key, start, end, percent, legacy
            )
            windows = sum(day["windows"] for day in days)
            proposed = None
            if not days or (month and len(days) < 3):
                reason = ("Insufficient steady battery data. Monthly calibration requires three "
                          "qualifying days in the last seven days." if month else
                          "No qualifying steady battery window in the last seven days.")
            else:
                proposed, reason = await asyncio.to_thread(
                    choose_efficiency, self.ollama, days, percent, legacy
                )
            updates = {"reason": f"{reason} ({windows} windows across {len(days)} days.)"}
            if proposed is not None:
                updates["correction_percent"] = proposed
            if month:
                updates["last_auto_month"] = month.isoformat()
            async with CONTROL_LOCK:
                if self.efficiency_options(key) is previous or (
                    not previous and not self.efficiency_options(key)
                ):
                    await self.set_efficiency(key, updates)
        finally:
            self.calibrating.remove(key)

    async def status(self):
        rows = await asyncio.to_thread(read_rows, self.archive.decisions) if self.archive else []
        latest = {row["device"]: row for row in rows}
        devices = {}
        for key in self.keys:
            options = self.config["devices"][key].get("reserve_tuning", {})
            if not isinstance(options, dict):
                options = {}
            devices[key] = {
                "mode": self.tuning.get(key, ("off",))[0],
                "min_percent": options.get("min_percent"),
                "max_percent": options.get("max_percent", 95),
                "latest": latest.get(key),
                "running": key in self.running_reserve,
            }
        return {"enabled": self.archive is not None, "devices": devices, "ollama_model": self.model}

    async def run_reserve(self, payload, stale_seconds, manual=True):
        if self.archive is None:
            raise ValueError("Enable long-term logging in config.json first")
        if not isinstance(payload, dict) or payload.get("device") not in self.keys:
            raise ValueError("Unknown device")
        key = payload["device"]
        if key not in self.tuning:
            if manual:
                raise ValueError("Set this device to Review or Auto and save first")
            return None
        # Serialize evaluations and audit writes, including the hourly check. A manual
        # request may deliberately rerun a month, but automatic checks never do.
        async with self.reserve_lock:
            month = date.today().replace(day=1)
            async with self.archive_lock:
                await asyncio.to_thread(
                    self.archive.refresh, date.today(), force_recent_days=30 if manual else 0
                )
                if self.archive.last_period is None:
                    if manual:
                        raise ValueError("No archived telemetry is available yet")
                    return None
                decisions, daily = await asyncio.to_thread(
                    lambda: (read_rows(self.archive.decisions), read_rows(self.archive.daily))
                )
            if not manual and any(row["device"] == key and row["month"] == month.isoformat()
                                  for row in decisions):
                return None
            state = next(state for state in self.states if state.key == key)
            if current_tuning_inputs(state, stale_seconds) is None:
                if manual:
                    raise ValueError("Device needs fresh telemetry, utility power, and Energy Backup enabled")
                return None
            self.running_reserve.add(key)
            try:
                result = await tune_reserve(
                    self.archive, state, self.tuning, month, daily, stale_seconds, self.ollama,
                    manual=manual
                )
                if manual and result is None:
                    raise ValueError("Device or tuning settings changed during evaluation; try again")
                return result
            finally:
                self.running_reserve.remove(key)

    async def save(self, payload):
        if self.archive is None:
            raise ValueError("Enable long-term logging in config.json first")
        if not isinstance(payload, dict) or payload.get("device") not in self.keys:
            raise ValueError("Unknown device")
        key = payload["device"]
        mode = payload.get("mode")
        minimum, maximum = payload.get("min_percent"), payload.get("max_percent")
        if mode not in ("off", "recommend", "auto"):
            raise ValueError("Choose Off, Review, or Auto")
        if not (mode == "off" and minimum is None) and (
            type(minimum) is not int or type(maximum) is not int or not 0 <= minimum <= maximum <= 100
        ):
            raise ValueError("Enter a valid minimum and maximum reserve between 0 and 100")
        async with CONTROL_LOCK:
            updates = {"mode": mode}
            if minimum is not None:
                updates.update(min_percent=minimum, max_percent=maximum)
            options = await asyncio.to_thread(self.write_config, key, "reserve_tuning", updates)
            self.config["devices"][key]["reserve_tuning"] = options
            if mode == "off":
                self.tuning.pop(key, None)
            else:
                self.tuning[key] = mode, minimum, maximum

    def write_config(self, key, section, updates):
        # Read the active file again to preserve unrelated edits.
        config = json.loads(self.path.read_text(encoding="utf-8"))
        options = config["devices"][key].setdefault(section, {})
        options.update(updates)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent, delete=False
            ) as target:
                temporary = Path(target.name)
                json.dump(config, target, indent=2)
                target.write("\n")
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return options


async def monitor(config: dict[str, Any], config_path: Path) -> None:
    global CONFIG
    CONFIG = config

    user_id = os.getenv("ECOFLOW_USER_ID") or str(config.get("user_id", "")).strip()
    if not user_id or user_id == "YOUR_ECOFLOW_USER_ID":
        raise SystemExit("EcoFlow user ID is required. Put it in config.json or set ECOFLOW_USER_ID.")

    device_entries = config.get("devices", {})
    states: list[DeviceState] = []
    for key in ("network", "server"):
        entry = device_entries.get(key, {})
        address = str(entry.get("address", "")).strip()
        if not address or address.startswith("BLE_ADDRESS_"):
            LOG.warning("No BLE address configured for %s; skipping", key)
            continue

        states.append(DeviceState(key=key, address=address))

    if not states:
        raise SystemExit("No River 2 BLE addresses are configured.")

    poll_seconds = max(1, int(config.get("poll_seconds", 2)))
    stale_seconds = max(poll_seconds * 2, int(config.get("stale_seconds", 15)))
    http_host = str(config.get("http_host", "0.0.0.0")).strip() or "0.0.0.0"
    http_port = max(1, int(config.get("http_port", 5005)))
    history_interval = int(config.get("history_sample_seconds", 60))
    history = (
        TelemetryHistory(config_path.resolve().parent / "logs" / "telemetry.sqlite3", max(10, history_interval))
        if history_interval > 0 else None
    )
    long_term, tuning = long_term_settings(config, history)
    ollama = ollama_settings(config) if long_term else None
    tuning_panel = TuningPanel(config, config_path, long_term, tuning, states, ollama)
    shutdown_store = ShutdownSettingsStore(config_path.resolve().parent / "shutdown-settings.json")
    settings = shutdown_store.load(config)
    if settings["device"] not in {s.key for s in states}:
        settings["enabled"] = False
        settings["device"] = states[0].key
    if settings["enabled"] and (os.name != "nt" or not any(s.key == settings["device"] for s in states)):
        LOG.error("Windows shutdown disabled: unsupported host or unconfigured device")
        settings["enabled"] = False
    shutdown_controller = ShutdownController(settings)
    shutdown_controller.store = shutdown_store
    http_server = await asyncio.start_server(
        lambda reader, writer: handle_http_client(
            reader, writer, states, stale_seconds, poll_seconds, history, tuning_panel, shutdown_controller
        ),
        http_host,
        http_port,
    )
    LOG.info("Telemetry API listening on %s:%d", http_host, http_port)

    watchdog = BLEWatchdog(
        BleakScanner.discover, river2_from_advertisement, install_telemetry,
        user_id, CONTROL_LOCK,
        stale_seconds=max(stale_seconds * 2, int(config.get("ble_recovery_stale_seconds", 60))),
    )
    recovery_tasks = [asyncio.create_task(watchdog.run(state)) for state in states]
    archive_task = (
        asyncio.create_task(archive_telemetry(history, states, stale_seconds, poll_seconds))
        if history is not None else None
    )
    long_term_task = (
        asyncio.create_task(maintain_long_term(long_term, states, tuning, stale_seconds, ollama, tuning_panel))
        if long_term is not None else None
    )
    try:
        while True:
            selected = find_device(states, shutdown_controller.settings["device"])
            if selected is not None:
                d = selected.device
                now = time.monotonic()
                # Require recent inverter and battery heartbeat data, not just any BLE packet.
                fresh = all(0 < selected.power_updates.get(k, 0) and
                            now - selected.power_updates[k] <= stale_seconds
                            for k in ("inverter", "battery"))
                shutdown_controller.update(
                    connected=bool(d is not None and d.is_connected and not selected.recovering),
                    fresh=fresh, battery=getattr(d, "battery_level", None),
                    voltage=getattr(d, "ac_input_voltage", None),
                    ac_threshold=float(config.get("ac_present_voltage", 80)), now=now)
            print("\x1b[2J\x1b[H", end="")
            print("UPSflow — EcoFlow River 2 Monitor")
            print("=" * 43)
            print()
            for state in states:
                for line in format_device(state, stale_seconds):
                    print(line)
                print()
            print(f"Refresh: {poll_seconds}s   API: http://{http_host}:{http_port}/v1/telemetry   Config: {config_path}")
            print("DC control is available through the local HTTP GUI.")
            await asyncio.sleep(poll_seconds)
    finally:
        http_server.close()
        await http_server.wait_closed()
        history_tasks = [task for task in (archive_task, long_term_task) if task is not None]
        for task in history_tasks:
            task.cancel()
        await asyncio.gather(*history_tasks, return_exceptions=True)
        for task in recovery_tasks:
            task.cancel()
        await asyncio.gather(*recovery_tasks, return_exceptions=True)
        await asyncio.gather(
            *(watchdog.disconnect(state) for state in states),
            return_exceptions=True,
        )


CONFIG: dict[str, Any] = {}
CONTROL_LOCK = asyncio.Lock()


def main() -> None:
    parser = argparse.ArgumentParser(description="Local EcoFlow River 2 telemetry for Keymaster/RFZ")
    parser.add_argument("command", choices=("scan", "monitor"), help="Scan for River 2 devices or monitor configured devices")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="Configuration file (default: config.json)")
    parser.add_argument("--debug", action="store_true", help="Enable BLE debug logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.command == "scan":
        asyncio.run(scan())
    else:
        asyncio.run(monitor(load_config(args.config), args.config))


if __name__ == "__main__":
    if sys.platform != "win32":
        LOG.warning("UPSflow is intended for the Windows host's native Bluetooth stack.")
    main()
