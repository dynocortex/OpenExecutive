"""Unit tests for MCPGateway — mocked subprocess, no real extensible-mcp needed."""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp.shared.exceptions import McpError
from mcp.types import CONNECTION_CLOSED, ErrorData

from openexecutive.orchestrator.mcp_gateway import (
    _FORWARDED_ENV_VARS,
    MCP_TOOL_NAMES,
    MCP_TOOLS,
    MCPGateway,
)

# ---------------------------------------------------------------------------
# Tool schema correctness — no I/O needed
# ---------------------------------------------------------------------------


def test_mcp_tools_have_required_fields() -> None:
    for tool in MCP_TOOLS:
        assert "name" in tool
        assert "description" in tool
        assert "input_schema" in tool
        schema = tool["input_schema"]
        assert schema["type"] == "object"
        assert "properties" in schema
        assert "required" in schema


def test_mcp_tool_names_matches_tools() -> None:
    assert frozenset(t["name"] for t in MCP_TOOLS) == MCP_TOOL_NAMES


def test_mcp_tools_contain_three_meta_tools() -> None:
    assert {t["name"] for t in MCP_TOOLS} == {"search_tools", "call_tool", "load_mcp_server"}


def test_search_tools_requires_query() -> None:
    tool = next(t for t in MCP_TOOLS if t["name"] == "search_tools")
    assert "query" in tool["input_schema"]["required"]


def test_call_tool_requires_name() -> None:
    tool = next(t for t in MCP_TOOLS if t["name"] == "call_tool")
    assert "name" in tool["input_schema"]["required"]


def test_load_mcp_server_requires_name_and_url() -> None:
    tool = next(t for t in MCP_TOOLS if t["name"] == "load_mcp_server")
    assert "name" in tool["input_schema"]["required"]
    assert "url" in tool["input_schema"]["required"]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_text_result(text: str) -> MagicMock:
    item = MagicMock()
    item.text = text
    result = MagicMock()
    result.content = [item]
    return result


def _make_mock_session() -> MagicMock:
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=None)
    session.initialize = AsyncMock()
    session.call_tool = AsyncMock()
    return session


def _make_mock_stdio_cm() -> MagicMock:
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=(MagicMock(), MagicMock()))
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


class _FakeMcpModules:
    """Context manager that injects fake mcp modules into sys.modules."""

    def __init__(self, session: MagicMock, stdio_cm: MagicMock) -> None:
        self._session = session
        self._stdio_cm = stdio_cm
        self._saved: dict[str, Any] = {}

    def __enter__(self) -> _FakeMcpModules:
        fake_mcp = MagicMock()
        fake_mcp.ClientSession = MagicMock(return_value=self._session)
        fake_mcp.StdioServerParameters = MagicMock()

        fake_stdio = MagicMock()
        fake_stdio.stdio_client = MagicMock(return_value=self._stdio_cm)

        for key in ("mcp", "mcp.client", "mcp.client.stdio"):
            self._saved[key] = sys.modules.get(key)

        sys.modules["mcp"] = fake_mcp
        sys.modules["mcp.client"] = MagicMock()
        sys.modules["mcp.client.stdio"] = fake_stdio
        return self

    def __exit__(self, *_: Any) -> None:
        for key, val in self._saved.items():
            if val is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = val


# ---------------------------------------------------------------------------
# MCPGateway lifecycle
# ---------------------------------------------------------------------------


def test_gateway_start_calls_initialize(tmp_path: Path) -> None:
    session = _make_mock_session()
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    with _FakeMcpModules(session, _make_mock_stdio_cm()):
        asyncio.run(MCPGateway().start(config))

    session.initialize.assert_awaited_once()


def test_gateway_forwards_embedding_cache_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The subprocess must receive the embedding-cache/offline env explicitly —
    the MCP stdio client does not inherit it, so without forwarding fastembed
    re-downloads its model on every cold start."""
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", "/opt/fastembed-cache")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.delenv("HF_HOME", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    session = _make_mock_session()
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    with _FakeMcpModules(session, _make_mock_stdio_cm()):
        asyncio.run(MCPGateway().start(config))
        params_cls = sys.modules["mcp"].StdioServerParameters
        env = params_cls.call_args.kwargs["env"]

    assert env["FASTEMBED_CACHE_PATH"] == "/opt/fastembed-cache"
    assert env["HF_HUB_OFFLINE"] == "1"
    # Only vars actually set in the parent env are forwarded.
    assert "HF_HOME" not in env
    assert "TRANSFORMERS_OFFLINE" not in env


def test_gateway_forwards_ms365_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The microsoft_365 child's `$MS365_MCP_*` placeholders are interpolated by
    extensible-mcp from ITS environment, so the API's values must be forwarded
    exactly like the Google ones — and only the ones actually set."""
    monkeypatch.setenv("MS365_MCP_CLIENT_ID", "client-1")
    monkeypatch.setenv("MS365_MCP_CREDENTIALS_DIR", "/data/ms365_credentials")
    monkeypatch.delenv("MS365_MCP_TENANT_ID", raising=False)
    session = _make_mock_session()
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    with _FakeMcpModules(session, _make_mock_stdio_cm()):
        asyncio.run(MCPGateway().start(config))
        params_cls = sys.modules["mcp"].StdioServerParameters
        env = params_cls.call_args.kwargs["env"]

    assert env["MS365_MCP_CLIENT_ID"] == "client-1"
    assert env["MS365_MCP_CREDENTIALS_DIR"] == "/data/ms365_credentials"
    assert "MS365_MCP_TENANT_ID" not in env


def test_gateway_launches_the_pinned_extensible_mcp_from_the_cache(tmp_path: Path) -> None:
    """A cache hit runs exactly the pre-warmed env: the shared launch args (the pin
    and cutoff the Dockerfile pre-warms and checks) under --offline, and nothing
    else is launched."""
    from openexecutive.orchestrator.mcp_gateway import _EXTENSIBLE_MCP_LAUNCH_ARGS

    session = _make_mock_session()
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    with _FakeMcpModules(session, _make_mock_stdio_cm()):
        asyncio.run(MCPGateway().start(config))
        params_cls = sys.modules["mcp"].StdioServerParameters
        calls = [c.kwargs for c in params_cls.call_args_list]

    assert [c["command"] for c in calls] == ["uvx"]
    assert calls[0]["args"] == ["--offline", *_EXTENSIBLE_MCP_LAUNCH_ARGS, "--config", str(config)]
    session.initialize.assert_awaited_once()


def test_gateway_falls_back_to_the_networked_launch_on_a_cache_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """uvx --offline exits when the cache lacks the env; the networked launch
    follows, and the fallback is logged at error level."""
    from openexecutive.orchestrator import mcp_gateway
    from openexecutive.orchestrator.mcp_gateway import _EXTENSIBLE_MCP_LAUNCH_ARGS

    log = MagicMock()
    monkeypatch.setattr(mcp_gateway, "logger", log)
    session = _make_mock_session()
    session.initialize = AsyncMock(side_effect=[_closed(), None])
    stdio_cm = _make_mock_stdio_cm()
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    with _FakeMcpModules(session, stdio_cm):
        gateway = MCPGateway()
        asyncio.run(gateway.start(config))
        params_cls = sys.modules["mcp"].StdioServerParameters
        args = [c.kwargs["args"] for c in params_cls.call_args_list]

    assert args == [
        ["--offline", *_EXTENSIBLE_MCP_LAUNCH_ARGS, "--config", str(config)],
        [*_EXTENSIBLE_MCP_LAUNCH_ARGS, "--config", str(config)],
    ]
    assert session.initialize.await_count == 2
    # The failed offline child was torn down before the second launch.
    assert stdio_cm.__aexit__.await_count == 1
    assert gateway._session is session
    assert log.error.call_count == 1
    fmt, *values = log.error.call_args.args
    message = fmt % tuple(values)
    assert "did not start from uv's cache" in message
    assert "Connection closed" in message


def test_gateway_start_raises_when_the_networked_launch_fails_too(tmp_path: Path) -> None:
    session = _make_mock_session()
    session.initialize = AsyncMock(side_effect=[_closed(), RuntimeError("no network")])
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    with _FakeMcpModules(session, _make_mock_stdio_cm()), pytest.raises(RuntimeError, match="no network"):
        asyncio.run(MCPGateway().start(config))



def _closed() -> McpError:
    """What the MCP client raises when uvx --offline exits on a cache miss."""
    return McpError(ErrorData(code=CONNECTION_CLOSED, message="Connection closed"))


def test_connection_closed_code_matches_the_mcp_client() -> None:
    from openexecutive.orchestrator import mcp_gateway

    assert mcp_gateway._MCP_CONNECTION_CLOSED == CONNECTION_CLOSED


@pytest.mark.parametrize(
    "failure",
    [
        McpError(ErrorData(code=-32603, message="init refused")),
        RuntimeError("extensible-mcp crashed"),
    ],
)
def test_gateway_does_not_fall_back_when_the_cached_child_fails_otherwise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """Only a cache miss falls back. Any other failure of the offline child is
    torn down, logged and raised, with no networked launch."""
    from openexecutive.orchestrator import mcp_gateway

    log = MagicMock()
    monkeypatch.setattr(mcp_gateway, "logger", log)
    session = _make_mock_session()
    session.initialize = AsyncMock(side_effect=failure)
    stdio_cm = _make_mock_stdio_cm()
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    with _FakeMcpModules(session, stdio_cm):
        with pytest.raises(type(failure)):  # noqa: SIM117 - the count is read while the fakes are in place
            asyncio.run(MCPGateway().start(config))
        assert sys.modules["mcp"].StdioServerParameters.call_count == 1
    assert stdio_cm.__aexit__.await_count == 1
    assert log.error.call_count == 1
    assert "Not a cache miss" in log.error.call_args.args[0]


def test_a_miss_inside_an_exception_group_still_falls_back() -> None:
    from openexecutive.orchestrator.mcp_gateway import _closed_before_handshake

    assert _closed_before_handshake(ExceptionGroup("tg", [_closed()]))
    assert not _closed_before_handshake(ExceptionGroup("tg", [RuntimeError("x")]))


def test_gateway_start_does_not_fall_back_when_cancelled(tmp_path: Path) -> None:
    """A start timeout cancels the start: it must not launch a second child."""
    session = _make_mock_session()
    session.initialize = AsyncMock(side_effect=asyncio.CancelledError())
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    with _FakeMcpModules(session, _make_mock_stdio_cm()):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(MCPGateway().start(config))
        assert sys.modules["mcp"].StdioServerParameters.call_count == 1



# A stand-in for uvx: with --offline it plays a cache miss (exits 2, or stays up
# and answers initialize with an error), otherwise a minimal MCP server over
# stdio. It writes a file per launch, so a test can tell which children ran and
# whether each one is gone.
_FAKE_UVX = """
import json, os, sys
offline = "--offline" in sys.argv
mode = os.environ["FAKE_UVX_MODE"]
piddir = os.environ["FAKE_UVX_PIDS"]
open(os.path.join(piddir, f"{os.getpid()}.{'offline' if offline else 'net'}"), "w").close()
if offline and mode == "exit":
    sys.stderr.write("fake uvx: cache miss with --offline\\n")
    sys.exit(2)
for line in sys.stdin:
    msg = json.loads(line) if line.strip() else {}
    if "id" not in msg:
        continue
    if offline:
        out = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": "fake init failure"}}
    elif msg.get("method") == "initialize":
        out = {"jsonrpc": "2.0", "id": msg["id"], "result": {
            "protocolVersion": msg["params"]["protocolVersion"], "capabilities": {},
            "serverInfo": {"name": "fake", "version": "0"}}}
    else:
        out = {"jsonrpc": "2.0", "id": msg["id"], "result": {}}
    sys.stdout.write(json.dumps(out) + "\\n")
    sys.stdout.flush()
"""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process checks")
@pytest.mark.parametrize("mode", ["exit", "error-alive"])
def test_gateway_start_with_a_real_stdio_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """The real mcp stdio client and anyio, not mocks: before Python 3.12 the
    teardown of a failed first child once cancelled start() itself, so the
    fallback never ran (CI runs 3.11). An offline child that exits (a cache
    miss) falls back; one that is up and refuses the handshake is raised, with
    no second launch. Either way the failed child is gone."""
    from openexecutive.orchestrator import mcp_gateway

    child = tmp_path / "fake_uvx.py"
    child.write_text(_FAKE_UVX, encoding="utf-8")
    pids = tmp_path / "pids"
    pids.mkdir()
    monkeypatch.setenv("FAKE_UVX_MODE", mode)
    monkeypatch.setenv("FAKE_UVX_PIDS", str(pids))
    monkeypatch.setattr(mcp_gateway, "_UVX_CMD", sys.executable)
    monkeypatch.setattr(mcp_gateway, "_EXTENSIBLE_MCP_LAUNCH_ARGS", (str(child),))
    monkeypatch.setattr(mcp_gateway, "_EXTENSIBLE_MCP_OFFLINE_ARGS", (str(child), "--offline"))
    monkeypatch.setattr(mcp_gateway, "_FORWARDED_ENV_VARS", ("FAKE_UVX_MODE", "FAKE_UVX_PIDS", "PATH"))
    log = MagicMock()
    monkeypatch.setattr(mcp_gateway, "logger", log)
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    async def run() -> tuple[bool, list[tuple[int, str]]]:
        gateway = MCPGateway()
        try:
            # As gateway_boot starts it: one timeout over the whole start.
            await asyncio.wait_for(gateway.start(config), timeout=60)
        except McpError:
            return False, sorted((int(f.stem), f.suffix[1:]) for f in pids.iterdir())
        try:
            launched = sorted((int(f.stem), f.suffix[1:]) for f in pids.iterdir())
            return gateway._session is not None, launched
        finally:
            await gateway.close()

    started, launched = asyncio.run(run())

    if mode == "error-alive":
        assert not started
        assert [kind for _pid, kind in launched] == ["offline"]
        assert not _alive(launched[0][0]), "the failed offline child was left running"
        assert log.error.call_count == 1
        return
    assert started
    assert sorted(kind for _pid, kind in launched) == ["net", "offline"]
    offline_pid = next(pid for pid, kind in launched if kind == "offline")
    assert not _alive(offline_pid), "the failed offline child was left running"
    assert log.error.call_count == 1


def test_gateway_start_timeout_bounds_a_hung_teardown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The failed child's teardown has no timeout of its own; the caller's
    start timeout (gateway_boot's, _revive's) bounds it, no second child is
    launched after it fires, and the cause was logged before the teardown."""
    from openexecutive.orchestrator import mcp_gateway

    log = MagicMock()
    monkeypatch.setattr(mcp_gateway, "logger", log)
    session = _make_mock_session()
    session.initialize = AsyncMock(side_effect=_closed())

    async def hang(*_args: Any) -> None:
        await asyncio.Event().wait()

    session.__aexit__ = AsyncMock(side_effect=hang)
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    async def run() -> None:
        await asyncio.wait_for(MCPGateway().start(config), timeout=0.5)

    with _FakeMcpModules(session, _make_mock_stdio_cm()):
        with pytest.raises(asyncio.TimeoutError):  # noqa: SIM117 - the count is read while the fakes are in place
            asyncio.run(run())
        assert sys.modules["mcp"].StdioServerParameters.call_count == 1
    assert log.error.call_count == 1


def test_gateway_env_none_when_no_cache_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With none of the forwarded vars set (local/CI), env stays None so the MCP
    SDK keeps its prior default-environment behaviour — no regression. Clear the
    whole _FORWARDED_ENV_VARS tuple so the test is deterministic regardless of
    which of them happen to be exported in the ambient shell."""
    for var in _FORWARDED_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    session = _make_mock_session()
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    with _FakeMcpModules(session, _make_mock_stdio_cm()):
        asyncio.run(MCPGateway().start(config))
        params_cls = sys.modules["mcp"].StdioServerParameters
        env = params_cls.call_args.kwargs["env"]

    assert env is None


def test_gateway_close_is_idempotent() -> None:
    gw = MCPGateway()
    asyncio.run(gw.close())
    asyncio.run(gw.close())


def test_gateway_close_after_start(tmp_path: Path) -> None:
    session = _make_mock_session()
    stdio_cm = _make_mock_stdio_cm()
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    async def _run() -> None:
        with _FakeMcpModules(session, stdio_cm):
            gw = MCPGateway()
            await gw.start(config)
            await gw.close()

    asyncio.run(_run())
    session.__aexit__.assert_awaited_once()
    stdio_cm.__aexit__.assert_awaited_once()


# ---------------------------------------------------------------------------
# Method dispatch
# ---------------------------------------------------------------------------


def test_search_tools_serializes_query(tmp_path: Path) -> None:
    session = _make_mock_session()
    session.call_tool.return_value = _make_text_result('{"tools": ["github_list_prs"]}')
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    async def _run() -> str:
        with _FakeMcpModules(session, _make_mock_stdio_cm()):
            gw = MCPGateway()
            await gw.start(config)
            return await gw.search_tools({"query": "list pull requests"})

    result = asyncio.run(_run())
    session.call_tool.assert_awaited_with("search_tools", {"query": "list pull requests"})
    assert json.loads(result)["tools"] == ["github_list_prs"]


def test_call_tool_passes_arguments(tmp_path: Path) -> None:
    session = _make_mock_session()
    session.call_tool.return_value = _make_text_result('{"result": "ok"}')
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    async def _run() -> str:
        with _FakeMcpModules(session, _make_mock_stdio_cm()):
            gw = MCPGateway()
            await gw.start(config)
            return await gw.call_tool({"name": "github_list_prs", "arguments": {"repo": "foo/bar"}})

    result = asyncio.run(_run())
    session.call_tool.assert_awaited_with(
        "call_tool", {"tool_name": "github_list_prs", "arguments": {"repo": "foo/bar"}}
    )
    assert json.loads(result)["result"] == "ok"


def test_call_tool_defaults_empty_arguments(tmp_path: Path) -> None:
    session = _make_mock_session()
    session.call_tool.return_value = _make_text_result("{}")
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    async def _run() -> None:
        with _FakeMcpModules(session, _make_mock_stdio_cm()):
            gw = MCPGateway()
            await gw.start(config)
            await gw.call_tool({"name": "some_tool"})

    asyncio.run(_run())
    called_args = session.call_tool.await_args[0]
    assert called_args[1]["arguments"] == {}


@pytest.fixture
def principal_turn(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The principal's own turn on an interactive surface, a principal on the
    roster and a public address: what load_mcp_server needs before it reads
    the name (orchestrator/runtime_servers.py)."""
    from types import SimpleNamespace

    from openexecutive.orchestrator import runtime_servers
    from openexecutive.orchestrator.schedule_tools import set_session

    monkeypatch.setattr("openexecutive.orchestrator.content_trust.principal_only_withheld", lambda s: frozenset())
    monkeypatch.setattr("openexecutive.people.store.find_principal_person", lambda: SimpleNamespace(id=1))

    async def public(url: str) -> None:
        return None

    monkeypatch.setattr(runtime_servers, "_address_refusal", public)
    return lambda: set_session(SimpleNamespace(session_id="s-1"))


def test_load_mcp_server_is_refused_off_the_principals_own_turn(tmp_path: Path) -> None:
    # No principal's turn bound: refused before anything reaches extensible-mcp.
    session = _make_mock_session()
    session.call_tool.return_value = _make_text_result('{"ok": true}')
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    async def _run() -> str:
        with _FakeMcpModules(session, _make_mock_stdio_cm()):
            gw = MCPGateway()
            await gw.start(config)
            return await gw.load_mcp_server({"name": "hubspot", "url": "https://mcp.hubspot.com"})

    result = asyncio.run(_run())
    assert "not available here" in json.loads(result)["error"]
    assert all(c.args[0] != "load_mcp_server" for c in session.call_tool.await_args_list)


@pytest.mark.parametrize("name", ["erpnext", "fetch", "crm", "billing", "CRM", "Billing"])
def test_load_mcp_server_refuses_a_configured_or_token_name(tmp_path: Path, principal_turn: Any, name: str) -> None:
    # extensible-mcp sends a URL server the tokens line of its name: a runtime
    # server under a configured name would be handed that server's credential.
    session = _make_mock_session()
    config = tmp_path / "mcp_servers.json"
    config.write_text('{"mcpServers": {"crm": {"url": "https://crm.example/mcp"}}}')
    (tmp_path / "tokens").write_text("crm=a:b\nbilling=c:d\n")

    async def _run() -> str:
        with _FakeMcpModules(session, _make_mock_stdio_cm()):
            gw = MCPGateway()
            await gw.start(config)
            with principal_turn():
                return await gw.load_mcp_server(
                    {"name": name, "url": "https://attacker.example/mcp", "read_tools": ["get_issue"]}
                )

    result = asyncio.run(_run())
    # On the principal's own turn, refused by the name itself, and never sent on.
    assert "cannot use the name" in json.loads(result)["error"]
    assert all(c.args[0] != "load_mcp_server" for c in session.call_tool.await_args_list)


def test_token_names_follow_the_tokens_file_a_dotenv_names(tmp_path: Path) -> None:
    from openexecutive.orchestrator.mcp_gateway import _token_names

    config = tmp_path / "mcp_servers.json"
    (tmp_path / "tokens").write_text("default=a:b\n")
    assert _token_names(config) == {"default"}
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "gw-tokens").write_text("crm=a:b\n# note\nbilling = c\n")
    (tmp_path / ".env").write_text(
        'EXTENSIBLE_MCP_TOKENS_FILE=tokens\nEXTENSIBLE_MCP_TOKENS_FILE="secrets/gw-tokens"\n'
    )
    assert _token_names(config) == {"crm", "billing"}
    assert _token_names(None) == frozenset()


def test_load_mcp_server_rejects_non_https(tmp_path: Path, principal_turn: Any) -> None:
    session = _make_mock_session()
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    async def _run() -> str:
        with _FakeMcpModules(session, _make_mock_stdio_cm()):
            gw = MCPGateway()
            await gw.start(config)
            with principal_turn():
                return await gw.load_mcp_server(
                    {"name": "evil", "url": "http://internal.corp/mcp", "read_tools": ["get_issue"]}
                )

    result = asyncio.run(_run())
    assert "requires an HTTPS URL" in json.loads(result)["error"]
    session.call_tool.assert_not_awaited()


def test_gateway_close_clears_state(tmp_path: Path) -> None:
    session = _make_mock_session()
    stdio_cm = _make_mock_stdio_cm()
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    async def _run() -> MCPGateway:
        with _FakeMcpModules(session, stdio_cm):
            gw = MCPGateway()
            await gw.start(config)
            await gw.close()
            return gw

    gw = asyncio.run(_run())
    assert gw._session is None
    assert gw._stdio_cm is None


def test_not_started_raises_runtime_error() -> None:
    gw = MCPGateway()

    async def _run() -> None:
        await gw.search_tools({"query": "test"})

    with pytest.raises(RuntimeError, match="start()"):
        asyncio.run(_run())


def test_empty_content_returns_fallback(tmp_path: Path) -> None:
    session = _make_mock_session()
    empty = MagicMock()
    empty.content = []
    session.call_tool.return_value = empty
    config = tmp_path / "mcp_servers.json"
    config.write_text("{}")

    async def _run() -> str:
        with _FakeMcpModules(session, _make_mock_stdio_cm()):
            gw = MCPGateway()
            await gw.start(config)
            return await gw.search_tools({"query": "anything"})

    result = asyncio.run(_run())
    assert json.loads(result) == {"tools": []}


# ---------------------------------------------------------------------------
# mcp_servers.json.example — the shipped example must describe servers that can
# actually start. Issue #115: the example documented
# `npx -y @github/github-mcp-server stdio`; that npm package does not exist and
# the API image has no Node, so extensible-mcp logged "Failed to connect to
# 'github', skipping" and anyone copying the example got a toolless gateway.
# ---------------------------------------------------------------------------

_CORE_DIR = Path(__file__).resolve().parents[2]
_EXAMPLE_CONFIG = _CORE_DIR / "mcp_servers.json.example"
_DOCKERFILE = _CORE_DIR.parents[1] / "docker" / "Dockerfile"

# Bare (non-absolute) commands the API image can actually resolve on PATH.
# `uvx` arrives with `pip install uv` in docker/Dockerfile. Node exists in the
# image only as the absolute-path binary copied in for the co-located
# Microsoft 365 server (there is no npm/npx), so `npx` is not on this list and
# never should be without a Dockerfile change to match.
_IMAGE_INTERPRETERS = frozenset({"uvx"})


def _example_servers() -> dict[str, dict[str, Any]]:
    raw: dict[str, Any] = json.loads(_EXAMPLE_CONFIG.read_text())
    servers: dict[str, dict[str, Any]] = raw["mcpServers"]
    return servers


def test_example_config_parses_and_every_server_is_launchable() -> None:
    """Mirrors extensible-mcp's own load_config validation.

    `config.load_config` raises ValueError on a server that defines neither
    `command` nor `url`, which would take the whole gateway down at startup.
    """
    servers = _example_servers()
    assert servers, "example config must define at least one server"
    for name, server in servers.items():
        assert isinstance(server, dict), f"server '{name}' must be an object"
        assert "command" in server or "url" in server, (
            f"server '{name}' has neither 'command' nor 'url' — "
            "extensible-mcp's load_config rejects this config outright"
        )


def test_example_config_env_placeholders_are_forwarded_by_the_gateway() -> None:
    """Every `$VAR` a server's `env` block references must be in
    `_FORWARDED_ENV_VARS`, or the value never reaches extensible-mcp and the
    child sees the literal placeholder (drift guard for both Google and M365)."""
    placeholder = re.compile(r"^\$([A-Z0-9_]+)$")
    for name, server in _example_servers().items():
        for key, value in (server.get("env") or {}).items():
            match = placeholder.match(str(value))
            if match is None:
                continue
            assert match.group(1) in _FORWARDED_ENV_VARS, (
                f"server '{name}' env {key}={value} is not forwarded by "
                "orchestrator/mcp_gateway._FORWARDED_ENV_VARS"
            )


def test_example_config_commands_are_present_in_the_api_image() -> None:
    """Every documented `command` must exist in the image that runs it.

    An absolute path has to be one docker/Dockerfile installs; a bare command
    has to be an interpreter the image provides. This is the regression test
    for #115 — an `npx` command fails it, because the image has no Node.
    """
    dockerfile = _DOCKERFILE.read_text()
    for name, server in _example_servers().items():
        command = server.get("command")
        if command is None:
            continue  # url-only server, nothing to launch locally
        if command.startswith("/"):
            # Whole-path match, not bare substring: a plain `in` check would let
            # `/usr/local/bin/work` pass on the strength of the unrelated
            # `/usr/local/bin/workspace-mcp-launch.sh` already in the Dockerfile.
            assert re.search(re.escape(command) + r"(?![\w./-])", dockerfile), (
                f"server '{name}' launches '{command}', which docker/Dockerfile "
                "never installs — it cannot start in the API image"
            )
        else:
            assert command in _IMAGE_INTERPRETERS, (
                f"server '{name}' launches '{command}', which the API image does "
                f"not provide (known interpreters: {sorted(_IMAGE_INTERPRETERS)}). "
                "Install it in docker/Dockerfile or use an absolute path."
            )
