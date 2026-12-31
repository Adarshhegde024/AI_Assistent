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
    from core.llm_client import generate_resilient_text

    catalog = "\n".join(
        f"- {name}: {info['description'][:180]} | params={list((info['parameters'].get('properties') or {}).keys())}"
        for name, info in sorted(tools.items())
    )
    prompt = f"""You are JARVIS's parallel DAG task planner. Break the user's goal into step objects (max {_MAX_STEPS} steps).
Available tools:
{catalog}

Special wait step allowed: {{"id": "w1", "tool": "wait", "args": {{"seconds": 2.0}}, "depends_on": []}}

Rules:
- Return ONLY a JSON array of objects:
  [{{"id": "s1", "tool": "...", "args": {{...}}, "depends_on": []}}]
- Independent tasks MUST have `"depends_on": []` so they run in parallel!
- If step B needs step A's output, list `"s1"` in `"depends_on"` and optionally reference `{{{{s1}}}}` inside step B's string argument.
- Use exact tool names and parameter names from the list above.
- If opening a page/video then sending a keypress (e.g. fullscreen), depend on the open step + a short wait.

Goal: {goal}
JSON:"""

    raw = generate_resilient_text(prompt, gemini_api_key=_get_api_key())
    raw = re.sub(r"^```[a-zA-Z]*\r?\n?", "", (raw or "").strip())
    raw = re.sub(r"\r?\n?```\s*$", "", raw).strip()
    m = re.search(r"\[.*\]", raw, re.DOTALL)
    steps = json.loads(m.group(0) if m else raw)
    if not isinstance(steps, list):
        raise ValueError("Planner did not return a JSON array.")
    normalized = []
    for idx, st in enumerate(steps[:_MAX_STEPS], 1):
        if not isinstance(st, dict):
            continue
        sid = str(st.get("id") or f"s{idx}").strip()
        deps = st.get("depends_on") if isinstance(st.get("depends_on"), list) else []
        normalized.append({
            "id": sid,
            "tool": str(st.get("tool") or "").strip(),
            "args": st.get("args") if isinstance(st.get("args"), dict) else {},
            "depends_on": [str(d) for d in deps],
        })
    return normalized


def _resolve_refs(obj, outputs: dict[str, str]):
    """Replace `{{step_id}}` placeholders in strings/dicts/lists with prior step outputs."""
    if isinstance(obj, str):
        def _sub(match):
            key = match.group(1).strip()
            return outputs.get(key, match.group(0))[:900]
        return re.sub(r"\{\{([a-zA-Z0-9_-]+)\}\}", _sub, obj)
    if isinstance(obj, dict):
        return {k: _resolve_refs(v, outputs) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_refs(v, outputs) for v in obj]
    return obj


def _invoke_tool_step(
    tool_name: str,
    args: dict,
    tools: dict[str, dict],
    player=None,
    session_memory=None,
    speak=None,
) -> str:
    if tool_name == "wait":
        secs = max(0.05, min(15.0, float(args.get("seconds", 1.5))))
        time.sleep(secs)
        return f"Waited {secs:.1f}s"

    entry = tools.get(tool_name)
    if not entry:
        raise ValueError(f"Unknown tool '{tool_name}'")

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

    def _call(a: dict) -> str:
        res = fn(a, **kw) if entry["kind"] == "plugin" else fn(parameters=a, **kw)
        return str(res if res is not None else "Done.")

    try:
        out = _call(args)
        # Transient soft retry once if tool hit temporary network/lock hiccup
        if out.lower().startswith(("error:", "tool ", f"{tool_name} '")) and "503" in out:
            time.sleep(0.5)
            out = _call(args)
        return out
    except Exception as first_exc:
        # Self-healing retry for transient execution error
        time.sleep(0.35)
        try:
            return _call(args)
        except Exception as second_exc:
            return f"{tool_name} error: {second_exc or first_exc}"


def _execute_dag(
    steps: list[dict],
    tools: dict[str, dict],
    player=None,
    session_memory=None,
    speak=None,
) -> list[str]:
    """Execute planned DAG waves concurrently when dependencies are satisfied."""
    from concurrent.futures import ThreadPoolExecutor

    outputs: dict[str, str] = {}
    done_ids: set[str] = set()
    remaining = list(steps)
    ordered_log: list[str] = []

    while remaining:
        ready = [st for st in remaining if all(d in done_ids or d not in {s["id"] for s in steps} for d in st["depends_on"])]
        if not ready:
            # Break malformed dependency cycle cleanly by running next remaining step
            ready = [remaining[0]]

        if player:
            try:
                names = ", ".join(f"{s['id']}:{s['tool']}" for s in ready)
                player.write_log(f"[Agent] Wave ({len(ready)}): {names}")
            except Exception:
                pass

        def _run_one(st: dict) -> tuple[dict, str]:
            resolved_args = _resolve_refs(st.get("args") or {}, outputs)
            res = _invoke_tool_step(
                st["tool"], resolved_args, tools,
                player=player, session_memory=session_memory, speak=speak,
            )
            return st, res

        if len(ready) == 1:
            st, out = _run_one(ready[0])
            outputs[st["id"]] = out
            done_ids.add(st["id"])
            ordered_log.append(f"[{st['id']}] {st['tool']}: {out[:160]}")
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(ready))) as pool:
                for st, out in pool.map(_run_one, ready):
                    outputs[st["id"]] = out
                    done_ids.add(st["id"])
                    ordered_log.append(f"[{st['id']}] {st['tool']}: {out[:160]}")

        ready_ids = {s["id"] for s in ready}
        remaining = [s for s in remaining if s["id"] not in ready_ids]

    return ordered_log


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
        player.write_log(f"[Agent] Planning DAG: {goal}")

    tools = _available_tools()
    try:
        steps = _plan_steps(goal, tools)
    except Exception as e:
        return f"Could not plan multi-step task: {e}"

    if not steps:
        return "No actionable steps were planned."

    if player:
        try:
            plan_md = "\n".join(
                f"- **{s['id']}** `{s['tool']}` (deps={s['depends_on'] or 'none'})"
                for s in steps
            )
            player.show_content(f"AGENT DAG ({len(steps)} steps)", plan_md)
        except Exception:
            pass

    results = _execute_dag(
        steps, tools, player=player, session_memory=session_memory, speak=speak
    )
    summary = "\n".join(results)
    if player:
        player.write_log(f"[Agent] Completed {len(steps)} steps.")
    return f"Completed multi-step task:\n{summary}"


TOOL = {
    "name": "agent_task",
    "description": (
        "Plans and executes a complex multi-step goal (3+ steps) using a parallel DAG runner "
        "with step output chaining (`{{step_id}}`), resilient LLM failover, and automatic self-healing retries."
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
