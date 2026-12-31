"""Governance engine: Permission Tiers, Hash-Chained Audit Log, and Workflow Macros."""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path
from threading import Lock


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR = _base_dir()
SETTINGS_PATH = BASE_DIR / "config" / "settings.json"
AUDIT_PATH = BASE_DIR / "logs" / "audit.jsonl"
MACROS_PATH = BASE_DIR / "config" / "macros.json"

_LOCK = Lock()
_VALID_MODES = ("safe", "copilot", "autonomous")

# Actions blocked when user enables strict 'safe' mode
_SAFE_BLOCKED_TOOLS = {
    "dev_power": {"run_command", "kill_port", "git_push", "git_commit"},
    "file_controller": {"delete", "move", "rename"},
    "email_assistant": {"send", "reply"},
    "computer_settings": {"shutdown", "restart", "sleep"},
    "send_message": {"*"},
    "send_instagram_dm": {"*"},
}

_SENSITIVE_KEYS = ("password", "token", "key", "secret", "auth")


def get_permission_mode() -> str:
    try:
        cfg = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        m = str(cfg.get("permission_mode") or "copilot").lower().strip()
        return m if m in _VALID_MODES else "copilot"
    except Exception:
        return "copilot"


def set_permission_mode(mode: str) -> str:
    m = (mode or "").lower().strip()
    if m not in _VALID_MODES:
        raise ValueError(f"Invalid mode '{mode}'. Choose: safe | copilot | autonomous")
    with _LOCK:
        try:
            cfg = json.loads(SETTINGS_PATH.read_text(encoding="utf-8")) if SETTINGS_PATH.exists() else {}
        except Exception:
            cfg = {}
        cfg["permission_mode"] = m
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return m


def check_permission(tool_name: str, args: dict | None = None) -> tuple[bool, str]:
    """Evaluate tool call against active permission mode."""
    mode = get_permission_mode()
    if mode != "safe":
        return True, ""
    blocked_actions = _SAFE_BLOCKED_TOOLS.get(tool_name)
    if not blocked_actions:
        return True, ""
    if "*" in blocked_actions:
        return False, f"Blocked in 'safe' permission mode: '{tool_name}'. Switch to 'copilot' or 'autonomous' to allow."
    act = str((args or {}).get("action") or "").lower().strip()
    if act in blocked_actions:
        return False, f"Blocked in 'safe' mode: '{tool_name}.{act}'. Switch to 'copilot' or 'autonomous' to allow."
    return True, ""


def _sanitize_args(args: dict | None) -> dict:
    clean = {}
    for k, v in (args or {}).items():
        if any(s in str(k).lower() for s in _SENSITIVE_KEYS):
            clean[k] = "***"
        else:
            s = str(v)
            clean[k] = (s[:120] + "…") if len(s) > 120 else v
    return clean


def record_audit(tool_name: str, args: dict | None, result: str, status: str = "ok") -> None:
    """Append a tamper-evident SHA-256 hash-chained audit record."""
    if tool_name in ("save_memory", "recall_memory"):
        return
    with _LOCK:
        AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        prev_hash = "GENESIS"
        if AUDIT_PATH.exists():
            try:
                lines = [ln for ln in AUDIT_PATH.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if lines:
                    prev_hash = json.loads(lines[-1]).get("entry_hash", "GENESIS")
            except Exception:
                prev_hash = "GENESIS"

        body = {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "mode": get_permission_mode(),
            "tool": tool_name,
            "args": _sanitize_args(args),
            "status": status,
            "result": str(result or "")[:180],
            "prev_hash": prev_hash,
        }
        canonical = json.dumps(body, sort_keys=True, ensure_ascii=False)
        body["entry_hash"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
        with AUDIT_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(body, ensure_ascii=False) + "\n")


def read_audit(limit: int = 12) -> list[dict]:
    if not AUDIT_PATH.exists():
        return []
    lines = [ln for ln in AUDIT_PATH.read_text(encoding="utf-8").splitlines() if ln.strip()]
    out = []
    for ln in lines[-max(1, limit):]:
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return list(reversed(out))


def verify_audit_chain() -> tuple[bool, int]:
    """Verify hash-chain integrity across all audit entries. Returns (ok, checked_count)."""
    if not AUDIT_PATH.exists():
        return True, 0
    lines = [ln for ln in AUDIT_PATH.read_text(encoding="utf-8").splitlines() if ln.strip()]
    expected_prev = "GENESIS"
    for idx, ln in enumerate(lines, 1):
        rec = json.loads(ln)
        if rec.get("prev_hash") != expected_prev:
            return False, idx
        recorded_hash = rec.pop("entry_hash", "")
        canonical = json.dumps(rec, sort_keys=True, ensure_ascii=False)
        actual_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
        if recorded_hash != actual_hash:
            return False, idx
        expected_prev = recorded_hash
    return True, len(lines)


# ── Teach-by-Example Workflow Macros ───────────────────────────────────────────

_RECORDING_NAME: str | None = None
_RECORDING_STEPS: list[dict] = []


def start_recording(name: str) -> str:
    global _RECORDING_NAME, _RECORDING_STEPS
    clean = (name or "").strip()
    if not clean:
        return "Provide a macro name to start recording."
    _RECORDING_NAME = clean
    _RECORDING_STEPS = []
    return f"Recording workflow macro '{clean}'. Perform your commands, then say stop recording."


def maybe_record_step(tool_name: str, args: dict | None) -> None:
    if _RECORDING_NAME is None:
        return
    if tool_name in ("workflow_governor", "save_memory", "recall_memory"):
        return
    _RECORDING_STEPS.append({"tool": tool_name, "args": dict(args or {})})


def stop_recording() -> str:
    global _RECORDING_NAME, _RECORDING_STEPS
    if _RECORDING_NAME is None:
        return "Not currently recording a macro."
    name = _RECORDING_NAME
    steps = list(_RECORDING_STEPS)
    _RECORDING_NAME = None
    _RECORDING_STEPS = []
    if not steps:
        return f"Stopped recording '{name}' (0 steps recorded; nothing saved)."
    save_macro(name, steps)
    return f"Saved macro '{name}' with {len(steps)} step(s)."


def _load_macros() -> dict[str, list[dict]]:
    if not MACROS_PATH.exists():
        return {}
    try:
        data = json.loads(MACROS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_macro(name: str, steps: list[dict]) -> None:
    with _LOCK:
        macros = _load_macros()
        macros[name.strip().lower()] = steps
        MACROS_PATH.parent.mkdir(parents=True, exist_ok=True)
        MACROS_PATH.write_text(json.dumps(macros, indent=2, ensure_ascii=False), encoding="utf-8")


def list_macros() -> dict[str, list[dict]]:
    return _load_macros()


def delete_macro(name: str) -> bool:
    key = (name or "").strip().lower()
    with _LOCK:
        macros = _load_macros()
        if key not in macros:
            return False
        del macros[key]
        MACROS_PATH.write_text(json.dumps(macros, indent=2, ensure_ascii=False), encoding="utf-8")
        return True
