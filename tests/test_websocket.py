import asyncio
import time

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from israel_transport_api.auth.middleware import ApiKeyAuthMiddleware
from israel_transport_api.config import env
from israel_transport_api.siri import router as siri
from tests.conftest import FakeStore, blocked_store, pending_writes, usage

URL = '/siri/track_vehicle/5200/123?api_key=good'
TEMPLATE = next(r.path for r in siri.siri_router.routes if r.path.endswith('/track_vehicle/{stop_code}/{vehicle_plate_number}'))


class Loc:
    def __init__(self, n):
        self.n = n

    def __eq__(self, other):
        return isinstance(other, Loc) and self.n == other.n

    def model_dump(self):
        return {'n': self.n}


def leave(ws):
    # Disconnect and give the handler time to finish before TestClient cancels it on exit
    # (the cancel races a handler that is still unwinding; a real server does not do that).
    ws.close()
    time.sleep(0.1)


@pytest.fixture
def setup(monkeypatch):
    store = FakeStore()
    calls = {'n': 0, 'raise': False}

    async def fake_loc(plate, stop):
        calls['n'] += 1
        if calls['raise']:
            raise RuntimeError('upstream')
        return Loc(1)

    monkeypatch.setattr(siri, 'get_vehicle_location', fake_loc)
    monkeypatch.setattr(env, 'WS_UPDATE_INTERVAL', 0.02)
    app = FastAPI()
    app.state.auth_store = store
    app.include_router(siri.siri_router)
    app.add_middleware(ApiKeyAuthMiddleware, store_getter=lambda: store)
    return TestClient(app), store, calls


def test_usage_per_open_and_per_poll_send_on_change(setup):
    client, store, calls = setup
    with client.websocket_connect(URL, headers={'User-Agent': 'webapp/1'}) as ws:
        assert ws.receive_json() == {'n': 1}
        time.sleep(0.15)
        leave(ws)
    channels = [u[1] for u in usage(store)]
    assert channels.count('ws') == 1
    assert channels.count('ws-poll') >= 2
    assert usage(store)[0] == (1, 'ws', TEMPLATE, 'webapp', 'query', False)
    assert all(u[2] == TEMPLATE for u in usage(store))


def test_disconnect_stops_polling(setup):
    client, store, calls = setup
    with client.websocket_connect(URL) as ws:
        ws.receive_json()
        leave(ws)
        # Observed before TestClient's __exit__ would cancel the app anyway: the handler
        # itself must stop polling once the client is gone.
        n = calls['n']
        time.sleep(0.2)
        assert calls['n'] == n


def test_revocation_closes_1008(setup):
    client, store, calls = setup
    with client.websocket_connect(URL) as ws:
        ws.receive_json()
        store.revoked.add(1)
        with pytest.raises(WebSocketDisconnect) as exc:
            while True:
                ws.receive_json()
        assert exc.value.code == 1008


def test_poll_error_counted_and_still_raised(setup):
    client, store, calls = setup
    calls['raise'] = True
    with pytest.raises(Exception):
        with client.websocket_connect(URL) as ws:
            ws.receive_json()
    polls = [u for u in usage(store) if u[1] == 'ws-poll']
    assert polls and polls[0][-1] is True


def test_blocked_write_does_not_delay_ws_update(setup):
    client, store, calls = setup
    gate = blocked_store(store)
    with client.websocket_connect(URL) as ws:
        assert ws.receive_json() == {'n': 1}
        # The update arrived while the usage writes are still blocked.
        assert not gate.is_set() and pending_writes() and store.usage == []
        gate.set()
        leave(ws)
    assert usage(store)


def test_disconnect_right_after_poll_still_records_it(setup, monkeypatch):
    client, store, calls = setup
    monkeypatch.setattr(env, 'WS_UPDATE_INTERVAL', 5)
    with client.websocket_connect(URL) as ws:
        assert ws.receive_json() == {'n': 1}
        leave(ws)
    channels = [u[1] for u in usage(store)]
    assert channels.count('ws') == 1 and channels.count('ws-poll') == 1
