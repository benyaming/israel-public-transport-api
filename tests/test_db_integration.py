"""SQL integration tests against a throwaway Postgres. Set TEST_DB_DSN to run."""
import os
import uuid

import psycopg
import pytest

from israel_transport_api import keys as cli
from israel_transport_api.auth import sql
from israel_transport_api.auth.store import PgKeyStore, generate_key, hash_key

DSN = os.environ.get('TEST_DB_DSN')
pytestmark = pytest.mark.skipif(not DSN, reason='TEST_DB_DSN not set')


@pytest.fixture
def schema():
    """A private schema per run: nothing outside it is ever touched, only it is dropped."""
    name = f'test_apikeys_{uuid.uuid4().hex}'
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute(f'CREATE SCHEMA {name}')
        try:
            yield name
        finally:
            admin.execute(f'DROP SCHEMA {name} CASCADE')


@pytest.fixture
def conn(schema):
    with psycopg.connect(DSN, autocommit=True, options=f'-c search_path={schema}') as c:
        c.execute(sql.DDL)
        c.execute(sql.DDL)  # idempotent
        yield c


@pytest.fixture
async def pool(schema, conn):
    from psycopg_pool import AsyncConnectionPool
    p = AsyncConnectionPool(
        DSN, min_size=1, max_size=2, open=False,
        kwargs={'autocommit': True, 'options': f'-c search_path={schema}'},
    )
    await p.open()
    yield p
    await p.close()


def test_stats_windows_are_independent_of_days(conn):
    day = "(now() AT TIME ZONE 'Asia/Jerusalem')::date"
    conn.execute(
        f"INSERT INTO api_key_usage (key_id, day, channel, endpoint, client, auth_via, calls, errors) "
        f"VALUES (0, {day}, 'rest', 'GET /x', 'curl', 'anonymous', 2, 0), "
        f"(0, {day} - 1, 'rest', 'GET /x', 'old-client', 'anonymous', 5, 0)")
    row = conn.execute(sql.STATS, {'n': 1}).fetchall()[0]
    assert (row[1], row[2], row[3]) == (2, 7, 2)  # today, 7d, Nd
    assert row[6] == ['curl']  # clients limited to the N window
    row = conn.execute(sql.STATS, {'n': 30}).fetchall()[0]
    assert (row[1], row[2], row[3]) == (2, 7, 7)
    assert row[6] == ['curl', 'old-client']
    out = cli.stats_breakdown(conn, 'anonymous', 1)
    assert 'curl' in out and 'old-client' in out  # yesterday's row still feeds the 7d column
    assert cli.stats_overview(conn, 1)


async def test_authenticate_revoke_usage_and_stats(conn, pool):
    store = PgKeyStore(pool, pool)
    key = generate_key()
    conn.execute(sql.INSERT_KEY, ('alice', hash_key(key), key[:12]))
    # duplicate active name refused
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(sql.INSERT_KEY, ('alice', 'other', 'p'))

    key_id = await store.authenticate(key)
    assert key_id is not None
    assert await store.authenticate('wrong') is None
    assert await store.is_active(key_id)
    # authenticate is read-only; last_used_at moves with the background usage write
    assert conn.execute('SELECT last_used_at FROM api_keys').fetchone()[0] is None

    await store.record_usage(key_id, 'rest', 'GET /x', 'curl', 'bearer', False)
    assert conn.execute('SELECT last_used_at FROM api_keys').fetchone()[0] is not None
    await store.record_usage(key_id, 'rest', 'GET /x', 'curl', 'bearer', True)
    await store.record_usage(key_id, 'mcp', 'find_stop_by_code', 'claude-code', 'query', False)
    await store.record_usage(0, 'rest', 'GET /x', 'unknown', 'anonymous', False)
    row = conn.execute("SELECT calls, errors FROM api_key_usage WHERE channel='rest' AND key_id=%s",
                       (key_id,)).fetchone()
    assert row == (2, 1)

    overview = cli.stats_overview(conn, 30)
    assert 'alice' in overview and '(anonymous)' in overview
    assert 'claude-code,curl' in overview

    breakdown = cli.stats_breakdown(conn, 'alice', 30)
    assert 'GET /x' in breakdown and 'find_stop_by_code' in breakdown
    assert 'GET /x' in cli.stats_breakdown(conn, 'anonymous', 30)

    rows = conn.execute(sql.STATS_DAILY, ([key_id], 14)).fetchall()
    assert len(rows) == 1
    assert rows[0][1:] == (3, 1, 'rest GET /x')  # calls, errors, top endpoint
    assert 'rest GET /x' in cli.stats_daily(conn, 'alice', 14)

    assert cli.cmd_revoke(conn, 'alice') == 0
    assert cli.cmd_revoke(conn, 'alice') == 1
    assert await store.authenticate(key) is None
    assert not await store.is_active(key_id)
    # name is reusable once revoked
    conn.execute(sql.INSERT_KEY, ('alice', 'h2', 'p2'))
    assert cli.cmd_list(conn) == 0
