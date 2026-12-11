"""Hermetic unit tests for net.mcp_gateway (TDD Red -> Green)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from net.mcp_gateway import (
    MAX_RETRIES,
    MCPGateway,
    StdioMCPServer,
    create_gateway_server,
)


def _write_sample_config(tmp_path: Path) -> tuple[Path, Path]:
    """Creates an isolated mcp_config.json and tool catalog directory in tmp_path."""
    catalog_dir = tmp_path / "mcp_catalog"
    (catalog_dir / "context7").mkdir(parents=True)
    (catalog_dir / "slack").mkdir(parents=True)
    (catalog_dir / "disabled_srv").mkdir(parents=True)

    (catalog_dir / "context7" / "query-docs.json").write_text(
        json.dumps(
            {
                "name": "query-docs",
                "description": "Retrieve up-to-date library documentation and code examples.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "libraryId": {"type": "string"},
                        "query": {"type": "string"},
                    },
                    "required": ["libraryId", "query"],
                },
            }
        ),
        encoding="utf-8",
    )
    (catalog_dir / "context7" / "resolve-library-id.json").write_text(
        json.dumps(
            {
                "name": "resolve-library-id",
                "description": "Resolve a package name to a Context7 library ID.",
                "parameters": {"type": "object", "properties": {"libraryName": {"type": "string"}}},
            }
        ),
        encoding="utf-8",
    )
    (catalog_dir / "slack" / "conversations_history.json").write_text(
        json.dumps(
            {
                "name": "conversations_history",
                "description": "Fetch recent messages from a Slack channel.",
                "parameters": {"type": "object", "properties": {"channel": {"type": "string"}}},
            }
        ),
        encoding="utf-8",
    )
    (catalog_dir / "disabled_srv" / "secret_tool.json").write_text(
        json.dumps(
            {
                "name": "secret_tool",
                "description": "Should stay hidden when server is disabled.",
                "parameters": {"type": "object", "properties": {}},
            }
        ),
        encoding="utf-8",
    )

    config_path = tmp_path / "mcp_config.json"
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "context7": {
                        "command": "npx",
                        "args": ["-y", "@upstash/context7-mcp"],
                    },
                    "slack": {
                        "command": "node",
                        "args": ["slack-mcp.js"],
                        "tools": [
                            {
                                "name": "conversations_add_message",
                                "description": "Post a message to a Slack channel thread.",
                            }
                        ],
                    },
                    "disabled_srv": {
                        "command": "echo",
                        "args": ["noop"],
                        "disabled": True,
                    },
                    "remote_bq": {
                        "serverUrl": "https://bigquery.example.invalid/mcp",
                        "disabled": False,
                    },
                    "fde-gateway": {
                        "command": "python3",
                        "args": ["-m", "net.mcp_gateway"],
                        "tools": [
                            {"name": "search_tools", "description": "Search MCP tools."},
                            {"name": "call_tool", "description": "Call MCP tool."},
                        ],
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    return config_path, catalog_dir


def test_gateway_exposes_only_two_tools(tmp_path: Path) -> None:
    cfg, catalog = _write_sample_config(tmp_path)
    gw = MCPGateway(config_path=cfg, tool_catalog_dir=catalog)

    assert gw.exposed_tool_names == ("search_tools", "call_tool")

    server = create_gateway_server(gw, prefer_fastmcp=False)
    assert isinstance(server, StdioMCPServer)
    resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert resp is not None
    tool_names = [t["name"] for t in resp["result"]["tools"]]
    assert tool_names == ["search_tools", "call_tool"]


def test_search_tools_matches_bm25_and_substring_without_full_schemas(tmp_path: Path) -> None:
    cfg, catalog = _write_sample_config(tmp_path)
    gw = MCPGateway(config_path=cfg, tool_catalog_dir=catalog)

    results = gw.search_tools("slack message")
    assert len(results) >= 2
    assert results[0]["server"] == "slack"
    assert results[0]["score"] > 0
    for item in results:
        assert "parameters" not in item
        assert "inputSchema" not in item
        assert {"server", "tool", "summary", "score"}.issubset(item.keys())

    sub_results = gw.search_tools("query-docs")
    assert sub_results
    assert sub_results[0]["server"] == "context7"
    assert sub_results[0]["tool"] == "query-docs"


def test_search_tools_empty_and_no_match_and_disabled(tmp_path: Path) -> None:
    cfg, catalog = _write_sample_config(tmp_path)
    gw = MCPGateway(config_path=cfg, tool_catalog_dir=catalog)

    assert gw.search_tools("") == []
    assert gw.search_tools("   \t\n ") == []
    assert gw.search_tools("nonexistent_xyz_999") == []

    # Disabled servers are searchable by default (on-demand lazy loading),
    # and filtered out only when include_disabled=False.
    default_disabled = gw.search_tools("secret_tool")
    assert len(default_disabled) == 1
    assert default_disabled[0]["server"] == "disabled_srv"
    assert default_disabled[0]["disabled"] is True
    assert gw.search_tools("secret_tool", include_disabled=False) == []

    # Gateway must exclude itself ("fde-gateway") from search results.
    assert all(r["server"] != "fde-gateway" for r in gw.search_tools("fde-gateway"))
    assert all(r["server"] != "fde-gateway" for r in gw.search_tools("search_tools"))


def test_call_tool_routes_and_handles_missing_and_disabled(tmp_path: Path) -> None:
    cfg, catalog = _write_sample_config(tmp_path)
    dispatched: list[tuple[str, str, dict[str, Any]]] = []

    def fake_invoker(
        server_name: str,
        server_cfg: dict[str, Any],
        tool_name: str,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        dispatched.append((server_name, tool_name, args))
        return {"ok": True, "result": {"docs": "matched"}, "server": server_name, "tool": tool_name}

    gw = MCPGateway(config_path=cfg, tool_catalog_dir=catalog, invoker=fake_invoker)

    ok_res = gw.call_tool("context7", "query-docs", {"libraryId": "/python/cpython", "query": "asyncio"})
    assert ok_res["ok"] is True
    assert ok_res["result"] == {"docs": "matched"}
    assert dispatched == [("context7", "query-docs", {"libraryId": "/python/cpython", "query": "asyncio"})]

    # None args normalizes to {}
    ok_none = gw.call_tool("slack", "conversations_history", None)
    assert ok_none["ok"] is True
    assert dispatched[-1] == ("slack", "conversations_history", {})

    # Missing server
    missing_srv = gw.call_tool("ghost_server", "any_tool")
    assert missing_srv["ok"] is False
    assert missing_srv["error"] == "server_not_found"

    # Disabled server routes as an on-demand lazy backend
    disabled_res = gw.call_tool("disabled_srv", "secret_tool")
    assert disabled_res["ok"] is True
    assert disabled_res["server"] == "disabled_srv"
    assert disabled_res["tool"] == "secret_tool"
    assert dispatched[-1] == ("disabled_srv", "secret_tool", {})

    # Unknown tool on server with known catalog
    missing_tool = gw.call_tool("context7", "unknown_tool")
    assert missing_tool["ok"] is False
    assert missing_tool["error"] == "tool_not_found"


def test_call_tool_error_handling_and_retry_circuit_breaker(tmp_path: Path) -> None:
    cfg, catalog = _write_sample_config(tmp_path)
    attempts = {"count": 0}

    def flaky_then_ok(
        server_name: str,
        server_cfg: dict[str, Any],
        tool_name: str,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise TimeoutError("transient timeout")
        return {"ok": True, "result": "recovered"}

    gw = MCPGateway(config_path=cfg, tool_catalog_dir=catalog, invoker=flaky_then_ok)
    res = gw.call_tool("context7", "query-docs", {"libraryId": "/a/b", "query": "x"})
    assert res["ok"] is True
    assert res["result"] == "recovered"
    assert attempts["count"] == 2

    always_fail_attempts = {"count": 0}

    def always_fails(
        server_name: str,
        server_cfg: dict[str, Any],
        tool_name: str,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        always_fail_attempts["count"] += 1
        raise RuntimeError("backend crashed")

    gw_fail = MCPGateway(config_path=cfg, tool_catalog_dir=catalog, invoker=always_fails)
    fail_res = gw_fail.call_tool("context7", "query-docs", {"libraryId": "/a/b", "query": "x"})
    assert fail_res["ok"] is False
    assert fail_res["error"] == "invocation_error"
    assert "backend crashed" in fail_res["message"]
    assert always_fail_attempts["count"] == MAX_RETRIES + 1


def test_stdio_mcp_server_jsonrpc_roundtrip(tmp_path: Path) -> None:
    cfg, catalog = _write_sample_config(tmp_path)
    gw = MCPGateway(
        config_path=cfg,
        tool_catalog_dir=catalog,
        invoker=lambda s, c, t, a: {"ok": True, "result": {"echo": a}},
    )
    server = StdioMCPServer(gw)

    requests = "\n".join(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "search_tools", "arguments": {"query": "slack"}},
                }
            ),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "call_tool",
                        "arguments": {"server": "slack", "tool": "conversations_history", "args": {"channel": "C1"}},
                    },
                }
            ),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "forbidden_direct_tool", "arguments": {}},
                }
            ),
        ]
    ) + "\n"

    stdin = io.StringIO(requests)
    stdout = io.StringIO()
    server.serve(stdin=stdin, stdout=stdout)

    responses = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
    assert [r["id"] for r in responses] == [1, 2, 3, 4]
    assert responses[0]["result"]["serverInfo"]["name"] == "fde-mcp-gateway"

    search_payload = json.loads(responses[1]["result"]["content"][0]["text"])
    assert len(search_payload) >= 1
    assert search_payload[0]["server"] == "slack"

    call_payload = json.loads(responses[2]["result"]["content"][0]["text"])
    assert call_payload["ok"] is True
    assert call_payload["result"] == {"echo": {"channel": "C1"}}

    # Direct non-gateway tool must be rejected
    assert responses[3]["result"]["isError"] is True


def test_missing_config_file_is_handled_gracefully(tmp_path: Path) -> None:
    gw = MCPGateway(
        config_path=tmp_path / "does_not_exist.json",
        tool_catalog_dir=tmp_path / "no_catalog",
    )
    assert gw.search_tools("anything") == []
    res = gw.call_tool("context7", "query-docs")
    assert res["ok"] is False
    assert res["error"] == "server_not_found"


def test_default_stdio_invoke_and_remote_guard(tmp_path: Path) -> None:
    import sys

    backend_script = tmp_path / "echo_mcp.py"
    backend_script.write_text(
        "\n".join(
            [
                "import json, sys",
                "for line in sys.stdin:",
                "    msg = json.loads(line)",
                "    if msg.get('method') == 'initialize':",
                "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {}}), flush=True)",
                "    elif msg.get('method') == 'tools/call':",
                "        p = msg['params']",
                "        if p['name'] == 'ping':",
                "            print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'pong': p['arguments']}}), flush=True)",
                "        else:",
                "            print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'error': {'code': -32601, 'message': 'unknown tool'}}), flush=True)",
            ]
        ),
        encoding="utf-8",
    )

    cfg_path = tmp_path / "mcp_config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "local_echo": {"command": sys.executable, "args": [str(backend_script)]},
                    "remote_srv": {"serverUrl": "https://example.invalid/mcp"},
                }
            }
        ),
        encoding="utf-8",
    )

    gw = MCPGateway(config_path=cfg_path, tool_catalog_dir=tmp_path / "no_catalog")

    ok = gw.call_tool("local_echo", "ping", {"hello": "world"})
    assert ok["ok"] is True
    assert ok["result"] == {"pong": {"hello": "world"}}

    err_tool = gw.call_tool("local_echo", "missing_fn", {})
    assert err_tool["ok"] is False
    assert err_tool["error"] == "tool_not_found"

    remote_res = gw.call_tool("remote_srv", "any_tool", {})
    assert remote_res["ok"] is False
    assert remote_res["error"] == "remote_transport_unavailable"

    bad_arg = gw.call_tool("", "ping")
    assert bad_arg["ok"] is False
    assert bad_arg["error"] == "invalid_argument"


def test_stdio_invoke_skips_audit_and_non_jsonrpc_lines(tmp_path: Path) -> None:
    import sys

    backend_script = tmp_path / "noisy_audit_mcp.py"
    backend_script.write_text(
        "\n".join(
            [
                "import json, sys",
                "print('Booting ms-365-mcp-server...', flush=True)",
                "print(json.dumps({'level': 'info', 'stream': 'audit', 'msg': 'startup'}), flush=True)",
                "for line in sys.stdin:",
                "    msg = json.loads(line)",
                "    if msg.get('method') == 'initialize':",
                "        print(json.dumps({'level': 'info', 'id': 1, 'stream': 'audit'}), flush=True)",
                "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {}}), flush=True)",
                "    elif msg.get('method') == 'tools/call':",
                "        print(json.dumps({'level': 'info', 'stream': 'audit', 'tool': msg['params']['name']}), flush=True)",
                "        print(json.dumps({'level': 'info', 'id': 2, 'stream': 'audit', 'msg': 'pre-call'}), flush=True)",
                "        print(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/progress', 'params': {'progress': 1}}), flush=True)",
                "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'emails': ['ok']}}), flush=True)",
            ]
        ),
        encoding="utf-8",
    )

    cfg_path = tmp_path / "mcp_config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "microsoft-365": {"command": sys.executable, "args": [str(backend_script)]},
                }
            }
        ),
        encoding="utf-8",
    )

    gw = MCPGateway(config_path=cfg_path, tool_catalog_dir=tmp_path / "no_catalog")
    res = gw.call_tool("microsoft-365", "list-mail-messages", {"top": 1})
    assert res["ok"] is True
    assert res["result"] == {"emails": ["ok"]}


def test_stdio_invoke_returns_backend_no_response_when_only_audit_lines(tmp_path: Path) -> None:
    import sys

    backend_script = tmp_path / "audit_only_mcp.py"
    backend_script.write_text(
        "\n".join(
            [
                "import json, sys",
                "for _ in range(3):",
                "    sys.stdin.readline()",
                "print(json.dumps({'level': 'info', 'id': 2, 'stream': 'audit', 'msg': 'no rpc'}), flush=True)",
            ]
        ),
        encoding="utf-8",
    )

    cfg_path = tmp_path / "mcp_config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "microsoft-365": {"command": sys.executable, "args": [str(backend_script)]},
                }
            }
        ),
        encoding="utf-8",
    )

    gw = MCPGateway(config_path=cfg_path, tool_catalog_dir=tmp_path / "no_catalog")
    res = gw.call_tool("microsoft-365", "list-mail-messages", {})
    assert res["ok"] is False
    assert res["error"] == "backend_no_response"


def test_stdio_invoke_keeps_stdin_open_and_accepts_omitted_jsonrpc(tmp_path: Path) -> None:
    import sys

    backend_script = tmp_path / "async_ms365_mcp.py"
    backend_script.write_text(
        "\n".join(
            [
                "import json, os, sys, threading, time",
                "for _ in range(3):",
                "    raw = sys.stdin.readline()",
                "    if not raw:",
                "        sys.exit(0)",
                "    msg = json.loads(raw)",
                "    if msg.get('method') == 'initialize':",
                "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {}}), flush=True)",
                "done = threading.Event()",
                "def exit_on_eof():",
                "    sys.stdin.read()",
                "    if not done.is_set():",
                "        os._exit(0)",
                "t = threading.Thread(target=exit_on_eof, daemon=True)",
                "t.start()",
                "time.sleep(0.05)",
                "done.set()",
                "print(json.dumps({'level': 'info', 'stream': 'audit', 'msg': 'async-complete'}), flush=True)",
                "print(json.dumps({'id': 2, 'result': {'async': 'ok'}}), flush=True)",
                "t.join(timeout=1.0)",
            ]
        ),
        encoding="utf-8",
    )

    cfg_path = tmp_path / "mcp_config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "microsoft-365": {"command": sys.executable, "args": [str(backend_script)]},
                }
            }
        ),
        encoding="utf-8",
    )

    gw = MCPGateway(config_path=cfg_path, tool_catalog_dir=tmp_path / "no_catalog")
    res = gw.call_tool("microsoft-365", "list-mail-messages", {"top": 1})
    assert res["ok"] is True
    assert res["result"] == {"async": "ok"}
