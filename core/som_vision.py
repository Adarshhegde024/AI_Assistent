"""Set-of-Mark (SoM) UI Element Annotator & Visual Desktop Agent loop.

Combines Windows UI Automation (`pywinauto` UIA tree) with OpenCV contour fallback
and Gemini Vision so JARVIS can see clickable buttons/inputs as numbered `[1]..[N]`
badges, click exact centers, and execute multi-step visual See->Act->Verify loops.
"""
from __future__ import annotations

import io
import json
import re
import sys
import time
from dataclasses import dataclass
from typing import Callable

import numpy as np

try:
    import cv2
    _CV2 = True
except ImportError:
    _CV2 = False

try:
    import mss
    _MSS = True
except ImportError:
    _MSS = False

try:
    from PIL import Image, ImageDraw, ImageFont
    _PIL = True
except ImportError:
    _PIL = False


_INTERACTIVE_UIA_TYPES = {
    "Button", "Edit", "MenuItem", "TabItem", "Hyperlink",
    "CheckBox", "RadioButton", "ComboBox", "ListItem", "TreeItem",
    "SplitButton", "Document", "Custom",
}


@dataclass
class UIElement:
    idx: int
    role: str
    name: str
    rect: tuple[int, int, int, int]   # left, top, right, bottom (real screen coords)
    center: tuple[int, int]
    source: str = "uia"


def _screen_size() -> tuple[int, int]:
    if _MSS:
        with mss.mss() as sct:
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            return int(mon["width"]), int(mon["height"])
    import pyautogui
    w, h = pyautogui.size()
    return int(w), int(h)


def capture_screen_pil() -> tuple["Image.Image", tuple[int, int, int, int]]:
    """Capture primary monitor as RGB PIL Image + virtual offset (left, top, width, height)."""
    if _MSS:
        try:
            with mss.mss() as sct:
                mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                shot = sct.grab(mon)
                img = Image.frombytes("RGB", shot.size, shot.rgb)
                return img, (int(mon["left"]), int(mon["top"]), int(mon["width"]), int(mon["height"]))
        except Exception as exc:
            print(f"[SoMVision] mss capture failed, falling back to pyautogui: {exc}")
    import pyautogui
    img = pyautogui.screenshot().convert("RGB")
    return img, (0, 0, img.width, img.height)


def collect_uia_elements(
    screen_box: tuple[int, int, int, int],
    max_elements: int = 45,
    time_budget: float = 1.6,
) -> list[UIElement]:
    """Collect visible interactive controls in the active window via Windows UIA."""
    if sys.platform != "win32":
        return []

    s_left, s_top, s_w, s_h = screen_box
    s_right, s_bot = s_left + s_w, s_top + s_h
    deadline = time.time() + time_budget
    found: list[UIElement] = []
    seen_centers: set[tuple[int, int]] = set()

    try:
        import win32gui
        from pywinauto import Application

        hwnd = win32gui.GetForegroundWindow()
        if not hwnd:
            return []
        app = Application(backend="uia").connect(handle=hwnd)
        top = app.window(handle=hwnd)

        for ctrl in top.descendants():
            if time.time() > deadline or len(found) >= max_elements:
                break
            try:
                info = ctrl.element_info
                ctype = str(getattr(info, "control_type", "") or "")
                if ctype not in _INTERACTIVE_UIA_TYPES:
                    continue
                if hasattr(ctrl, "is_visible") and not ctrl.is_visible():
                    continue
                r = info.rectangle
                w = r.right - r.left
                h = r.bottom - r.top
                if w < 10 or h < 10 or w > s_w * 0.92 or h > s_h * 0.85:
                    continue
                if r.right <= s_left or r.left >= s_right or r.bottom <= s_top or r.top >= s_bot:
                    continue
                cx = max(s_left + 1, min(s_right - 1, (r.left + r.right) // 2))
                cy = max(s_top + 1, min(s_bot - 1, (r.top + r.bottom) // 2))
                bucket = (cx // 14, cy // 14)
                if bucket in seen_centers:
                    continue
                name = str(getattr(info, "name", "") or "").strip()
                if not name and ctype == "Custom":
                    continue
                seen_centers.add(bucket)
                found.append(
                    UIElement(
                        idx=len(found) + 1,
                        role=ctype,
                        name=name[:60],
                        rect=(r.left, r.top, r.right, r.bottom),
                        center=(cx, cy),
                        source="uia",
                    )
                )
            except Exception:
                continue
    except Exception:
        return []
    return found


def _iou_or_near(r1: tuple[int, int, int, int], r2: tuple[int, int, int, int]) -> bool:
    cx1, cy1 = (r1[0] + r1[2]) // 2, (r1[1] + r1[3]) // 2
    cx2, cy2 = (r2[0] + r2[2]) // 2, (r2[1] + r2[3]) // 2
    return abs(cx1 - cx2) < 22 and abs(cy1 - cy2) < 18


def collect_cv_regions(
    img_pil: "Image.Image",
    screen_box: tuple[int, int, int, int],
    existing: list[UIElement],
    max_total: int = 55,
) -> list[UIElement]:
    """Detect clickable-looking UI buttons/inputs visually when UIA leaves gaps."""
    if not _CV2 or len(existing) >= max_total:
        return existing
    s_left, s_top, s_w, s_h = screen_box
    rgb = np.array(img_pil)
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    edges = cv2.Canny(gray, 45, 130)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 3))
    dilated = cv2.dilate(edges, kernel, iterations=1)
    contours, _ = cv2.findContours(dilated, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    sx = s_w / max(1, img_pil.width)
    sy = s_h / max(1, img_pil.height)
    out = list(existing)
    candidates = []
    for c in contours:
        x, y, w, h = cv2.boundingRect(c)
        if 18 <= w <= int(img_pil.width * 0.45) and 14 <= h <= int(img_pil.height * 0.14):
            aspect = w / max(1, h)
            if 0.6 <= aspect <= 18.0:
                rx1 = int(s_left + x * sx)
                ry1 = int(s_top + y * sy)
                rx2 = int(s_left + (x + w) * sx)
                ry2 = int(s_top + (y + h) * sy)
                candidates.append((w * h, (rx1, ry1, rx2, ry2)))

    candidates.sort(key=lambda t: t[0], reverse=True)
    for _, rect in candidates:
        if len(out) >= max_total:
            break
        if any(_iou_or_near(rect, e.rect) for e in out):
            continue
        cx = (rect[0] + rect[2]) // 2
        cy = (rect[1] + rect[3]) // 2
        out.append(
            UIElement(
                idx=len(out) + 1,
                role="Region",
                name="",
                rect=rect,
                center=(cx, cy),
                source="vision_cv",
            )
        )
    return out


def annotate_screenshot(
    img_pil: "Image.Image",
    screen_box: tuple[int, int, int, int],
    elements: list[UIElement],
    max_w: int = 1280,
) -> tuple[bytes, str, float]:
    """Draw Set-of-Mark `[id]` boxes onto the screenshot; return (jpeg_bytes, text_index, scale)."""
    s_left, s_top, s_w, _ = screen_box
    scale = min(1.0, max_w / max(1, img_pil.width))
    vis = img_pil.copy()
    if scale < 1.0:
        vis = vis.resize((int(img_pil.width * scale), int(img_pil.height * scale)), Image.Resampling.BILINEAR)

    draw = ImageDraw.Draw(vis, "RGBA")
    try:
        font = ImageFont.truetype(r"C:\Windows\Fonts\segoeuib.ttf", 13)
    except Exception:
        font = ImageFont.load_default()

    lines: list[str] = []
    px_scale_x = vis.width / max(1, s_w)
    px_scale_y = vis.height / max(1, screen_box[3])

    for el in elements:
        l = int((el.rect[0] - s_left) * px_scale_x)
        t = int((el.rect[1] - s_top) * px_scale_y)
        r = int((el.rect[2] - s_left) * px_scale_x)
        b = int((el.rect[3] - s_top) * px_scale_y)
        color = (0, 212, 255, 220) if el.source == "uia" else (255, 190, 40, 200)
        fill_tag = (0, 22, 34, 220) if el.source == "uia" else (34, 22, 0, 215)
        draw.rectangle([l, t, r, b], outline=color, width=2)
        tag = f"[{el.idx}]"
        tb = draw.textbbox((0, 0), tag, font=font)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        tx, ty = max(0, l), max(0, t - th - 4)
        draw.rectangle([tx, ty, tx + tw + 6, ty + th + 4], fill=fill_tag, outline=color, width=1)
        draw.text((tx + 3, ty + 1), tag, font=font, fill=(255, 255, 255, 255))
        label = f' "{el.name}"' if el.name else ""
        lines.append(f"[{el.idx}] {el.role}{label} @ ({el.center[0]},{el.center[1]})")

    buf = io.BytesIO()
    vis.convert("RGB").save(buf, format="JPEG", quality=84)
    return buf.getvalue(), "\n".join(lines), vis.width / max(1, s_w)


def _direct_uia_match(description: str, elements: list[UIElement]) -> UIElement | None:
    """Fast local exact/high-confidence match against named UIA elements (no LLM latency)."""
    q = re.sub(r"\s+", " ", (description or "").strip().lower())
    q_clean = re.sub(
        r"\b(button|icon|tab|link|menu|field|box|input|click|press|tap|select|open|the|a|an|on|in|at)\b",
        "",
        q,
    )
    q_clean = re.sub(r"\s+", " ", q_clean).strip() or q
    if not q_clean:
        return None
    uia_named = [e for e in elements if e.source == "uia" and e.name]
    exact = [e for e in uia_named if e.name.strip().lower() == q_clean]
    if len(exact) == 1:
        return exact[0]
    q_words = set(re.findall(r"[a-z0-9]+", q_clean))
    if not q_words:
        return None
    best, best_score = None, 0.0
    for e in uia_named:
        ew = set(re.findall(r"[a-z0-9]+", e.name.lower()))
        if not ew:
            continue
        score = len(q_words & ew) / max(len(q_words), len(ew))
        if score > best_score:
            best_score = score
            best = e
    return best if best_score >= 0.85 else None


def _vision_json_call(api_key: str, img_bytes: bytes, prompt: str) -> dict:
    from google import genai
    from google.genai import types as gtypes

    client = genai.Client(api_key=api_key)
    last_err = None
    for mdl in ("gemini-3.5-flash-lite", "gemini-3.5-flash"):
        try:
            resp = client.models.generate_content(
                model=mdl,
                contents=[gtypes.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"), prompt],
            )
            raw = (resp.text or "").strip()
            raw = re.sub(r"^```[a-zA-Z]*\r?\n?", "", raw)
            raw = re.sub(r"\r?\n?```\s*$", "", raw).strip()
            m = re.search(r"\{.*\}", raw, re.DOTALL)
            if m:
                return json.loads(m.group(0))
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Vision reasoning failed: {last_err}")


def locate_element_som(description: str, api_key: str) -> tuple[int, int, str] | None:
    """Locate UI element using Windows UIA fast-path + Set-of-Mark Vision fallback."""
    if not _PIL:
        return None
    img_pil, screen_box = capture_screen_pil()
    elements = collect_uia_elements(screen_box)
    direct = _direct_uia_match(description, elements)
    if direct is not None:
        return (direct.center[0], direct.center[1], f"UIA [{direct.idx}] {direct.role} '{direct.name}'")

    if not api_key:
        return None

    elements = collect_cv_regions(img_pil, screen_box, elements)
    jpeg_bytes, index_text, scale = annotate_screenshot(img_pil, screen_box, elements)
    s_left, s_top, s_w, s_h = screen_box

    prompt = (
        f"You are inspecting a Windows screen ({s_w}x{s_h}) annotated with numbered Set-of-Mark boxes.\n"
        f"Find the UI element matching: \"{description}\".\n\n"
        f"Detected elements:\n{index_text or '(none detected by UIA)'}\n\n"
        "Return ONLY valid JSON:\n"
        '{"element_id": <int from list if box matches target, else null>, '
        '"x": <int coordinate in annotated image if element_id is null>, '
        '"y": <int coordinate in annotated image if element_id is null>, '
        '"found": true|false, "reason": "<brief>"}\n'
    )
    data = _vision_json_call(api_key, jpeg_bytes, prompt)
    if not data.get("found", True):
        return None
    eid = data.get("element_id")
    if isinstance(eid, int):
        for el in elements:
            if el.idx == eid:
                return (el.center[0], el.center[1], f"SoM [{el.idx}] {el.role} '{el.name}'")
    if data.get("x") is not None and data.get("y") is not None:
        real_x = int(s_left + float(data["x"]) / max(0.1, scale))
        real_y = int(s_top + float(data["y"]) / max(0.1, scale))
        return (real_x, real_y, f"Vision ({real_x},{real_y})")
    return None


def run_visual_task(
    goal: str,
    api_key: str,
    max_steps: int = 6,
    log_cb: Callable[[str], None] | None = None,
) -> str:
    """Execute a closed-loop visual desktop task: See -> Choose SoM Action -> Act -> Verify."""
    if not api_key:
        return "ERROR: gemini_api_key is required for visual_task."
    if not _PIL:
        return "ERROR: Pillow is required for visual_task."

    import pyautogui
    try:
        import pyperclip
    except ImportError:
        pyperclip = None

    history: list[str] = []
    max_steps = max(1, min(10, int(max_steps)))

    for step in range(1, max_steps + 1):
        img_pil, screen_box = capture_screen_pil()
        elements = collect_uia_elements(screen_box)
        elements = collect_cv_regions(img_pil, screen_box, elements)
        jpeg_bytes, index_text, scale = annotate_screenshot(img_pil, screen_box, elements)
        s_left, s_top, s_w, s_h = screen_box

        hist_txt = "\n".join(f"Step {i+1}: {h}" for i, h in enumerate(history)) or "None yet."
        prompt = (
            f"You are JARVIS Visual Desktop Agent controlling a {s_w}x{s_h} Windows screen.\n"
            f"Goal: {goal}\n"
            f"Step {step}/{max_steps}. Action history:\n{hist_txt}\n\n"
            f"Annotated UI elements:\n{index_text or '(no UIA elements; use annotated image coordinates)'}\n\n"
            "Decide the SINGLE next action, or finish if the goal is already visibly achieved.\n"
            "If you see a login, password prompt, CAPTCHA, or payment page, return status='blocked'.\n"
            "Return ONLY valid JSON:\n"
            '{"status": "continue"|"done"|"blocked", '
            '"action": "click"|"double_click"|"right_click"|"type"|"press"|"hotkey"|"scroll"|"wait", '
            '"element_id": <int or null>, "x": <int or null>, "y": <int or null>, '
            '"text": "<for type>", "key": "<for press/hotkey e.g. ctrl+l or enter>", '
            '"direction": "down"|"up", "reason": "<short note>"}'
        )
        decision = _vision_json_call(api_key, jpeg_bytes, prompt)
        status = str(decision.get("status", "continue")).lower().strip()
        reason = str(decision.get("reason", "")).strip()

        if status == "done":
            return f"Visual task completed in {step - 1} step(s): {reason or goal}"
        if status == "blocked":
            return f"Visual task paused (user action required): {reason}"

        act = str(decision.get("action", "wait")).lower().strip()
        tx, ty = None, None
        eid = decision.get("element_id")
        if isinstance(eid, int):
            for el in elements:
                if el.idx == eid:
                    tx, ty = el.center
                    break
        if tx is None and decision.get("x") is not None and decision.get("y") is not None:
            tx = int(s_left + float(decision["x"]) / max(0.1, scale))
            ty = int(s_top + float(decision["y"]) / max(0.1, scale))

        note = f"{act} ({reason})"
        if log_cb:
            log_cb(f"Step {step}/{max_steps}: {note}")

        if act in ("click", "double_click", "right_click"):
            if tx is None or ty is None:
                history.append(f"skipped {act}: no coordinates")
                continue
            clicks = 2 if act == "double_click" else 1
            btn = "right" if act == "right_click" else "left"
            pyautogui.click(tx, ty, clicks=clicks, button=btn)
            note = f"{act} @ ({tx},{ty}) — {reason}"
        elif act == "type":
            txt = str(decision.get("text", ""))
            if tx is not None and ty is not None:
                pyautogui.click(tx, ty)
                time.sleep(0.15)
            if len(txt) > 20 and pyperclip is not None:
                pyperclip.copy(txt)
                pyautogui.hotkey("ctrl", "v")
            else:
                pyautogui.typewrite(txt, interval=0.03)
            note = f"typed '{txt[:30]}' — {reason}"
        elif act == "press":
            k = str(decision.get("key") or "enter").strip().lower()
            pyautogui.press(k)
            note = f"press '{k}' — {reason}"
        elif act == "hotkey":
            raw_keys = str(decision.get("key") or decision.get("text") or "").strip().lower()
            keys = [p.strip() for p in raw_keys.split("+") if p.strip()]
            if keys:
                pyautogui.hotkey(*keys)
            note = f"hotkey '{raw_keys}' — {reason}"
        elif act == "scroll":
            d = str(decision.get("direction") or "down").lower()
            pyautogui.scroll(-400 if d == "down" else 400)
            note = f"scroll {d} — {reason}"
        else:
            time.sleep(0.8)

        history.append(note)
        time.sleep(0.55)

    return f"Visual task reached max {max_steps} steps. Last actions: {' | '.join(history[-3:])}"
