"""Cinema Studio Pro plugin: high-end AI filmmaking, image-to-video, and pro API integration."""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    import truststore

    truststore.inject_into_ssl()
except Exception:
    pass

from actions.video_studio import _out_file, video_studio
from memory.config_manager import get_plugin_config, get_plugin_setting


PLUGIN = {
    "name": "cinema_studio_pro",
    "description": (
        "High-end AI Cinema Studio plugin for turning uploaded photos into short films "
        "(`image_to_film`), face-consistent character posters/scenes (`character_scene`), "
        "animating a single image (`image_to_video`), generating AI videos (`text_to_video`), "
        "generating pro images (`generate_image`), and checking studio readiness (`status`). "
        "Works out-of-the-box locally with zero API keys, and automatically unlocks Fal.ai / "
        "Hugging Face motion & PuLID face-preserving models when keys are configured."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": [
                    "image_to_film",
                    "character_scene",
                    "image_to_video",
                    "text_to_video",
                    "generate_image",
                    "status",
                ],
                "description": "Studio action to execute.",
            },
            "prompt": {
                "type": "STRING",
                "description": "Story concept, movie direction, or image/video generation prompt.",
            },
            "file_path": {
                "type": "STRING",
                "description": "Path to uploaded image (auto-filled from HUD upload when omitted).",
            },
            "duration": {
                "type": "INTEGER",
                "description": "Target duration in seconds (default 20 for short film, 6 for single clip).",
            },
            "aspect_ratio": {
                "type": "STRING",
                "description": "Target aspect ratio: '16:9', '9:16', or '1:1'.",
            },
            "voice": {
                "type": "STRING",
                "description": "Optional EdgeTTS voice name (e.g. 'en-US-AndrewNeural', 'en-IN-PrabhatNeural').",
            },
            "mood": {
                "type": "STRING",
                "description": "Ambient music mood: 'epic', 'calm', 'cinematic', 'dark', 'upbeat'.",
            },
            "style": {
                "type": "STRING",
                "description": "Visual style: 'cinematic', 'anime', 'cyberpunk', 'noir', 'photorealistic'.",
            },
            "output_path": {
                "type": "STRING",
                "description": "Optional explicit output path.",
            },
            "open_output": {
                "type": "BOOLEAN",
                "description": "Whether to open the rendered file when finished (default true).",
            },
        },
        "required": ["action"],
    },
}


def _test_connection(values: dict) -> tuple[bool, str]:
    """Validate optional ComfyUI / Hugging Face / Fal.ai and local rendering readiness."""
    from core.comfy_client import probe_comfyui

    hf_token = str(values.get("hf_token", "") or "").strip()
    fal_key = str(values.get("fal_key", "") or "").strip()
    comfy_url = str(values.get("comfyui_url", "http://127.0.0.1:8188") or "").strip()
    notes = ["Local Cinema Engine (2.5D Parallax + EdgeTTS + FFmpeg xfade + Pollinations): READY"]

    c_info = probe_comfyui(comfy_url, timeout=1.5)
    if c_info.get("available"):
        ckpts = c_info.get("checkpoints") or []
        notes.append(f"ComfyUI Local Diffusion: ONLINE ({len(ckpts)} checkpoint(s))")
    elif comfy_url:
        notes.append(f"ComfyUI ({comfy_url}): offline (start ComfyUI/Pinokio anytime for zero-quota local SD/Flux)")

    if hf_token:
        try:
            req = urllib.request.Request(
                "https://huggingface.co/api/whoami-v2",
                headers={"Authorization": f"Bearer {hf_token}", "User-Agent": "JarvisStudio/1.0"},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                info = json.loads(resp.read().decode("utf-8", errors="ignore"))
                user = info.get("name") or info.get("fullname") or "verified"
                notes.append(f"Hugging Face token: OK ({user})")
        except Exception as exc:
            return False, f"Hugging Face token check failed: {exc}"

    if fal_key:
        notes.append("Fal.ai API key: saved (used for cloud Image-to-Video / Text-to-Video / PuLID)")

    if not hf_token and not fal_key and not c_info.get("available"):
        notes.append("No cloud keys entered — zero-key AI filmmaking mode is active and ready.")

    return True, " | ".join(notes)


PLUGIN_SETTINGS = {
    "namespace": "cinema_studio_pro",
    "title": "Cinema Studio Pro",
    "fields": [
        {
            "key": "comfyui_url",
            "label": "Local ComfyUI URL (optional)",
            "type": "text",
            "default": "http://127.0.0.1:8188",
            "placeholder": "http://127.0.0.1:8188",
        },
        {
            "key": "comfyui_checkpoint",
            "label": "ComfyUI Checkpoint (blank=auto)",
            "type": "text",
            "default": "",
            "placeholder": "sd_xl_base_1.0.safetensors",
        },
        {
            "key": "hf_token",
            "label": "Hugging Face Token (optional)",
            "type": "password",
            "default": "",
            "placeholder": "hf_... for FLUX / LTX-Video",
        },
        {
            "key": "fal_key",
            "label": "Fal.ai API Key (optional)",
            "type": "password",
            "default": "",
            "placeholder": "key_id:key_secret for Kling / Wan I2V",
        },
        {
            "key": "default_aspect",
            "label": "Default Aspect Ratio",
            "type": "choice",
            "options": ["16:9", "9:16", "1:1"],
            "default": "16:9",
        },
        {
            "key": "default_voice",
            "label": "Default Narrator Voice",
            "type": "choice",
            "options": [
                "en-US-AndrewNeural",
                "en-IN-PrabhatNeural",
                "en-IN-NeerjaNeural",
                "kn-IN-GaganNeural",
                "hi-IN-MadhurNeural",
            ],
            "default": "en-US-AndrewNeural",
        },
    ],
    "action": {
        "label": "TEST STUDIO",
        "run": _test_connection,
    },
}


def _file_to_data_uri(path: Path) -> str:
    mime, _ = mimetypes.guess_type(str(path))
    if not mime:
        mime = "image/png"
    raw = path.read_bytes()
    encoded = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _download_binary(url: str, out_path: Path, timeout: int = 90) -> Path:
    req = urllib.request.Request(url, headers={"User-Agent": "JarvisStudio/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
    if len(data) < 2048:
        raise RuntimeError(f"Downloaded media too small ({len(data)} bytes)")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(data)
    return out_path


def _fal_queue_run(endpoint: str, payload: dict, fal_key: str) -> dict:
    """Submit and poll any Fal.ai queue endpoint until completion and return result JSON."""
    headers = {
        "Authorization": f"Key {fal_key}",
        "Content-Type": "application/json",
        "User-Agent": "JarvisStudio/1.0",
    }
    submit_req = urllib.request.Request(
        f"https://queue.fal.run/{endpoint}",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(submit_req, timeout=30) as resp:
        queued = json.loads(resp.read().decode("utf-8"))

    status_url = queued.get("status_url")
    response_url = queued.get("response_url")
    if not status_url or not response_url:
        return queued

    deadline = time.time() + 180
    while time.time() < deadline:
        poll_req = urllib.request.Request(status_url, headers={"Authorization": f"Key {fal_key}"})
        with urllib.request.urlopen(poll_req, timeout=20) as resp:
            st = json.loads(resp.read().decode("utf-8"))
        state = str(st.get("status", "")).upper()
        if state == "COMPLETED":
            break
        if state in ("FAILED", "CANCELLED"):
            raise RuntimeError(f"Fal job {state}: {st}")
        time.sleep(3)

    res_req = urllib.request.Request(response_url, headers={"Authorization": f"Key {fal_key}"})
    with urllib.request.urlopen(res_req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fal_generate_video(endpoint: str, payload: dict, fal_key: str, out_path: Path) -> Path:
    """Submit and poll a Fal.ai queue video job until the .mp4 completes."""
    res_data = _fal_queue_run(endpoint, payload, fal_key)
    video_url = (res_data.get("video") or {}).get("url")
    if not video_url:
        raise RuntimeError(f"Fal result contained no video URL: {res_data}")
    return _download_binary(video_url, out_path)


def _local_poster_composite(src_file: Path, title_hint: str, aspect: str, out_path: Path) -> Path:
    """Create a dramatic cinema poster/still starring the uploaded photo locally."""
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter
    from actions.video_studio import _load_font

    dims = {"16:9": (1280, 720), "9:16": (720, 1280), "1:1": (1080, 1080)}
    w, h = dims.get(aspect, (720, 1280))
    hero = Image.open(src_file).convert("RGB")
    bg_scale = max(w / hero.width, h / hero.height) * 1.15
    bg = hero.resize((int(hero.width * bg_scale), int(hero.height * bg_scale)), Image.Resampling.LANCZOS)
    bx = max(0, (bg.width - w) // 2)
    by = max(0, (bg.height - h) // 2)
    canvas = bg.crop((bx, by, bx + w, by + h)).filter(ImageFilter.GaussianBlur(22))
    canvas = ImageEnhance.Brightness(canvas).enhance(0.45)

    fg_scale = min((w * 0.86) / hero.width, (h * 0.78) / hero.height)
    fg = hero.resize((int(hero.width * fg_scale), int(hero.height * fg_scale)), Image.Resampling.LANCZOS)
    fg = ImageEnhance.Contrast(fg).enhance(1.18)
    canvas.paste(fg, ((w - fg.width) // 2, int(h * 0.08)))

    draw = ImageDraw.Draw(canvas)
    headline = " ".join(title_hint.split()[:4]).upper() or "FEATURED"
    font = _load_font(max(32, int(w * 0.06)))
    tb = draw.textbbox((0, 0), headline, font=font)
    tx = (w - (tb[2] - tb[0])) // 2
    ty = int(h * 0.88) - (tb[3] - tb[1]) // 2
    draw.text((tx + 2, ty + 2), headline, font=font, fill=(0, 0, 0))
    draw.text((tx, ty), headline, font=font, fill=(235, 245, 255))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, "PNG")
    return out_path


def _hf_generate_video(prompt: str, hf_token: str, out_path: Path) -> Path:
    """Attempt Hugging Face Inference video generation when an HF token is provided."""
    models = ("Lightricks/LTX-Video", "Wan-AI/Wan2.1-T2V-14B")
    last_err = None
    for model_id in models:
        try:
            req = urllib.request.Request(
                f"https://router.huggingface.co/hf-inference/models/{model_id}",
                data=json.dumps({"inputs": prompt}).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {hf_token}",
                    "Content-Type": "application/json",
                    "User-Agent": "JarvisStudio/1.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = resp.read()
            if len(data) > 10000:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(data)
                return out_path
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"HF video inference unavailable: {last_err}")


def _resolve_upload(params: dict, player) -> str:
    candidate = params.get("file_path") or params.get("src") or params.get("image_path") or ""
    if not candidate and player is not None:
        candidate = getattr(player, "current_file", "") or ""
    return str(candidate).strip()


def run(parameters: dict, player=None, session_memory=None) -> str:
    """Execute Cinema Studio Pro actions with automatic zero-key fallbacks."""
    params = dict(parameters or {})
    action = str(params.get("action") or "status").strip().lower()
    cfg = get_plugin_config("cinema_studio_pro")
    hf_token = str(get_plugin_setting("cinema_studio_pro", "hf_token", "") or "").strip()
    fal_key = str(get_plugin_setting("cinema_studio_pro", "fal_key", "") or "").strip()
    aspect = str(params.get("aspect_ratio") or cfg.get("default_aspect") or "16:9")
    voice = str(params.get("voice") or cfg.get("default_voice") or "en-US-AndrewNeural")
    prompt = str(params.get("prompt") or "A cinematic short film starring the hero subject").strip()
    src_file = _resolve_upload(params, player)

    if action == "status":
        return (
            "Cinema Studio Pro ready. "
            f"Default aspect: {aspect}, default voice: {voice}. "
            f"Fal.ai key: {'configured' if fal_key else 'not set (using local 2.5D studio)'}; "
            f"HF token: {'configured' if hf_token else 'not set (using Pollinations + DDG + local studio)'}."
        )

    if action == "character_scene":
        if not src_file or not Path(src_file).exists():
            return "ERROR: Please upload a reference photo first or provide `file_path`."
        out_path = Path(
            params.get("output_path") or _out_file(None, "character_poster", ".png")
        )
        if fal_key:
            try:
                res_data = _fal_queue_run(
                    "fal-ai/flux-pulid",
                    {
                        "prompt": prompt,
                        "reference_image_url": _file_to_data_uri(Path(src_file)),
                    },
                    fal_key,
                )
                imgs = res_data.get("images") or []
                img_url = imgs[0].get("url") if imgs else ""
                if img_url:
                    _download_binary(img_url, out_path)
                    return f"Face-consistent scene generated via Fal PuLID: {out_path}"
            except Exception as exc:
                print(f"[cinema_studio_pro] Fal PuLID fallback to local poster composite: {exc}")

        _local_poster_composite(Path(src_file), prompt, aspect, out_path)
        return (
            f"Poster composite generated locally: {out_path}. "
            "(Tip: add a Fal.ai key in Settings -> Cinema Studio Pro to unlock AI outfit/face re-posing.)"
        )

    if action == "generate_image":
        return video_studio(
            {
                "action": "generate_image",
                "prompt": prompt,
                "aspect_ratio": aspect,
                "style": params.get("style", "cinematic"),
                "output_path": params.get("output_path"),
                "open_output": params.get("open_output", True),
            },
            player=player,
            session_memory=session_memory,
        )

    if action == "image_to_video":
        if not src_file or not Path(src_file).exists():
            return "ERROR: Please upload an image first or provide a valid `file_path`."
        out_path = Path(
            params.get("output_path") or _out_file(None, "cinema_i2v", ".mp4")
        )
        if fal_key:
            try:
                _fal_generate_video(
                    "fal-ai/wan-i2v",
                    {"prompt": prompt, "image_url": _file_to_data_uri(Path(src_file))},
                    fal_key,
                    out_path,
                )
                return f"Cloud Image-to-Video generated cleanly: {out_path}"
            except Exception as exc:
                print(f"[cinema_studio_pro] Fal I2V fallback to local studio: {exc}")

        return video_studio(
            {
                "action": "image_to_film",
                "file_path": src_file,
                "prompt": prompt,
                "duration": int(params.get("duration") or 10),
                "aspect_ratio": aspect,
                "voice": voice,
                "mood": params.get("mood", "cinematic"),
                "style": params.get("style", "cinematic"),
                "output_path": params.get("output_path"),
                "open_output": params.get("open_output", True),
            },
            player=player,
            session_memory=session_memory,
        )

    if action == "text_to_video":
        out_path = Path(
            params.get("output_path") or _out_file(None, "cinema_t2v", ".mp4")
        )
        if fal_key:
            try:
                _fal_generate_video(
                    "fal-ai/wan-t2v",
                    {"prompt": prompt},
                    fal_key,
                    out_path,
                )
                return f"Cloud Text-to-Video generated cleanly: {out_path}"
            except Exception as exc:
                print(f"[cinema_studio_pro] Fal T2V fallback to local studio: {exc}")
        if hf_token:
            try:
                _hf_generate_video(prompt, hf_token, out_path)
                return f"Hugging Face Text-to-Video generated cleanly: {out_path}"
            except Exception as exc:
                print(f"[cinema_studio_pro] HF T2V fallback to local studio: {exc}")

        return video_studio(
            {
                "action": "create_film",
                "prompt": prompt,
                "duration": int(params.get("duration") or 18),
                "aspect_ratio": aspect,
                "voice": voice,
                "mood": params.get("mood", "epic"),
                "style": params.get("style", "cinematic"),
                "output_path": params.get("output_path"),
                "open_output": params.get("open_output", True),
            },
            player=player,
            session_memory=session_memory,
        )

    if action == "image_to_film":
        film_params = {
            "action": "image_to_film",
            "prompt": prompt,
            "duration": int(params.get("duration") or 20),
            "aspect_ratio": aspect,
            "voice": voice,
            "mood": params.get("mood", "epic"),
            "style": params.get("style", "cinematic"),
            "output_path": params.get("output_path"),
            "open_output": params.get("open_output", True),
        }
        if src_file:
            film_params["file_path"] = src_file
        return video_studio(film_params, player=player, session_memory=session_memory)

    return f"ERROR: Unknown cinema_studio_pro action '{action}'."
