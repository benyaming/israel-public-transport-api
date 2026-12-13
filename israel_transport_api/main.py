import asyncio
import os
import sys
from contextlib import asynccontextmanager

import uvicorn
import betterlogging as logging
from fastapi import FastAPI
from psycopg.connection_async import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from israel_transport_api import misc, mcp_server
from israel_transport_api.auth import sql
from israel_transport_api.auth.middleware import ApiKeyAuthMiddleware
from israel_transport_api.auth.paths import normalize_root_path
from israel_transport_api.auth.ratelimit import log_minute_summary
from israel_transport_api.auth.store import PgKeyStore, drain_usage_writes, log_dropped_writes
from israel_transport_api.__version__ import version
from israel_transport_api.config import env
from israel_transport_api.gtfs import init_gtfs_data, stops_router, routes_router
from israel_transport_api.misc import daily_trigger
from israel_transport_api.siri import siri_router


@asynccontextmanager
async def lifespan(_):
    conn = await AsyncConnection.connect(env.DB_DSN)
    app.state.conn = conn
    mcp_server.set_connection(conn)

    # API keys and usage live on their own small pools, never on the shared GTFS
    # connection (which is busy during the daily reload).
    # Separate pools: usage writes can never starve (or be starved by) authentication,
    # and a slow DB fails authentication closed after 5s instead of the 30s default.
    auth_pool = AsyncConnectionPool(
        env.DB_DSN, min_size=1, max_size=4, timeout=5, open=False, kwargs={'autocommit': True})
    usage_pool = AsyncConnectionPool(env.DB_DSN, min_size=1, max_size=2, open=False, kwargs={'autocommit': True})
    await auth_pool.open()
    await usage_pool.open()
    try:
        async with auth_pool.connection() as auth_conn:
            await auth_conn.execute(sql.DDL)
        store = PgKeyStore(auth_pool, usage_pool)
        app.state.auth_pool = auth_pool
        app.state.usage_pool = usage_pool
        app.state.auth_store = store
        mcp_server.set_auth_store(store)

        misc.scheduler.add_job(init_gtfs_data, args=(conn, True,), trigger=daily_trigger)
        misc.scheduler.add_job(log_minute_summary, 'interval', seconds=60)
        misc.scheduler.add_job(log_dropped_writes, 'interval', seconds=60)
        misc.scheduler.start()

        asyncio.create_task(init_gtfs_data(conn))

        # Run the MCP server's session manager alongside the FastAPI app so the mounted
        # streamable-HTTP endpoint at /mcp is served.
        async with mcp_server.mcp.session_manager.run():
            yield
    finally:
        await drain_usage_writes()
        await usage_pool.close()
        await auth_pool.close()


app = FastAPI(
    root_path=normalize_root_path(env.ROOT_PATH),
    docs_url='/',
    title='Israel public transport API',
    version=version,
    lifespan=lifespan
)


app.include_router(stops_router)
app.include_router(routes_router)
app.include_router(siri_router)


def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    schema = FastAPI.openapi(app)
    schema.setdefault('components', {})['securitySchemes'] = {
        'BearerAuth': {'type': 'http', 'scheme': 'bearer'},
        'ApiKeyHeader': {'type': 'apiKey', 'in': 'header', 'name': 'X-API-Key'},
    }
    schema['security'] = [{'BearerAuth': []}, {'ApiKeyHeader': []}]
    if env.ANONYMOUS_RATE_LIMIT > 0:
        schema['security'].append({})  # anonymous (rate limited) is a valid alternative
    app.openapi_schema = schema
    return schema


app.openapi = custom_openapi

# Require an API key on REST, MCP and WebSocket (see auth/middleware.py for the public
# paths). Added once and wraps the routers and the MCP mount alike.
app.add_middleware(ApiKeyAuthMiddleware, store_getter=lambda: app.state.auth_store)

# Keep reverse proxies (nginx) from buffering the MCP SSE responses, which otherwise
# stalls the client's handshake. add_middleware wraps the whole app, mounts included,
# regardless of call order.
app.add_middleware(mcp_server.DisableProxyBuffering)

# Expose the same operations over the Model Context Protocol. The MCP app is mounted
# at the root and serves its endpoint at /mcp (see mcp_server for why this avoids a
# trailing-slash redirect); FastAPI's own routes and docs are matched first.
app.mount('/', mcp_server.mcp.streamable_http_app())

if __name__ == '__main__':
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    uvicorn.run(
        app,
        host='0.0.0.0' if os.getenv('DOCKER_MODE') else '127.0.0.1',
        port=8000,
        use_colors=True,
        log_level=logging.INFO,
        log_config='../uvicorn_logger.json',
        # The rate limit keys on the client IP, which behind nginx is only right when nginx
        # sends X-Forwarded-For and its address is trusted here.
        forwarded_allow_ips=env.FORWARDED_ALLOW_IPS,
    )
