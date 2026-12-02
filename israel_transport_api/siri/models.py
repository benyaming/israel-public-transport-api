from datetime import date, datetime

from pydantic import BaseModel, Field

from israel_transport_api.gtfs.models import Stop, Route
from israel_transport_api.siri.siri_models import VehicleLocation


class IncomingRoutesResponse(BaseModel):
    response_time: datetime = Field(default_factory=datetime.now)
    stop_info: Stop
    incoming_routes: list['IncomingRoute']


class IncomingRoute(BaseModel):
    eta: int = Field(description='Minutes until arrival; 0 when the expected arrival time has already passed.')
    plate_number: str
    route: Route
    dated_vehicle_journey_ref: str | None = Field(
        None, description='SIRI DatedVehicleJourneyRef: numeric part of the trip id, i.e. TripId in the GTFS TripIdToDate.txt.'
    )
    data_frame_ref: date | None = Field(
        None, description='SIRI DataFrameRef: the service date of that trip.'
    )
    aimed_arrival_time: datetime | None = Field(
        None, description='SIRI AimedArrivalTime: scheduled arrival at this stop. Often absent once the trip has started.'
    )
    expected_arrival_time: datetime | None = Field(
        None, description='SIRI ExpectedArrivalTime: predicted arrival at this stop.'
    )


class VehicleLocationResponse(BaseModel):
    latitude: float
    longitude: float

    @classmethod
    def from_siri_model(cls, siri_model: VehicleLocation):
        return cls(
            latitude=siri_model.latitude,
            longitude=siri_model.longitude
        )


IncomingRoutesResponse.model_rebuild()
