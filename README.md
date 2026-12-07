# UPSflow

UPSflow is a small Windows-native BLE monitor/control service for two EcoFlow River 2 units. It is the telemetry and deterministic power-control source for the Keymaster/RFZ command chain.

UPSflow maintains the BLE telemetry stream continuously and exposes the latest cached state through a small local HTTP API. The console `poll_seconds` setting only controls how often the display redraws.

## Telemetry

Each configured unit reports:

- BLE connection state
- Battery percentage
- AC input present/absent
- AC input voltage
- AC input watts
- Solar input watts
- Total input watts
- Output watts
- Telemetry age/staleness

### AC input detection

AC presence is based on the River 2's reported AC input voltage, not AC input watts. This is intentional: the UPS units can remain connected to utility AC while solar is supplying the load, so AC input power can be near zero even though utility AC is still available.

The default AC-present threshold is 80 V. It can be changed with `ac_present_voltage` in `config.json`.

## Requirements

- Windows host with a working Bluetooth LE adapter
- Python 3.13 or newer
- Git (required by the pinned `ha-ef-ble` dependency)
- EcoFlow user ID used by the local BLE authentication
- Both River 2 units awake and within BLE range
- NSSM, if installing UPSflow as a Windows service

The underlying BLE implementation is the community `rabits/ha-ef-ble` project, pinned to commit `89fa21c113f38640b65fdaa9329a918a14d9efd3`. That implementation explicitly supports the base River 2 and exposes River 2 AC input power and other telemetry.

## Automatic BLE recovery

UPSflow owns recovery for each configured unit. A dropped connection triggers a
fresh BLE scan and authentication. If a unit is absent at startup, its dashboard
entry and API remain available while UPSflow keeps looking for it.

Failed attempts retry indefinitely, waiting 5, 10, 20, 40, then at most 60 seconds
between attempts. These delays follow the attempt, so scanning and connection
work add to the total recovery time. A working unit continues streaming while
the other recovers. Recovery and power commands share a lock so an active power
cycle is allowed to finish before its BLE session is reset.

Telemetry is marked stale after `stale_seconds` (15 seconds by default). A BLE
link that remains connected but delivers no telemetry is rebuilt after
`ble_recovery_stale_seconds` (60 seconds by default, with a minimum of twice
`stale_seconds`). Authentication alone does not mark telemetry fresh.

Each recovery attempt has a 60-second timeout and BLE cleanup has a 10-second
timeout. The watchdog disables the library's separate reconnect loop to prevent
competing connections. `/v1/telemetry` includes `recovering`, `recovery_attempts`,
and the most recent recovery error. NSSM still handles process exits; recovery
runs inside UPSflow without requiring a service restart.

## Initial setup

From a PowerShell window:

```powershell
cd UPSflow
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

First scan without connecting:

```powershell
python upsflow.py scan
```

You should see each River 2's name, serial number, and Windows BLE address.

Copy the two addresses into a local `config.json`:

```powershell
Copy-Item config.example.json config.json
notepad config.json
```

Fill in the EcoFlow user ID and assign the units. The API listens on TCP port 5005 by default:

```json
{
  "user_id": "YOUR_ECOFLOW_USER_ID",
  "poll_seconds": 2,
  "ac_present_voltage": 80.0,
  "stale_seconds": 15,
  "http_host": "0.0.0.0",
  "http_port": 5005,
  "devices": {
    "server": {
      "address": "..."
    },
    "network": {
      "address": "..."
    }
  }
}
```

Run the monitor directly for testing:

```powershell
python upsflow.py monitor
```

## Local Web GUI

UPSflow serves a basic read-only dashboard from the same HTTP server used by Keymaster. No second BLE connection or separate web service is required.

Open this in a browser on the Windows host:

```text
http://localhost:5005/
```

The dashboard shows both UPS units with the primary operating telemetry and a **Show more** section on each device that exposes the full read-only telemetry set returned by UPSflow, including raw `ha-ef-ble` fields and device identity. It refreshes automatically every 2 seconds. All River 2 write controls are separated onto the `/controls` page.

The existing endpoints remain available at `/health` and `/v1/telemetry`. The control API is exposed at `POST /v1/devices/{device}/control`; the deterministic five-second DC reset workflow remains available at `POST /v1/devices/{device}/dc/reset`.

The older Tkinter desktop viewer can still be run with `python upsflow_gui.py`, but the browser dashboard is the recommended local display.

The dashboard displays time to charge/discharge as signed `HH:MM`. River 2
`remaining_time_charging` and `remaining_time_discharging` values in
`raw_telemetry` are minutes; for example, 76 charging minutes displays `+01:16`.

## Telemetry history

Open **History** from the dashboard, or visit `http://localhost:5005/history`.
The chart compares the Server and Network UPS units over ranges from 15 minutes
to 30 days, including 2-hour and 4-hour views. Readings include cell temperature
in °C, plus AC output, 12V DC output, and combined USB-A and USB-C output in watts.
Hover or tap the chart to see the nearest recorded sample time and both units’
values. Disconnected and stale samples appear as gaps.

UPSflow saves full timestamped telemetry snapshots, including raw fields and
connection status, in `logs/telemetry.sqlite3` beside the active configuration
file. The archive survives restarts and does not expire by default. It grows
as samples accumulate. Set `history_sample_seconds` in `config.json` to change
the default 60-second interval (minimum 10 seconds), or set it to 0 to disable
archival. Events shorter than the sample interval may fall between samples.

**Export CSV** downloads the selected time range for both units, regardless of
the chart reading selected. It includes one row per unit per snapshot, with UTC
timestamps, connection and stale flags, power and battery readings, and raw
telemetry in a JSON column.

For archival access, `GET /v1/history` returns up to 500 full snapshots in archive
order. Pass the returned `next_after` as `?after=<id>` for the next page.
Timestamps are Unix milliseconds in UTC. The history API uses the same local
HTTP listener as live telemetry. For a consistent file backup, stop UPSflow
before copying the SQLite database, then restart it.

## Net power correction

On **Controls**, enter each device's estimated loss as a **percentage of DC
input** and select **Save**. On **History**, enable **Show corrected net power** for dashed
lines over the raw net power chart. With the AC inverter on, corrected net
power is raw net power minus DC input watts times the loss fraction. This
works with any DC input source, including when AC input is also present.
The overlay uses the current setting across the selected history. Existing
watt-based settings stay active until replaced by a percentage.

**Calibrate now** and **Monthly Ollama calibration** both use the most recent
seven days. The monthly option runs once per month and requires qualifying
data on at least three days. UPSflow compares raw and corrected net power
in nearly hour-long windows of steady reported battery charge. The gap
shows how much correction was applied, and any remaining corrected net
power represents the apparent imbalance. Ollama uses those windows to
propose a new loss percentage within two percentage points of the median
daily target. UPSflow keeps the existing setting if there is insufficient
data or Ollama fails.

## Long-term history and seasonal reserve tuning

Enable the following option in the active `config.json` and restart UPSflow.

```json
"long_term_history": {
  "enabled": true,
  "raw_retention_days": 0
}
```

UPSflow backfills completed periods from the existing SQLite history. The Windows
host's local calendar defines weeks (Monday through Sunday) and calendar months.
The ongoing CSVs are in the `logs` directory beside the configuration:

- `long-term-weekly.csv` has one row per device per completed week.
- `long-term-monthly.csv` has one row per device per completed month.
- `long-term-daily.csv` keeps the compact daily totals used for both rollups, so
  weeks crossing month boundaries contribute the correct days to each month.

The files record battery range, estimated solar/grid/output Wh and observed
hours. Missing or stale intervals are omitted. A zero energy total can also
reflect an unavailable power reading. Set `raw_retention_days` to 35 or more to
expire old SQLite rows after the CSVs are saved. Zero keeps the full archive.
SQLite reuses freed space for new records.

On **Controls**, each unit has a **Reserve setpoint tuning** section with its
current mode, reserve bounds, and latest recorded monthly decision. Choose
**Auto**, **Review**, or **Off**, then select **Save**. UPSflow saves the
setting to the active configuration and uses it at the next tuning check
without a restart. Review displays a proposed reserve, which you can apply
using the **Energy Backup reserve** control. A decision already recorded for
the current month stays in the audit log and is not rerun by the hourly check
after a mode change.

Select **Run tuning now** for a unit to evaluate the prior calendar month
immediately using its saved mode and bounds. Review records a recommendation
without changing the unit; Auto can apply a new reserve if the data supports it.
The unit must be connected with fresh telemetry, utility power, and Energy
Backup enabled. A manual run can be repeated within the same month, including
after changing settings; every run is appended to `reserve-tuning.csv`. The
hourly automatic check still makes at most one decision per unit per month.
If the prior month has fewer than 14 eligible days at the current reserve and
charge limit, a manual run first uses matching eligible days from the last 30
completed days, including the current month. If there are fewer than 3, it can
use days recorded at earlier reserve settings when their charge ceiling matches
the current one. It shows which historical reserves supplied those days.
This provisional result is **Review only**, even when the saved mode is Auto;
apply it yourself with the **Energy Backup reserve** control if appropriate.
With fewer than 3 days at the current charge ceiling, the result stays unchanged
and reports eligibility exclusions. Manual runs rebuild recent daily summaries
from available raw history so the revised solar classification applies to past
days. Daily history also includes completed days in the current week. Eligible
days need at least 80% telemetry coverage, utility power, one hour of measured
solar, and stable reserve and charge-limit settings for that day. In AUTO DC
mode, UPSflow treats power on the shared DC port as solar when the car input
channel explicitly reports zero; this is inferred input rather than a separate
solar sensor reading. The 14-day threshold and matching-setting requirement for
automatic changes remain unchanged.

To review monthly reserve changes for a particular unit, add this object inside
that unit's entry under `devices`. Choose the lowest reserve you want UPSflow to
use for that load. The numbers here are examples.

```json
"reserve_tuning": {
  "mode": "recommend",
  "min_percent": 30,
  "max_percent": 85
}
```

Use `"mode": "auto"` to apply changes, or `"mode": "off"` to disable tuning.
Each month UPSflow evaluates the preceding calendar month independently per
unit. It requires at least 14 days with at least 80% telemetry coverage, utility
power, at least an hour of measured solar, and matching reserve and charge-limit
settings. If most qualifying days reached within two points of the charge ceiling
within three hours of solar starting, with at least 30 minutes of solar afterward,
it recommends lowering the reserve five points. If most stayed more than five
points below the ceiling all day, it recommends raising it five points. The
configured bounds and device charge ceiling constrain the change.

Auto mode checks that the unit is online, utility power is present, and Energy
Backup is enabled. It changes only the Energy Backup reserve. The audit file
`reserve-tuning.csv` records monthly recommendations, attempted writes, and
whether the device confirmed the new reserve. UPSflow attempts at most one
automatic change per unit per month. The tuning rules use observed solar input
and battery behavior. A higher reserve can increase grid charging.

### Optional Ollama tuning

Add a top-level object to the active `config.json` and restart UPSflow to use
the same Ollama server and model for both units. Each unit retains its own
Off, Review, or Auto mode and reserve bounds.

```json
"ollama_tuning": {
  "url": "http://192.168.68.107:11434",
  "model": "qwen3.5:9b"
}
```

UPSflow sends Ollama a compact summary of the qualifying days, including each
day's recorded reserve and charge limit. The server must be reachable from the UPSflow host and have the
configured model installed. The model may propose any whole percentage
within the unit's configured bounds and below its charge ceiling. The
five-point step applies to the rules and their fallback.
If Ollama suggests no change or the opposite direction while a majority of
eligible days supports a rule-based increase or decrease, UPSflow uses the
rule-based direction and labels the decision **Rules override**. The decision
also displays the device's charge ceiling and counts of below-target,
early-full, and on-target days. Provisional manual decisions remain Review only.

If the request fails or the model returns an invalid recommendation, UPSflow
uses the existing rules in the selected mode. The Controls panel and
`reserve-tuning.csv` identify the source and show **Rules fallback (Ollama
failed: …)** with the failure reason. When Ollama is skipped for insufficient
history, the decision says so. Omit `ollama_tuning` to use the rules alone.

## Windows service with NSSM

The recommended service arrangement is:

```text
River 2s --BLE--> UPSflow (NSSM service) --HTTP :5005--> Keymaster
                                      \
                                       \--> local GUI
```

NSSM runs the existing `python upsflow.py monitor` process continuously. The GUI is a separate desktop application and can be opened or closed independently.

Install NSSM so `nssm.exe` is in PATH, or pass its full path to the installer. From an **Administrator PowerShell** in the UPSflow directory:

```powershell
.\install-service.ps1
```

If NSSM is not in PATH:

```powershell
.\install-service.ps1 -NssmPath C:\path\to\nssm.exe
```

Then start the service:

```powershell
Start-Service UPSflow
Get-Service UPSflow
```

The service is configured for automatic startup and automatic restart after an unexpected process exit. The installer discards the service's console output. The telemetry archive is written by UPSflow directly, so it works under NSSM and when running the monitor interactively.

### Moving UPSflow

The installer derives all application paths from `$PSScriptRoot`, so the UPSflow directory itself can live anywhere. Windows services, however, store the resolved executable/script paths when the service is registered; they cannot automatically follow a directory that is subsequently moved.

After moving the entire UPSflow directory, open **Administrator PowerShell** in its new location and run:

```powershell
.\reinstall-service.ps1
Start-Service UPSflow
```

The relocation helper invokes the installer from the new directory, causing NSSM to register the service with the new paths. No path inside the script needs to be edited.

To remove the service without deleting UPSflow files or logs:

```powershell
.\remove-service.ps1
```

### Bluetooth service account

The installer uses the Windows LocalSystem account by default. If Windows/Bleak does not permit the service to access the River 2 BLE devices under LocalSystem, configure the NSSM service to run under the same Windows user account that successfully runs `upsflow.py monitor` interactively. The application itself does not require an interactive GUI session.

## Telemetry and control API

`GET /health` returns a simple service-health response.

`GET /v1/telemetry` returns the latest cached telemetry for the configured `server` and `network` River 2s. It is read-only and does not expose EcoFlow credentials or control operations.

The Keymaster container is expected to reach this API at `http://host.docker.internal:5005`.

### Control API

`POST /v1/devices/{device}/control` accepts `{"control":"...","value":...}`. The controls page exposes the River 2 controls implemented by the pinned `ha-ef-ble` River 2 device class:

- `ac` — AC output on/off
- `dc` — 12V DC output on/off
- `xboost` — AC X-Boost on/off
- `ac_always_on` — AC always-on mode on/off
- `energy_backup` — Energy Backup on/off
- `backup_reserve` — Energy Backup reserve percentage
- `charge_min` — minimum battery discharge limit
- `charge_max` — maximum battery charge limit
- `dc_amps` — maximum DC charging current
- `dc_mode` — `AUTO`, `SOLAR`, or `CAR`
- `ac_charge_watts` — AC charging power

`POST /v1/devices/{device}/dc/reset` remains available as a deterministic five-second DC reset. UPSflow reads the current DC state, requires that state to be known, forces DC OFF, waits five seconds, then forces DC ON. The reset workflow and timing live entirely in UPSflow; Keymaster only requests it.

The reset endpoint fails closed if the current DC state cannot be determined and never blindly toggles an unknown state.

## What to test first

1. Confirm both River 2s are discovered.
2. Confirm both authenticate and remain connected.
3. Confirm battery, output, and solar readings look sensible.
4. With utility AC present and solar carrying the load, verify `AC input: YES` even when `AC watts` is low or zero.
5. If practical, interrupt utility AC to one unit and verify it changes to `AC input: NO` while the battery continues supplying the load.
6. Restore AC and verify it returns to `YES`.
7. With UPSflow running, verify `http://localhost:5005/health` and `http://localhost:5005/v1/telemetry` from the Windows host.
8. Start the GUI and confirm it follows the same telemetry without interrupting the service.
9. Reboot Windows and confirm the UPSflow service starts automatically.

## Control boundary

UPSflow owns EcoFlow control operations exposed through its local API. Keymaster does not implement or time EcoFlow control operations. The controls page/API currently mirrors the actual write methods available in the pinned River 2 implementation.

## Verified power commands

`POST /v1/devices/{key}/power` accepts JSON such as
`{"subsystem":"ac","action":"CYCLE"}`. Subsystems: `ac`, `dc` (12V),
`reserve` (Energy Backup). Actions: `STATE`, `ON`, `OFF`, `CYCLE`, `RESET`.
RESET aliases CYCLE. Only configured device keys are accepted.

STATE requires fresh subsystem telemetry and returns `verified` and `final_state`.
ON/OFF require a new heartbeat for that subsystem after the write. CYCLE confirms
ON (enabling first if OFF), confirms OFF, waits five seconds, and confirms ON;
success includes `cycle_confirmed: true`. Unknown, stale, disconnected, or rejected
states fail. An OFF-step failure attempts ON restoration and still reports failure.
A final ON failure is reported as unconfirmed. Concurrent controls are serialized.
Reserve toggles preserve the existing percentage and reject unknown percentages.

The local controls page adds CYCLE beside AC, DC, and Energy Backup. Their ON/OFF
buttons use the verified endpoint too. Existing `/dc` and `/dc/reset` endpoints
remain available with verified behavior. Update UPSflow before the PWR client.

Run offline recovery and control tests with `python -m pytest -q`.

## Local Windows shutdown

On the Windows host open http://localhost:5005/controls (use your configured port). Under Local Windows shutdown select the device actually powering the PC, threshold, confirmation period and countdown. Enable automatic shutdown with Dry run checked first and save. After a successful outage test, uncheck Dry run and save to enable actual shutdown. Changes take effect immediately and persist in shutdown-settings.json beside config.json; existing config.json shutdown settings are used only until the first UI save. Remote views are read-only. Utility AC must be absent and fresh connected battery telemetry at or below the threshold continuously through both timers. AC restoration, recovery, stale or invalid telemetry, or battery recovery cancels the countdown. The Windows service account must have shutdown permission. Unsaved applications can block graceful shutdown. No remote shutdown, automatic power-on or email integration is provided.

`GET /v1/windows-shutdown` includes a read-only `countdown` object with a
unique ID and seconds remaining while the shutdown countdown is active, or
`null` otherwise. A canceled countdown that starts again gets a new ID. The
Keymaster PWR plugin on `dev` can monitor this endpoint and queue its existing
email and APRS recipients a warning on the next five-second poll. Keymaster
does not control the local Windows shutdown.
