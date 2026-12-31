"""Smart Home IoT plugin via TinyTuya LAN control (smart bulbs, switches & lighting scenes)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from memory.config_manager import get_plugin_config

_NAMESPACE = "smart_home"


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


DEVICES_PATH = _base_dir() / "config" / "smart_home_devices.json"

_COLOR_RGB = {
    "white":  (255, 255, 255),
    "warm":   (255, 195, 120),
    "cool":   (210, 235, 255),
    "red":    (255, 40, 40),
    "green":  (40, 255, 80),
    "blue":   (40, 120, 255),
    "cyan":   (0, 212, 255),
    "purple": (175, 70, 255),
    "amber":  (255, 145, 30),
}

_SCENES = {
    "coding": {"power": True,  "brightness": 85, "color": "cool"},
    "cinema": {"power": True,  "brightness": 18, "color": "amber"},
    "focus":  {"power": True,  "brightness": 95, "color": "white"},
    "relax":  {"power": True,  "brightness": 30, "color": "warm"},
    "sleep":  {"power": False},
}


def _scan_and_test(values: dict) -> tuple[bool, str]:
    try:
        import tinytuya
        dev_id = str(values.get("device_id") or "").strip()
        dev_ip = str(values.get("device_ip") or "").strip()
        lkey = str(values.get("local_key") or "").strip()
        if dev_id and dev_ip and lkey:
            d = tinytuya.BulbDevice(dev_id, dev_ip, lkey)
            d.set_version(float(values.get("version") or 3.3))
            d.set_socketTimeout(3)
            st = d.status()
            return True, f"Smart device reachable: {str(st)[:140]}"
        found = tinytuya.deviceScan(verbose=False, maxretry=1) or {}
        if found:
            DEVICES_PATH.parent.mkdir(parents=True, exist_ok=True)
            DEVICES_PATH.write_text(json.dumps(found, indent=2), encoding="utf-8")
            return True, f"Discovered {len(found)} Tuya LAN device(s)."
        return True, "No Tuya LAN devices responded right now (enter device_id / ip / local_key in Settings)."
    except Exception as exc:
        return False, f"TinyTuya check failed: {exc}"


PLUGIN = {
    "name": "smart_home",
    "description": (
        "Local Smart Home IoT controller via TinyTuya (`turn_on`, `turn_off`, `set_brightness`, "
        "`set_color`, `scene` [`coding`|`cinema`|`focus`|`relax`|`sleep`], `discover`, `status`)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["turn_on", "turn_off", "set_brightness", "set_color", "scene", "discover", "status"],
                "description": "Smart home control action.",
            },
            "brightness": {"type": "INTEGER", "description": "Brightness percent (1-100)."},
            "color": {"type": "STRING", "description": "Color name ('cyan', 'warm', 'cool', 'blue', etc.) or '#RRGGBB'."},
            "scene": {"type": "STRING", "enum": ["coding", "cinema", "focus", "relax", "sleep"], "description": "Preset lighting scene."},
        },
        "required": ["action"],
    },
}

PLUGIN_SETTINGS = {
    "namespace": _NAMESPACE,
    "title": "Smart Home (Tuya LAN)",
    "fields": [
        {"key": "device_id", "label": "Tuya Device ID", "type": "text", "default": ""},
        {"key": "device_ip", "label": "Device LAN IP", "type": "text", "default": "", "placeholder": "192.168.1.50"},
        {"key": "local_key", "label": "Device Local Key", "type": "password", "default": ""},
        {"key": "version", "label": "Protocol Version", "type": "choice", "options": ["3.3", "3.4", "3.5", "3.1"], "default": "3.3"},
    ],
    "action": {
        "label": "DISCOVER / TEST",
        "run": _scan_and_test,
    },
}


def _hex_to_rgb(raw: str) -> tuple[int, int, int]:
    s = (raw or "").strip().lower()
    if s in _COLOR_RGB:
        return _COLOR_RGB[s]
    if s.startswith("#") and len(s) == 7:
        return (int(s[1:3], 16), int(s[3:5], 16), int(s[5:7], 16))
    return _COLOR_RGB["white"]


def _get_bulb():
    import tinytuya
    cfg = get_plugin_config(_NAMESPACE)
    dev_id = str(cfg.get("device_id") or "").strip()
    dev_ip = str(cfg.get("device_ip") or "").strip()
    lkey = str(cfg.get("local_key") or "").strip()
    if not (dev_id and dev_ip and lkey):
        return None
    bulb = tinytuya.BulbDevice(dev_id, dev_ip, lkey)
    bulb.set_version(float(cfg.get("version") or 3.3))
    bulb.set_socketTimeout(3)
    return bulb


def run(parameters: dict, player=None, session_memory=None) -> str:
    params = parameters or {}
    action = str(params.get("action") or "status").lower().strip()

    try:
        if action == "discover":
            ok, msg = _scan_and_test(get_plugin_config(_NAMESPACE))
            return msg

        bulb = _get_bulb()
        if action == "status":
            if bulb is None:
                return (
                    "Smart Home ready (TinyTuya LAN). No device configured yet — "
                    "add device_id, LAN IP, and local_key in Settings -> Smart Home."
                )
            return f"Smart device status: {bulb.status()}"

        if bulb is None:
            return (
                "No smart light/plug paired yet. Open Settings -> Smart Home -> DISCOVER / TEST "
                "or enter your Tuya device_id, LAN IP, and local_key."
            )

        if action == "turn_on":
            bulb.turn_on()
            return "Smart light turned ON."
        if action == "turn_off":
            bulb.turn_off()
            return "Smart light turned OFF."
        if action == "set_brightness":
            pct = max(1, min(100, int(params.get("brightness") or 80)))
            bulb.turn_on()
            bulb.set_brightness_percentage(pct)
            return f"Brightness set to {pct}%."
        if action == "set_color":
            r, g, b = _hex_to_rgb(str(params.get("color") or "white"))
            bulb.turn_on()
            bulb.set_colour(r, g, b)
            return f"Light color set to RGB({r}, {g}, {b})."
        if action == "scene":
            sc_name = str(params.get("scene") or "coding").lower().strip()
            sc = _SCENES.get(sc_name, _SCENES["coding"])
            if not sc.get("power"):
                bulb.turn_off()
                return f"Applied '{sc_name}' scene (lights off)."
            bulb.turn_on()
            bulb.set_brightness_percentage(sc["brightness"])
            r, g, b = _hex_to_rgb(sc["color"])
            bulb.set_colour(r, g, b)
            return f"Applied '{sc_name}' lighting scene ({sc['color']}, {sc['brightness']}%)."

        return f"Unknown smart_home action: '{action}'"
    except Exception as exc:
        return f"smart_home '{action}' failed: {exc}"
