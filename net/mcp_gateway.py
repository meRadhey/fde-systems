#!/usr/bin/env python3
"""net.mcp_gateway: Local FastMCP-compatible gateway with lazy BM25 tool search.

Reads `~/.gemini/config/mcp_config.json` (or a configurable path) and exposes
ONLY two tools (`search_tools` and `call_tool`) to avoid upfront schema bloat.
Uses `fastmcp.FastMCP` when installed and falls back to a zero-dependency
stdio JSON-RPC 2.0 server otherwise.
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
from typing import Any, Callable, Iterable, TextIO

try:
    from fastmcp import FastMCP  # type: ignore[import-not-found]
except ImportError:
    FastMCP = None  # type: ignore[assignment,misc]

try:
    from base.trace import traced
except ImportError:  # pragma: no cover - standalone fallback

    def traced(span_name: str | None = None) -> Callable[..., Any]:
        def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            return fn

        return _decorator


DEFAULT_CONFIG_PATH = Path("~/.gemini/config/mcp_config.json")
DEFAULT_CATALOG_DIR = Path("~/.gemini/antigravity/mcp")
EXPOSED_TOOL_NAMES: tuple[str, str] = ("search_tools", "call_tool")
SELF_SERVER_NAME = "fde-gateway"
MAX_RETRIES = 2
DEFAULT_STDIO_TIMEOUT_S = 15.0

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text: str) -> list[str]:
    """Splits text into lowercase alphanumeric tokens (handles snake/kebab-case)."""
    return _TOKEN_RE.findall(text.lower())


def _compact_summary(text: str, max_chars: int = 180) -> str:
    """Extracts a compact single-line summary without retaining full doc bloat."""
    first_line = " ".join(text.strip().splitlines()[:1]).strip()
    if len(first_line) <= max_chars:
        return first_line
    return first_line[: max_chars - 3].rstrip() + "..."


@dataclass(frozen=True)
class ToolIndexEntry:
    """Lightweight tool index record (never stores full JSON parameter schemas)."""

    server: str
    tool: str
    summary: str
    disabled: bool
    transport: str
    tokens: tuple[str, ...]
    is_server_placeholder: bool = False


BackendInvoker = Callable[
    [str, dict[str, Any], str, dict[str, Any]],
    dict[str, Any],
]


def _read_json_file(path: Path) -> dict[str, Any] | None:
    """Reads a JSON object file; returns None on missing or invalid JSON."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"[mcp_gateway] Failed reading {path}: {exc}\n")
        return None
    return data if isinstance(data, dict) else None


def _is_jsonrpc_response(msg: Any, expected_id: int) -> bool:
    """Returns True for JSON-RPC 2.0 response dicts matching expected_id."""
    return (
        isinstance(msg, dict)
        and msg.get("id") == expected_id
        and ("result" in msg or "error" in msg)
        and msg.get("jsonrpc", "2.0") == "2.0"
    )


def _default_stdio_invoke(
    server_name: str,
    server_cfg: dict[str, Any],
    tool_name: str,
    args: dict[str, Any],
    timeout_s: float = DEFAULT_STDIO_TIMEOUT_S,
) -> dict[str, Any]:
    """Invokes a backend MCP server over stdio JSON-RPC 2.0 (zero sockets)."""
    command = server_cfg.get("command")
    if not command:
        if server_cfg.get("serverUrl"):
            return {
                "ok": False,
                "error": "remote_transport_unavailable",
                "message": f"Server '{server_name}' uses remote serverUrl without an HTTP invoker.",
                "server": server_name,
                "tool": tool_name,
            }
        return {
            "ok": False,
            "error": "invalid_server_config",
            "message": f"Server '{server_name}' has no stdio 'command' configured.",
            "server": server_name,
            "tool": tool_name,
        }

    cmd = [str(command), *[str(a) for a in server_cfg.get("args", [])]]
    env = os.environ.copy()
    cfg_env = server_cfg.get("env")
    if isinstance(cfg_env, dict):
        env.update({str(k): str(v) for k, v in cfg_env.items()})

    rpc_messages = "\n".join(
        [
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "fde-mcp-gateway", "version": "1.0.0"},
                    },
                }
            ),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": args},
                }
            ),
        ]
    ) + "\n"

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    timed_out = threading.Event()

    def _kill_on_timeout() -> None:
        timed_out.set()
        try:
            proc.kill()
        except OSError:
            pass

    timer = threading.Timer(timeout_s, _kill_on_timeout)
    timer.daemon = True
    timer.start()

    stderr_chunks: list[str] = []

    def _drain_stderr() -> None:
        try:
            if proc.stderr is not None:
                stderr_chunks.append(proc.stderr.read())
        except (OSError, ValueError):
            pass

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    call_response: dict[str, Any] | None = None
    try:
        try:
            proc.stdin.write(rpc_messages)
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass

        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if _is_jsonrpc_response(msg, expected_id=2):
                call_response = msg
                break
    finally:
        timer.cancel()
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        stderr_thread.join(timeout=1.0)
        try:
            proc.stderr.close()
        except OSError:
            pass

    if timed_out.is_set() and call_response is None:
        raise TimeoutError(f"Stdio server '{server_name}' timed out after {timeout_s}s")

    stderr_text = "".join(stderr_chunks)

    if call_response is None:
        detail = stderr_text.strip() or f"exit_code={proc.returncode}"
        return {
            "ok": False,
            "error": "backend_no_response",
            "message": f"Server '{server_name}' returned no JSON-RPC response ({detail}).",
            "server": server_name,
            "tool": tool_name,
        }

    if "error" in call_response:
        err_obj = call_response["error"]
        code = err_obj.get("code") if isinstance(err_obj, dict) else None
        msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
        err_kind = "tool_not_found" if code in (-32601, -32602) else "invocation_error"
        return {
            "ok": False,
            "error": err_kind,
            "message": msg,
            "server": server_name,
            "tool": tool_name,
        }

    result = call_response.get("result", {})
    if isinstance(result, dict) and result.get("isError"):
        return {
            "ok": False,
            "error": "tool_execution_error",
            "result": result,
            "server": server_name,
            "tool": tool_name,
        }

    return {
        "ok": True,
        "server": server_name,
        "tool": tool_name,
        "result": result,
    }


class MCPGateway:
    """Two-tool MCP gateway with lazy BM25/substring index and dynamic routing."""

    exposed_tool_names: tuple[str, str] = EXPOSED_TOOL_NAMES

    def __init__(
        self,
        config_path: str | Path | None = None,
        tool_catalog_dir: str | Path | None = None,
        invoker: BackendInvoker | None = None,
    ) -> None:
        env_cfg = os.environ.get("MCP_GATEWAY_CONFIG")
        resolved_cfg = Path(config_path or env_cfg or DEFAULT_CONFIG_PATH).expanduser()
        self._config_path = resolved_cfg

        if tool_catalog_dir is None:
            env_cat = os.environ.get("MCP_GATEWAY_CATALOG_DIR")
            self._catalog_dir: Path | None = Path(env_cat or DEFAULT_CATALOG_DIR).expanduser()
        else:
            self._catalog_dir = Path(tool_catalog_dir).expanduser()

        self._invoker: BackendInvoker = invoker or _default_stdio_invoke
        self._servers: dict[str, dict[str, Any]] = {}
        self._entries: list[ToolIndexEntry] = []
        self._known_tools_by_server: dict[str, set[str]] = {}
        self.reload()

    @property
    def config_path(self) -> Path:
        return self._config_path

    def reload(self) -> None:
        """Reloads server configuration and builds the lightweight tool index."""
        raw = _read_json_file(self._config_path) or {}
        servers_raw = raw.get("mcpServers", {})
        self._servers = {
            str(name): cfg
            for name, cfg in (servers_raw.items() if isinstance(servers_raw, dict) else ())
            if isinstance(cfg, dict)
        }
        self._entries = []
        self._known_tools_by_server = {}

        for server_name, cfg in sorted(self._servers.items()):
            disabled = bool(cfg.get("disabled", False))
            transport = "stdio" if cfg.get("command") else ("remote" if cfg.get("serverUrl") else "unknown")
            discovered: dict[str, str] = {}

            # 1. Inline lightweight tool declarations in mcp_config.json (optional)
            inline_tools = cfg.get("tools", [])
            if isinstance(inline_tools, list):
                for item in inline_tools:
                    if isinstance(item, str) and item.strip():
                        discovered[item.strip()] = ""
                    elif isinstance(item, dict) and isinstance(item.get("name"), str):
                        tname = item["name"].strip()
                        if tname:
                            discovered[tname] = _compact_summary(str(item.get("description", "")))

            # 2. Local tool catalog metadata (extract ONLY name + short summary; skip parameters)
            if self._catalog_dir is not None:
                srv_dir = self._catalog_dir / server_name
                if srv_dir.is_dir():
                    for tool_file in sorted(srv_dir.glob("*.json")):
                        meta = _read_json_file(tool_file)
                        if not meta:
                            continue
                        tname = str(meta.get("name") or tool_file.stem).strip()
                        if tname and tname not in discovered:
                            discovered[tname] = _compact_summary(str(meta.get("description", "")))

            if discovered:
                self._known_tools_by_server[server_name] = set(discovered.keys())
                for tname, summary in sorted(discovered.items()):
                    doc_text = f"{server_name} {tname} {summary}"
                    self._entries.append(
                        ToolIndexEntry(
                            server=server_name,
                            tool=tname,
                            summary=summary or f"{server_name}.{tname}",
                            disabled=disabled,
                            transport=transport,
                            tokens=tuple(_tokenize(doc_text)),
                        )
                    )
            else:
                # Server-only index entry when no static tool schemas exist on disk
                summary = f"MCP server {server_name} ({transport})"
                self._entries.append(
                    ToolIndexEntry(
                        server=server_name,
                        tool="__server__",
                        summary=summary,
                        disabled=disabled,
                        transport=transport,
                        tokens=tuple(_tokenize(f"{server_name} {transport}")),
                        is_server_placeholder=True,
                    )
                )

    @traced("mcp_gateway.search_tools")
    def search_tools(
        self,
        query: str,
        *,
        limit: int = 10,
        include_disabled: bool = True,
    ) -> list[dict[str, Any]]:
        """Searches indexed MCP servers/tools by BM25 + substring match."""
        if not isinstance(query, str):
            return []
        stripped = query.strip()
        if not stripped or limit <= 0:
            return []

        candidates = [
            e
            for e in self._entries
            if e.server != SELF_SERVER_NAME and (include_disabled or not e.disabled)
        ]
        if not candidates:
            return []

        q_lower = stripped.lower()
        q_tokens = _tokenize(stripped)
        n_docs = len(candidates)
        avg_dl = sum(len(e.tokens) for e in candidates) / n_docs if n_docs else 1.0
        avg_dl = max(avg_dl, 1.0)

        # Document frequency for BM25 IDF
        df: Counter[str] = Counter()
        for entry in candidates:
            for tok in set(entry.tokens):
                df[tok] += 1

        k1 = 1.5
        b = 0.75
        scored: list[tuple[float, ToolIndexEntry]] = []

        for entry in candidates:
            tf = Counter(entry.tokens)
            dl = max(len(entry.tokens), 1)
            bm25 = 0.0
            for tok in q_tokens:
                freq = tf.get(tok, 0)
                if freq <= 0:
                    continue
                n_qi = df.get(tok, 0)
                idf = math.log(1.0 + (n_docs - n_qi + 0.5) / (n_qi + 0.5))
                denom = freq + k1 * (1.0 - b + b * (dl / avg_dl))
                bm25 += idf * ((freq * (k1 + 1.0)) / denom)

            # Substring / exact match boost for partial identifiers like "query-docs"
            sub_boost = 0.0
            srv_l = entry.server.lower()
            tool_l = entry.tool.lower()
            sum_l = entry.summary.lower()
            if q_lower == tool_l or q_lower == srv_l:
                sub_boost += 3.0
            elif q_lower in tool_l or q_lower in srv_l:
                sub_boost += 1.5
            elif q_lower in sum_l:
                sub_boost += 0.5

            total_score = round(bm25 + sub_boost, 6)
            if total_score > 0.0:
                scored.append((total_score, entry))

        scored.sort(key=lambda pair: (-pair[0], pair[1].server, pair[1].tool))
        return [
            {
                "server": entry.server,
                "tool": entry.tool,
                "summary": entry.summary,
                "score": score,
                "disabled": entry.disabled,
                "transport": entry.transport,
            }
            for score, entry in scored[:limit]
        ]

    @traced("mcp_gateway.call_tool")
    def call_tool(
        self,
        server: str,
        tool: str,
        args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Dynamically routes a tool invocation to the target backend MCP server."""
        if not isinstance(server, str) or not server.strip():
            return {"ok": False, "error": "invalid_argument", "message": "server must be a non-empty string."}
        if not isinstance(tool, str) or not tool.strip():
            return {"ok": False, "error": "invalid_argument", "message": "tool must be a non-empty string."}
        if args is not None and not isinstance(args, dict):
            return {"ok": False, "error": "invalid_argument", "message": "args must be a dict or None."}

        server_name = server.strip()
        tool_name = tool.strip()
        normalized_args: dict[str, Any] = dict(args) if args is not None else {}

        server_cfg = self._servers.get(server_name)
        if server_cfg is None:
            return {
                "ok": False,
                "error": "server_not_found",
                "message": f"Server '{server_name}' is not configured.",
                "server": server_name,
                "tool": tool_name,
            }

        known_tools = self._known_tools_by_server.get(server_name)
        if known_tools is not None and tool_name not in known_tools:
            return {
                "ok": False,
                "error": "tool_not_found",
                "message": f"Tool '{tool_name}' not found on server '{server_name}'.",
                "server": server_name,
                "tool": tool_name,
            }

        last_exc: Exception | None = None
        for attempt in range(MAX_RETRIES + 1):
            try:
                response = self._invoker(server_name, server_cfg, tool_name, normalized_args)
                if isinstance(response, dict):
                    return response
                return {"ok": True, "server": server_name, "tool": tool_name, "result": response}
            except Exception as exc:
                last_exc = exc
                if attempt >= MAX_RETRIES:
                    break

        return {
            "ok": False,
            "error": "invocation_error",
            "message": f"Failed calling {server_name}.{tool_name}: {last_exc}",
            "server": server_name,
            "tool": tool_name,
        }


_GATEWAY_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "search_tools",
        "description": "Search indexed MCP servers and tools by keyword without loading all schemas upfront.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword or tool query string."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "call_tool",
        "description": "Dynamically invoke a tool on a configured backend MCP server.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server": {"type": "string", "description": "Configured MCP server name."},
                "tool": {"type": "string", "description": "Target tool name on that server."},
                "args": {"type": "object", "description": "Optional tool arguments object."},
            },
            "required": ["server", "tool"],
        },
    },
]


class StdioMCPServer:
    """Zero-dependency stdio JSON-RPC 2.0 MCP server exposing ONLY search_tools & call_tool."""

    def __init__(self, gateway: MCPGateway) -> None:
        self._gateway = gateway

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Processes a single JSON-RPC 2.0 message; returns None for notifications."""
        req_id = message.get("id")
        method = message.get("method")
        params = message.get("params") or {}

        if method == "notifications/initialized" or req_id is None:
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fde-mcp-gateway", "version": "1.0.0"},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": list(_GATEWAY_TOOL_SCHEMAS)}}

        if method == "tools/call":
            name = params.get("name") if isinstance(params, dict) else None
            arguments = params.get("arguments") if isinstance(params, dict) else {}
            if not isinstance(arguments, dict):
                arguments = {}

            if name == "search_tools":
                payload = self._gateway.search_tools(str(arguments.get("query", "")))
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(payload)}],
                        "isError": False,
                    },
                }

            if name == "call_tool":
                payload_dict = self._gateway.call_tool(
                    server=str(arguments.get("server", "")),
                    tool=str(arguments.get("tool", "")),
                    args=arguments.get("args"),
                )
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(payload_dict)}],
                        "isError": not bool(payload_dict.get("ok", False)),
                    },
                }

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "ok": False,
                                    "error": "tool_not_found",
                                    "message": f"Gateway only exposes {EXPOSED_TOOL_NAMES}, not '{name}'.",
                                }
                            ),
                        }
                    ],
                    "isError": True,
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        """Reads line-delimited JSON-RPC requests from stdin and writes responses to stdout."""
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                out_stream.write(json.dumps(err_resp) + "\n")
                out_stream.flush()
                continue
            if not isinstance(msg, dict):
                continue
            resp = self.handle_message(msg)
            if resp is not None:
                out_stream.write(json.dumps(resp) + "\n")
                out_stream.flush()


def create_gateway_server(
    gateway: MCPGateway | None = None,
    *,
    prefer_fastmcp: bool = True,
) -> Any:
    """Returns a FastMCP server if installed, else the StdioMCPServer fallback."""
    gw = gateway or MCPGateway()
    if prefer_fastmcp and FastMCP is not None:
        mcp = FastMCP("fde-mcp-gateway")

        @mcp.tool()
        def search_tools(query: str) -> list[dict[str, Any]]:
            """Search indexed MCP servers and tools by keyword without loading all schemas upfront."""
            return gw.search_tools(query)

        @mcp.tool()
        def call_tool(server: str, tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
            """Dynamically route and invoke a tool on the target backend MCP server."""
            return gw.call_tool(server=server, tool=tool, args=args)

        return mcp

    return StdioMCPServer(gw)


def main(argv: Iterable[str] | None = None) -> int:
    """CLI entrypoint to run the stdio MCP gateway or perform a one-shot tool search."""
    parser = argparse.ArgumentParser(description="Local FastMCP-compatible MCP gateway.")
    parser.add_argument("--config", help="Path to mcp_config.json", default=None)
    parser.add_argument("--catalog-dir", help="Path to local MCP tool metadata directory", default=None)
    parser.add_argument("--search", help="Run a one-shot BM25 tool search and print JSON", default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)

    gateway = MCPGateway(config_path=args.config, tool_catalog_dir=args.catalog_dir)
    if args.search is not None:
        print(json.dumps(gateway.search_tools(args.search), indent=2))
        return 0

    server = create_gateway_server(gateway)
    if isinstance(server, StdioMCPServer):
        server.serve()
    else:
        server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
