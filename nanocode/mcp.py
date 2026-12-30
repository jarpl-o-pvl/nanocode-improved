"""MCP (Model Context Protocol) client for NanoCode.

Supports stdio MCP servers and remote HTTP MCP servers configured in
~/.config/nanocode/mcp.json:
{
  "servers": [
    {"name": "github", "command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"], "env": {"GITHUB_TOKEN": "..."}},
    {"name": "remote", "url": "https://example.com/mcp"}
  ]
}
Provides list_tools and call_tool via JSON-RPC 2.0.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

from .config import config_dir


MCP_PATH = config_dir() / "mcp.json"


def load_config() -> dict:
    try:
        data = json.loads(MCP_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def save_config(data: dict) -> None:
    MCP_PATH.parent.mkdir(parents=True, exist_ok=True)
    MCP_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def add_server(name: str, command: str = "", args: list[str] | None = None, env: dict | None = None, url: str = "") -> dict:
    """Add or replace an MCP server in mcp.json."""
    name = (name or "").strip()
    if not name:
        raise ValueError("Нужно имя MCP-сервера")
    if not command and not url:
        raise ValueError("Нужна команда запуска или URL сервера")
    spec: dict = {"name": name}
    if url:
        spec["url"] = url
    else:
        spec["command"] = command
        spec["args"] = list(args or [])
        if env:
            spec["env"] = dict(env)
    data = load_config()
    servers = [s for s in (data.get("servers") or []) if isinstance(s, dict) and s.get("name") != name]
    servers.append(spec)
    data["servers"] = servers
    save_config(data)
    return spec


def remove_server(name: str) -> bool:
    data = load_config()
    servers = [s for s in (data.get("servers") or []) if isinstance(s, dict)]
    kept = [s for s in servers if s.get("name") != name]
    if len(kept) == len(servers):
        return False
    data["servers"] = kept
    save_config(data)
    return True


class McpServer:
    def __init__(self, spec: dict):
        self.name = spec.get("name") or spec.get("url") or spec.get("command")
        self.spec = spec
        self.proc: subprocess.Popen | None = None
        self._id = 0
        self._lock = threading.Lock()
        self.tools: list[dict] = []
        self.remote = bool(spec.get("url"))

    def start(self) -> None:
        if self.remote:
            self._http_request("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "nanocode", "version": "1.0.1 Beta"},
            })
            self._http_notify("notifications/initialized", {})
            tools = self._http_request("tools/list", {})
            self.tools = (tools or {}).get("tools", []) if isinstance(tools, dict) else []
            return
        cmd = [self.spec["command"]] + list(self.spec.get("args") or [])
        env = dict(os.environ)
        env.update(self.spec.get("env") or {})
        self.proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, env=env, bufsize=1,
        )
        self._request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "nanocode", "version": "1.0.1 Beta"},
        })
        self._notify("notifications/initialized", {})
        tools = self._request("tools/list", {})
        self.tools = (tools or {}).get("tools", []) if isinstance(tools, dict) else []

    def _next_id(self) -> int:
        with self._lock:
            self._id += 1
            return self._id

    def _http_request(self, method: str, params: dict, timeout: float = 30.0):
        url = self.spec.get("url") or ""
        if not url:
            return None
        rid = self._next_id()
        msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "NanoCode/1.0.1 Beta",
        }
        token = self.spec.get("token") or (self.spec.get("env") or {}).get("MCP_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=json.dumps(msg).encode("utf-8"), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                raw = resp.read(4_000_000).decode("utf-8", "replace")
        except (urllib.error.HTTPError, urllib.error.URLError, OSError) as exc:
            raise RuntimeError(f"MCP {self.name}: нет связи ({str(exc)[:120]})") from None
        if "text/event-stream" in ctype:
            result = None
            for line in raw.splitlines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                try:
                    obj = json.loads(line[5:].strip())
                except ValueError:
                    continue
                if obj.get("id") == rid:
                    if "error" in obj:
                        return {"error": obj["error"]}
                    result = obj.get("result")
            return result
        try:
            obj = json.loads(raw)
        except ValueError:
            return None
        if "error" in obj:
            return {"error": obj["error"]}
        return obj.get("result")

    def _http_notify(self, method: str, params: dict) -> None:
        url = self.spec.get("url") or ""
        if not url:
            return
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        try:
            req = urllib.request.Request(url, data=json.dumps(msg).encode("utf-8"), headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=10):
                pass
        except Exception:
            pass

    def _request(self, method: str, params: dict):
        if self.proc is None or self.proc.stdin is None or self.proc.stdout is None:
            return None
        rid = self._next_id()
        msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        try:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            return None
        while True:
            try:
                line = self.proc.stdout.readline()
            except (OSError, ValueError):
                return None
            if not line:
                return None
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if obj.get("id") == rid:
                if "error" in obj:
                    return {"error": obj["error"]}
                return obj.get("result")

    def _notify(self, method: str, params: dict) -> None:
        if self.proc is None or self.proc.stdin is None:
            return
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        try:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        if self.remote:
            return self._http_request("tools/call", {"name": name, "arguments": arguments or {}}) or {}
        return self._request("tools/call", {"name": name, "arguments": arguments or {}}) or {}

    def stop(self) -> None:
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    self.proc.kill()
                except Exception:
                    pass
            for stream in (self.proc.stdin, self.proc.stdout):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
            self.proc = None


def list_servers() -> list[dict]:
    return load_config().get("servers", []) or []


def connect_all(*, timeout: float | None = None) -> list[McpServer]:
    servers = []
    for spec in list_servers():
        s = McpServer(spec)
        try:
            if timeout is not None and not s.remote:
                # Guard against a hung server start.
                box: dict = {}

                def run() -> None:
                    try:
                        s.start()
                        box["ok"] = True
                    except Exception as exc:  # noqa: BLE001
                        box["err"] = str(exc)

                th = threading.Thread(target=run, daemon=True)
                th.start()
                th.join(timeout)
                if not box.get("ok"):
                    s.stop()
                    continue
            else:
                s.start()
            servers.append(s)
        except Exception:  # noqa: BLE001
            s.stop()
    return servers
