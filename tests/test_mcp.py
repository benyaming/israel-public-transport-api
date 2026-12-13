import pytest
from mcp.server.fastmcp.exceptions import ToolError

from israel_transport_api import mcp_server
from israel_transport_api.auth.store import drain_usage_writes
from tests.conftest import blocked_store, pending_writes


class FakeRequest:
    def __init__(self, state):
        self.scope = {'state': state}


class FakeRC:
    def __init__(self, state):
        self.request = FakeRequest(state)


def State():
    return {'api_key_id': 7, 'auth_via': 'bearer', 'client': 'claude-code'}


@pytest.fixture
def wired(store, monkeypatch):
    mcp_server.set_auth_store(store)
    monkeypatch.setattr(mcp_server.mcp._mcp_server.__class__, 'request_context',
                        property(lambda self: FakeRC(State())), raising=False)
    yield store
    mcp_server.set_auth_store(None)


def test_handler_is_the_override():
    # FastMCP registers self.call_tool with the low-level server, so the subclass override is hit.
    assert isinstance(mcp_server.mcp, mcp_server.CountingFastMCP)


async def test_known_tool_counted_once_unknown_not(wired, monkeypatch):
    async def fake_find(code, conn):
        return []

    monkeypatch.setattr(mcp_server.routes_repository, 'get_available_routes_for_stop', fake_find)
    monkeypatch.setattr(mcp_server, '_conn', object())
    await mcp_server.mcp.call_tool('get_available_routes_for_stop', {'stop_code': 5200})
    await drain_usage_writes()
    assert wired.usage == [(7, 'mcp', 'get_available_routes_for_stop', 'claude-code', 'bearer', False)]
    with pytest.raises(ToolError):
        await mcp_server.mcp.call_tool('no_such_tool', {})
    await drain_usage_writes()
    assert len(wired.usage) == 1


async def test_tool_error_counted_as_error_and_reraised(wired, monkeypatch):
    async def fail(code, conn):
        raise ValueError('nope')

    monkeypatch.setattr(mcp_server.stops_repository, 'find_stop_by_code', fail)
    monkeypatch.setattr(mcp_server, '_conn', object())
    with pytest.raises(ToolError):
        await mcp_server.mcp.call_tool('find_stop_by_code', {'stop_code': 1})
    await drain_usage_writes()
    assert wired.usage[-1][-1] is True


async def test_usage_failure_does_not_break_tool(wired, monkeypatch):
    async def fake_find(code, conn):
        return []

    monkeypatch.setattr(mcp_server.routes_repository, 'get_available_routes_for_stop', fake_find)
    monkeypatch.setattr(mcp_server, '_conn', object())
    wired.fail_usage = True
    await mcp_server.mcp.call_tool('get_available_routes_for_stop', {'stop_code': 1})


async def test_blocked_write_does_not_delay_tool_and_cancel_counts_as_plain_call(wired, monkeypatch):
    import asyncio

    async def fake_find(code, conn):
        return []

    monkeypatch.setattr(mcp_server.routes_repository, 'get_available_routes_for_stop', fake_find)
    monkeypatch.setattr(mcp_server, '_conn', object())
    gate = blocked_store(wired)
    await mcp_server.mcp.call_tool('get_available_routes_for_stop', {'stop_code': 1})
    # The tool returned while its usage write is still blocked.
    assert not gate.is_set() and pending_writes() and wired.usage == []
    gate.set()
    await drain_usage_writes()
    assert len(wired.usage) == 1

    wired.usage.clear()

    async def hang(code, conn):
        await asyncio.sleep(60)

    monkeypatch.setattr(mcp_server.routes_repository, 'get_available_routes_for_stop', hang)
    task = asyncio.create_task(mcp_server.mcp.call_tool('get_available_routes_for_stop', {'stop_code': 1}))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await drain_usage_writes()
    assert wired.usage == [(7, 'mcp', 'get_available_routes_for_stop', 'claude-code', 'bearer', False)]


async def test_missing_request_state_warns_and_does_not_break_tool(store, monkeypatch, caplog):
    async def fake_find(code, conn):
        return []

    mcp_server.set_auth_store(store)
    monkeypatch.setattr(mcp_server.routes_repository, 'get_available_routes_for_stop', fake_find)
    monkeypatch.setattr(mcp_server, '_conn', object())
    with caplog.at_level('WARNING'):
        await mcp_server.mcp.call_tool('get_available_routes_for_stop', {'stop_code': 1})
    assert 'usage not counted' in caplog.text
    assert store.usage == []
    mcp_server.set_auth_store(None)
