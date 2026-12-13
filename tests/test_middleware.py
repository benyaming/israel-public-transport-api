import pytest
from fastapi import FastAPI, WebSocket
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from israel_transport_api.auth.client import normalize_client
from israel_transport_api.auth.middleware import ApiKeyAuthMiddleware, extract_credential
from israel_transport_api.auth.paths import normalize_root_path, route_path
from israel_transport_api.auth.ratelimit import anonymous_limiter
from israel_transport_api.config import env
from tests.conftest import blocked_store, pending_writes, usage


def make_app(store, root_path=''):
    app = FastAPI(root_path=root_path, docs_url='/')

    @app.get('/stop/by_code/{stop_code}')
    async def stop(stop_code: int):
        return {'stop': stop_code}

    @app.get('/boom')
    async def boom():
        from fastapi import HTTPException
        raise HTTPException(status_code=500, detail='x')

    @app.websocket('/ws')
    async def ws_route(ws: WebSocket):
        await ws.accept()
        await ws.send_json({'id': ws.state.api_key_id, 'via': ws.state.auth_via})
        await ws.close()

    async def mcp(request):
        return PlainTextResponse(f'{request.state.api_key_id}')

    app.mount('/', Starlette(routes=[Route('/mcp', mcp, methods=['GET', 'POST'])]))
    app.add_middleware(ApiKeyAuthMiddleware, store_getter=lambda: store)
    return app


def test_normalize_client():
    assert normalize_client('claude-code/2.1 (x)') == 'claude-code'
    assert normalize_client('openai-mcp/1.0.0') == 'openai-mcp'
    assert normalize_client('Mozilla/5.0 (Macintosh)') == 'mozilla'
    assert normalize_client('python-httpx/0.27') == 'python-httpx'
    assert normalize_client('') == 'unknown'
    assert normalize_client(None) == 'unknown'
    assert normalize_client('/1.0') == 'unknown'
    assert normalize_client('Weird$$Agent!/1') == 'weirdagent'
    assert len(normalize_client('a' * 100)) == 32


def test_route_path_helper():
    assert normalize_root_path('//') == ''
    assert normalize_root_path('/il/') == '/il'
    assert route_path({'path': '/il/mcp', 'root_path': '/il'}) == '/mcp'
    assert route_path({'path': '/mcp', 'root_path': '/il'}) == '/mcp'
    assert route_path({'path': '/il', 'root_path': '/il'}) == '/'
    assert route_path({'path': '/mcp', 'root_path': '//'}) == '/mcp'
    assert route_path({'path': '/ilx/mcp', 'root_path': '/il'}) == '/ilx/mcp'


@pytest.mark.parametrize('root_path', ['', '/il', '//'])
def test_public_paths_need_no_key_and_are_not_counted(store, root_path):
    client = TestClient(make_app(store, root_path), root_path=root_path if root_path != '//' else '')
    prefix = root_path if root_path not in ('//',) else ''
    for path in ('/', '/openapi.json', '/redoc', '/docs/oauth2-redirect'):
        r = client.get(prefix + path)
        assert r.status_code != 401, path
    assert usage(store) == []


@pytest.mark.parametrize('headers,params,via', [
    ({'Authorization': 'Bearer good'}, {}, 'bearer'),
    ({'authorization': 'bearer good'}, {}, 'bearer'),
    ({'X-API-Key': 'good'}, {}, 'x-api-key'),
    ({}, {'api_key': 'good'}, 'query'),
])
def test_each_credential_source(store, headers, params, via):
    client = TestClient(make_app(store))
    r = client.get('/stop/by_code/5200', headers={**headers, 'User-Agent': 'claude-code/2.1'}, params=params)
    assert r.status_code == 200
    assert usage(store) == [(1, 'rest', 'GET /stop/by_code/{stop_code}', 'claude-code', via, False)]


def test_protected_responses_are_not_cacheable_public_ones_untouched(store):
    client = TestClient(make_app(store))
    for path in ('/stop/by_code/1', '/mcp'):
        r = client.get(path, headers={'X-API-Key': 'good'})
        assert r.status_code == 200
        assert r.headers['cache-control'] == 'private, no-store'
    assert 'cache-control' not in client.get('/openapi.json').headers


def test_first_credential_wins(store):
    client = TestClient(make_app(store))
    r = client.get('/stop/by_code/1', headers={'Authorization': 'Bearer bad', 'X-API-Key': 'good'})
    assert r.status_code == 401


def test_missing_invalid_revoked_rejected():
    store = _store(revoked={2}, keys={'good': 1, 'old': 2})
    client = TestClient(make_app(store))
    for headers in ({}, {'Authorization': 'Bearer nope'}, {'X-API-Key': 'old'}, {'Authorization': 'Bearer '}):
        r = client.get('/stop/by_code/1', headers=headers)
        assert r.status_code == 401
        assert r.headers['www-authenticate'] == 'Bearer'
        assert r.json() == {'detail': 'Invalid or missing API key'}
    assert usage(store) == []


def _store(**kw):
    from tests.conftest import FakeStore, usage
    return FakeStore(**kw)


def test_anonymous_only_covers_missing_credentials(monkeypatch):
    monkeypatch.setattr(env, 'ANONYMOUS_RATE_LIMIT', 100)
    store = _store()
    client = TestClient(make_app(store))
    assert client.get('/stop/by_code/1').status_code == 200
    assert usage(store) == [(0, 'rest', 'GET /stop/by_code/{stop_code}', 'testclient', 'anonymous', False)]
    assert client.get('/stop/by_code/1', headers={'Authorization': 'Bearer nope'}).status_code == 401


def test_db_error_fails_closed(store):
    store.fail_auth = True
    client = TestClient(make_app(store))
    r = client.get('/stop/by_code/1', headers={'Authorization': 'Bearer good'})
    assert r.status_code == 503
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect('/ws?api_key=good'):
            pass
    assert exc.value.code == 1011


def test_rest_counting_template_422_404_500_and_mcp(store):
    client = TestClient(make_app(store), raise_server_exceptions=False)
    h = {'Authorization': 'Bearer good', 'User-Agent': 'x/1'}
    client.get('/stop/by_code/abc', headers=h)  # 422, route matched
    client.get('/nope/123', headers=h)  # 404 falls to the mount, no route
    client.get('/boom', headers=h)
    client.get('/mcp', headers=h)  # counted by MCP itself, not here
    assert usage(store) == [
        (1, 'rest', 'GET /stop/by_code/{stop_code}', 'x', 'bearer', True),
        (1, 'rest', 'GET /boom', 'x', 'bearer', True),
    ]


def test_usage_failure_never_fails_request(store):
    store.fail_usage = True
    client = TestClient(make_app(store))
    assert client.get('/stop/by_code/1', headers={'Authorization': 'Bearer good'}).status_code == 200


def test_mcp_mount_receives_key_id_and_root_path_stripped(store):
    client = TestClient(make_app(store, '/il'), root_path='/il')
    r = client.get('/mcp', headers={'Authorization': 'Bearer good'})
    assert r.status_code == 200 and r.text == '1'
    assert client.get('/mcp').status_code == 401


def test_websocket_rejected_with_1008(store):
    client = TestClient(make_app(store))
    for url in ('/ws', '/ws?api_key=bad'):
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(url):
                pass
        assert exc.value.code == 1008


def test_websocket_query_key_accepted(store):
    client = TestClient(make_app(store))
    with client.websocket_connect('/ws?api_key=good') as ws:
        assert ws.receive_json() == {'id': 1, 'via': 'query'}


async def test_blocked_write_does_not_delay_rest_response(store):
    import httpx
    from israel_transport_api.auth.store import drain_usage_writes
    gate = blocked_store(store)
    # One event loop for client and app, so the detached write task outlives the request.
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(store)), base_url='http://t') as c:
        r = await c.get('/stop/by_code/1', headers={'Authorization': 'Bearer good'})
    assert r.status_code == 200
    # The response arrived while its usage write is still blocked.
    assert not gate.is_set() and pending_writes() and store.usage == []
    gate.set()
    await drain_usage_writes()
    assert len(store.usage) == 1


def test_query_name_must_be_literal_and_value_is_decoded(store):
    scope = lambda qs: {'headers': [], 'query_string': qs}  # noqa: E731
    assert extract_credential(scope(b'api%5Fkey=good')) is None  # encoded name: not a credential
    assert extract_credential(scope(b'API_KEY=good')) is None
    assert extract_credential(scope(b'x=1&api_key=a%2Bb%20c+d')) == ('a+b c d', 'query')
    client = TestClient(make_app(store))
    assert client.get('/stop/by_code/1?api%5Fkey=good').status_code == 401
    assert client.get('/stop/by_code/1?api_key=%67ood').status_code == 200


UNUSABLE = [
    {'headers': {'Authorization': 'Basic abc'}},
    {'headers': {'Authorization': 'Bearer '}},
    {'headers': {'Authorization': 'Token good'}},
    {'headers': {'X-API-Key': ''}},
    {'headers': {'X-API-Key': '  '}},
    {'params': {'api_key': ''}},
    {'headers': {'Authorization': 'Bearer '}, 'params': {'api_key': ''}},
]


@pytest.mark.parametrize('allow', [0, 100])
@pytest.mark.parametrize('req', UNUSABLE)
def test_present_but_unusable_credential_is_always_401(monkeypatch, allow, req):
    monkeypatch.setattr(env, 'ANONYMOUS_RATE_LIMIT', allow)
    store = _store()
    r = TestClient(make_app(store)).get('/stop/by_code/1', **req)
    assert r.status_code == 401
    assert usage(store) == []


@pytest.mark.parametrize('allow', [0, 100])
def test_no_credential_input_only_anonymous_when_allowed(monkeypatch, allow):
    monkeypatch.setattr(env, 'ANONYMOUS_RATE_LIMIT', allow)
    r = TestClient(make_app(_store())).get('/stop/by_code/1')
    assert r.status_code == (200 if allow else 401)


def test_anonymous_over_limit_gets_429(monkeypatch):
    monkeypatch.setattr(env, 'ANONYMOUS_RATE_LIMIT', 3)
    store = _store()
    client = TestClient(make_app(store))
    for _ in range(3):
        assert client.get('/stop/by_code/1').status_code == 200
    assert len(usage(store)) == 3 and all(u[0] == 0 for u in usage(store))
    r = client.get('/stop/by_code/1')
    assert r.status_code == 429
    assert 1 <= int(r.headers['retry-after']) <= 60
    assert r.headers['cache-control'] == 'private, no-store'
    assert r.headers['content-type'] == 'application/json'
    assert r.json() == {
        'detail': 'Rate limit exceeded: 3 requests per minute without an API key. Send an API key for more.'}
    assert len(usage(store)) == 3


def test_keyed_requests_are_never_limited(monkeypatch):
    monkeypatch.setattr(env, 'ANONYMOUS_RATE_LIMIT', 1)
    client = TestClient(make_app(_store()))
    for _ in range(10):
        assert client.get('/stop/by_code/1', headers={'Authorization': 'Bearer good'}).status_code == 200


def test_invalid_credential_is_401_not_429_with_positive_limit(monkeypatch):
    monkeypatch.setattr(env, 'ANONYMOUS_RATE_LIMIT', 1)
    client = TestClient(make_app(_store()))
    for _ in range(3):
        assert client.get('/stop/by_code/1', headers={'Authorization': 'Bearer nope'}).status_code == 401


def test_anonymous_websocket_rejected_even_with_positive_limit(monkeypatch):
    monkeypatch.setattr(env, 'ANONYMOUS_RATE_LIMIT', 100)
    client = TestClient(make_app(_store()))
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect('/ws'):
            pass
    assert exc.value.code == 1008


def test_public_paths_do_not_consume_budget(monkeypatch):
    monkeypatch.setattr(env, 'ANONYMOUS_RATE_LIMIT', 1)
    client = TestClient(make_app(_store()))
    for path in ('/', '/openapi.json', '/redoc', '/docs/oauth2-redirect') * 3:
        assert client.get(path).status_code != 429
    assert client.get('/stop/by_code/1').status_code == 200
    assert client.get('/stop/by_code/1').status_code == 429


def test_mcp_and_404_consume_budget_and_are_attributed(monkeypatch):
    monkeypatch.setattr(env, 'ANONYMOUS_RATE_LIMIT', 2)
    client = TestClient(make_app(_store()))
    assert client.get('/mcp').status_code == 200
    assert client.get('/nope').status_code == 404
    assert client.get('/mcp').status_code == 429
    assert client.get('/mcp').status_code == 429
    assert client.get('/nope').status_code == 429
    counts, clients = anonymous_limiter.take_summary()
    assert dict(counts) == {'mcp': 2, 'rest': 1} and clients == 1


def test_mcp_attribution_under_root_path(monkeypatch):
    monkeypatch.setattr(env, 'ANONYMOUS_RATE_LIMIT', 1)
    client = TestClient(make_app(_store(), root_path='/il'))
    assert client.get('/il/mcp').status_code == 200
    assert client.get('/il/mcp').status_code == 429
    assert dict(anonymous_limiter.take_summary()[0]) == {'mcp': 1}


def test_ipv6_clients_share_a_budget_per_64(monkeypatch):
    monkeypatch.setattr(env, 'ANONYMOUS_RATE_LIMIT', 1)
    app = make_app(_store())
    assert TestClient(app, client=('2001:db8:1:2::1', 1)).get('/stop/by_code/1').status_code == 200
    assert TestClient(app, client=('2001:db8:1:2::99', 1)).get('/stop/by_code/1').status_code == 429
    assert TestClient(app, client=('2001:db8:1:3::1', 1)).get('/stop/by_code/1').status_code == 200


def test_client_ips_have_independent_budgets(monkeypatch):
    monkeypatch.setattr(env, 'ANONYMOUS_RATE_LIMIT', 1)
    app = make_app(_store())
    a = TestClient(app, client=('1.2.3.4', 123))
    b = TestClient(app, client=('5.6.7.8', 123))
    assert a.get('/stop/by_code/1').status_code == 200
    assert a.get('/stop/by_code/1').status_code == 429
    assert b.get('/stop/by_code/1').status_code == 200
    assert anonymous_limiter.take_summary()[1] == 1


def test_budget_follows_forwarded_client_only_from_a_trusted_proxy(monkeypatch):
    # What uvicorn.run(forwarded_allow_ips=...) wires in production: behind a trusted nginx
    # each real client gets its own budget; an untrusted peer cannot pick its IP via the header.
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
    monkeypatch.setattr(env, 'ANONYMOUS_RATE_LIMIT', 1)
    app = ProxyHeadersMiddleware(make_app(_store()), trusted_hosts='172.18.0.0/16')
    nginx = TestClient(app, client=('172.18.0.5', 40000))
    assert nginx.get('/stop/by_code/1', headers={'X-Forwarded-For': '1.2.3.4'}).status_code == 200
    assert nginx.get('/stop/by_code/1', headers={'X-Forwarded-For': '1.2.3.4'}).status_code == 429
    assert nginx.get('/stop/by_code/1', headers={'X-Forwarded-For': '5.6.7.8'}).status_code == 200
    direct = TestClient(app, client=('9.9.9.9', 40000))
    assert direct.get('/stop/by_code/1', headers={'X-Forwarded-For': '10.0.0.1'}).status_code == 200
    assert direct.get('/stop/by_code/1', headers={'X-Forwarded-For': '10.0.0.2'}).status_code == 429


def test_early_401_and_503_are_not_cacheable(store):
    client = TestClient(make_app(store))
    assert client.get('/stop/by_code/1').headers['cache-control'] == 'private, no-store'
    store.fail_auth = True
    r = client.get('/stop/by_code/1', headers={'Authorization': 'Bearer good'})
    assert r.status_code == 503 and r.headers['cache-control'] == 'private, no-store'


def test_pending_write_caps(monkeypatch, store):
    from israel_transport_api.auth import store as store_mod
    from israel_transport_api.auth.store import safe_record_usage
    monkeypatch.setattr(store_mod, 'ANONYMOUS_PENDING_WRITES', 2)
    monkeypatch.setattr(store_mod, 'MAX_PENDING_WRITES', 4)

    async def scenario():
        gate = blocked_store(store)
        anon = {'api_key_id': 0, 'auth_via': 'anonymous'}
        keyed = {'api_key_id': 1, 'auth_via': 'bearer'}
        for _ in range(5):
            safe_record_usage(store, anon, 'rest', 'GET /x')
        assert len(pending_writes()) == 2
        safe_record_usage(store, keyed, 'rest', 'GET /x')
        safe_record_usage(store, keyed, 'rest', 'GET /x')
        assert len(pending_writes()) == 4
        safe_record_usage(store, keyed, 'rest', 'GET /x')
        assert len(pending_writes()) == 4
        gate.set()
        await store_mod.drain_usage_writes()

    import asyncio
    asyncio.run(scenario())
    assert store_mod.take_dropped_writes() == (1, 3)
    assert store_mod.take_dropped_writes() == (0, 0)


@pytest.mark.parametrize('limit,expected', [(0, False), (5, True)])
def test_openapi_security_alternative(monkeypatch, limit, expected):
    from israel_transport_api.main import app
    monkeypatch.setattr(env, 'ANONYMOUS_RATE_LIMIT', limit)
    app.openapi_schema = None
    try:
        assert ({} in app.openapi()['security']) is expected
    finally:
        app.openapi_schema = None


def test_first_usable_credential_wins_over_unusable_earlier_one(store):
    r = TestClient(make_app(store)).get(
        '/stop/by_code/1', headers={'Authorization': 'Basic abc', 'X-API-Key': 'good'})
    assert r.status_code == 200
    assert usage(store)[0][4] == 'x-api-key'
