import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from pydantic import TypeAdapter
from httpx import ReadTimeout, ConnectError
from psycopg.connection_async import AsyncConnection

from israel_transport_api.config import env
from israel_transport_api.gtfs.repository import routes_repository, stops_repository
from israel_transport_api.misc import http_client
from israel_transport_api.siri.exceptions import SiriException
from israel_transport_api.siri.models import IncomingRoute, IncomingRoutesResponse
from israel_transport_api.siri.siri_models import MonitoredStopVisit, VehicleLocation

RETRY_COUNT = 3
ISRAEL_TZ = ZoneInfo('Asia/Jerusalem')
logger = logging.getLogger('siri_client')


def _eta_minutes(arrival: datetime, now: datetime) -> int:
    """Whole minutes from `now` until `arrival`, never negative. SIRI sends offset-aware
    times; a naive one is taken as Israel local time rather than the server's clock.
    Both sides go to UTC first: aware datetimes sharing one tzinfo subtract as wall-clock
    times, which miscounts across a DST switch."""
    if arrival.tzinfo is None:
        arrival = arrival.replace(tzinfo=ISRAEL_TZ)
    delta = arrival.astimezone(timezone.utc) - now.astimezone(timezone.utc)
    return max(0, int(delta.total_seconds() // 60))


async def _make_request(stop_code: int, monitoring_interval: int, retry_count: int = 0) -> list[MonitoredStopVisit]:
    params = {
        'Key': env.API_KEY,
        'MonitoringRef': stop_code,
        'PreviewInterval': f'PT{monitoring_interval}M'
    }

    try:
        resp = await http_client.get(env.SIRI_URL, params=params)
    except (ReadTimeout, ConnectError):
        logger.error('Read timeout!')
        if retry_count >= RETRY_COUNT:
            raise SiriException('Siri API is not responding', 2, status_code=502)
        return await _make_request(stop_code, monitoring_interval, retry_count + 1)

    raw_data: dict = resp.json()
    raw_stop_data: list[dict] = raw_data.get('Siri', {}).get('ServiceDelivery', {}).get('StopMonitoringDelivery', [])

    if len(raw_stop_data) == 0:
        raise SiriException('No data received', 3, status_code=400)

    if raw_stop_data[0]['Status'] != 'true':
        message = raw_stop_data[0].get('ErrorCondition', {}).get('Description')
        raise SiriException(message, 1)

    parsed_data = TypeAdapter(list[MonitoredStopVisit]).validate_python(raw_stop_data[0]['MonitoredStopVisit'])  # currently support for one stop code
    return parsed_data


async def get_incoming_routes(
    conn: AsyncConnection,
    *,
    stop_code: int | None = None,
    stop_id: int | None = None,
    monitoring_interval: int = 30
) -> IncomingRoutesResponse:
    if stop_id is not None:
        stop_info = await stops_repository.find_stop_by_id(stop_id, conn)
    elif stop_code is not None:
        stop_info = await stops_repository.find_stop_by_code(stop_code, conn)
    else:
        raise ValueError('Either stop_code or stop_id must be provided')

    siri_data = await _make_request(stop_info.code, monitoring_interval)

    now = datetime.now(ISRAEL_TZ)
    incoming_routes: list[IncomingRoute] = []
    for stop_visit in siri_data:
        journey = stop_visit.monitored_vehicle_journey
        call = journey.monitored_call
        arrival_time = call.expected_arrival_time or call.aimed_arrival_time
        if arrival_time is None:
            logger.warning('Stop visit %s has no arrival time, skipping', stop_visit.item_identifier)
            continue
        route = await routes_repository.find_route_by_id(int(journey.line_ref), conn)
        incoming_routes.append(
            IncomingRoute(
                eta=_eta_minutes(arrival_time, now),
                route=route,
                plate_number=journey.vehicle_ref,
                dated_vehicle_journey_ref=journey.framed_vehicle_journey_ref.dated_vehicle_journey_ref,
                data_frame_ref=journey.framed_vehicle_journey_ref.data_frame_ref,
                origin_aimed_departure_time=journey.origin_aimed_departure_time,
                aimed_arrival_time=call.aimed_arrival_time,
                expected_arrival_time=call.expected_arrival_time,
            )
        )

    resp = IncomingRoutesResponse(stop_info=stop_info, incoming_routes=sorted(incoming_routes, key=lambda r: r.eta))
    return resp


async def get_vehicle_location(vehicle_plate_number: str, stop_code: int) -> VehicleLocation:
    siri_data = await _make_request(stop_code, 30)
    vehicle = list(
        filter(
            lambda m: m.monitored_vehicle_journey.vehicle_ref == vehicle_plate_number,
            siri_data
        )
    )
    if len(vehicle) == 0:
        raise ValueError(f'Vehicle {vehicle_plate_number} is not currently reported as inbound to stop {stop_code}')
    current_location = vehicle[0].monitored_vehicle_journey.vehicle_location
    return current_location
