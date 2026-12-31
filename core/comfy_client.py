"""Lightweight zero-dependency ComfyUI REST client for zero-quota local diffusion."""
from __future__ import annotations

import json
import random
import time
import urllib.parse
import urllib.request
from typing import Optional


def probe_comfyui(base_url: str = "http://127.0.0.1:8188", timeout: float = 1.2) -> dict:
    """Check if local ComfyUI server is running and list available checkpoints."""
    url = (base_url or "http://127.0.0.1:8188").strip().rstrip("/")
    if not url:
        return {"available": False, "url": "", "checkpoints": []}
    try:
        req = urllib.request.Request(
            f"{url}/object_info/CheckpointLoaderSimple",
            headers={"User-Agent": "JarvisStudio/1.0"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        ckpts = (
            (((data.get("CheckpointLoaderSimple") or {}).get("input") or {}).get("required") or {})
            .get("ckpt_name") or [[]]
        )
        names = list(ckpts[0]) if ckpts and isinstance(ckpts[0], list) else []
        return {"available": True, "url": url, "checkpoints": [str(n) for n in names]}
    except Exception:
        return {"available": False, "url": url, "checkpoints": []}


def comfyui_txt2img(
    prompt: str,
    width: int = 768,
    height: int = 512,
    checkpoint: str = "",
    base_url: str = "http://127.0.0.1:8188",
    steps: int = 18,
    seed: int = 0,
    timeout: float = 90.0,
) -> Optional[bytes]:
    """Run a standard ComfyUI txt2img workflow graph and return raw image bytes."""
    info = probe_comfyui(base_url, timeout=1.0)
    if not info.get("available"):
        return None

    url = info["url"]
    ckpts = info.get("checkpoints") or []
    ckpt = (checkpoint or "").strip() or (ckpts[0] if ckpts else "")
    if not ckpt:
        return None

    w = max(256, (int(width) // 64) * 64)
    h = max(256, (int(height) // 64) * 64)
    s_val = int(seed) if seed else random.randint(1, 2_000_000_000)

    workflow = {
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "cfg": 7.0,
                "denoise": 1.0,
                "latent_image": ["5", 0],
                "model": ["4", 0],
                "negative": ["7", 0],
                "positive": ["6", 0],
                "sampler_name": "euler",
                "scheduler": "normal",
                "seed": s_val,
                "steps": max(6, min(40, int(steps))),
            },
        },
        "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
        "5": {"class_type": "EmptyLatentImage", "inputs": {"batch_size": 1, "height": h, "width": w}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["4", 1], "text": prompt}},
        "7": {
            "class_type": "CLIPTextEncode",
            "inputs": {"clip": ["4", 1], "text": "blurry, watermark, distorted, low quality"},
        },
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["3", 0], "vae": ["4", 2]}},
        "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "jarvis_studio", "images": ["8", 0]}},
    }

    req = urllib.request.Request(
        f"{url}/prompt",
        data=json.dumps({"prompt": workflow}).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "JarvisStudio/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        queued = json.loads(resp.read().decode("utf-8", errors="ignore"))
    prompt_id = queued.get("prompt_id")
    if not prompt_id:
        return None

    deadline = time.time() + timeout
    while time.time() < deadline:
        hreq = urllib.request.Request(f"{url}/history/{urllib.parse.quote(str(prompt_id))}")
        with urllib.request.urlopen(hreq, timeout=10) as hresp:
            hist = json.loads(hresp.read().decode("utf-8", errors="ignore"))
        item = hist.get(prompt_id)
        if item and isinstance(item.get("outputs"), dict):
            for node_out in item["outputs"].values():
                imgs = node_out.get("images") or []
                if imgs:
                    meta = imgs[0]
                    qs = urllib.parse.urlencode({
                        "filename": meta.get("filename", ""),
                        "subfolder": meta.get("subfolder", ""),
                        "type": meta.get("type", "output"),
                    })
                    vreq = urllib.request.Request(f"{url}/view?{qs}")
                    with urllib.request.urlopen(vreq, timeout=20) as vresp:
                        return vresp.read()
        time.sleep(0.4)
    return None
