"""MCP Bridge plugin: configure, inspect, and invoke Model Context Protocol (MCP) servers."""
from __future__ import annotations

import json
from core.mcp_client import MCP_CONFIG_PATH, get_mcp_manager


PLUGIN = {
    "name": "mcp_bridge",
    "description": (
        "Manage and call external Model Context Protocol (MCP) servers configured in "
        "config/mcp_servers.json (`list_servers`, `add_server`, `remove_server`, "
        "`list_tools`, `call_tool`, `status`). Supports both local stdio commands and HTTP URLs."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["list_servers", "add_server", "remove_server", "list_tools", "call_tool", "status"],
                "description": "MCP operation to execute.",
            },
            "server": {
                "type": "STRING",
                "description": "Configured MCP server name (e.g. 'filesystem', 'github').",
            },
            "command": {
                "type": "STRING",
                "description": "Executable command for stdio MCP server (e.g. 'npx' or 'python').",
            },
            "args": {
                "type": "ARRAY",
                "items": {"type": "STRING"},
                "description": "Command-line arguments for stdio MCP server.",
            },
            "url": {
                "type": "STRING",
                "description": "Streamable HTTP endpoint URL for remote MCP server.",
            },
            "tool": {
                "type": "STRING",
                "description": "MCP tool name for call_tool.",
            },
            "arguments": {
                "type": "STRING",
                "description": "JSON string of tool arguments for call_tool.",
            },
        },
        "required": ["action"],
    },
}


def run(parameters: dict, player=None, session_memory=None) -> str:
    params = parameters or {}
    action = str(params.get("action") or "list_servers").lower().strip()
    mgr = get_mcp_manager()

    try:
        if action in ("status", "list_servers"):
            servers = mgr.load_config()
            if not servers:
                return (
                    f"No MCP servers configured yet in {MCP_CONFIG_PATH}. "
                    "Use add_server with a stdio command or HTTP url to connect one."
                )
            lines = []
            for name, cfg in servers.items():
                kind = cfg.get("url") or f"{cfg.get('command', '')} {' '.join(cfg.get('args') or [])}".strip()
                state = "enabled" if cfg.get("enabled", True) else "disabled"
                lines.append(f"- {name} ({state}): {kind}")
            return "Configured MCP servers:\n" + "\n".join(lines)

        if action == "add_server":
            srv = str(params.get("server") or "").strip()
            if not srv:
                return "Please provide a 'server' name."
            entry = mgr.add_server(
                srv,
                command=str(params.get("command") or ""),
                args=list(params.get("args") or []),
                url=str(params.get("url") or ""),
            )
            tools = mgr.list_tools(srv)
            t_names = [t.get("name") for t in tools[:10]]
            return f"Added MCP server '{srv}' ({entry.get('url') or entry.get('command')}) — discovered {len(tools)} tool(s): {t_names}"

        if action == "remove_server":
            srv = str(params.get("server") or "").strip()
            if mgr.remove_server(srv):
                return f"Removed MCP server '{srv}'."
            return f"MCP server '{srv}' was not found."

        if action == "list_tools":
            srv = str(params.get("server") or "").strip()
            if not srv:
                return "Please provide 'server'."
            tools = mgr.list_tools(srv)
            if not tools:
                return f"MCP server '{srv}' exposed 0 tools."
            lines = [f"- {t.get('name')}: {(t.get('description') or '')[:100]}" for t in tools]
            if player:
                try:
                    player.show_content(f"MCP TOOLS — {srv}", "\n".join(lines))
                except Exception:
                    pass
            return f"Tools on MCP server '{srv}':\n" + "\n".join(lines[:15])

        if action == "call_tool":
            srv = str(params.get("server") or "").strip()
            tool = str(params.get("tool") or "").strip()
            if not srv or not tool:
                return "Provide both 'server' and 'tool'."
            raw_args = params.get("arguments") or {}
            if isinstance(raw_args, str):
                raw_args = json.loads(raw_args) if raw_args.strip() else {}
            return mgr.call_tool(srv, tool, raw_args)

        return f"Unknown mcp_bridge action: '{action}'"
    except Exception as exc:
        return f"mcp_bridge '{action}' failed: {exc}"
