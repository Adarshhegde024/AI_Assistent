"""
actions/agent_task.py — Multi-step autonomous task planner & executor.

Referenced in core/prompt.txt for complex 3+ step requests (e.g., "Open Chrome,
play a video on YouTube, wait 3 seconds, and make it full screen", or "Read my
latest unread email and send a summary message on WhatsApp").
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

_MAX_STEPS = 8


def _get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


def _get_api_key() -> str:
    cfg = json.loads((_get_base_dir() / "config" / "api_keys.json").read_text(encoding="utf-8"))
    return cfg["gemini_api_key"]


def _available_tools() -> dict[str, dict]:
    """Collect currently loaded action & plugin handlers from sys.modules."""
    tools: dict[str, dict] = {}
    for mod_name, mod in list(sys.modules.items()):
        if not (mod_name.startswith("actions.") or mod_name.startswith("plugins.")):
            continue
        if mod_name.endswith("agent_task"):
            continue
        meta = getattr(mod, "TOOL", None)
        if isinstance(meta, dict) and callable(meta.get("handler")):
            tools[meta["name"]] = {
                "description": meta.get("description", ""),
                "parameters": meta.get("parameters", {}),
                "handler": meta["handler"],
                "kind": "action",
            }
            continue
        pmeta = getattr(mod, "PLUGIN", None)
        run_fn = getattr(mod, "run", None)
        if isinstance(pmeta, dict) and callable(run_fn):
            tools[pmeta["name"]] = {
                "description": pmeta.get("description", ""),
                "parameters": pmeta.get("parameters", {}),
                "handler": run_fn,
                "kind": "plugin",
            }
    return tools


def _plan_steps(goal: str, tools: dict[str, dict]) -> list[dict]:
    from google import genai

    catalog = "\n".join(
        f"- {name}: {info['description'][:180]} | params={list((info['parameters'].get('properties') or {}).keys())}"
        for name, info in sorted(tools.items())
    )
    prompt = f"""You are JARVIS's task planner. Break the user's goal into an ordered list of tool calls (max {_MAX_STEPS} steps).
Available tools:
{catalog}

Special wait step allowed: {{"tool": "wait", "args": {{"seconds": 2.0}}}}

Rules:
- Return ONLY a JSON array of objects: [{{"tool": "...", "args": {{...}}}}]. No markdown, no explanation.
- Use exact tool names and parameter names from the list above.
- If the goal opens a web page/video and then interacts with it (e.g. fullscreen 'f' or closing tabs), add a short wait (2-3s) after opening.

Goal: {goal}
JSON:"""

    client = genai.Client(api_key=_get_api_key())
    resp = client.models.generate_content(model="gemini-3.5-flash", contents=prompt)
    raw = (resp.text or "").strip()
    raw = re.sub(r"^```[a-zA-Z]*\r?\n?", "", raw)
    raw = re.sub(r"\r?\n?```\s*$", "", raw).strip()
    steps = json.loads(raw)
    if not isinstance(steps, list):
        raise ValueError("Planner did not return a JSON array.")
    return steps[:_MAX_STEPS]


def agent_task(
    parameters: dict = None,
    response=None,
    player=None,
    session_memory=None,
    speak=None,
) -> str:
    params = parameters or {}
    goal = (params.get("goal") or params.get("task") or "").strip()
    if not goal:
        return "Please provide a goal for agent_task."

    if player:
        player.write_log(f"[Agent] Planning: {goal}")

    tools = _available_tools()
    try:
        steps = _plan_steps(goal, tools)
    except Exception as e:
        return f"Could not plan multi-step task: {e}"

    if not steps:
        return "No actionable steps were planned."

    results: list[str] = []
    for idx, step in enumerate(steps, 1):
        tool_name = str(step.get("tool", "")).strip()
        args = step.get("args") or {}
        if not isinstance(args, dict):
            args = {}

        if tool_name == "wait":
            secs = max(0.1, min(15.0, float(args.get("seconds", 1.5))))
            time.sleep(secs)
            results.append(f"{idx}. Waited {secs:.1f}s")
            continue

        entry = tools.get(tool_name)
        if not entry:
            results.append(f"{idx}. Skipped unknown tool '{tool_name}'")
            continue

        if player:
            player.write_log(f"[Agent] Step {idx}/{len(steps)}: {tool_name}")

        try:
            import inspect
            fn = entry["handler"]
            sig = inspect.signature(fn)
            has_var = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            kw = {}
            if has_var or "player" in sig.parameters:
                kw["player"] = player
            if has_var or "session_memory" in sig.parameters:
                kw["session_memory"] = session_memory
            if has_var or "speak" in sig.parameters:
                kw["speak"] = speak
            out = fn(args, **kw) if entry["kind"] == "plugin" else fn(parameters=args, **kw)
            results.append(f"{idx}. {tool_name}: {str(out)[:140]}")
        except Exception as e:
            results.append(f"{idx}. {tool_name} error: {e}")

    summary = "\n".join(results)
    if player:
        player.write_log(f"[Agent] Completed {len(steps)} steps.")
    return f"Completed multi-step task:\n{summary}"


TOOL = {
    "name": "agent_task",
    "description": (
        "Plans and executes a complex multi-step goal (3+ steps) sequentially using "
        "JARVIS's tools (e.g. open Chrome, play a video, wait, fullscreen; or read an "
        "email and message someone). Only use for multi-step workflows that require "
        "several tools in sequence."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "goal": {
                "type": "STRING",
                "description": "Full natural-language description of the multi-step goal to execute",
            }
        },
        "required": ["goal"],
    },
    "handler": agent_task,
}
