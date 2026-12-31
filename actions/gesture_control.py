"""Air-Gesture ("Tony Stark") Webcam Controller action for JARVIS."""
from __future__ import annotations

from core.gestures import get_gesture_controller


def gesture_control(parameters: dict = None, player=None, session_memory=None) -> str:
    params = parameters or {}
    action = str(params.get("action") or "status").lower().strip()
    mode = params.get("mode")
    log_cb = (lambda msg: player.write_log(msg)) if player else None
    ctrl = get_gesture_controller(log_cb=log_cb)

    try:
        if action == "start":
            return ctrl.start(mode=mode)
        if action == "stop":
            return ctrl.stop()
        if action == "set_mode":
            if not mode:
                return "Specify mode: 'media', 'presentation', or 'air_mouse'."
            new_mode = ctrl.set_mode(str(mode))
            return f"Air-Gesture mode switched to '{new_mode}'."
        if action == "status":
            return ctrl.status()
        return "Unknown gesture_control action. Use: start, stop, set_mode, status."
    except Exception as exc:
        return f"gesture_control '{action}' failed: {exc}"


TOOL = {
    "name": "gesture_control",
    "description": (
        "Touchless MediaPipe webcam Air-Gesture controller (`start`, `stop`, `set_mode`, `status`). "
        "Modes: `media` (open palm play/pause, swipe next/prev, thumb volume up, pinch mute), "
        "`presentation` (swipe/pinch slides), or `air_mouse` (point cursor, pinch click)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["start", "stop", "set_mode", "status"],
                "description": "Gesture controller action.",
            },
            "mode": {
                "type": "STRING",
                "enum": ["media", "presentation", "air_mouse"],
                "description": "Gesture mapping mode (default 'media').",
            },
        },
        "required": ["action"],
    },
    "handler": gesture_control,
}
