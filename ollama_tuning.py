"""Generate and validate an Ollama reserve recommendation."""
import json
from http.client import HTTPException
from math import ceil
from statistics import median
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from efficiency import MAX_CORRECTION_PERCENT, valid_correction
from long_term import matching_days, recommendation


def ollama_settings(config):
    settings = config.get("ollama_tuning")
    if settings is None:
        return None
    if not isinstance(settings, dict):
        raise SystemExit("ollama_tuning must be a JSON object")
    url, model = settings.get("url"), settings.get("model")
    if isinstance(url, str):
        try:
            parts = urlsplit(url)
            if (parts.scheme in {"http", "https"} and parts.hostname
                    and parts.username is None and not parts.query and not parts.fragment
                    and parts.path in {"", "/"} and isinstance(model, str) and model.strip()):
                return url.rstrip("/"), model.strip()
        except ValueError:
            pass
    raise SystemExit("ollama_tuning requires an HTTP(S) base URL and a model name")


def choose_reserve(settings, daily, device, month, reserve, limit, minimum, maximum,
                   rows=None, min_days=14):
    args = daily, device, month, reserve, limit, minimum, maximum
    fallback, reason = recommendation(*args, rows=rows, min_days=min_days)
    if settings is None:
        return fallback, f"Rules: {reason}"
    if rows is None:
        rows = matching_days(*args[:5])
    upper = min(maximum, ceil(limit) - 1)
    if len(rows) < min_days or not minimum <= reserve <= maximum or upper < minimum:
        return fallback, f"Rules (Ollama skipped): {reason}"

    url, model = settings
    summary = {
        "current_reserve_percent": reserve,
        "charge_ceiling_percent": limit,
        "minimum_reserve_percent": minimum,
        "maximum_reserve_percent": upper,
        "days": [
            {key: row[key] for key in (
                "date", "coverage", "battery_min", "battery_max",
                "solar_wh", "ac_wh", "output_wh", "reserve", "charge_limit",
                "tuning_signal",
            ) if key in row}
            for row in rows
        ],
    }
    body = {
        "model": model,
        "stream": False,
        "think": False,
        "options": {"temperature": 0, "num_predict": 256},
        "format": {
            "type": "object",
            "properties": {
                "reserve_percent": {"type": "integer", "minimum": minimum, "maximum": upper},
                "reason": {"type": "string"},
            },
            "required": ["reserve_percent", "reason"],
        },
        "messages": [
            {"role": "system", "content": (
                "Recommend the monthly Energy Backup reserve for one solar-powered UPS. "
                "Balance outage reserve, solar capture, and grid energy. Follow this tuning policy: "
                "if a majority of eligible days are below_target, raise the reserve to improve the "
                "minimum outage backup, accepting some additional grid charging. If a majority are "
                "early_full, lower the reserve to make better use of solar. "
                "The daily reserve field may differ from current_reserve_percent after a manual "
                "setting change. Treat those historical days as directional evidence only, "
                "and explain the uncertainty in your recommendation. "
                "Daily energy figures are observed estimates; early_full means the ceiling was reached "
                "within three hours of solar starting and solar continued afterward. "
                "Keep the current reserve if the evidence is mixed. Return one integer percentage "
                "inside the supplied bounds and a concise explanation based on the data."
            )},
            {"role": "user", "content": json.dumps(summary)},
        ],
    }
    try:
        result = chat_json(url, body)
        proposed, explanation = result["reserve_percent"], result["reason"]
        if (type(proposed) is not int or not minimum <= proposed <= upper
                or not isinstance(explanation, str) or not explanation.strip()):
            raise ValueError("invalid recommendation")
    except HTTPError as exc:
        failure = f"HTTP {exc.code}"
    except (URLError, OSError, HTTPException):
        failure = "connection failed or timed out"
    except (ValueError, KeyError, TypeError):
        failure = "invalid or out-of-bounds recommendation"
    else:
        if ((fallback > reserve and proposed <= reserve)
                or (fallback < reserve and proposed >= reserve)):
            return fallback, (f"Rules override (Ollama suggested {proposed}% contrary to "
                              f"the majority tuning signal): {reason}")
        return proposed, f"Ollama ({model}): {' '.join(explanation.split())[:400]}"
    return fallback, f"Rules fallback (Ollama failed: {failure}): {reason}"


def chat_json(url, body):
    request = Request(url + "/api/chat", json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urlopen(request, timeout=60) as response:
        reply = json.loads(response.read(65536))
    return json.loads(reply["message"]["content"])


def choose_efficiency(settings, days, current, legacy_watts=0):
    url, model = settings
    reference = median(day["target_percent"] for day in days)
    lower = max(0, round(reference - 2, 2))
    upper = min(MAX_CORRECTION_PERCENT, round(reference + 2, 2))
    body = {
        "model": model,
        "stream": False,
        "think": False,
        "options": {"temperature": 0, "num_predict": 256},
        "format": {
            "type": "object",
            "properties": {
                "correction_percent": {"type": "number", "minimum": lower, "maximum": upper},
                "reason": {"type": "string"},
            },
            "required": ["correction_percent", "reason"],
        },
        "messages": [
            {"role": "system", "content": (
                "Calibrate apparent losses as a percentage of DC input for a UPS with "
                "its AC inverter on. Corrected net equals raw net minus DC input times "
                "the loss fraction. Windows have steady reported state of charge. The "
                "difference between raw and corrected net is the applied correction; the "
                "corrected net is the residual to close. Each day includes a target percent "
                "calculated from both. Use the median target as the default, stay within "
                "the supplied bounds, and return the percentage and a concise reason."
            )},
            {"role": "user", "content": json.dumps({
                "current_correction_percent": current, "legacy_loss_watts": legacy_watts,
                "median_target_percent": reference, "minimum_percent": lower,
                "maximum_percent": upper, "days": days,
            })},
        ],
    }
    try:
        result = chat_json(url, body)
        proposed, reason = result["correction_percent"], result["reason"]
        if (not valid_correction(proposed) or not lower <= proposed <= upper
                or not isinstance(reason, str) or not reason.strip()):
            raise ValueError("invalid recommendation")
    except HTTPError as exc:
        failure = f"HTTP {exc.code}"
    except (URLError, OSError, HTTPException):
        failure = "connection failed or timed out"
    except (ValueError, KeyError, TypeError):
        failure = "invalid or out-of-bounds recommendation"
    else:
        return round(proposed, 2), f"Ollama ({model}): {' '.join(reason.split())[:400]}"
    return None, f"Ollama failed: {failure}. Kept the existing correction."
