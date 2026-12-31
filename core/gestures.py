"""Air-Gesture Recognition Engine using MediaPipe Tasks HandLandmarker (mp >= 0.10 / 1.0+).

Supports:
  - Pure normalized 21-landmark classification (`pinch`, `open_palm`, `fist`, `peace`,
    `point`, `thumb_up`) independent of camera distance.
  - Horizontal wrist velocity swipe detection (`swipe_left`, `swipe_right`).
  - Temporal debouncing + cooldowns + smoothed air-mouse cursor mapping.
  - Optional background webcam loop (`AirGestureController`) with clean start/stop.
"""
from __future__ import annotations

import collections
import math
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

try:
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/"
    "hand_landmarker/hand_landmarker/float16/1/hand_landmarker.task"
)
MODEL_PATH = _base_dir() / "config" / "models" / "hand_landmarker.task"


@dataclass
class LandmarkPt:
    x: float
    y: float
    z: float = 0.0


def ensure_hand_model(timeout: int = 35) -> Path:
    """Download MediaPipe `hand_landmarker.task` once (~7.5 MB) if missing."""
    if MODEL_PATH.exists() and MODEL_PATH.stat().st_size > 100_000:
        return MODEL_PATH
    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(MODEL_URL, headers={"User-Agent": "JarvisGesture/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
    if len(data) < 100_000:
        raise RuntimeError(f"Downloaded hand_landmarker.task too small ({len(data)} bytes)")
    tmp = MODEL_PATH.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(MODEL_PATH)
    return MODEL_PATH


def _dist(a, b) -> float:
    return math.hypot(float(a.x) - float(b.x), float(a.y) - float(b.y))


def classify_hand_gesture(landmarks: Sequence) -> tuple[str, tuple[float, float]]:
    """Classify 21 hand landmarks into a discrete gesture label + index-tip `(x, y)`."""
    if not landmarks or len(landmarks) < 21:
        return "none", (0.5, 0.5)

    wrist = landmarks[0]
    mid_mcp = landmarks[9]
    palm_size = max(0.05, _dist(wrist, mid_mcp))

    # Finger extension via tip-vs-PIP y distance (works naturally for upright hand)
    index_up = float(landmarks[8].y) < float(landmarks[6].y) - 0.02
    middle_up = float(landmarks[12].y) < float(landmarks[10].y) - 0.02
    ring_up = float(landmarks[16].y) < float(landmarks[14].y) - 0.02
    pinky_up = float(landmarks[20].y) < float(landmarks[18].y) - 0.02

    # Thumb extended upwards relative to thumb IP & palm
    thumb_up_dir = float(landmarks[4].y) < float(landmarks[3].y) - 0.03 and _dist(landmarks[4], mid_mcp) > palm_size * 0.45

    pinch_ratio = _dist(landmarks[4], landmarks[8]) / palm_size
    tip_xy = (float(landmarks[8].x), float(landmarks[8].y))

    if pinch_ratio < 0.34:
        return "pinch", tip_xy
    if index_up and middle_up and ring_up and pinky_up:
        return "open_palm", tip_xy
    if index_up and middle_up and not ring_up and not pinky_up:
        return "peace", tip_xy
    if index_up and not middle_up and not ring_up and not pinky_up:
        return "point", tip_xy
    if not index_up and not middle_up and not ring_up and not pinky_up:
        if thumb_up_dir and float(landmarks[4].y) < float(landmarks[5].y):
            return "thumb_up", tip_xy
        return "fist", tip_xy

    return "other", tip_xy


class GestureTracker:
    """Debounces hand gestures, detects swipes, and enforces per-gesture cooldowns."""

    def __init__(self, hold_frames: int = 3, cooldown_s: float = 1.4):
        self.hold_frames = max(2, int(hold_frames))
        self.cooldown_s = float(cooldown_s)
        self._last_raw = "none"
        self._streak = 0
        self._cooldowns: dict[str, float] = {}
        self._wrist_hist: collections.deque[tuple[float, float]] = collections.deque(maxlen=8)
        self._cursor_xy: tuple[float, float] | None = None

    def update(self, landmarks: Sequence, now: float | None = None) -> dict:
        ts = time.monotonic() if now is None else float(now)
        gesture, tip_xy = classify_hand_gesture(landmarks)

        # Horizontal swipe detection from wrist motion
        swipe = None
        if landmarks and len(landmarks) >= 21:
            wx = float(landmarks[0].x)
            self._wrist_hist.append((ts, wx))
            if len(self._wrist_hist) >= 5:
                t0, x0 = self._wrist_hist[0]
                dt = ts - t0
                dx = wx - x0
                if 0.08 <= dt <= 0.65 and abs(dx) >= 0.22:
                    swipe = "swipe_right" if dx > 0 else "swipe_left"
                    self._wrist_hist.clear()
        else:
            self._wrist_hist.clear()

        if gesture == self._last_raw and gesture not in ("none", "other"):
            self._streak += 1
        else:
            self._last_raw = gesture
            self._streak = 1 if gesture not in ("none", "other") else 0

        triggered = None
        if swipe and ("swipe" not in self._cooldowns or (ts - self._cooldowns["swipe"]) >= self.cooldown_s):
            self._cooldowns["swipe"] = ts
            triggered = swipe
        elif (
            gesture in ("pinch", "open_palm", "peace", "fist", "thumb_up")
            and self._streak == self.hold_frames
            and (gesture not in self._cooldowns or (ts - self._cooldowns[gesture]) >= self.cooldown_s)
        ):
            self._cooldowns[gesture] = ts
            triggered = gesture

        # Smoothed normalized cursor position in [0, 1]
        if self._cursor_xy is None:
            self._cursor_xy = tip_xy
        else:
            a = 0.35
            self._cursor_xy = (
                (1.0 - a) * self._cursor_xy[0] + a * tip_xy[0],
                (1.0 - a) * self._cursor_xy[1] + a * tip_xy[1],
            )

        return {
            "gesture": gesture,
            "triggered": triggered,
            "cursor_norm": self._cursor_xy,
        }


class AirGestureController:
    """Runs background webcam capture + MediaPipe HandLandmarker + desktop actions."""

    def __init__(self, log_cb: Callable[[str], None] | None = None):
        self._log_cb = log_cb
        self._mode = "media"    # 'media' | 'presentation' | 'air_mouse'
        self._running = False
        self._thread: threading.Thread | None = None
        self._tracker = GestureTracker()
        self._last_action = ""

    @property
    def running(self) -> bool:
        return self._running

    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> str:
        m = (mode or "media").strip().lower()
        if m not in ("media", "presentation", "air_mouse"):
            m = "media"
        self._mode = m
        return self._mode

    def _log(self, msg: str) -> None:
        print(f"[Gesture] {msg}")
        if self._log_cb:
            try:
                self._log_cb(f"[Gesture] {msg}")
            except Exception:
                pass

    def _dispatch_event(self, evt: dict) -> None:
        import pyautogui
        trig = evt.get("triggered")
        if self._mode == "air_mouse" and evt.get("gesture") == "point":
            sw, sh = pyautogui.size()
            nx, ny = evt["cursor_norm"]
            # Mirror horizontally & clamp active box [0.15..0.85] -> full screen
            mx = max(0.0, min(1.0, ((1.0 - nx) - 0.15) / 0.70))
            my = max(0.0, min(1.0, (ny - 0.15) / 0.70))
            pyautogui.moveTo(int(mx * (sw - 1)), int(my * (sh - 1)), _pause=False)

        if not trig:
            return

        self._last_action = f"{self._mode}:{trig}"
        self._log(f"Detected {trig} ({self._mode})")

        if self._mode == "air_mouse":
            if trig == "pinch":
                pyautogui.click()
            elif trig == "peace":
                pyautogui.scroll(-320)
            elif trig == "open_palm":
                pyautogui.press("playpause")
        elif self._mode == "presentation":
            if trig == "swipe_right" or trig == "pinch":
                pyautogui.press("right")
            elif trig == "swipe_left":
                pyautogui.press("left")
            elif trig == "open_palm":
                pyautogui.press("b")
            elif trig == "peace":
                pyautogui.press("f5")
        else:  # media mode
            if trig == "open_palm":
                pyautogui.press("playpause")
            elif trig == "pinch":
                pyautogui.press("volumemute")
            elif trig == "thumb_up":
                pyautogui.press("volumeup", presses=2)
            elif trig == "fist":
                pyautogui.press("volumedown", presses=2)
            elif trig == "swipe_right":
                pyautogui.press("nexttrack")
            elif trig == "swipe_left":
                pyautogui.press("prevtrack")
            elif trig == "peace":
                pyautogui.hotkey("ctrl", "tab")

    def start(self, mode: str | None = None) -> str:
        if mode:
            self.set_mode(mode)
        if self._running:
            return f"Air-Gesture controller already active (mode={self._mode})."

        model_file = ensure_hand_model()
        self._running = True
        self._thread = threading.Thread(
            target=self._loop, args=(model_file,), daemon=True, name="AirGestureThread"
        )
        self._thread.start()
        return f"Air-Gesture controller started (mode={self._mode}). Use stop to turn off webcam tracking."

    def stop(self) -> str:
        if not self._running:
            return "Air-Gesture controller is not running."
        self._running = False
        if self._thread:
            self._thread.join(timeout=2.5)
            self._thread = None
        return "Air-Gesture controller stopped."

    def status(self) -> str:
        return (
            f"Air-Gesture running={self._running}, mode={self._mode}, "
            f"model_cached={MODEL_PATH.exists()}, last={self._last_action or 'none'}"
        )

    def _loop(self, model_file: Path) -> None:
        try:
            import cv2
            import mediapipe as mp
            from mediapipe.tasks import python as mp_python
            from mediapipe.tasks.python import vision as mp_vision
            from actions.screen_processor import _cv2_backend, _get_camera_index

            opts = mp_vision.HandLandmarkerOptions(
                base_options=mp_python.BaseOptions(model_asset_path=str(model_file)),
                num_hands=1,
                min_hand_detection_confidence=0.55,
                min_hand_presence_confidence=0.55,
                min_tracking_confidence=0.55,
            )
            landmarker = mp_vision.HandLandmarker.create_from_options(opts)
            cap = cv2.VideoCapture(_get_camera_index(), _cv2_backend())
            if not cap.isOpened():
                self._log("Could not open webcam for Air-Gesture tracking.")
                self._running = False
                return
            try:
                while self._running:
                    ret, frame = cap.read()
                    if not ret or frame is None:
                        time.sleep(0.05)
                        continue
                    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    mp_img = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
                    res = landmarker.detect(mp_img)
                    if res.hand_landmarks:
                        evt = self._tracker.update(res.hand_landmarks[0])
                        self._dispatch_event(evt)
                    time.sleep(0.035)
            finally:
                cap.release()
                landmarker.close()
        except Exception as exc:
            self._log(f"Air-Gesture stopped with error: {exc}")
        finally:
            self._running = False


_CONTROLLER: AirGestureController | None = None


def get_gesture_controller(log_cb: Callable[[str], None] | None = None) -> AirGestureController:
    global _CONTROLLER
    if _CONTROLLER is None:
        _CONTROLLER = AirGestureController(log_cb=log_cb)
    elif log_cb is not None:
        _CONTROLLER._log_cb = log_cb
    return _CONTROLLER
