"""
Local wake-word detection for JARVIS ("Hey Jarvis").

Design goals:
  • ZERO cost when the feature is off — openwakeword is imported ONLY inside
    start()/install helpers, never at module load.
  • ZERO latency on the audio path — the microphone callback only ever does a
    cheap, non-blocking queue push (feed()); inference runs in its own thread.
  • Soft-speech & accent friendly — applies gentle adaptive RMS gain on quiet
    speech before wake inference, buffers a short pre-roll ring so commands
    spoken in one breath ("Hey Jarvis, open Chrome") aren't clipped, and resets
    model state cleanly across sleep/wake transitions.
"""
from __future__ import annotations

import collections
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

# Pretrained openwakeword model that listens for "Hey Jarvis".
WAKE_MODEL = "hey_jarvis"
# Sensitivity presets -> detection threshold in [0, 1].
SENSITIVITY_THRESHOLDS = {
    "low":    0.62,
    "medium": 0.50,
    "high":   0.42,
    "ultra":  0.34,
}
DEFAULT_THRESHOLD = SENSITIVITY_THRESHOLDS["medium"]
# Mic frames arrive at 16 kHz int16; openwakeword runs natively on 80 ms (1280 samples).
SAMPLE_RATE = 16000
_OWW_FRAME_SAMPLES = 1280
# Cooldown (seconds) between consecutive detections so one utterance fires once.
_DETECT_COOLDOWN = 1.6


def threshold_for_sensitivity(level: str) -> float:
    return SENSITIVITY_THRESHOLDS.get((level or "").strip().lower(), DEFAULT_THRESHOLD)


def play_chime(kind: str = "wake", output_device=None) -> None:
    """Play a brief, non-blocking tone so the user knows JARVIS woke/slept."""
    def _worker():
        try:
            import numpy as np
            import sounddevice as sd

            sr = 24000
            tones = (
                [(660.0, 0.055), (880.0, 0.075)]
                if kind == "wake"
                else [(520.0, 0.055), (390.0, 0.070)]
            )
            parts = []
            for freq, dur in tones:
                n = int(sr * dur)
                t = np.linspace(0.0, dur, n, endpoint=False, dtype=np.float32)
                # Smooth fade in/out envelope to eliminate clicks
                env = np.sin(np.pi * np.arange(n, dtype=np.float32) / max(1, n))
                parts.append(0.14 * env * np.sin(2.0 * np.pi * freq * t))
            pcm = (np.concatenate(parts) * 32767.0).astype(np.int16)
            sd.play(pcm, samplerate=sr, device=output_device, blocking=True)
        except Exception:
            if sys.platform == "win32":
                try:
                    import winsound
                    if kind == "wake":
                        winsound.Beep(660, 55)
                        winsound.Beep(880, 75)
                    else:
                        winsound.Beep(520, 55)
                except Exception:
                    pass

    threading.Thread(target=_worker, daemon=True, name="WakeChime").start()


def is_installed() -> bool:
    """True if the openwakeword package is importable (no model check)."""
    try:
        import importlib.util
        return importlib.util.find_spec("openwakeword") is not None
    except Exception:
        return False


def is_ready() -> bool:
    """True if openwakeword is installed AND its model files are present on disk."""
    if not is_installed():
        return False
    try:
        import openwakeword
        models_dir = Path(openwakeword.__file__).resolve().parent / "resources" / "models"
        if not models_dir.is_dir():
            return False
        has_wake = (any(models_dir.glob(f"{WAKE_MODEL}*.onnx"))
                    or any(models_dir.glob(f"{WAKE_MODEL}*.tflite")))
        has_mel = (any(models_dir.glob("melspectrogram*.onnx"))
                   or any(models_dir.glob("melspectrogram*.tflite")))
        has_emb = (any(models_dir.glob("embedding_model*.onnx"))
                   or any(models_dir.glob("embedding_model*.tflite")))
        return bool(has_wake and has_mel and has_emb)
    except Exception:
        return False


def install_and_download(logger: Callable[[str], None] = print) -> tuple[bool, str]:
    """
    One-click setup for the UI button: pip-install openwakeword if missing, then
    download the wake model. Returns (ok, message). Never raises.
    """
    try:
        if not is_installed():
            logger("Wake word: installing openwakeword (one-time)…")
            r = subprocess.run(
                [sys.executable, "-m", "pip", "install", "openwakeword"],
                capture_output=True, text=True,
            )
            if r.returncode != 0:
                tail = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or [""]
                return False, f"pip install failed: {tail[0][:160]}"
        logger("Wake word: downloading models…")
        try:
            import openwakeword.utils as _u
            try:
                _u.download_models([WAKE_MODEL])
            except TypeError:
                _u.download_models()
        except Exception as e:
            return False, f"model download failed: {e}"

        if not is_ready():
            return False, "installed, but the wake model could not be loaded."
        logger("Wake word: ready.")
        return True, "Wake word installed and ready."
    except Exception as e:
        return False, f"setup error: {e}"


class SpeechEnergyVAD:
    """Lightweight adaptive noise-floor Voice Activity Detector (no heavy deps)."""

    def __init__(self, initial_noise_rms: float = 40.0):
        self.noise_rms = float(initial_noise_rms)

    def analyze(self, frame_int16) -> tuple[bool, float]:
        """Update noise estimate and return (is_speech, rms)."""
        import numpy as np
        x = np.asarray(frame_int16, dtype=np.float32)
        rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
        gate = max(48.0, self.noise_rms * 2.15)
        is_speech = rms >= gate
        if not is_speech:
            # Quiet room lowers baseline quicker; higher hum rises gently
            alpha = 0.08 if rms < self.noise_rms else 0.015
            self.noise_rms = max(12.0, min(600.0, (1.0 - alpha) * self.noise_rms + alpha * rms))
        return is_speech, rms


class WakeWordDetector:
    """
    Runs the wake model in a dedicated thread. The mic thread calls feed() with
    raw int16 frames; detections invoke on_detect() (called from this thread).
    """

    def __init__(self, on_detect: Callable[[], None],
                 threshold: float = DEFAULT_THRESHOLD,
                 logger: Callable[[str], None] = print):
        self._on_detect = on_detect
        self._threshold = float(threshold)
        self._logger    = logger
        self._queue: queue.Queue = queue.Queue(maxsize=80)
        # Keep ~1.1 s of recent raw PCM frames so commands spoken immediately
        # after "Hey Jarvis" in one breath can be forwarded without clipping.
        self._preroll: collections.deque[bytes] = collections.deque(maxlen=18)
        self._preroll_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._running = False
        self._model = None
        self._ready = False
        self._last_detect_at = 0.0
        self._reset_requested = False
        self._vad = SpeechEnergyVAD()

    @property
    def noise_floor(self) -> float:
        return round(self._vad.noise_rms, 1)

    def set_threshold(self, threshold: float) -> None:
        self._threshold = max(0.08, min(0.90, float(threshold)))

    def get_threshold(self) -> float:
        return self._threshold

    def start(self) -> bool:
        """Load the model and spawn the inference thread. Returns True on success."""
        if self._running:
            return True
        try:
            from openwakeword.model import Model
            self._model = Model(wakeword_models=[WAKE_MODEL], inference_framework="onnx")
        except Exception as e:
            self._logger(f"Wake word: could not load model — {e}")
            self._model = None
            return False
        self._running = True
        self._ready = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="WakeWordThread")
        self._thread.start()
        self._logger("Wake word: listening for 'Hey Jarvis'.")
        return True

    def stop(self) -> None:
        self._running = False
        try:
            self._queue.put_nowait(None)
        except Exception:
            pass
        self._model = None
        self._ready = False

    def reset(self) -> None:
        """Clear queued audio, pre-roll, and request model state reset when sleeping."""
        self._drain()
        with self._preroll_lock:
            self._preroll.clear()
        self._reset_requested = True

    def pop_preroll(self) -> list[bytes]:
        """Return and clear the most recent raw PCM frames around wake detection."""
        with self._preroll_lock:
            frames = list(self._preroll)
            self._preroll.clear()
            return frames

    @property
    def ready(self) -> bool:
        return self._ready

    def feed(self, frame_int16) -> None:
        """Called from the mic callback (real-time thread). Non-blocking."""
        if not self._running:
            return
        try:
            data = frame_int16[:, 0].copy() if getattr(frame_int16, "ndim", 1) > 1 else frame_int16.copy()
            raw = data.tobytes()
            with self._preroll_lock:
                self._preroll.append(raw)
            self._queue.put_nowait(data)
        except queue.Full:
            pass
        except Exception:
            pass

    @staticmethod
    def _boost_soft_speech(frame_np):
        """Apply gentle adaptive gain ONLY for soft speech (RMS 55..1100), leaving
        quiet room noise (<55) unamplified so background hum never false-triggers."""
        import numpy as np
        x = frame_np.astype(np.float32)
        rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
        if 55.0 <= rms < 1100.0:
            target_rms = 1100.0
            gain = min(2.2, target_rms / rms)
            x = np.clip(x * gain, -32768.0, 32767.0)
        return x.astype(np.int16)

    def _loop(self) -> None:
        import numpy as np
        pcm_buf = np.empty(0, dtype=np.int16)
        hit_streak = 0
        while self._running:
            try:
                frame = self._queue.get()
                if frame is None or not self._running:
                    break
                if self._reset_requested:
                    self._reset_requested = False
                    pcm_buf = np.empty(0, dtype=np.int16)
                    hit_streak = 0
                    if self._model is not None and hasattr(self._model, "reset"):
                        try:
                            self._model.reset()
                        except Exception:
                            pass

                raw_np = np.asarray(frame, dtype=np.int16)
                is_speech, rms = self._vad.analyze(raw_np)
                boosted = self._boost_soft_speech(raw_np) if is_speech else raw_np
                pcm_buf = np.concatenate((pcm_buf, boosted)) if pcm_buf.size else boosted

                # Process in openwakeword's optimal 1280-sample (80 ms) chunks
                while pcm_buf.size >= _OWW_FRAME_SAMPLES:
                    chunk = pcm_buf[:_OWW_FRAME_SAMPLES]
                    pcm_buf = pcm_buf[_OWW_FRAME_SAMPLES:]

                    scores = self._model.predict(chunk)
                    score = 0.0
                    if isinstance(scores, dict):
                        for k, v in scores.items():
                            if "jarvis" in k.lower():
                                score = max(score, float(v))
                        if score == 0.0 and scores:
                            score = max(float(v) for v in scores.values())

                    if score >= self._threshold * 0.88:
                        hit_streak += 1
                    else:
                        hit_streak = 0

                    now = time.monotonic()
                    strong_peak = score >= min(0.85, self._threshold + 0.12)
                    confirmed = (score >= self._threshold and hit_streak >= 2) or strong_peak
                    if confirmed and (now - self._last_detect_at) >= _DETECT_COOLDOWN:
                        self._last_detect_at = now
                        hit_streak = 0
                        self._drain()
                        pcm_buf = np.empty(0, dtype=np.int16)
                        if hasattr(self._model, "reset"):
                            try:
                                self._model.reset()
                            except Exception:
                                pass
                        print(f"[Wake] Triggered 'Hey Jarvis' (score={score:.2f}, thresh={self._threshold:.2f})")
                        try:
                            self._on_detect()
                        except Exception as e:
                            self._logger(f"Wake word: on_detect error — {e}")
                        break
            except Exception as e:
                self._logger(f"Wake word: inference error — {e}")

    def _drain(self) -> None:
        try:
            while True:
                self._queue.get_nowait()
        except Exception:
            pass
