import asyncio
import logging
from asyncio import sleep

from fastapi import APIRouter, Path, Query, Request, WebSocket, WebSocketDisconnect

from israel_transport_api.auth.store import safe_record_usage
from israel_transport_api.siri.client import get_incoming_routes, get_vehicle_location
from israel_transport_api.siri.models import IncomingRoutesResponse
from israel_transport_api.config import env


logger = logging.getLogger('siri_router')

siri_router = APIRouter(prefix='/siri', tags=['Siri'])

# Route template, never the concrete path: keeps usage cardinality bounded.
WS_ENDPOINT = '/siri/track_vehicle/{stop_code}/{vehicle_plate_number}'


@siri_router.get('/get_routes_for_stop/{stop_code}')
async def get_routes_for_stop(
        request: Request,
        stop_code: int = Path(..., description='Stop code', examples=[5200]),
        monitoring_interval: int = Query(30, description='Monitoring interval in minutes')
) -> IncomingRoutesResponse:
    return await get_incoming_routes(request.app.state.conn, stop_code=stop_code, monitoring_interval=monitoring_interval)


@siri_router.get('/get_routes_for_stop_by_id/{stop_id}')
async def get_routes_for_stop_by_id(
        request: Request,
        stop_id: int = Path(..., description='Stop id', examples=[35136]),
        monitoring_interval: int = Query(30, description='Monitoring interval in minutes')
) -> IncomingRoutesResponse:
    return await get_incoming_routes(request.app.state.conn, stop_id=stop_id, monitoring_interval=monitoring_interval)


@siri_router.websocket('/track_vehicle/{stop_code}/{vehicle_plate_number}')
async def track_vehicle(
        ws: WebSocket,
        stop_code: int = Path(..., description='Stop code for tracking'),
        vehicle_plate_number: str = Path(..., description='Vehicle plate number')
):
    await ws.accept()
    store = ws.app.state.auth_store
    state = ws.state
    key_id = getattr(state, 'api_key_id', None)
    if key_id is None:
        await ws.close(code=1008)
        return
    await safe_record_usage(store, state, 'ws', WS_ENDPOINT)

    async def receiver():
        # Nothing is expected from the client; reading is how a disconnect is noticed.
        while (await ws.receive())['type'] != 'websocket.disconnect':
            pass

    async def poller():
        previous_resp = None
        while True:
            try:
                active = await store.is_active(key_id)
            except Exception:
                logger.exception('API key recheck failed')
                await ws.close(code=1011)
                return
            if not active:
                await ws.close(code=1008)
                return
            error = False
            try:
                resp = await get_vehicle_location(vehicle_plate_number, stop_code)
            except asyncio.CancelledError:
                raise
            except BaseException:
                error = True
                raise
            finally:
                await safe_record_usage(store, state, 'ws-poll', WS_ENDPOINT, error=error)
            resp and previous_resp != resp and await ws.send_json(resp.model_dump())
            previous_resp = resp
            await sleep(env.WS_UPDATE_INTERVAL)

    tasks = [asyncio.create_task(receiver()), asyncio.create_task(poller())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    for task in done:
        if not task.cancelled() and not isinstance(task.exception(), WebSocketDisconnect):
            task.result()
