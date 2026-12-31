"""Standard Model Context Protocol (MCP) Client for JARVIS.

Supports both `stdio` subprocess MCP servers and Streamable HTTP (`url`) servers
using standard JSON-RPC 2.0 (`initialize`, `tools/list`, `tools/call`) with zero
external binary dependencies. Mounted MCP tools convert JSON Schema cleanly into
Gemini Live function-declaration schemas and register into PluginRegistry.
"""
from __future__ import annotations

import atexit
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from threading import Lock
from typing import Any

import requests


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR = _base_dir()
MCP_CONFIG_PATH = BASE_DIR / "config" / "mcp_servers.json"
_WIN_HIDE: dict = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}


def _safe_tool_name(server: str, tool: str) -> str:
    raw = re.sub(r"[^a-zA-Z0-9_]+", "_", f"mcp_{server}_{tool}".lower()).strip("_")
    if not raw or not (raw[0].isalpha() or raw[0] == "_"):
        raw = f"mcp_{raw}"
    return raw[:64]


def normalize_schema_for_gemini(schema: dict | None) -> dict:
    """Convert standard JSON Schema (MCP `inputSchema`) into Gemini `OBJECT` parameter schema."""
    if not isinstance(schema, dict):
        return {"type": "OBJECT", "properties": {}}

    type_map = {
        "string": "STRING",
        "integer": "INTEGER",
        "number": "NUMBER",
        "boolean": "BOOLEAN",
        "array": "ARRAY",
        "object": "OBJECT",
    }

    def _convert(node: Any) -> Any:
        if not isinstance(node, dict):
            return {"type": "STRING"}
        raw_t = node.get("type", "object")
        if isinstance(raw_t, list):
            non_null = [t for t in raw_t if t != "null"]
            raw_t = non_null[0] if non_null else "string"
        g_type = type_map.get(str(raw_t).lower(), "STRING")
        out: dict[str, Any] = {"type": g_type}
        if node.get("description"):
            out["description"] = str(node["description"])[:300]
        if isinstance(node.get("enum"), list) and node["enum"]:
            out["enum"] = [str(x) for x in node["enum"][:25]]
        if g_type == "OBJECT":
            props = {}
            for pk, pv in (node.get("properties") or {}).items():
                props[str(pk)] = _convert(pv)
            out["properties"] = props
            if isinstance(node.get("required"), list):
                out["required"] = [str(r) for r in node["required"] if str(r) in props]
        elif g_type == "ARRAY":
            out["items"] = _convert(node.get("items") or {"type": "string"})
        return out

    converted = _convert(schema)
    if converted.get("type") != "OBJECT":
        converted = {"type": "OBJECT", "properties": {}}
    converted.setdefault("properties", {})
    return converted


class StdioMCPConnection:
    """Persistent JSON-RPC 2.0 `stdio` client for local MCP servers."""

    def __init__(
        self,
        name: str,
        command: str,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
        timeout: float = 20.0,
    ):
        self.name = name
        self.command = command
        self.args = list(args or [])
        self.env = dict(env or {})
        self.timeout = timeout
        self._proc: subprocess.Popen | None = None
        self._lock = Lock()
        self._req_id = 0
        self._initialized = False

    def _start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        proc_env = os.environ.copy()
        for k, v in self.env.items():
            proc_env[str(k)] = str(v)
        self._proc = subprocess.Popen(
            [self.command, *self.args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=proc_env,
            text=False,
            **_WIN_HIDE,
        )
        self._initialized = False

    def _write_msg(self, obj: dict) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        line = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        self._proc.stdin.write(line)
        self._proc.stdin.flush()

    def _read_msg(self) -> dict:
        assert self._proc is not None and self._proc.stdout is not None
        while True:
            raw_line = self._proc.stdout.readline()
            if not raw_line:
                err_tail = ""
                if self._proc.stderr is not None:
                    try:
                        err_tail = self._proc.stderr.read1(512).decode("utf-8", errors="ignore")  # type: ignore[attr-defined]
                    except Exception:
                        pass
                raise RuntimeError(f"MCP server '{self.name}' closed stdout cleanly/unexpectedly. {err_tail}".strip())

            text = raw_line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            # Support Content-Length framing if a server emits LSP-style headers
            if text.lower().startswith("content-length:"):
                length = int(text.split(":", 1)[1].strip())
                while True:
                    sep = self._proc.stdout.readline()
                    if not sep or sep in (b"\r\n", b"\n"):
                        break
                body = self._proc.stdout.read(length)
                return json.loads(body.decode("utf-8", errors="replace"))
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                continue

    def request(self, method: str, params: dict | None = None) -> dict:
        with self._lock:
            self._start()
            self._req_id += 1
            rid = self._req_id
            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
            if params is not None:
                payload["params"] = params
            self._write_msg(payload)
            while True:
                msg = self._read_msg()
                if msg.get("id") == rid:
                    if "error" in msg and msg["error"] is not None:
                        err = msg["error"]
                        raise RuntimeError(f"MCP '{self.name}' {method} error: {err}")
                    return msg.get("result") or {}

    def notify(self, method: str, params: dict | None = None) -> None:
        with self._lock:
            self._start()
            payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                payload["params"] = params
            self._write_msg(payload)

    def ensure_initialized(self) -> None:
        if self._initialized and self._proc is not None and self._proc.poll() is None:
            return
        self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "JARVIS", "version": "2.0"},
            },
        )
        self.notify("notifications/initialized")
        self._initialized = True

    def list_tools(self) -> list[dict]:
        self.ensure_initialized()
        res = self.request("tools/list", {})
        return list(res.get("tools") or [])

    def call_tool(self, tool_name: str, arguments: dict | None = None) -> str:
        self.ensure_initialized()
        res = self.request("tools/call", {"name": tool_name, "arguments": arguments or {}})
        return _format_mcp_tool_result(res)

    def close(self) -> None:
        with self._lock:
            self._initialized = False
            if self._proc is not None:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=2)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
                self._proc = None


class HttpMCPConnection:
    """Streamable HTTP JSON-RPC 2.0 MCP client."""

    def __init__(
        self,
        name: str,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 25.0,
    ):
        self.name = name
        self.url = url.strip()
        self.headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if headers:
            for k, v in headers.items():
                self.headers[str(k)] = str(v)
        self.timeout = timeout
        self._session_id: str | None = None
        self._req_id = 0
        self._initialized = False
        self._lock = Lock()

    def _post(self, payload: dict) -> dict:
        hdrs = dict(self.headers)
        if self._session_id:
            hdrs["Mcp-Session-Id"] = self._session_id
        resp = requests.post(self.url, json=payload, headers=hdrs, timeout=self.timeout)
        resp.raise_for_status()
        sid = resp.headers.get("Mcp-Session-Id")
        if sid:
            self._session_id = sid
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "text/event-stream" in ctype:
            for line in resp.text.splitlines():
                if line.startswith("data:"):
                    body = line[5:].strip()
                    if body and body != "[DONE]":
                        data = json.loads(body)
                        if "id" in data:
                            return data
            return {}
        return resp.json() if resp.text.strip() else {}

    def request(self, method: str, params: dict | None = None) -> dict:
        with self._lock:
            self._req_id += 1
            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": self._req_id, "method": method}
            if params is not None:
                payload["params"] = params
            msg = self._post(payload)
            if "error" in msg and msg["error"] is not None:
                raise RuntimeError(f"MCP '{self.name}' {method} error: {msg['error']}")
            return msg.get("result") or {}

    def ensure_initialized(self) -> None:
        if self._initialized:
            return
        self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "JARVIS", "version": "2.0"},
            },
        )
        try:
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except Exception:
            pass
        self._initialized = True

    def list_tools(self) -> list[dict]:
        self.ensure_initialized()
        return list((self.request("tools/list", {}) or {}).get("tools") or [])

    def call_tool(self, tool_name: str, arguments: dict | None = None) -> str:
        self.ensure_initialized()
        res = self.request("tools/call", {"name": tool_name, "arguments": arguments or {}})
        return _format_mcp_tool_result(res)

    def close(self) -> None:
        self._initialized = False
        self._session_id = None


def _format_mcp_tool_result(res: dict) -> str:
    if not isinstance(res, dict):
        return str(res)
    is_err = bool(res.get("isError"))
    parts: list[str] = []
    for item in (res.get("content") or []):
        if isinstance(item, dict):
            if item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            else:
                parts.append(json.dumps(item, ensure_ascii=False))
        else:
            parts.append(str(item))
    if not parts and "structuredContent" in res:
        parts.append(json.dumps(res["structuredContent"], ensure_ascii=False))
    text = "\n".join(p for p in parts if p).strip() or "Done."
    return f"MCP ERROR: {text}" if is_err else text


class MCPManager:
    """Manages configured MCP servers and mounts their tools into JARVIS PluginRegistry."""

    def __init__(self, config_path: Path = MCP_CONFIG_PATH):
        self.config_path = config_path
        self._conns: dict[str, StdioMCPConnection | HttpMCPConnection] = {}
        self._lock = Lock()

    def load_config(self) -> dict[str, dict]:
        if not self.config_path.exists():
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            self.config_path.write_text('{\n  "mcpServers": {}\n}\n', encoding="utf-8")
            return {}
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            servers = raw.get("mcpServers") or {}
            return servers if isinstance(servers, dict) else {}
        except Exception:
            return {}

    def save_config(self, servers: dict[str, dict]) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(
            json.dumps({"mcpServers": servers}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    def add_server(
        self,
        name: str,
        command: str = "",
        args: list[str] | None = None,
        url: str = "",
        headers: dict[str, str] | None = None,
        env: dict[str, str] | None = None,
        enabled: bool = True,
    ) -> dict:
        clean_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip().lower()).strip("_")
        if not clean_name:
            raise ValueError("Server name is required.")
        servers = self.load_config()
        entry: dict[str, Any] = {"enabled": bool(enabled)}
        if url.strip():
            entry["url"] = url.strip()
            if headers:
                entry["headers"] = headers
        elif command.strip():
            entry["command"] = command.strip()
            entry["args"] = list(args or [])
            if env:
                entry["env"] = env
        else:
            raise ValueError("Provide either `command` (stdio) or `url` (http).")
        servers[clean_name] = entry
        self.save_config(servers)
        self.close_server(clean_name)
        return entry

    def remove_server(self, name: str) -> bool:
        servers = self.load_config()
        if name not in servers:
            return False
        del servers[name]
        self.save_config(servers)
        self.close_server(name)
        return True

    def get_connection(self, name: str) -> StdioMCPConnection | HttpMCPConnection:
        with self._lock:
            if name in self._conns:
                return self._conns[name]
            servers = self.load_config()
            cfg = servers.get(name)
            if not cfg:
                raise KeyError(f"Unknown MCP server: {name}")
            if cfg.get("url"):
                conn: StdioMCPConnection | HttpMCPConnection = HttpMCPConnection(
                    name, cfg["url"], headers=cfg.get("headers")
                )
            elif cfg.get("command"):
                conn = StdioMCPConnection(
                    name, cfg["command"], args=cfg.get("args"), env=cfg.get("env")
                )
            else:
                raise ValueError(f"MCP server '{name}' has neither 'command' nor 'url'")
            self._conns[name] = conn
            return conn

    def close_server(self, name: str) -> None:
        with self._lock:
            conn = self._conns.pop(name, None)
        if conn is not None:
            conn.close()

    def close_all(self) -> None:
        with self._lock:
            conns = list(self._conns.values())
            self._conns.clear()
        for c in conns:
            try:
                c.close()
            except Exception:
                pass

    def list_tools(self, server_name: str) -> list[dict]:
        return self.get_connection(server_name).list_tools()

    def call_tool(self, server_name: str, tool_name: str, arguments: dict | None = None) -> str:
        return self.get_connection(server_name).call_tool(tool_name, arguments)

    def mount_into_registry(self, registry, core_tool_names: set[str], logger=print) -> int:
        """Connect enabled MCP servers and register their tools as PluginRecords."""
        from core.plugin_loader import PluginRecord

        servers = self.load_config()
        mounted = 0
        for srv_name, cfg in servers.items():
            if not isinstance(cfg, dict) or not cfg.get("enabled", True):
                continue
            try:
                tools = self.list_tools(srv_name)
                for t in tools:
                    orig_name = str(t.get("name") or "").strip()
                    if not orig_name:
                        continue
                    safe_name = _safe_tool_name(srv_name, orig_name)
                    if safe_name in core_tool_names or registry.has(safe_name):
                        continue
                    desc = str(t.get("description") or f"MCP tool '{orig_name}' on server '{srv_name}'").strip()
                    params = normalize_schema_for_gemini(t.get("inputSchema"))

                    def _make_runner(sn: str, tn: str):
                        def _runner(parameters: dict, player=None, session_memory=None) -> str:
                            return self.call_tool(sn, tn, parameters or {})
                        return _runner

                    rec = PluginRecord(
                        name=safe_name,
                        description=f"[MCP:{srv_name}] {desc}",
                        parameters=params,
                        run=_make_runner(srv_name, orig_name),
                        file=f"mcp:{srv_name}",
                        valid=True,
                        error="",
                        settings=None,
                    )
                    registry._plugins[safe_name] = rec
                    registry._all_records.append(rec)
                    mounted += 1
                logger(f"[MCP] Mounted {len(tools)} tool(s) from '{srv_name}'.")
            except Exception as exc:
                logger(f"[MCP] Skipping server '{srv_name}': {exc}")
        return mounted


_MANAGER = MCPManager()
atexit.register(_MANAGER.close_all)


def get_mcp_manager() -> MCPManager:
    return _MANAGER
