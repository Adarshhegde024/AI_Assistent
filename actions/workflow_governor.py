"""Workflow Governor tool: Permission Tiers, Audit Trail, Macros & Plugin Hot-Reload."""
from __future__ import annotations

from actions.agent_task import _available_tools, _invoke_tool_step
from core import governance as gov


def workflow_governor(
    parameters: dict = None,
    player=None,
    session_memory=None,
    speak=None,
) -> str:
    params = parameters or {}
    action = str(params.get("action") or "get_mode").lower().strip()

    try:
        if action == "get_mode":
            return f"Current permission tier: '{gov.get_permission_mode()}' (safe | copilot | autonomous)."

        if action == "set_mode":
            m = gov.set_permission_mode(str(params.get("mode") or ""))
            return f"Permission tier updated to '{m}'."

        if action == "audit_log":
            rows = gov.read_audit(limit=int(params.get("limit") or 10))
            if not rows:
                return "Audit log is empty."
            lines = [f"- {r['ts']} [{r['mode']}] {r['tool']} ({r['status']}): {r['result'][:80]}" for r in rows]
            txt = "Recent tool audit trail:\n" + "\n".join(lines)
            if player:
                try:
                    player.show_content("ACTION AUDIT LOG", txt)
                except Exception:
                    pass
            return txt

        if action == "verify_audit":
            ok, count = gov.verify_audit_chain()
            return (
                f"Audit hash-chain VERIFIED ({count} entries intact)."
                if ok
                else f"WARNING: Audit hash-chain mismatch detected at entry #{count}!"
            )

        if action == "macro_start":
            return gov.start_recording(str(params.get("name") or ""))

        if action == "macro_stop":
            return gov.stop_recording()

        if action == "macro_list":
            macros = gov.list_macros()
            if not macros:
                return "No workflow macros saved yet."
            return "Saved workflow macros:\n" + "\n".join(
                f"- {k}: {len(v)} step(s) ({', '.join(s['tool'] for s in v[:4])})"
                for k, v in macros.items()
            )

        if action == "macro_delete":
            name = str(params.get("name") or "")
            return f"Deleted macro '{name}'." if gov.delete_macro(name) else f"Macro '{name}' not found."

        if action == "macro_run":
            name = str(params.get("name") or "").strip().lower()
            macros = gov.list_macros()
            steps = macros.get(name)
            if not steps:
                return f"Macro '{name}' not found."
            tools = _available_tools()
            out_lines = []
            for idx, st in enumerate(steps, 1):
                res = _invoke_tool_step(
                    st["tool"], st.get("args") or {}, tools,
                    player=player, session_memory=session_memory, speak=speak,
                )
                out_lines.append(f"{idx}. {st['tool']}: {res[:120]}")
            return f"Ran macro '{name}':\n" + "\n".join(out_lines)

        if action == "reload_plugins":
            # Look up active PluginRegistry via caller-injected reference or fresh discovery
            import sys
            from pathlib import Path
            from core.action_loader import discover_actions
            from core.plugin_loader import discover_plugins

            root = Path(__file__).resolve().parent.parent
            acts = discover_actions(root / "actions")
            plugs = discover_plugins(root / "plugins", acts.names())
            rej = sum(1 for r in plugs._all_records if not r.valid)
            return f"Hot-reloaded plugins: {len(plugs._plugins)} active, {rej} rejected."

        return f"Unknown workflow_governor action: '{action}'"
    except Exception as exc:
        return f"workflow_governor '{action}' failed: {exc}"


TOOL = {
    "name": "workflow_governor",
    "description": (
        "Safety tiers, audit trail, teach-by-example workflow macros, and live plugin hot-reload "
        "(`set_mode`, `get_mode`, `audit_log`, `verify_audit`, `macro_start`, `macro_stop`, "
        "`macro_list`, `macro_run`, `macro_delete`, `reload_plugins`)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": [
                    "get_mode", "set_mode", "audit_log", "verify_audit",
                    "macro_start", "macro_stop", "macro_list", "macro_run", "macro_delete",
                    "reload_plugins",
                ],
                "description": "Governor operation.",
            },
            "mode": {"type": "STRING", "enum": ["safe", "copilot", "autonomous"], "description": "Permission tier for set_mode."},
            "name": {"type": "STRING", "description": "Macro name for macro_start / macro_run / macro_delete."},
            "limit": {"type": "INTEGER", "description": "Number of audit entries to read (default 10)."},
        },
        "required": ["action"],
    },
    "handler": workflow_governor,
}
