from __future__ import annotations

from datetime import datetime, date

from pydantic import BaseModel, ConfigDict


def _to_pascal(string: str) -> str:
    return ''.join(word.capitalize() for word in string.split('_'))


class BaseModelPascal(BaseModel):
    model_config = ConfigDict(alias_generator=_to_pascal)


class MonitoredStopVisit(BaseModelPascal):
    """
    Describes a response with set of arriving lines to the station.
    """
    item_identifier: str  # Unique identifier of the MonitoredStopVisit.
    monitoring_ref: str  # The monitored stop code.
    monitored_vehicle_journey: MonitoredVehicleJourney


class MonitoredVehicleJourney(BaseModelPascal):
    """
    Describes one arriving vehicle item.
    """
    published_line_name: str  # The line number, as published on the vehicle like (561, 7, א99). The value is reference to route_short_name at the GTFS.
    line_ref: str  # GTFS ref to line.
    direction_ref: str  # GTFS ref to direction.
    operator_ref: str  # GTFS ref to operator.
    destination_ref: str  # GTFS ref to destination.
    vehicle_ref: str  # Vehicle's license plate number
    framed_vehicle_journey_ref: FramedVehicleJourneyRef  # SIRI's own trip reference; not guaranteed to equal the GTFS trip_id.
    origin_aimed_departure_time: datetime | None = None  # Scheduled departure of the trip from its first stop.
    vehicle_location: VehicleLocation | None = None  # class for vehicle current location.
    monitored_call: MonitoredCall  # class for vehicle's predicted arrival time.


class FramedVehicleJourneyRef(BaseModelPascal):
    """
    SIRI's reference to the trip. DatedVehicleJourneyRef need not equal the GTFS trip_id
    (or TripId). LineRef and OriginAimedDepartureTime can help identify candidate GTFS trips;
    a unique match is not guaranteed.
    """
    data_frame_ref: date  # Service date of the trip.
    dated_vehicle_journey_ref: str  # SIRI trip id.


class VehicleLocation(BaseModelPascal):
    """
    Describes vehicle's current location.
    """
    latitude: float
    longitude: float


class MonitoredCall(BaseModelPascal):
    """
    Describes expected vehicle arrival time, predicted by SIRI server
    """
    stop_point_ref: str | None = None  # stop_id in GTFS. Usually the same as passed to request.
    order: str | None = None  # Monitored stop order. The first stop is at order 1
    aimed_arrival_time: datetime | None = None  # Planned arrival time to the Monitored stop. The value will be pass only when the Vehicle have not started the journey.
    expected_arrival_time: datetime | None = None  # Expected arrival time to the Monitored stop.
    arrival_platform_name: str | None = None  # Arrival platform name, mainly for trains.


MonitoredStopVisit.model_rebuild()
MonitoredVehicleJourney.model_rebuild()
FramedVehicleJourneyRef.model_rebuild()
VehicleLocation.model_rebuild()
MonitoredCall.model_rebuild()
