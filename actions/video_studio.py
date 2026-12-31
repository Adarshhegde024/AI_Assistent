"""
actions/video_studio.py — JARVIS AI Filmmaking & Video Editing Studio.

Capabilities:
  Editing:
    trim, merge, speed, aspect_ratio, color_grade, add_text, add_music,
    auto_subtitles, highlights, to_gif, rotate, reverse, slideshow
  Filmmaking:
    write_script, generate_scene, create_film (end-to-end storyboard ->
    AI visuals / Veo / Imagen + Ken Burns motion -> EdgeTTS voiceover ->
    subtitles -> color grade -> final MP4 in Desktop/JarvisFilms/)
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

try:
    import truststore as _truststore
    _truststore.inject_into_ssl()
except Exception:
    pass

_WIN_HIDE: dict = (
    {"creationflags": subprocess.CREATE_NO_WINDOW}
    if sys.platform == "win32" else {}
)


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


def _get_api_key() -> str:
    cfg = json.loads((_base_dir() / "config" / "api_keys.json").read_text(encoding="utf-8"))
    return cfg["gemini_api_key"]


def _films_dir() -> Path:
    d = Path.home() / "Desktop" / "JarvisFilms"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _ffmpeg() -> str:
    sys_bin = shutil.which("ffmpeg")
    if sys_bin:
        return sys_bin
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            return exe
    except Exception:
        pass
    raise RuntimeError(
        "FFmpeg is not available. Run: pip install imageio-ffmpeg"
    )


def _run_ffmpeg(args: list[str], timeout: int = 900) -> subprocess.CompletedProcess:
    cmd = [_ffmpeg(), "-y", *args]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **_WIN_HIDE)
    if res.returncode != 0:
        tail = (res.stderr or res.stdout or "").strip().splitlines()[-6:]
        raise RuntimeError("FFmpeg error: " + " | ".join(tail))
    return res


_VIDEO_ENC_CACHE: list[str] | None = None


def _video_enc_args() -> list[str]:
    """Return fastest verified H.264 encoder flags (NVENC GPU if functional, else veryfast x264)."""
    global _VIDEO_ENC_CACHE
    if _VIDEO_ENC_CACHE is not None:
        return list(_VIDEO_ENC_CACHE)
    probe_out = Path(tempfile.mktemp(suffix=".mp4"))
    try:
        res = subprocess.run(
            [
                _ffmpeg(), "-y", "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.2",
                "-c:v", "h264_nvenc", "-preset", "p4", "-cq", "22", "-pix_fmt", "yuv420p",
                str(probe_out),
            ],
            capture_output=True, text=True, timeout=8, **_WIN_HIDE,
        )
        if res.returncode == 0 and probe_out.exists() and probe_out.stat().st_size > 200:
            _VIDEO_ENC_CACHE = ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "22"]
            return list(_VIDEO_ENC_CACHE)
    except Exception:
        pass
    finally:
        probe_out.unlink(missing_ok=True)
    _VIDEO_ENC_CACHE = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-threads", "0"]
    return list(_VIDEO_ENC_CACHE)


def _video_info_cv2(path: Path) -> dict:
    """Probe width, height, fps, duration without requiring ffprobe."""
    info = {"width": 1280, "height": 720, "fps": 30.0, "duration": 0.0}
    try:
        import cv2
        cap = cv2.VideoCapture(str(path))
        if cap.isOpened():
            w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 1280)
            h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 720)
            fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
            frames = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0)
            cap.release()
            if w > 0 and h > 0:
                info["width"], info["height"] = w, h
            if fps > 0:
                info["fps"] = fps
            if frames > 0 and fps > 0:
                info["duration"] = frames / fps
    except Exception:
        pass
    return info


def _has_audio_stream(path: Path) -> bool:
    """Check via ffmpeg stderr probe whether input contains an audio stream."""
    try:
        res = subprocess.run(
            [_ffmpeg(), "-i", str(path)],
            capture_output=True, text=True, timeout=15, **_WIN_HIDE,
        )
        return "Audio:" in (res.stderr or "")
    except Exception:
        return False


def _out_file(src: Path | None, tag: str, ext: str = ".mp4") -> Path:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    if src is not None:
        stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", src.stem)[:32]
        return src.parent / f"{stem}_{tag}_{ts}{ext}"
    safe_tag = re.sub(r"[^a-zA-Z0-9_-]+", "_", tag)[:36]
    return _films_dir() / f"{safe_tag}_{ts}{ext}"


def _log(player, msg: str) -> None:
    print(f"[VideoStudio] {msg}")
    if player:
        try:
            player.write_log(f"[Studio] {msg}")
        except Exception:
            pass


# ── Pillow text overlay / title card helpers ─────────────────────────────────

def _load_font(size: int):
    from PIL import ImageFont
    candidates = [
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\arial.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
    for fp in candidates:
        if Path(fp).exists():
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _render_text_overlay_png(
    width: int,
    height: int,
    text: str,
    position: str = "bottom",
    font_size: int = 44,
    color: str = "#FFFFFF",
    box: bool = True,
) -> Path:
    """Render crisp transparent PNG overlay for FFmpeg (avoids fontconfig bugs)."""
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = _load_font(max(18, font_size))
    wrapped = textwrap.fill(text.strip(), width=max(16, int(width / max(12, font_size * 0.58))))
    bbox = draw.multiline_textbbox((0, 0), wrapped, font=font, align="center")
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]

    x = (width - tw) // 2
    if position == "top":
        y = int(height * 0.08)
    elif position == "center":
        y = (height - th) // 2
    else:
        y = int(height * 0.88) - th

    if box:
        pad_x, pad_y = 26, 14
        draw.rounded_rectangle(
            [x - pad_x, y - pad_y, x + tw + pad_x, y + th + pad_y],
            radius=12,
            fill=(0, 8, 16, 185),
            outline=(0, 212, 255, 130),
            width=2,
        )

    # Subtle drop shadow + main text
    draw.multiline_text((x + 2, y + 2), wrapped, font=font, fill=(0, 0, 0, 210), align="center")
    draw.multiline_text((x, y), wrapped, font=font, fill=color, align="center")

    tmp = Path(tempfile.mktemp(suffix=".png"))
    img.save(tmp, "PNG")
    return tmp


def _chunk_caption_segments(text: str, duration: float, max_words: int = 6) -> list[tuple[float, float, str]]:
    """Split narration into punchy timed subtitle phrases across the clip."""
    words = (text or "").strip().split()
    if not words:
        return []
    if len(words) <= max_words:
        return [(0.15, max(0.4, duration - 0.10), " ".join(words))]
    chunks = [" ".join(words[i:i + max_words]) for i in range(0, len(words), max_words)]
    total_w = max(1, sum(len(c) for c in chunks))
    usable = max(0.8, duration - 0.25)
    t_cur = 0.12
    out: list[tuple[float, float, str]] = []
    for idx, chunk in enumerate(chunks):
        span = usable * (len(chunk) / total_w)
        t_end = (duration - 0.08) if idx == len(chunks) - 1 else min(duration - 0.10, t_cur + max(0.6, span))
        out.append((t_cur, max(t_cur + 0.35, t_end), chunk))
        t_cur = t_end
    return out


def _render_title_card(title: str, subtitle: str, width: int, height: int, duration: float = 2.6) -> Path:
    """Create a sleek cinematic title card MP4 clip with silent audio track."""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (width, height), (4, 9, 18))
    draw = ImageDraw.Draw(img)
    # Subtle vertical gradient
    for row in range(height):
        frac = row / max(1, height - 1)
        r = int(4 + 14 * math.sin(frac * math.pi))
        g = int(10 + 28 * math.sin(frac * math.pi))
        b = int(20 + 46 * math.sin(frac * math.pi))
        draw.line([(0, row), (width, row)], fill=(r, g, b))

    f_title = _load_font(max(36, int(width * 0.045)))
    f_sub = _load_font(max(20, int(width * 0.022)))

    t_wrap = textwrap.fill(title.strip().upper(), width=24)
    tb = draw.multiline_textbbox((0, 0), t_wrap, font=f_title, align="center")
    tx = (width - (tb[2] - tb[0])) // 2
    ty = int(height * 0.40) - (tb[3] - tb[1]) // 2
    draw.multiline_text((tx, ty), t_wrap, font=f_title, fill=(225, 248, 255), align="center")

    if subtitle.strip():
        sb = draw.textbbox((0, 0), subtitle.strip(), font=f_sub)
        sx = (width - (sb[2] - sb[0])) // 2
        sy = ty + (tb[3] - tb[1]) + 28
        draw.text((sx, sy), subtitle.strip(), font=f_sub, fill=(0, 212, 255))

    png_path = Path(tempfile.mktemp(suffix=".png"))
    mp4_path = Path(tempfile.mktemp(suffix=".mp4"))
    img.save(png_path, "PNG")
    try:
        _run_ffmpeg([
            "-loop", "1", "-t", f"{duration:.2f}", "-i", str(png_path),
            "-f", "lavfi", "-t", f"{duration:.2f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-vf", f"fade=t=in:st=0:d=0.5,fade=t=out:st={max(0.2, duration - 0.5):.2f}:d=0.5,format=yuv420p",
            *_video_enc_args(), "-r", "30", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(mp4_path),
        ])
    finally:
        png_path.unlink(missing_ok=True)
    return mp4_path


# ── Ken Burns + 2.5D Parallax motion renderer (smooth 30 fps) ─────────────────

def _detect_subject_center(src_bgr) -> tuple[float, float]:
    """Return normalized (cx, cy) of the primary face/subject so zoom never crops heads."""
    try:
        import cv2
        gray = cv2.cvtColor(src_bgr, cv2.COLOR_BGR2GRAY)
        cascade_path = Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
        if cascade_path.exists():
            clf = cv2.CascadeClassifier(str(cascade_path))
            faces = clf.detectMultiScale(gray, scaleFactor=1.15, minNeighbors=5, minSize=(40, 40))
            if len(faces) > 0:
                x, y, fw, fh = max(faces, key=lambda b: b[2] * b[3])
                sh, sw = src_bgr.shape[:2]
                return ((x + fw * 0.5) / max(1, sw), (y + fh * 0.45) / max(1, sh))
    except Exception:
        pass
    return (0.5, 0.46)


def _render_ken_burns_clip(
    image_path: Path,
    duration: float,
    width: int,
    height: int,
    motion: str = "zoom_in",
    subtitle_text: str = "",
    audio_path: Optional[Path] = None,
    grade: str = "cinematic",
    parallax_hero: bool = False,
) -> Path:
    """Turn a still image into a smooth 30 fps cinematic motion clip with
    subject-aware framing, optional 2.5D bokeh parallax (for uploaded hero photos),
    subtitles, grading, and narration audio."""
    import cv2
    import numpy as np
    import random

    fps = 30
    total_frames = max(15, int(round(duration * fps)))
    src = cv2.imread(str(image_path))
    if src is None:
        src = np.zeros((height, width, 3), dtype=np.uint8)
        src[:] = (18, 12, 8)

    # Focus on detected face/subject when zooming
    subj_x, subj_y = _detect_subject_center(src)

    # Fit image cleanly onto cinematic canvas (blurred ambient fill if aspect differs)
    sh, sw = src.shape[:2]
    src_ar = sw / max(1.0, sh)
    tgt_ar = width / max(1.0, height)
    if parallax_hero and abs(src_ar - tgt_ar) > 0.25:
        # Compose blurred full-bleed backdrop + sharp centered subject card
        bg_scale = max(width / max(1, sw), height / max(1, sh)) * 1.15
        bg = cv2.resize(src, (int(sw * bg_scale), int(sh * bg_scale)), interpolation=cv2.INTER_AREA)
        bg_y0 = max(0, (bg.shape[0] - height) // 2)
        bg_x0 = max(0, (bg.shape[1] - width) // 2)
        bg_crop = cv2.GaussianBlur(bg[bg_y0:bg_y0 + height, bg_x0:bg_x0 + width], (51, 51), 0)
        bg_crop = (bg_crop.astype(np.float32) * 0.48).astype(np.uint8)

        fg_scale = min((width * 0.88) / max(1, sw), (height * 0.92) / max(1, sh))
        fg = cv2.resize(src, (int(sw * fg_scale), int(sh * fg_scale)), interpolation=cv2.INTER_LANCZOS4)
        fx0 = (width - fg.shape[1]) // 2
        fy0 = (height - fg.shape[0]) // 2
        composed = bg_crop.copy()
        composed[fy0:fy0 + fg.shape[0], fx0:fx0 + fg.shape[1]] = fg
        src = composed
        subj_x, subj_y = 0.5, 0.45

    pad_scale = 1.24
    sh, sw = src.shape[:2]
    scale = max((width * pad_scale) / max(1, sw), (height * pad_scale) / max(1, sh))
    big = cv2.resize(src, (int(sw * scale), int(sh * scale)), interpolation=cv2.INTER_LANCZOS4)
    bh, bw = big.shape[:2]

    # Subtle glowing bokeh particles for hero parallax shots
    particles = []
    if parallax_hero:
        rnd = random.Random(42)
        for _ in range(22):
            particles.append([
                rnd.uniform(0, width), rnd.uniform(0, height),
                rnd.uniform(-0.35, 0.35), rnd.uniform(-0.7, -0.2),
                rnd.uniform(3.0, 9.0), rnd.uniform(0.10, 0.26),
            ])

    raw_vid = Path(tempfile.mktemp(suffix=".mp4"))
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(raw_vid), fourcc, fps, (width, height))

    motion = (motion or "zoom_in").lower().strip()
    bar_h = int(height * 0.055) if parallax_hero else 0
    for i in range(total_frames):
        t = i / max(1, total_frames - 1)
        e = 0.5 - 0.5 * math.cos(math.pi * t)

        if motion == "zoom_out":
            zoom = 1.18 - 0.16 * e
            cx, cy = bw * (0.5 + (subj_x - 0.5) * 0.4), bh * (0.5 + (subj_y - 0.5) * 0.4)
        elif motion == "pan_left":
            zoom = 1.13
            cx = bw * (0.54 - 0.08 * e)
            cy = bh * (0.5 + (subj_y - 0.5) * 0.35)
        elif motion == "pan_right":
            zoom = 1.13
            cx = bw * (0.46 + 0.08 * e)
            cy = bh * (0.5 + (subj_y - 0.5) * 0.35)
        else:  # zoom_in
            zoom = 1.02 + 0.17 * e
            cx = bw * (0.5 + (subj_x - 0.5) * 0.45 * e)
            cy = bh * (0.5 + (subj_y - 0.5) * 0.45 * e)

        crop_w = min(bw, int(width * pad_scale / zoom))
        crop_h = min(bh, int(height * pad_scale / zoom))
        x1 = max(0, min(bw - crop_w, int(cx - crop_w / 2)))
        y1 = max(0, min(bh - crop_h, int(cy - crop_h / 2)))
        crop = big[y1 : y1 + crop_h, x1 : x1 + crop_w]
        frame = cv2.resize(crop, (width, height), interpolation=cv2.INTER_LINEAR)

        if parallax_hero and particles:
            overlay = frame.copy()
            for pt in particles:
                px = int((pt[0] + pt[2] * i) % width)
                py = int((pt[1] + pt[3] * i) % height)
                cv2.circle(overlay, (px, py), int(pt[4]), (210, 235, 255), -1)
            cv2.addWeighted(overlay, 0.22, frame, 0.78, 0, frame)
            if bar_h > 0:
                frame[:bar_h, :] = 0
                frame[-bar_h:, :] = 0

        writer.write(frame)
    writer.release()

    # Mux audio + timed dynamic captions + color grade + fades via FFmpeg
    out_mp4 = Path(tempfile.mktemp(suffix=".mp4"))
    sub_items: list[tuple[float, float, Path]] = []
    if subtitle_text.strip():
        segs = _chunk_caption_segments(subtitle_text, duration, max_words=6)
        fsize = max(26, int(width * 0.025))
        for st_t, en_t, chunk in segs:
            sub_items.append((st_t, en_t, _render_text_overlay_png(width, height, chunk, "bottom", fsize)))
    try:
        vf_parts = [_grade_filter(grade), f"fade=t=in:st=0:d=0.35,fade=t=out:st={max(0.1, duration - 0.35):.2f}:d=0.35"]
        vf_base = ",".join(p for p in vf_parts if p)

        inputs = ["-i", str(raw_vid)]
        if audio_path and audio_path.exists():
            inputs += ["-i", str(audio_path)]
        else:
            inputs += ["-f", "lavfi", "-t", f"{duration:.2f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]

        if sub_items:
            for _, _, sp in sub_items:
                inputs += ["-i", str(sp)]
            fc_parts = [f"[0:v]{vf_base}[v0]"]
            prev = "v0"
            for idx, (st_t, en_t, _) in enumerate(sub_items):
                in_idx = 2 + idx
                nxt = f"v{idx + 1}" if idx < len(sub_items) - 1 else "vout"
                suffix_fmt = ",format=yuv420p" if nxt == "vout" else ""
                fc_parts.append(
                    f"[{prev}][{in_idx}:v]overlay=0:0:enable='between(t,{st_t:.2f},{en_t:.2f})'{suffix_fmt}[{nxt}]"
                )
                prev = nxt
            cmd = inputs + [
                "-filter_complex", ";".join(fc_parts),
                "-map", "[vout]", "-map", "1:a",
                *_video_enc_args(), "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-t", f"{duration:.2f}", str(out_mp4),
            ]
        else:
            cmd = inputs + [
                "-vf", f"{vf_base},format=yuv420p",
                "-map", "0:v", "-map", "1:a",
                *_video_enc_args(), "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-t", f"{duration:.2f}", str(out_mp4),
            ]
        _run_ffmpeg(cmd)
    finally:
        raw_vid.unlink(missing_ok=True)
        for _, _, sp in sub_items:
            sp.unlink(missing_ok=True)
    return out_mp4


# ── Color Grading Presets ────────────────────────────────────────────────────

_GRADE_PRESETS: dict[str, str] = {
    "cinematic": "eq=contrast=1.12:saturation=1.08:brightness=-0.02,vignette=PI/5",
    "warm":      "colorbalance=rs=0.08:gs=0.02:bs=-0.08,eq=contrast=1.06:saturation=1.12",
    "cool":      "colorbalance=rs=-0.08:gs=0.01:bs=0.10,eq=contrast=1.08:saturation=0.95",
    "noir":      "hue=s=0,eq=contrast=1.28:brightness=-0.04,vignette=PI/4",
    "vibrant":   "eq=contrast=1.10:saturation=1.35:brightness=0.02",
    "vintage":   "colorbalance=rs=0.09:gs=0.04:bs=-0.06,eq=contrast=0.95:saturation=0.80,vignette=PI/4",
    "none":      "",
}


def _grade_filter(preset: str) -> str:
    return _GRADE_PRESETS.get((preset or "cinematic").lower().strip(), _GRADE_PRESETS["cinematic"])


# ── Voiceover synthesis (Gemini 3.8 Flash TTS -> EdgeTTS -> Windows SAPI5) ───

def _wav_duration(path: Path) -> float:
    try:
        import wave
        with wave.open(str(path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            if rate > 0:
                return frames / float(rate)
    except Exception:
        pass
    try:
        res = subprocess.run([_ffmpeg(), "-i", str(path)], capture_output=True, text=True, timeout=15, **_WIN_HIDE)
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", res.stderr or "")
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception:
        pass
    return 4.0


def _synthesize_voiceover(text: str, voice: str = "en-US-AndrewNeural") -> tuple[Path, float]:
    """Generate studio voiceover audio using EdgeTTS (neural voices, fast with
    Windows truststore), falling back to Gemini 3.8 Flash TTS or Windows SAPI5."""
    clean_text = (text or "").strip()
    out_wav = Path(tempfile.mktemp(suffix=".wav"))

    # 1. EdgeTTS primary (crisp neural narrator voices, <1s)
    try:
        import edge_tts
        out_mp3 = Path(tempfile.mktemp(suffix=".mp3"))
        from core.tts import voice_for_text
        edge_voice = voice if "-" in str(voice) else "en-US-AndrewNeural"
        edge_voice = voice_for_text(clean_text, edge_voice)

        async def _gen():
            comm = edge_tts.Communicate(clean_text, edge_voice)
            await comm.save(str(out_mp3))

        asyncio.run(_gen())
        if out_mp3.exists() and out_mp3.stat().st_size > 1000:
            return out_mp3, max(1.5, _wav_duration(out_mp3))
    except Exception as e:
        print(f"[VideoStudio] EdgeTTS fallback: {str(e)[:120]}")

    # 2. Gemini 3.8 Flash native TTS fallback
    try:
        from google import genai
        from google.genai import types
        import wave

        gvoice = voice if voice in ("Charon", "Puck", "Kore", "Fenrir", "Aoede") else "Kore"
        client = genai.Client(api_key=_get_api_key(), http_options={"api_version": "v1beta"})
        resp = client.models.generate_content(
            model="gemini-3.8-flash-tts",
            contents=clean_text,
            config=types.GenerateContentConfig(
                response_modalities=["AUDIO"],
                speech_config=types.SpeechConfig(
                    voice_config=types.VoiceConfig(
                        prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=gvoice)
                    )
                ),
            ),
        )
        raw_audio = b""
        for cand in (resp.candidates or []):
            for part in (cand.content.parts or []):
                inline = getattr(part, "inline_data", None)
                if inline and getattr(inline, "data", None):
                    raw_audio += inline.data
        if raw_audio:
            if raw_audio[:4] == b"RIFF":
                out_wav.write_bytes(raw_audio)
            else:
                with wave.open(str(out_wav), "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(24000)
                    wf.writeframes(raw_audio)
            return out_wav, max(1.5, _wav_duration(out_wav))
    except Exception as e:
        print(f"[VideoStudio] Gemini TTS fallback: {str(e)[:120]}")

    # 3. Windows offline System.Speech fallback (zero network dependency)
    if sys.platform == "win32":
        safe_txt = clean_text.replace("'", " ").replace('"', " ")
        ps = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            f"$s.SetOutputToWaveFile('{out_wav}'); "
            f"$s.Speak('{safe_txt}'); $s.Dispose()"
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, timeout=20, **_WIN_HIDE)
        if out_wav.exists() and out_wav.stat().st_size > 500:
            return out_wav, max(1.5, _wav_duration(out_wav))

    raise RuntimeError("No voiceover backend succeeded.")


def _generate_ambient_score(duration_s: float, mood: str = "cinematic") -> Path:
    """Synthesize a warm, subtle stereo ambient film score WAV (numpy/scipy)."""
    import numpy as np
    import wave

    sr = 22050
    dur = max(3.0, float(duration_s) + 1.0)
    t = np.linspace(0.0, dur, int(sr * dur), endpoint=False, dtype=np.float32)

    chords = {
        "noir":     [110.0, 130.81, 164.81, 220.0],
        "warm":     [130.81, 164.81, 196.0, 261.63],
        "cool":     [146.83, 174.61, 220.0, 293.66],
        "vibrant":  [164.81, 207.65, 246.94, 329.63],
    }.get((mood or "cinematic").lower(), [110.0, 164.81, 196.0, 246.94])

    pad = np.zeros_like(t)
    for idx, f in enumerate(chords):
        lfo = 0.7 + 0.3 * np.sin(2.0 * np.pi * (0.12 + 0.04 * idx) * t)
        pad += lfo * (0.65 * np.sin(2.0 * np.pi * f * t) + 0.25 * np.sin(2.0 * np.pi * (f * 2.002) * t))
    pad /= max(1.0, len(chords) * 1.4)

    # Gentle fade in & out
    fade_n = min(len(t) // 4, int(sr * 1.8))
    if fade_n > 0:
        pad[:fade_n] *= np.linspace(0.0, 1.0, fade_n, dtype=np.float32)
        pad[-fade_n:] *= np.linspace(1.0, 0.0, fade_n, dtype=np.float32)

    left = np.clip(pad * 0.45, -0.95, 0.95)
    right = np.clip(np.roll(pad, 350) * 0.45, -0.95, 0.95)
    stereo = np.column_stack((left, right))
    pcm = (stereo * 32767.0).astype(np.int16)

    out_wav = Path(tempfile.mktemp(suffix=".wav"))
    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return out_wav


# ── AI Visuals (Gemini Image -> Playwright HTML/SVG Scene -> Procedural) ───────

_GEMINI_IMAGE_BLOCKED = False


def _generate_html_scene_markup(prompt: str, width: int, height: int, scene_title: str = "") -> Optional[str]:
    """Use fast gemini-3.5-flash-lite to generate layered SVG/CSS scene HTML."""
    try:
        from google import genai
        client = genai.Client(api_key=_get_api_key())
        art_prompt = f"""Create a visually stunning, full-viewport ({width}x{height}) cinematic HTML+CSS+SVG illustration for this film scene.

Scene description: {prompt}
{f"Subtle mood label: {scene_title}" if scene_title else ""}

Requirements:
- Output ONLY a complete <!DOCTYPE html> document (no markdown fences, no explanation).
- Set html,body {{ margin:0; padding:0; width:{width}px; height:{height}px; overflow:hidden; background:#050814; }}.
- Use rich atmospheric gradients, radial lighting/glows, silhouettes, architecture/nature/space/characters in detailed <svg viewBox="0 0 {width} {height}"> layers, stars/particles/rain/fog, and cinematic depth.
- Keep it pure cinematic art with no large text boxes.
"""
        for _mdl in ("gemini-3.5-flash-lite", "gemini-3.5-flash"):
            try:
                resp = client.models.generate_content(model=_mdl, contents=art_prompt)
                html = (resp.text or "").strip()
                html = re.sub(r"^```[a-zA-Z]*\r?\n?", "", html)
                html = re.sub(r"\r?\n?```\s*$", "", html).strip()
                if "<html" in html.lower() or "<svg" in html.lower():
                    return html
            except Exception as _me:
                print(f"[VideoStudio] HTML scene {_mdl} error: {_me}")
    except Exception as e:
        print(f"[VideoStudio] HTML scene generation error: {e}")
    return None


def _render_html_scene_with_playwright(
    prompt: str,
    width: int,
    height: int,
    scene_title: str = "",
) -> Optional[Path]:
    """Design and screenshot a single HTML/SVG cinematic scene via Playwright."""
    html = _generate_html_scene_markup(prompt, width, height, scene_title=scene_title)
    if not html:
        return None
    try:
        from playwright.sync_api import sync_playwright
        out = Path(tempfile.mktemp(suffix=".png"))
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": width, "height": height})
            page.set_content(html, wait_until="load")
            page.screenshot(path=str(out), type="png")
            browser.close()
        if out.exists() and out.stat().st_size > 2000:
            return out
    except Exception as e:
        print(f"[VideoStudio] Playwright screenshot error: {e}")
    return None


def _validate_image_bytes(data: bytes) -> Optional[bytes]:
    if not data or len(data) < 2000:
        return None
    try:
        from PIL import Image
        import io
        im = Image.open(io.BytesIO(data))
        im.verify()
        return data
    except Exception:
        return None


def _generate_ai_image(prompt: str, aspect: str = "16:9", scene_title: str = "", seed: int = 0) -> Path:
    global _GEMINI_IMAGE_BLOCKED
    import urllib.request
    from urllib.parse import quote
    from google import genai
    from google.genai import types

    dims = {"16:9": (1280, 720), "9:16": (720, 1280), "1:1": (1080, 1080)}
    w, h = dims.get(aspect, (1280, 720))
    out = Path(tempfile.mktemp(suffix=".png"))

    # 0. Local zero-quota ComfyUI diffusion (when ComfyUI/Pinokio server is running)
    try:
        from memory.config_manager import get_plugin_setting
        from core.comfy_client import comfyui_txt2img
        comfy_url = (get_plugin_setting("cinema_studio_pro", "comfyui_url", "http://127.0.0.1:8188") or "").strip()
        comfy_ckpt = (get_plugin_setting("cinema_studio_pro", "comfyui_checkpoint", "") or "").strip()
        if comfy_url:
            raw_comfy = comfyui_txt2img(
                prompt,
                width=min(w, 896),
                height=min(h, 896),
                checkpoint=comfy_ckpt,
                base_url=comfy_url,
                seed=seed,
            )
            valid = _validate_image_bytes(raw_comfy or b"")
            if valid:
                out.write_bytes(valid)
                return out
    except Exception as e:
        print(f"[VideoStudio] ComfyUI skipped: {str(e)[:100]}")

    # 1. Optional Hugging Face FLUX.1-schnell (if token configured in Cinema Studio Pro)
    try:
        from memory.config_manager import get_plugin_setting
        hf_token = (get_plugin_setting("cinema_studio_pro", "hf_token", "") or "").strip()
        if hf_token:
            req = urllib.request.Request(
                "https://router.huggingface.co/hf-inference/models/black-forest-labs/FLUX.1-schnell",
                data=json.dumps({"inputs": prompt}).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {hf_token}",
                    "Content-Type": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=35) as r:
                valid = _validate_image_bytes(r.read())
                if valid:
                    out.write_bytes(valid)
                    return out
    except Exception as e:
        print(f"[VideoStudio] HF FLUX fallback: {str(e)[:120]}")

    # 2. Gemini native image models (if user has paid quota)
    if not _GEMINI_IMAGE_BLOCKED:
        client = genai.Client(api_key=_get_api_key())
        for model_name in ("gemini-3.1-flash-image", "gemini-2.5-flash-image"):
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(response_modalities=["IMAGE", "TEXT"]),
                )
                for cand in (resp.candidates or []):
                    for part in (cand.content.parts or []):
                        inline = getattr(part, "inline_data", None)
                        if inline and getattr(inline, "data", None):
                            out.write_bytes(inline.data)
                            return out
            except Exception as e:
                msg = str(e)
                print(f"[VideoStudio] {model_name} unavailable: {msg[:120]}")
                if "429" in msg or "RESOURCE_EXHAUSTED" in msg or "limit: 0" in msg:
                    _GEMINI_IMAGE_BLOCKED = True
                    break

    # 3. Pollinations.ai free AI image generation (works with Windows truststore)
    for attempt in range(2):
        try:
            extra = f"&seed={seed or (abs(hash(prompt)) % 99999 + attempt)}" if attempt == 1 else ""
            url = (
                f"https://image.pollinations.ai/prompt/{quote(prompt[:280])}"
                f"?width={w}&height={h}&nologo=true{extra}"
            )
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=28) as r:
                valid = _validate_image_bytes(r.read())
                if valid:
                    jpg_out = Path(tempfile.mktemp(suffix=".jpg"))
                    jpg_out.write_bytes(valid)
                    return jpg_out
        except Exception as e:
            print(f"[VideoStudio] Pollinations attempt {attempt+1}: {str(e)[:100]}")
            time.sleep(1.2)

    # 4. Real high-res photography / cinema stills via DuckDuckGo Images
    try:
        try:
            from ddgs import DDGS
        except ImportError:
            from duckduckgo_search import DDGS
        kw = " ".join(re.findall(r"[a-zA-Z0-9]+", prompt)[:7]) + " cinematic 4k wallpaper"
        with DDGS() as ddgs:
            results = list(ddgs.images(kw, max_results=5))
        for item in results:
            img_url = item.get("image") or ""
            if not img_url:
                continue
            try:
                req = urllib.request.Request(img_url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    valid = _validate_image_bytes(r.read())
                    if valid:
                        jpg_out = Path(tempfile.mktemp(suffix=".jpg"))
                        jpg_out.write_bytes(valid)
                        return jpg_out
            except Exception:
                continue
    except Exception as e:
        print(f"[VideoStudio] DDG images fallback: {str(e)[:100]}")

    # 4b. Wikimedia Commons bitmap photography fallback (zero API key, reliable)
    try:
        wm_kw = " ".join(re.findall(r"[a-zA-Z0-9]+", prompt)[:5]) or "cinematic landscape"
        wm_url = (
            "https://commons.wikimedia.org/w/api.php?action=query&generator=search"
            f"&gsrsearch={quote('filetype:bitmap ' + wm_kw)}&gsrnamespace=6&gsrlimit=5"
            f"&prop=imageinfo&iiprop=url|size&iiurlwidth={w}&format=json"
        )
        req = urllib.request.Request(wm_url, headers={"User-Agent": "JarvisStudio/1.0"})
        with urllib.request.urlopen(req, timeout=12) as r:
            wm_data = json.loads(r.read().decode("utf-8", errors="ignore"))
        pages = (wm_data.get("query") or {}).get("pages") or {}
        for page in pages.values():
            ii = (page.get("imageinfo") or [{}])[0]
            img_url = ii.get("thumburl") or ii.get("url") or ""
            if not img_url:
                continue
            try:
                ireq = urllib.request.Request(img_url, headers={"User-Agent": "JarvisStudio/1.0"})
                with urllib.request.urlopen(ireq, timeout=12) as ir:
                    valid = _validate_image_bytes(ir.read())
                    if valid:
                        wm_out = Path(tempfile.mktemp(suffix=".jpg"))
                        wm_out.write_bytes(valid)
                        return wm_out
            except Exception:
                continue
    except Exception as e:
        print(f"[VideoStudio] Wikimedia fallback: {str(e)[:100]}")

    # 5. Gemini-directed SVG/HTML5 cinematic illustration rendered via Playwright
    pw_img = _render_html_scene_with_playwright(prompt, w, h, scene_title=scene_title)
    if pw_img is not None:
        return pw_img

    # 6. Deterministic atmospheric procedural backdrop (offline fallback)
    from PIL import Image, ImageDraw
    import random
    rnd = random.Random(hash(prompt) & 0xFFFFFFFF)
    im = Image.new("RGB", (w, h), (6, 12, 24))
    draw = ImageDraw.Draw(im)
    base_r, base_g, base_b = rnd.randint(10, 45), rnd.randint(25, 70), rnd.randint(55, 120)
    for y in range(h):
        frac = y / max(1, h - 1)
        draw.line(
            [(0, y), (w, y)],
            fill=(int(base_r * (0.4 + 0.8 * frac)), int(base_g * (0.4 + 0.9 * frac)), int(base_b * (0.5 + 0.9 * frac))),
        )
    for _ in range(90):
        sx, sy, sr = rnd.randint(0, w), rnd.randint(0, h), rnd.randint(1, 3)
        draw.ellipse([sx - sr, sy - sr, sx + sr, sy + sr], fill=(180, 230, 255))
    im.save(out, "PNG")
    return out


def _generate_veo_clip(prompt: str, aspect: str = "16:9", duration_secs: int = 5) -> Optional[Path]:
    """Attempt native AI video generation via Gemini Veo; returns MP4 path or None."""
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=_get_api_key())
        for model_name in ("veo-3.0-generate-preview", "veo-2.0-generate-001"):
            try:
                op = client.models.generate_videos(
                    model=model_name,
                    prompt=prompt,
                    config=types.GenerateVideosConfig(
                        aspect_ratio=aspect,
                        duration_seconds=max(4, min(8, int(duration_secs))),
                    ),
                )
                deadline = time.monotonic() + 240
                while not getattr(op, "done", False) and time.monotonic() < deadline:
                    time.sleep(6)
                    op = client.operations.get(op)
                if getattr(op, "done", False) and getattr(op, "response", None):
                    vids = getattr(op.response, "generated_videos", None) or []
                    if vids:
                        vid_obj = vids[0].video
                        out = Path(tempfile.mktemp(suffix=".mp4"))
                        data = client.files.download(file=vid_obj)
                        out.write_bytes(data)
                        return out
            except Exception as inner_e:
                print(f"[VideoStudio] Veo {model_name} unavailable: {inner_e}")
                continue
    except Exception as e:
        print(f"[VideoStudio] Veo init error: {e}")
    return None


# ── Editing Operations ───────────────────────────────────────────────────────

def _edit_trim(src: Path, params: dict) -> Path:
    start = str(params.get("start", "00:00:00"))
    end = str(params.get("end", ""))
    out = _out_file(src, "trimmed", src.suffix or ".mp4")
    args = ["-ss", start, "-i", str(src)]
    if end:
        args += ["-to", end]
    args += [*_video_enc_args(), "-c:a", "aac", str(out)]
    _run_ffmpeg(args)
    return out


def _edit_merge(clips: list[Path], crossfade: float = 0.0) -> Path:
    out = _out_file(clips[0], "merged", ".mp4")
    normed: list[Path] = []
    target_info = _video_info_cv2(clips[0])
    tw = target_info["width"] - (target_info["width"] % 2)
    th = target_info["height"] - (target_info["height"] % 2)
    try:
        for c in clips:
            tmp = Path(tempfile.mktemp(suffix=".mp4"))
            has_aud = _has_audio_stream(c)
            if has_aud:
                _run_ffmpeg([
                    "-i", str(c),
                    "-vf", f"scale={tw}:{th}:force_original_aspect_ratio=decrease,pad={tw}:{th}:(ow-iw)/2:(oh-ih)/2,fps=30,format=yuv420p",
                    *_video_enc_args(), "-c:a", "aac", "-ar", "44100", "-ac", "2", str(tmp),
                ])
            else:
                _run_ffmpeg([
                    "-i", str(c),
                    "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                    "-vf", f"scale={tw}:{th}:force_original_aspect_ratio=decrease,pad={tw}:{th}:(ow-iw)/2:(oh-ih)/2,fps=30,format=yuv420p",
                    *_video_enc_args(), "-c:a", "aac", "-shortest", str(tmp),
                ])
            normed.append(tmp)

        # Apply smooth FFmpeg xfade + acrossfade transitions when requested and >=2 clips
        if crossfade > 0.05 and len(normed) >= 2:
            durs = [max(1.0, _video_info_cv2(p)["duration"] or 3.0) for p in normed]
            cf = min(float(crossfade), min(durs) * 0.35)
            if cf >= 0.15:
                try:
                    inputs = sum((["-i", str(p)] for p in normed), [])
                    v_filters, a_filters = [], []
                    prev_v, prev_a = "[0:v]", "[0:a]"
                    offset = durs[0] - cf
                    for idx in range(1, len(normed)):
                        out_v = f"[v{idx}]" if idx < len(normed) - 1 else "[vout]"
                        out_a = f"[a{idx}]" if idx < len(normed) - 1 else "[aout]"
                        v_filters.append(f"{prev_v}[{idx}:v]xfade=transition=fade:duration={cf:.2f}:offset={max(0.1, offset):.2f}{out_v}")
                        a_filters.append(f"{prev_a}[{idx}:a]acrossfade=d={cf:.2f}{out_a}")
                        prev_v, prev_a = out_v, out_a
                        offset += durs[idx] - cf
                    fc = ";".join(v_filters + a_filters)
                    _run_ffmpeg(inputs + [
                        "-filter_complex", fc,
                        "-map", "[vout]", "-map", "[aout]",
                        *_video_enc_args(), "-pix_fmt", "yuv420p", "-c:a", "aac", str(out),
                    ])
                    return out
                except Exception as xf_err:
                    print(f"[VideoStudio] xfade fallback to concat: {xf_err}")

        lst = Path(tempfile.mktemp(suffix=".txt"))
        lst.write_text("\n".join(f"file '{p.as_posix()}'" for p in normed), encoding="utf-8")
        try:
            _run_ffmpeg(["-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(out)])
        finally:
            lst.unlink(missing_ok=True)
    finally:
        for p in normed:
            p.unlink(missing_ok=True)
    return out


def _edit_speed(src: Path, speed: float) -> Path:
    spd = max(0.25, min(4.0, float(speed)))
    out = _out_file(src, f"speed_{spd}x", ".mp4")
    v_pts = 1.0 / spd
    # Chain atempo filters if outside [0.5, 2.0]
    atempo_parts = []
    rem = spd
    while rem > 2.0:
        atempo_parts.append("atempo=2.0")
        rem /= 2.0
    while rem < 0.5:
        atempo_parts.append("atempo=0.5")
        rem /= 0.5
    atempo_parts.append(f"atempo={rem:.3f}")
    af = ",".join(atempo_parts)

    if _has_audio_stream(src):
        _run_ffmpeg(["-i", str(src), "-filter:v", f"setpts={v_pts:.4f}*PTS", "-filter:a", af, str(out)])
    else:
        _run_ffmpeg(["-i", str(src), "-filter:v", f"setpts={v_pts:.4f}*PTS", "-an", str(out)])
    return out


def _edit_aspect_ratio(src: Path, ratio: str) -> Path:
    dims = {"16:9": (1920, 1080), "9:16": (1080, 1920), "1:1": (1080, 1080), "4:5": (1080, 1350)}
    w, h = dims.get((ratio or "9:16").strip(), (1080, 1920))
    out = _out_file(src, ratio.replace(":", "x"), ".mp4")
    # Blurred backdrop + crisp centered foreground (social-media/Reels style)
    fc = (
        f"[0:v]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},boxblur=20:10[bg];"
        f"[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease[fg];"
        f"[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p[v]"
    )
    args = ["-i", str(src), "-filter_complex", fc, "-map", "[v]"]
    if _has_audio_stream(src):
        args += ["-map", "0:a", "-c:a", "copy"]
    args += [*_video_enc_args(), str(out)]
    _run_ffmpeg(args)
    return out


def _edit_color_grade(src: Path, preset: str) -> Path:
    vf = _grade_filter(preset)
    if not vf:
        return src
    out = _out_file(src, preset.lower(), ".mp4")
    args = ["-i", str(src), "-vf", f"{vf},format=yuv420p", *_video_enc_args()]
    if _has_audio_stream(src):
        args += ["-c:a", "copy"]
    args.append(str(out))
    _run_ffmpeg(args)
    return out


def _edit_add_text(src: Path, params: dict) -> Path:
    text = (params.get("text") or "").strip()
    if not text:
        raise ValueError("Please provide 'text' to overlay on the video.")
    info = _video_info_cv2(src)
    pos = (params.get("position") or "bottom").lower().strip()
    fsize = int(params.get("font_size") or max(32, int(info["width"] * 0.036)))
    color = (params.get("color") or "#FFFFFF").strip()
    png = _render_text_overlay_png(info["width"], info["height"], text, pos, fsize, color)
    out = _out_file(src, "titled", ".mp4")
    start_t = params.get("start_time")
    end_t = params.get("end_time")
    enable = ""
    if start_t is not None and end_t is not None:
        enable = f":enable='between(t,{float(start_t)},{float(end_t)})'"
    try:
        args = [
            "-i", str(src), "-i", str(png),
            "-filter_complex", f"[0:v][1:v]overlay=0:0{enable},format=yuv420p[v]",
            "-map", "[v]",
        ]
        if _has_audio_stream(src):
            args += ["-map", "0:a", "-c:a", "copy"]
        args += [*_video_enc_args(), str(out)]
        _run_ffmpeg(args)
    finally:
        png.unlink(missing_ok=True)
    return out


def _edit_add_music(src: Path, music_path: Path, volume: float = 0.25, replace: bool = False) -> Path:
    out = _out_file(src, "scored", ".mp4")
    vol = max(0.05, min(2.0, float(volume)))
    if replace or not _has_audio_stream(src):
        _run_ffmpeg([
            "-i", str(src), "-stream_loop", "-1", "-i", str(music_path),
            "-filter_complex", f"[1:a]volume={vol:.2f}[m]",
            "-map", "0:v", "-map", "[m]", "-c:v", "copy", "-c:a", "aac", "-shortest", str(out),
        ])
    else:
        _run_ffmpeg([
            "-i", str(src), "-stream_loop", "-1", "-i", str(music_path),
            "-filter_complex",
            f"[1:a]volume={vol:.2f}[bg];[0:a][bg]amix=inputs=2:duration=first:dropout_transition=2[a]",
            "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", str(out),
        ])
    return out


def _edit_auto_subtitles(src: Path, burn: bool = True) -> tuple[Path, Path]:
    """Transcribe video audio with Gemini into an SRT file and optionally burn in."""
    from google import genai
    from google.genai import types

    tmp_mp3 = Path(tempfile.mktemp(suffix=".mp3"))
    try:
        _run_ffmpeg(["-i", str(src), "-vn", "-acodec", "libmp3lame", "-q:a", "4", str(tmp_mp3)])
        client = genai.Client(api_key=_get_api_key())
        audio_bytes = tmp_mp3.read_bytes()
        resp = client.models.generate_content(
            model="gemini-3.5-flash",
            contents=[
                types.Part.from_bytes(data=audio_bytes, mime_type="audio/mp3"),
                "Transcribe this audio as clean, accurate SRT subtitles with realistic timestamps. "
                "Output ONLY valid SRT format (1\\n00:00:00,000 --> ...).",
            ],
        )
        srt_text = re.sub(r"^```[a-zA-Z]*\r?\n?", "", (resp.text or "").strip())
        srt_text = re.sub(r"\r?\n?```\s*$", "", srt_text).strip()
    finally:
        tmp_mp3.unlink(missing_ok=True)

    srt_path = _out_file(src, "subtitles", ".srt")
    srt_path.write_text(srt_text, encoding="utf-8")
    if not burn:
        return srt_path, srt_path

    # Parse SRT blocks and overlay via Pillow PNGs (portable across Windows FFmpeg builds)
    blocks = re.findall(
        r"(\d{2}:\d{2}:\d{2}[,\.]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[,\.]\d{3})\s*\r?\n([\s\S]*?)(?=\r?\n\r?\n|\Z)",
        srt_text,
    )
    if not blocks:
        return src, srt_path

    def _to_sec(ts: str) -> float:
        h, m, s_ms = ts.replace(",", ".").split(":")
        return int(h) * 3600 + int(m) * 60 + float(s_ms)

    info = _video_info_cv2(src)
    pngs: list[tuple[float, float, Path]] = []
    try:
        for st_s, en_s, txt in blocks[:40]:
            clean = " ".join(txt.strip().splitlines())
            if not clean:
                continue
            png = _render_text_overlay_png(
                info["width"], info["height"], clean, "bottom",
                max(26, int(info["width"] * 0.028)),
            )
            pngs.append((_to_sec(st_s), _to_sec(en_s), png))

        if not pngs:
            return src, srt_path

        inputs = ["-i", str(src)] + sum((["-i", str(p)] for _, _, p in pngs), [])
        fc_parts = []
        prev = "0:v"
        for idx, (s_t, e_t, _) in enumerate(pngs, 1):
            nxt = f"v{idx}"
            fc_parts.append(f"[{prev}][{idx}:v]overlay=0:0:enable='between(t,{s_t:.2f},{e_t:.2f})'[{nxt}]")
            prev = nxt
        out = _out_file(src, "subtitled", ".mp4")
        args = inputs + ["-filter_complex", ";".join(fc_parts), "-map", f"[{prev}]"]
        if _has_audio_stream(src):
            args += ["-map", "0:a", "-c:a", "copy"]
        args += ["-c:v", "libx264", "-pix_fmt", "yuv420p", str(out)]
        _run_ffmpeg(args)
        return out, srt_path
    finally:
        for _, _, p in pngs:
            p.unlink(missing_ok=True)


def _edit_to_gif(src: Path, fps: int = 12, width: int = 480) -> Path:
    out = _out_file(src, "clip", ".gif")
    _run_ffmpeg([
        "-i", str(src),
        "-vf", f"fps={fps},scale={width}:-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse",
        str(out),
    ])
    return out


# ── AI Filmmaking Pipeline ───────────────────────────────────────────────────

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


def _analyze_uploaded_image(img_path: Path) -> str:
    """Use Gemini Vision to inspect the user's uploaded photo so the film story
    and scenes are tailored directly around what is in the image."""
    try:
        from PIL import Image
        from google import genai
        img = Image.open(img_path)
        client = genai.Client(api_key=_get_api_key())
        resp = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=[
                "Describe this image concisely for a film director: who/what is the main subject, "
                "expression/pose, clothing/colors, background setting, and cinematic mood (2-3 sentences).",
                img,
            ],
        )
        return (resp.text or "").strip()
    except Exception as e:
        print(f"[VideoStudio] Uploaded image vision skipped: {e}")
        return ""


def _write_film_script(
    idea: str,
    duration_secs: int = 25,
    aspect: str = "16:9",
    image_context: str = "",
) -> dict:
    from google import genai

    client = genai.Client(api_key=_get_api_key())
    scenes_n = max(3, min(6, round(duration_secs / 6)))
    img_clause = (
        f"\nFeatured uploaded hero photo context (Scene 1 WILL star this exact photo): {image_context}\n"
        if image_context else ""
    )
    prompt = f"""You are an award-winning film director and screenwriter.
Turn this idea into a production-ready short film storyboard JSON.

Idea: {idea}{img_clause}
Target duration: ~{duration_secs} seconds ({scenes_n} scenes)
Aspect ratio: {aspect}

Return ONLY valid JSON (no markdown, no explanation):
{{
  "title": "Short Punchy Film Title",
  "subtitle": "A JARVIS Studio Production",
  "grade": "cinematic",
  "voice": "en-US-AndrewNeural",
  "scenes": [
    {{
      "scene_number": 1,
      "visual_prompt": "Photorealistic cinematic film still description, lighting, camera lens, mood, 8k",
      "narration": "Short evocative voiceover line (1-2 sentences max)",
      "motion": "zoom_in"
    }}
  ]
}}

Rules:
- "grade" must be one of: cinematic | warm | cool | noir | vibrant | vintage
- "motion" must be one of: zoom_in | zoom_out | pan_left | pan_right
- Keep narration crisp so the pacing feels theatrical.
JSON:"""

    for _mdl in ("gemini-3.5-flash-lite", "gemini-3.5-flash"):
        try:
            resp = client.models.generate_content(model=_mdl, contents=prompt)
            raw = re.sub(r"^```[a-zA-Z]*\r?\n?", "", (resp.text or "").strip())
            raw = re.sub(r"\r?\n?```\s*$", "", raw).strip()
            return json.loads(raw)
        except Exception as _me:
            print(f"[VideoStudio] Script {_mdl} unavailable: {str(_me)[:100]}")

    # Deterministic storyboard fallback when LLM endpoints hit temporary 503 spikes
    short_title = " ".join(re.findall(r"[A-Za-z0-9]+", idea)[:4]).title() or "Cinematic Vision"
    return {
        "title": short_title,
        "subtitle": "A JARVIS Studio Production",
        "grade": "cinematic",
        "voice": "en-US-AndrewNeural",
        "scenes": [
            {
                "scene_number": i + 1,
                "visual_prompt": f"{idea}, dramatic anamorphic lighting, ultra detailed 8k film still, scene {i + 1}",
                "narration": (
                    f"{idea[:120]}."
                    if i == 0
                    else (
                        "Every breakthrough begins with relentless focus and a vision worth chasing."
                        if i < scenes_n - 1
                        else "The moment arrives, and everything changes forever."
                    )
                ),
                "motion": ("zoom_in", "pan_right", "zoom_out", "pan_left")[i % 4],
            }
            for i in range(scenes_n)
        ],
    }


def _create_film(params: dict, player=None, uploaded_file: Path | None = None) -> str:
    idea = (params.get("prompt") or params.get("goal") or params.get("instruction") or "").strip()
    hero_img = uploaded_file if (uploaded_file and uploaded_file.is_file() and uploaded_file.suffix.lower() in _IMAGE_EXTS) else None
    if not idea and hero_img is None:
        return "Please describe the film or upload an image you want me to turn into a film."
    if not idea and hero_img is not None:
        idea = "Create an emotional, inspiring cinematic short film starring the uploaded image."

    aspect = (params.get("aspect_ratio") or "16:9").strip()
    target_dur = int(params.get("duration") or 25)
    use_veo = bool(params.get("use_veo", False))
    music_path = Path(params["music_path"]).expanduser() if params.get("music_path") else None
    dims = {"16:9": (1280, 720), "9:16": (720, 1280), "1:1": (1080, 1080)}
    w, h = dims.get(aspect, (1280, 720))

    img_context = ""
    if hero_img is not None:
        _log(player, f"Analyzing uploaded photo ({hero_img.name}) with Vision...")
        img_context = _analyze_uploaded_image(hero_img)

    _log(player, f"Directing film: {idea[:60]}...")
    plan = _write_film_script(idea, duration_secs=target_dur, aspect=aspect, image_context=img_context)
    title = plan.get("title") or "Untitled Film"
    subtitle = plan.get("subtitle") or "Directed by JARVIS"
    grade = plan.get("grade") or "cinematic"
    voice = params.get("voice") or plan.get("voice") or "en-US-AndrewNeural"
    scenes = plan.get("scenes") or []
    if not scenes:
        return "Failed to generate storyboard scenes."

    if player:
        sb_lines = [f"# {title}\n*{subtitle}* ({aspect}, grade={grade})\n"]
        for sc in scenes:
            sb_lines.append(
                f"Scene {sc.get('scene_number', '?')} [{sc.get('motion', 'zoom_in')}]: "
                f"{sc.get('narration', '')}\nVisual: {sc.get('visual_prompt', '')}"
            )
        player.show_content(f"STORYBOARD — {title}", "\n\n".join(sb_lines))

    temp_files: list[Path] = []
    scene_clips: list[Path] = []
    try:
        from concurrent.futures import ThreadPoolExecutor

        # 1. Opening title card + parallel voiceover & high-res visual generation
        title_clip = _render_title_card(title, subtitle, w, h, duration=2.2)
        scene_clips.append(title_clip)
        temp_files.append(title_clip)

        _log(player, f"Synthesizing {len(scenes)} scenes (visuals + neural voiceover) in parallel...")

        def _prep_scene(sc_item: tuple[int, dict]) -> dict:
            idx, sc = sc_item
            narration = (sc.get("narration") or "").strip()
            vprompt = (sc.get("visual_prompt") or idea).strip()
            is_hero = bool(hero_img is not None and (idx == 1 or (idx == len(scenes) and len(scenes) >= 3)))

            vo_path, dur = (None, 4.0)
            if narration:
                try:
                    vo_path, vo_dur = _synthesize_voiceover(narration, voice=voice)
                    dur = max(3.0, vo_dur + 0.5)
                except Exception as e:
                    print(f"[VideoStudio] Voiceover skipped for scene {idx}: {e}")

            img_path = None
            if is_hero:
                img_path = hero_img
            elif not use_veo:
                img_path = _generate_ai_image(vprompt, aspect=aspect, scene_title=f"Scene {idx}", seed=100 + idx)

            return {
                "idx": idx, "sc": sc, "narration": narration, "vprompt": vprompt,
                "motion": sc.get("motion") or "zoom_in", "vo_path": vo_path, "dur": dur,
                "img_path": img_path, "is_hero": is_hero,
            }

        with ThreadPoolExecutor(max_workers=min(5, max(2, len(scenes)))) as pool:
            prepped = list(pool.map(_prep_scene, enumerate(scenes, 1)))

        # 2. Render each scene clip (supports optional HF/Fal/Veo I2V or 2.5D parallax)
        for item in prepped:
            idx = item["idx"]
            narration = item["narration"]
            vprompt = item["vprompt"]
            motion = item["motion"]
            vo_path = item["vo_path"]
            dur = item["dur"]
            is_hero = item["is_hero"]
            img_path = item["img_path"]
            if vo_path:
                temp_files.append(vo_path)
            if img_path and not is_hero:
                temp_files.append(img_path)

            clip_path: Optional[Path] = None
            if use_veo:
                veo_mp4 = _generate_veo_clip(vprompt, aspect=aspect, duration_secs=int(round(dur)))
                if veo_mp4:
                    temp_files.append(veo_mp4)
                    clip_path = Path(tempfile.mktemp(suffix=".mp4"))
                    sub_png = _render_text_overlay_png(w, h, narration, "bottom", max(24, int(w * 0.025))) if narration else None
                    if sub_png:
                        temp_files.append(sub_png)
                    inputs = ["-i", str(veo_mp4)]
                    if vo_path:
                        inputs += ["-i", str(vo_path)]
                    else:
                        inputs += ["-f", "lavfi", "-t", f"{dur:.2f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
                    vf_g = _grade_filter(grade)
                    if sub_png:
                        inputs += ["-i", str(sub_png)]
                        fc = f"[0:v]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},{vf_g}[g];[g][2:v]overlay=0:0,format=yuv420p[v]"
                        _run_ffmpeg(inputs + ["-filter_complex", fc, "-map", "[v]", "-map", "1:a", *_video_enc_args(), "-c:a", "aac", "-shortest", str(clip_path)])
                    else:
                        _run_ffmpeg(inputs + ["-vf", f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},{vf_g},format=yuv420p", "-map", "0:v", "-map", "1:a", *_video_enc_args(), "-c:a", "aac", "-shortest", str(clip_path)])
                    temp_files.append(clip_path)

            if clip_path is None:
                if img_path is None:
                    img_path = _generate_ai_image(vprompt, aspect=aspect, scene_title=f"Scene {idx}")
                    temp_files.append(img_path)
                clip_path = _render_ken_burns_clip(
                    img_path, duration=dur, width=w, height=h,
                    motion=motion, subtitle_text=narration,
                    audio_path=vo_path, grade=grade,
                    parallax_hero=is_hero,
                )
                temp_files.append(clip_path)

            scene_clips.append(clip_path)

        # 3. End card
        end_clip = _render_title_card("FIN", f"{title} — Directed by JARVIS", w, h, duration=2.0)
        scene_clips.append(end_clip)
        temp_files.append(end_clip)

        # 4. Merge all scenes with smooth cinema crossfades + background score
        merged = _edit_merge(scene_clips, crossfade=0.40)
        final_path = (
            Path(params["output_path"]).expanduser()
            if params.get("output_path")
            else _out_file(None, title.lower().replace(" ", "_"), ".mp4")
        )
        final_path.parent.mkdir(parents=True, exist_ok=True)
        if music_path and music_path.is_file():
            scored = _edit_add_music(merged, music_path, volume=0.18)
            merged.unlink(missing_ok=True)
            shutil.move(str(scored), str(final_path))
        else:
            total_dur = max(10.0, _video_info_cv2(merged)["duration"] or 20.0)
            ambient = _generate_ambient_score(total_dur, mood=grade)
            temp_files.append(ambient)
            scored = _edit_add_music(merged, ambient, volume=0.14)
            merged.unlink(missing_ok=True)
            shutil.move(str(scored), str(final_path))

        _log(player, f"Film ready: {final_path}")
        if sys.platform == "win32" and params.get("open_output", True):
            try:
                os.startfile(str(final_path))
            except Exception:
                pass
        return f"Your film '{title}' is complete and saved to {final_path}."
    finally:
        for tf in temp_files:
            tf.unlink(missing_ok=True)


# ── Tool Entrypoint ──────────────────────────────────────────────────────────

def video_studio(
    parameters: dict = None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params = parameters or {}
    action = (params.get("action") or "create_film").lower().strip()
    raw_file = (params.get("file_path") or "").strip()
    if not raw_file and player and getattr(player, "current_file", None):
        raw_file = str(player.current_file)
    src = Path(raw_file).expanduser() if raw_file else None

    try:
        if action == "write_script":
            idea = (params.get("prompt") or params.get("goal") or "").strip()
            if not idea:
                return "Please describe the story or video concept for the script."
            plan = _write_film_script(
                idea,
                duration_secs=int(params.get("duration") or 30),
                aspect=(params.get("aspect_ratio") or "16:9"),
            )
            title = plan.get("title") or "Film Script"
            lines = [f"# {title}\n*{plan.get('subtitle', '')}*\n"]
            for sc in plan.get("scenes", []):
                lines.append(
                    f"## Scene {sc.get('scene_number')} ({sc.get('motion', 'zoom_in')})\n"
                    f"- **Visual**: {sc.get('visual_prompt')}\n"
                    f"- **Narration**: {sc.get('narration')}"
                )
            script_md = "\n\n".join(lines)
            out_md = _out_file(None, f"{title}_script", ".md")
            out_md.write_text(script_md, encoding="utf-8")
            if player:
                player.show_content(f"SCRIPT — {title}", script_md)
            return f"Script '{title}' written and saved to {out_md}."

        if action == "generate_image":
            prompt = (params.get("prompt") or "").strip()
            if not prompt:
                return "Please describe the image you want me to create."
            aspect = (params.get("aspect_ratio") or "16:9").strip()
            img = _generate_ai_image(prompt, aspect=aspect)
            out = (
                Path(params["output_path"]).expanduser()
                if params.get("output_path")
                else _out_file(None, "image", ".png")
            )
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(img), str(out))
            _log(player, f"Image saved: {out}")
            if sys.platform == "win32" and params.get("open_output", True):
                try:
                    os.startfile(str(out))
                except Exception:
                    pass
            return f"Generated image saved to {out}."

        if action == "screen_record":
            secs = max(3, min(120, int(params.get("duration") or 10)))
            out = _out_file(None, "screen_recording", ".mp4")
            if sys.platform == "win32":
                _run_ffmpeg([
                    "-f", "gdigrab", "-framerate", "30", "-t", str(secs),
                    "-i", "desktop", *_video_enc_args(), "-pix_fmt", "yuv420p", str(out),
                ], timeout=secs + 30)
                _log(player, f"Screen recording saved: {out}")
                return f"Recorded {secs}s of your screen to {out}."
            return "Screen recording via gdigrab is currently configured for Windows."

        if action == "generate_scene":
            prompt = (params.get("prompt") or "").strip()
            if not prompt:
                return "Please describe the scene to generate."
            aspect = (params.get("aspect_ratio") or "16:9").strip()
            dur = int(params.get("duration") or 5)
            dims = {"16:9": (1280, 720), "9:16": (720, 1280), "1:1": (1080, 1080)}
            w, h = dims.get(aspect, (1280, 720))
            veo_mp4 = _generate_veo_clip(prompt, aspect=aspect, duration_secs=dur) if params.get("use_veo", False) else None
            out = _out_file(None, "scene", ".mp4")
            if veo_mp4:
                shutil.move(str(veo_mp4), str(out))
            else:
                img = _generate_ai_image(prompt, aspect=aspect)
                try:
                    clip = _render_ken_burns_clip(
                        img, duration=float(dur), width=w, height=h,
                        motion=params.get("motion") or "zoom_in",
                        grade=params.get("grade") or "cinematic",
                    )
                    shutil.move(str(clip), str(out))
                finally:
                    img.unlink(missing_ok=True)
            _log(player, f"Scene saved: {out}")
            if sys.platform == "win32" and params.get("open_output", True):
                try:
                    os.startfile(str(out))
                except Exception:
                    pass
            return f"Generated scene saved to {out}."

        if action in ("create_film", "image_to_film", "animate_image"):
            return _create_film(params, player=player, uploaded_file=src)

        if action == "slideshow":
            raw_imgs = params.get("clips") or params.get("images") or []
            if isinstance(raw_imgs, str):
                raw_imgs = [x.strip() for x in raw_imgs.split(",") if x.strip()]
            imgs = [Path(x).expanduser() for x in raw_imgs if Path(x).expanduser().is_file()]
            if not imgs:
                return "Please provide valid image file paths for the slideshow."
            dur_each = float(params.get("duration") or 3.5)
            grade = params.get("grade") or "cinematic"
            motions = ("zoom_in", "pan_right", "zoom_out", "pan_left")
            clips = []
            try:
                for i, im in enumerate(imgs):
                    clips.append(_render_ken_burns_clip(im, dur_each, 1280, 720, motions[i % 4], grade=grade))
                merged = _edit_merge(clips)
                out = _out_file(imgs[0], "slideshow", ".mp4")
                if params.get("music_path") and Path(params["music_path"]).expanduser().is_file():
                    scored = _edit_add_music(merged, Path(params["music_path"]).expanduser(), volume=0.30)
                    merged.unlink(missing_ok=True)
                    shutil.move(str(scored), str(out))
                else:
                    shutil.move(str(merged), str(out))
                return f"Slideshow video saved to {out}."
            finally:
                for c in clips:
                    c.unlink(missing_ok=True)

        if action == "merge":
            raw_clips = params.get("clips") or []
            if isinstance(raw_clips, str):
                raw_clips = [x.strip() for x in raw_clips.split(",") if x.strip()]
            clips = [Path(x).expanduser() for x in raw_clips if Path(x).expanduser().is_file()]
            if len(clips) < 2:
                return "Please provide at least two video file paths to merge."
            out = _edit_merge(clips)
            return f"Merged {len(clips)} clips into {out}."

        if not src or not src.is_file():
            return "Please provide a valid video file_path (or drop a video file onto the HUD)."

        if action == "trim":
            out = _edit_trim(src, params)
            return f"Trimmed video saved to {out}."
        if action == "speed":
            out = _edit_speed(src, float(params.get("speed") or 1.5))
            return f"Speed-adjusted video saved to {out}."
        if action == "aspect_ratio":
            out = _edit_aspect_ratio(src, params.get("aspect_ratio") or "9:16")
            return f"Converted aspect ratio video saved to {out}."
        if action == "color_grade":
            out = _edit_color_grade(src, params.get("grade") or "cinematic")
            return f"Color-graded video saved to {out}."
        if action == "add_text":
            out = _edit_add_text(src, params)
            return f"Added text overlay. Saved to {out}."
        if action == "add_music":
            mpath = Path(params.get("music_path") or "").expanduser()
            if not mpath.is_file():
                return "Please provide a valid music_path audio file."
            out = _edit_add_music(
                src, mpath,
                volume=float(params.get("volume") or 0.25),
                replace=bool(params.get("replace_audio", False)),
            )
            return f"Audio mixed into video. Saved to {out}."
        if action == "auto_subtitles":
            out, srt = _edit_auto_subtitles(src, burn=bool(params.get("burn", True)))
            return f"Subtitles generated ({srt.name}). Video saved to {out}."
        if action == "to_gif":
            out = _edit_to_gif(src, fps=int(params.get("fps") or 12), width=int(params.get("width") or 480))
            return f"GIF saved to {out}."
        if action == "rotate":
            deg = str(params.get("angle") or "90").strip()
            vf = {"90": "transpose=1", "180": "transpose=1,transpose=1", "270": "transpose=2",
                  "hflip": "hflip", "vflip": "vflip"}.get(deg, "transpose=1")
            out = _out_file(src, f"rot_{deg}", ".mp4")
            args = ["-i", str(src), "-vf", vf, *_video_enc_args()]
            if _has_audio_stream(src):
                args += ["-c:a", "copy"]
            args.append(str(out))
            _run_ffmpeg(args)
            return f"Rotated video saved to {out}."
        if action == "reverse":
            out = _out_file(src, "reversed", ".mp4")
            if _has_audio_stream(src):
                _run_ffmpeg(["-i", str(src), "-vf", "reverse", "-af", "areverse", str(out)])
            else:
                _run_ffmpeg(["-i", str(src), "-vf", "reverse", str(out)])
            return f"Reversed video saved to {out}."

        return (
            f"Unknown video_studio action '{action}'. Available: "
            "create_film, write_script, generate_scene, generate_image, screen_record, "
            "slideshow, trim, merge, speed, aspect_ratio, color_grade, add_text, "
            "add_music, auto_subtitles, to_gif, rotate, reverse."
        )
    except Exception as e:
        return f"Video studio failed: {e}"


TOOL = {
    "name": "video_studio",
    "description": (
        "Complete AI filmmaking, image-to-film animation, image generation, screen recording, "
        "and video editing studio. Use `create_film` or `image_to_film` to turn a prompt OR "
        "an uploaded photo (from HUD file drop or `file_path`) into a complete narrated short film "
        "with 2.5D parallax motion, AI visuals, ambient film score, subtitles, and crossfades. "
        "Also supports `write_script`, `generate_scene`, `generate_image`, `screen_record`, "
        "`slideshow`, `trim`, `merge`, `speed`, `aspect_ratio`, `color_grade`, `add_text`, "
        "`add_music`, `auto_subtitles`, `to_gif`, `rotate`, `reverse`."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "create_film | image_to_film | animate_image | write_script | generate_scene | "
                    "generate_image | screen_record | slideshow | trim | merge | speed | aspect_ratio | "
                    "color_grade | add_text | add_music | auto_subtitles | to_gif | rotate | reverse"
                ),
            },
            "prompt": {"type": "STRING", "description": "Film/scene idea or story description"},
            "file_path": {"type": "STRING", "description": "Input video file path (uses uploaded HUD file if omitted)"},
            "clips": {"type": "STRING", "description": "Comma-separated file paths for merge or slideshow"},
            "start": {"type": "STRING", "description": "Start timestamp e.g. '00:00:05' for trim"},
            "end": {"type": "STRING", "description": "End timestamp e.g. '00:00:20' for trim"},
            "speed": {"type": "NUMBER", "description": "Playback speed multiplier (0.25 to 4.0)"},
            "aspect_ratio": {"type": "STRING", "description": "16:9 | 9:16 | 1:1 | 4:5"},
            "grade": {"type": "STRING", "description": "cinematic | warm | cool | noir | vibrant | vintage | none"},
            "text": {"type": "STRING", "description": "Title or caption text for add_text"},
            "position": {"type": "STRING", "description": "top | center | bottom for add_text"},
            "music_path": {"type": "STRING", "description": "Background audio/music file path"},
            "duration": {"type": "INTEGER", "description": "Target duration in seconds"},
            "use_veo": {"type": "BOOLEAN", "description": "Try native Veo AI video generation (falls back to AI images + motion if unavailable)"},
            "burn": {"type": "BOOLEAN", "description": "Burn subtitles into video (default true)"},
            "angle": {"type": "STRING", "description": "90 | 180 | 270 | hflip | vflip for rotate"},
        },
        "required": ["action"],
    },
    "handler": video_studio,
}
