"""MCP interface for the Israel public transport API.

Exposes the same stops / routes / real-time-arrivals operations as MCP tools over
streamable HTTP. The server is mounted onto the FastAPI app (see ``main.py``) and
shares its database connection, which is injected via :func:`set_connection` during
the app lifespan.
"""
import asyncio
import logging

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from psycopg.connection_async import AsyncConnection

from israel_transport_api.auth.paths import route_path
from israel_transport_api.auth.store import KeyStore, safe_record_usage
from israel_transport_api.config import env
from israel_transport_api.gtfs.models import Stop, Route
from israel_transport_api.gtfs.repository import stops_repository, routes_repository
from israel_transport_api.siri.client import get_incoming_routes, get_vehicle_location as _get_vehicle_location
from israel_transport_api.siri.models import IncomingRoutesResponse
from israel_transport_api.siri.siri_models import VehicleLocation

logger = logging.getLogger('mcp_server')


class CountingFastMCP(FastMCP):
    """FastMCP that counts each ``tools/call`` per API key (known tool names only).

    The low-level server is wired to ``self.call_tool`` (see FastMCP.__init__), so this
    override sees every tool call and not the initialize / list handshakes.
    """

    async def call_tool(self, name, arguments):
        known = name in {t.name for t in self._tool_manager.list_tools()}
        error = False
        try:
            result = await super().call_tool(name, arguments)
            error = bool(getattr(result, 'isError', False))
            return result
        except asyncio.CancelledError:
            raise  # the client went away; the call was issued, so it counts as a plain call
        except BaseException:
            error = True
            raise
        finally:
            if known:
                self._record(name, error)

    def _record(self, name: str, error: bool) -> None:
        try:
            state = self.get_context().request_context.request.scope['state']
        except (ValueError, LookupError, AttributeError):
            # Context.request_context raises ValueError outside a request (e.g. stdio or a
            # direct call), and the scope has no state if the auth middleware did not run.
            logger.warning('MCP tool %s called without request state; usage not counted', name)
            return
        if _auth_store is None:
            logger.warning('MCP tool %s called before the auth store is set; usage not counted', name)
            return
        safe_record_usage(_auth_store, state, 'mcp', name, error=error)


# The streamable endpoint lives at "/mcp"; the app is mounted at the root (see
# main.py). Mounting the sub-app at "/mcp" instead would leave its route at "/",
# which makes Starlette 307-redirect "/mcp" -> "/mcp/" — and behind a path-stripping
# reverse proxy that redirect drops the prefix and the client never connects.
mcp = CountingFastMCP(
    'Israel public transport',
    stateless_http=True,
    # Reply to POSTs with plain application/json instead of an SSE stream. This server
    # has no server-initiated messages, and JSON responses survive reverse proxies
    # (e.g. nginx) cleanly, whereas buffered text/event-stream responses can hang the
    # client until it times out.
    json_response=True,
    streamable_http_path='/mcp',
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=bool(env.MCP_ALLOWED_HOSTS),
        allowed_hosts=env.MCP_ALLOWED_HOSTS,
        allowed_origins=env.MCP_ALLOWED_ORIGINS,
    ),
)

# Database connection shared with the FastAPI app; set during the app lifespan.
_conn: AsyncConnection | None = None
# API key store used for per-tool usage counting; set during the app lifespan.
_auth_store: KeyStore | None = None


def set_auth_store(store: KeyStore | None) -> None:
    global _auth_store
    _auth_store = store


class DisableProxyBuffering:
    """ASGI middleware that adds ``X-Accel-Buffering: no`` to MCP responses.

    The MCP client opens a long-lived GET SSE stream and waits for its response
    headers before it will POST ``initialize``. A buffering reverse proxy (nginx's
    default) holds those headers back, so the client never proceeds and times out.
    This header tells nginx not to buffer the response even when ``proxy_buffering``
    is on, so the fix doesn't depend on the proxy being configured correctly.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        # Strip any root_path prefix so the check works whether or not the reverse
        # proxy strips the deployment prefix (e.g. /il_transport) before the app.
        if scope['type'] != 'http' or not route_path(scope).startswith('/mcp'):
            return await self.app(scope, receive, send)

        async def send_wrapper(message):
            if message['type'] == 'http.response.start':
                headers = message.setdefault('headers', [])
                headers.append((b'x-accel-buffering', b'no'))
            await send(message)

        await self.app(scope, receive, send_wrapper)


def set_connection(conn: AsyncConnection) -> None:
    global _conn
    _conn = conn


def _get_conn() -> AsyncConnection:
    if _conn is None:
        raise RuntimeError('Database connection is not initialized')
    return _conn


# Upper bound on result size for caller-controlled (LLM) `limit` arguments.
_MAX_LIMIT = 100


def _clamp_limit(limit: int) -> int:
    return max(1, min(limit, _MAX_LIMIT))


@mcp.tool()
async def find_stop_by_code(stop_code: int) -> Stop:
    """Find a public transport stop by its public stop code (e.g. 5200)."""
    return await stops_repository.find_stop_by_code(stop_code, _get_conn())


@mcp.tool()
async def find_stop_by_id(stop_id: int) -> Stop:
    """Find a public transport stop by its internal GTFS stop id (e.g. 10846)."""
    return await stops_repository.find_stop_by_id(stop_id, _get_conn())


@mcp.tool()
async def search_stops_by_name(query: str, limit: int = 20) -> list[Stop]:
    """Search for stops by (partial) name, e.g. "בנייני האומה" or "Savidor".
    Use this to turn a place the user named into concrete stops before fetching
    arrivals or routes. Returns up to `limit` matches (capped at 100), prefix matches first."""
    return await stops_repository.search_stops_by_name(query, _get_conn(), _clamp_limit(limit))


@mcp.tool()
async def find_stops_by_parent_id(parent_stop_id: int) -> list[Stop]:
    """List the child stops / platforms belonging to a parent station id (e.g. 48631)."""
    return await stops_repository.find_stops_by_parent_id(parent_stop_id, _get_conn())


@mcp.tool()
async def find_nearest_stops(lat: float, lng: float, radius: int = 100) -> list[Stop]:
    """Find stops within ``radius`` meters of a latitude/longitude point (radius max 5000)."""
    radius = max(0, min(radius, 5000))
    return await stops_repository.find_stops_in_area(lat, lng, radius, _get_conn())


@mcp.tool()
async def find_route_by_id(route_id: int) -> Route:
    """Get a route by its GTFS route id."""
    return await routes_repository.find_route_by_id(route_id, _get_conn())


@mcp.tool()
async def search_routes(query: str, limit: int = 20) -> list[Route]:
    """Search for routes/lines by line number (short name) or origin/destination city,
    e.g. "480" or "חיפה". Returns up to `limit` de-duplicated matches (capped at 100),
    exact line-number matches first."""
    return await routes_repository.search_routes(query, _get_conn(), _clamp_limit(limit))


@mcp.tool()
async def get_available_routes_for_stop(stop_code: int) -> list[Route]:
    """List all routes that serve a given stop code."""
    return await routes_repository.get_available_routes_for_stop(stop_code, _get_conn())


@mcp.tool()
async def get_arrivals_for_stop(stop_code: int, monitoring_interval: int = 30) -> IncomingRoutesResponse:
    """Get real-time (SIRI) incoming routes and ETAs for a stop code within the next
    ``monitoring_interval`` minutes."""
    return await get_incoming_routes(_get_conn(), stop_code=stop_code, monitoring_interval=monitoring_interval)


@mcp.tool()
async def get_arrivals_for_stop_by_id(stop_id: int, monitoring_interval: int = 30) -> IncomingRoutesResponse:
    """Get real-time (SIRI) incoming routes and ETAs for a stop, addressed by its GTFS
    stop id, within the next ``monitoring_interval`` minutes."""
    return await get_incoming_routes(_get_conn(), stop_id=stop_id, monitoring_interval=monitoring_interval)


@mcp.tool()
async def get_vehicle_location(vehicle_plate_number: str, stop_code: int) -> VehicleLocation:
    """Get the current GPS location (lat/lng) of a specific vehicle, identified by its
    license-plate / vehicle ref, that is currently inbound to the given stop code.
    Answers "where is my bus right now?". The vehicle ref comes from the `plate_number`
    field of `get_arrivals_for_stop`. Errors if the vehicle is not currently reported as
    approaching that stop."""
    return await _get_vehicle_location(vehicle_plate_number, stop_code)
